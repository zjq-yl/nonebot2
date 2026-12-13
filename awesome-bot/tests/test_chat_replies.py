"""Verify QQ message boundaries with a simulated model and OneBot adapter."""

import importlib
import json
import sys
from pathlib import Path
from time import monotonic, time
from types import ModuleType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import ANY, AsyncMock, Mock, patch

from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.exception import ActionFailed

# 用测试包加载回复模块，使这组用例只启动替身服务和模拟的 QQ 适配器。
PACKAGE = "_chat_replies_subject"
package = ModuleType(PACKAGE)
package.__path__ = [
    str(Path(__file__).resolve().parents[1] / "awesome_bot/plugins/ai_agent")
]
modules = {PACKAGE: package}
group_package = ModuleType(f"{PACKAGE}.group_chat")
group_package.__path__ = [str(Path(package.__path__[0]) / "group_chat")]
modules[group_package.__name__] = group_package
for name, exports in {
    "chat_deletion": {"install_chat_deletion": Mock()},
    "life.daily_life": {"install_life_schedule": Mock()},
    "group_chat.bridge": {"install_group_bridge": Mock()},
    "memory.long_term": {"queue_private_messages": Mock()},
    "memory.history": {"load_history": AsyncMock(), "format_user_message": Mock()},
    "poke": {"install_poke_handlers": Mock()},
    "memory.tools": {"TOOLS": [], "search_memory": AsyncMock()},
}.items():
    stub = ModuleType(f"{PACKAGE}.{name}")
    vars(stub).update(exports)
    modules[stub.__name__] = stub
chat_matcher = Mock()
chat_matcher.handle.return_value = lambda handler: handler
with (
    patch.dict(sys.modules, modules),
    patch("nonebot.on_message", return_value=chat_matcher),
    patch("nonebot.get_plugin_config", side_effect=lambda model: model()),
):
    agent = importlib.import_module(f"{PACKAGE}.agent")
    meme_reply = importlib.import_module(f"{PACKAGE}.media.meme_reply")
    group_reply = importlib.import_module(f"{PACKAGE}.group_chat.reply")

BURST = "<QQ_SPLIT>\n你这也太拼了\n先吃点东西吧"


class ChatReplyTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        agent._group_topic_cooldowns.clear()
        agent._group_intent_cooldowns.clear()
        agent._recent_group_replies.clear()

    async def test_xiaoli_can_make_a_meme_in_chat_without_a_command(self) -> None:
        caption = "今天也太棒了"
        artwork = b"generated-image"
        meme = Mock(generate=Mock(return_value=artwork))
        manager = Mock(get_meme=Mock(return_value=meme), check=Mock(return_value=True))
        call = SimpleNamespace(
            id="make",
            type="function",
            function=SimpleNamespace(
                name=agent.STICKER_TOOL_NAME,
                arguments=json.dumps({"id": "meme_praise", "caption": caption}),
            ),
        )
        reply = Mock(
            content=None,
            tool_calls=[call],
            model_dump=Mock(return_value={"role": "assistant"}),
        )
        completion = SimpleNamespace(choices=[SimpleNamespace(message=reply)])
        personality = Mock(hints=tuple)
        for message, draws in (
            ("我今天把活全干完了", [0.05]),
            ("小黎，帮我做个表情包", []),
        ):
            with self.subTest(message=message):
                text = Message(message)
                event = PrivateMessageEvent.model_construct(
                    self_id=123,
                    user_id=555,
                    message_id=10,
                    time=int(time()),
                    message=text,
                    original_message=text,
                    sub_type="friend",
                )
                complete = AsyncMock(return_value=completion)
                client = Mock()
                client.chat.completions.create = complete
                bot = Mock(send=AsyncMock())
                with (
                    patch.object(agent, "client", client),
                    patch.object(agent, "load_history", AsyncMock(return_value=[])),
                    patch.object(
                        agent,
                        "load_personality",
                        AsyncMock(return_value=personality),
                    ),
                    patch.object(agent, "is_admin_private", return_value=False),
                    patch.object(
                        agent,
                        "_format_context_message",
                        side_effect=lambda _, text: text,
                    ),
                    patch.object(agent, "random", side_effect=draws),
                    patch.object(meme_reply, "_manager", return_value=manager),
                ):
                    await agent._reply_directly(bot, [event], {}, "private:555")

                complete.assert_awaited_once()
                tool = next(
                    item
                    for item in complete.await_args.kwargs["tools"]
                    if item["function"]["name"] == agent.STICKER_TOOL_NAME
                )
                self.assertIn("meme_praise", tool["function"]["description"])
                bot.send.assert_awaited_once()
                self.assertEqual(
                    list(bot.send.await_args.args[1]),
                    [MessageSegment.image(artwork)],
                )
        self.assertEqual(meme.generate.call_count, 2)
        meme.generate.assert_called_with([], [caption], {})
        manager.check.assert_any_call("QQClient_123_555", "praise")

    async def test_group_reply_sends_each_short_message_and_quotes_once(self) -> None:
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            message=Message(),
            original_message=Message(),
        )
        bot = Mock(send=AsyncMock())
        text = "你这也太拼了\n先吃点东西吧"
        draft = AsyncMock(return_value=(text, [555], False, None))
        pause = AsyncMock()
        with (
            patch.object(agent, "_generate_reply", draft),
            patch.object(agent, "should_quote_group_reply", return_value=True),
            patch.object(agent, "random", return_value=0.75),
            patch.object(agent.asyncio, "sleep", pause),
        ):
            await agent._reply_directly(bot, [event], {}, "group:20")

        first, second = bot.send.await_args_list
        self.assertEqual(first.args[1][0], MessageSegment.at(555))
        self.assertEqual(first.args[1].extract_plain_text().strip(), "你这也太拼了")
        self.assertTrue(first.kwargs["reply_message"])
        self.assertEqual(list(second.args[1]), [MessageSegment.text("先吃点东西吧")])
        self.assertFalse(second.kwargs["reply_message"])
        pause.assert_awaited_once_with(len("先吃点东西吧") / 7.5)

    async def test_chat_reply_keeps_message_ids_out_of_private_and_group_text(
        self,
    ) -> None:
        question = Message("能帮我看看这段话吗")
        fields = {
            "self_id": 123,
            "user_id": 555,
            "message_id": 221970826,
            "time": int(time()),
            "message": question,
            "original_message": question,
        }
        metadata_reply = '{"消息ID": 221970826} 来了来了，别催'
        for event, key in (
            (PrivateMessageEvent.model_construct(**fields), "private:555"),
            (GroupMessageEvent.model_construct(**fields, group_id=20), "group:20"),
        ):
            with self.subTest(key=key):
                bot = Mock(send=AsyncMock())
                draft = AsyncMock(return_value=(metadata_reply, [], None))
                with (
                    patch.object(agent, "client", Mock()),
                    patch.object(agent, "_reply_to_messages", draft),
                    patch.object(agent, "_choose_reply_mode", return_value="text"),
                    patch.object(agent, "should_quote_group_reply", return_value=True),
                ):
                    await agent._reply_directly(bot, [event], {}, key)

                bot.send.assert_awaited_once()
                self.assertEqual(
                    bot.send.await_args.args[1].extract_plain_text(), "来了来了，别催"
                )
                self.assertEqual(
                    bot.send.await_args.kwargs.get("reply_message", False),
                    key == "group:20",
                )

    async def test_buried_group_call_uses_a_real_mention_of_the_caller(self) -> None:
        bot = Bot(Mock(), "123")
        sender = 555
        for content, mention, draft_text, answer in (
            ("", True, "怎么啦", "怎么啦"),
            ("小黎小黎，来一下~", False, "我在呀", "我在呀"),
            ("嘿，想喊你一下", True, "<ASK_CALLER> 怎么啦", "怎么啦"),
        ):
            with self.subTest(content=content):
                message = Message(content)
                original = MessageSegment.at(123) + message if mention else message
                event = GroupMessageEvent.model_construct(
                    self_id=123,
                    user_id=sender,
                    group_id=20,
                    message_id=10,
                    message=message,
                    original_message=original,
                    time=int(time()),
                )
                state = {}
                await group_reply.track_group_activity(event, state)
                await group_reply.track_group_activity(
                    event.model_copy(update={"message_id": 11}),
                    {},
                )
                send = AsyncMock()
                draft = AsyncMock(return_value=(draft_text, [], False, None))
                with (
                    patch.object(bot, "call_api", send),
                    patch.object(agent, "_generate_reply", draft),
                    patch.object(chat_matcher, "finish", AsyncMock()),
                ):
                    self.assertTrue(agent._should_answer(event))
                    await agent.handle_chat(bot, event, state)

                draft.assert_awaited_once()
                send.assert_awaited_once()
                result = send.await_args.kwargs["message"]
                self.assertEqual(result[0], MessageSegment.at(sender))
                self.assertEqual(result.extract_plain_text().strip(), answer)

    async def test_same_short_reply_can_be_sent_as_one_message(self) -> None:
        event = PrivateMessageEvent.model_construct(
            message_id=10,
            message=Message(),
            original_message=Message(),
        )
        bot = Mock(send=AsyncMock())
        text = "你这也太拼了，先吃点东西吧"
        draft = AsyncMock(return_value=(text, [], False, None))
        with (
            patch.object(agent, "_generate_reply", draft),
            patch.object(agent, "random", return_value=0.25),
        ):
            await agent._reply_directly(bot, [event], {}, "private:10")

        bot.send.assert_awaited_once()
        self.assertEqual(bot.send.await_args.args[1].extract_plain_text(), text)

    async def test_group_topic_reply_sends_one_onebot_message(self) -> None:
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=Message("这题怎么解决"),
            original_message=Message("这题怎么解决"),
        )
        bot = Bot(Mock(), "123")
        send = AsyncMock()
        pause = AsyncMock()
        draft = AsyncMock(
            return_value=group_reply.GroupTopicReply(
                event,
                "这题我也遇到过。更新之后就好了",
                "INTEREST",
            )
        )
        topic = Mock(
            collect=AsyncMock(return_value=[event]),
            events=[],
            interrupted=False,
        )
        with (
            patch.object(bot, "call_api", send),
            patch.object(agent, "_choose_group_topic_reply", draft),
            patch.object(agent, "random", return_value=0.69),
            patch.object(agent, "_remaining", return_value=1.2),
            patch.object(agent.asyncio, "sleep", pause),
        ):
            await agent._run_group_topic(bot, {}, "123:group:20", topic, 8)

        calls = send.await_args_list
        self.assertEqual([call.args for call in calls], [("send_msg",)])
        self.assertEqual(
            [call.kwargs["message"].extract_plain_text() for call in calls],
            ["这题我也遇到过。更新之后就好了"],
        )
        self.assertEqual([call.kwargs["group_id"] for call in calls], [20])
        pause.assert_not_awaited()
        next_message = Message("大家下一步怎么安排？")
        next_event = event.model_copy(
            update={
                "message_id": 11,
                "user_id": 777,
                "message": next_message,
                "original_message": next_message,
            }
        )
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_group_topics", {}),
            patch.object(agent, "_run_group_topic", AsyncMock()) as decide,
        ):
            await agent._handle_group_topic(bot, next_event, {}, "123:group:20")
        decide.assert_awaited_once()

    async def test_public_topic_reply_uses_configured_chance(self) -> None:
        message = Message("这个方案还挺有意思的")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        chance = agent.config.group_public_topic_reply_chance
        self.assertEqual(agent._group_audience(event), "open")
        for draw, expected_sends in ((chance - 0.001, 1), (chance, 0)):
            with self.subTest(draw=draw):
                topic = Mock(
                    collect=AsyncMock(return_value=[event]),
                    events=[],
                    interrupted=False,
                )
                selected = group_reply.GroupTopicReply(event, "我觉得可以", "INTEREST")
                with (
                    patch.object(
                        agent,
                        "_choose_group_topic_reply",
                        AsyncMock(return_value=selected),
                    ),
                    patch.object(
                        agent,
                        "_reply_messages",
                        AsyncMock(return_value=[message]),
                    ),
                    patch.object(
                        agent, "_send_reply", AsyncMock(return_value=False)
                    ) as send,
                    patch.object(agent, "random", return_value=draw) as probability,
                ):
                    await agent._run_group_topic(Mock(), {}, "123:group:20", topic, 8)
                probability.assert_called_once()
                self.assertEqual(send.await_count, expected_sends)

    async def test_first_batch_reply_is_quoted_when_new_messages_arrive(self) -> None:
        original = Message("怎么把这条日志打开？")
        question = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=original,
            original_message=original,
        )
        later = [question.model_copy(update={"message_id": i}) for i in range(11, 18)]
        state = {}
        await group_reply.track_group_activity(question, state)
        for event in later:
            await group_reply.track_group_activity(event, {})
        topic = Mock(
            collect=AsyncMock(return_value=[question]),
            events=later.copy(),
            interrupted=False,
            recent_messages=Mock(return_value=later.copy()),
        )
        bot = Bot(Mock(), "123")
        send = AsyncMock()
        draft = AsyncMock(
            return_value=group_reply.GroupTopicReply(
                question,
                "用文本编辑器就能看",
                "INTEREST",
            )
        )
        with (
            patch.object(bot, "call_api", send),
            patch.object(agent, "_choose_group_topic_reply", draft),
            patch.object(agent, "random", return_value=0.69),
        ):
            await agent._run_group_topic(bot, state, "123:group:20", topic, 8)

        draft.assert_awaited_once()
        self.assertEqual(draft.await_args.args, (bot, [question]))
        send.assert_awaited_once()
        message = send.await_args.kwargs["message"]
        self.assertEqual(message[0], MessageSegment.reply(question.message_id))
        self.assertEqual(message.extract_plain_text(), "用文本编辑器就能看")

    async def test_new_answer_is_buffered_for_the_next_round(self) -> None:
        question = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=Message("各位，这个权限从哪开"),
            original_message=Message("各位，这个权限从哪开"),
        )
        answer = question.model_copy(
            update={
                "user_id": 777,
                "message_id": 11,
                "message": Message("管理面板里能开"),
                "original_message": Message("管理面板里能开"),
            }
        )
        topic = group_reply.GroupTopic()
        bot = Mock()

        async def decide(
            _bot: Bot, batch: list[GroupMessageEvent], **_kwargs: object
        ) -> group_reply.GroupTopicReply | None:
            if answer in batch:
                return None
            topic.add(answer)
            return group_reply.GroupTopicReply(question, "去管理面板看看", "INTEREST")

        with (
            patch.object(topic, "collect", AsyncMock(return_value=[question])),
            patch.object(
                agent, "_choose_group_topic_reply", AsyncMock(side_effect=decide)
            ) as choose,
            patch.object(agent, "random", return_value=0),
            patch.object(agent, "_send_reply", AsyncMock()) as send,
        ):
            await agent._run_group_topic(bot, {}, "123:group:20", topic, 8)

        self.assertEqual(choose.await_args.args, (bot, [question]))
        choose.assert_awaited_once()
        send.assert_awaited_once()
        self.assertEqual(topic.recent_messages(), [answer])

    async def test_silent_decision_starts_the_next_public_round(self) -> None:
        message = Message("大家怎么看这个方案？")
        first = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        next_event = first.model_copy(update={"message_id": 11})
        key = "123:group:20"
        calls = 0

        async def decide(
            _bot: Bot, _batch: list[GroupMessageEvent], **_kwargs: object
        ) -> group_reply.GroupTopicReply | None:
            nonlocal calls
            calls += 1
            if calls == 1:
                agent._group_topics[key].add(next_event)
                return None
            return group_reply.GroupTopicReply(next_event, "我也想听听", "INTEREST")

        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_group_topics", {}),
            patch.object(agent.config, "group_topic_quiet_seconds", 0),
            patch.object(agent, "_choose_group_topic_reply", side_effect=decide),
            patch.object(agent, "_reply_messages", AsyncMock(return_value=[message])),
            patch.object(agent, "_send_reply", AsyncMock()) as send,
            patch.object(agent, "random", return_value=0),
        ):
            await agent._handle_group_topic(Mock(), first, {}, key)

        self.assertEqual(calls, 2)
        send.assert_awaited_once()

    async def test_new_messages_during_decisions_enter_later_rounds(self) -> None:
        message = Message("大家怎么看这个方案？")
        first = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        second = first.model_copy(update={"message_id": 11})
        third = first.model_copy(update={"message_id": 12})
        key = "123:group:20"
        seen: list[list[int]] = []
        second_round = 2

        async def decide(
            _bot: Bot, batch: list[GroupMessageEvent], **_kwargs: object
        ) -> group_reply.GroupTopicReply:
            seen.append([item.message_id for item in batch])
            if len(seen) == 1:
                agent._group_topics[key].add(second)
                target = first
            elif len(seen) == second_round:
                agent._group_topics[key].add(third)
                target = second
            else:
                target = third
            return group_reply.GroupTopicReply(target, "我也觉得可以", "INTEREST")

        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_group_topics", {}),
            patch.object(agent.config, "group_topic_quiet_seconds", 0),
            patch.object(agent, "_choose_group_topic_reply", side_effect=decide),
            patch.object(agent, "_reply_messages", AsyncMock(return_value=[message])),
            patch.object(agent, "_send_reply", AsyncMock()) as send,
            patch.object(agent, "random", return_value=0),
        ):
            await agent._handle_group_topic(Mock(), first, {}, key)

        self.assertEqual(seen, [[10], [11], [12]])
        self.assertEqual(send.await_count, 3)

    async def test_message_during_send_reenters_next_round_without_cooldown(
        self,
    ) -> None:
        message = Message("大家聊聊这个吧")
        first = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        second = first.model_copy(update={"message_id": 11})
        key = "123:group:20"

        async def decide(
            _bot: Bot, batch: list[GroupMessageEvent], **_kwargs: object
        ) -> group_reply.GroupTopicReply:
            return group_reply.GroupTopicReply(batch[-1], "可以呀", "INTEREST")

        async def send(*_args: object) -> bool:
            if sent.await_count == 1:
                agent._group_topics[key].add(second)
            return True

        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_group_topics", {}),
            patch.object(agent.config, "group_topic_quiet_seconds", 0),
            patch.object(agent, "_choose_group_topic_reply", side_effect=decide),
            patch.object(agent, "_reply_messages", AsyncMock(return_value=[message])),
            patch.object(agent, "_send_reply", side_effect=send) as sent,
            patch.object(agent, "random", return_value=0),
        ):
            await agent._handle_group_topic(Mock(), first, {}, key)

        self.assertEqual(sent.await_count, 2)

    async def test_group_call_uses_the_public_reply_probability(self) -> None:
        message = Message("来冒个泡呗，还有谁在线")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        later = [event.model_copy(update={"message_id": i}) for i in range(11, 18)]
        chance = agent.config.group_public_topic_reply_chance
        for draw, expected_sends in ((chance - 0.001, 1), (chance, 0)):
            with self.subTest(draw=draw):
                topic = Mock(
                    collect=AsyncMock(return_value=[event]),
                    events=later.copy(),
                    interrupted=False,
                    recent_messages=Mock(return_value=later.copy()),
                )
                choose = AsyncMock(
                    return_value=group_reply.GroupTopicReply(
                        event,
                        "我冒个泡",
                        "GROUP_CALL",
                    )
                )
                bot = Mock(send=AsyncMock())
                with (
                    patch.object(agent, "_choose_group_topic_reply", choose),
                    patch.object(agent, "random", return_value=draw) as probability,
                    patch.object(
                        agent, "_send_reply", AsyncMock(return_value=False)
                    ) as send,
                ):
                    await agent._run_group_topic(bot, {}, "123:group:20", topic, 8)
                choose.assert_awaited_once()
                probability.assert_called_once()
                self.assertEqual(send.await_count, expected_sends)

    async def test_group_intent_uses_recent_context_and_only_answers_a_valid_target(
        self,
    ) -> None:
        def event(
            sender: int, number: int, text: str, at: int | None = None
        ) -> GroupMessageEvent:
            message = Message(text)
            original = MessageSegment.at(at) + message if at else message
            return GroupMessageEvent.model_construct(
                self_id=123,
                user_id=sender,
                group_id=20,
                message_id=number,
                message=message,
                original_message=original,
                time=int(time()),
            )

        elsewhere = event(777, 10, "你把日志发我看看", at=999)
        follow_up = event(555, 11, "那第二种呢")
        reply = "<JOIN:FOLLOW_UP:2:123> 第二种先查引用。"
        complete = AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=reply))],
            )
        )
        model = Mock()
        model.with_options.return_value.chat.completions.create = complete
        history = AsyncMock(
            return_value=[{"role": "assistant", "content": "我会试两种办法。"}]
        )
        personality = AsyncMock(return_value=Mock(hints=tuple))
        bot = Mock()
        with (
            patch.object(agent, "client", model),
            patch.object(agent, "load_history", history),
            patch.object(agent, "load_personality", personality),
            patch.object(
                agent, "_review_group_topic_reply", AsyncMock(return_value=True)
            ) as review,
            patch.object(
                agent, "_format_context_message", side_effect=lambda _, text: text
            ),
            patch.object(
                agent,
                "_recent_group_replies",
                {
                    (123, 20, 555): agent._RecentGroupReply(monotonic() + 10),
                },
            ),
        ):
            self.assertIsNone(await agent._choose_group_topic_reply(bot, [elsewhere]))
            history.assert_not_awaited()
            complete.assert_not_awaited()
            result = await agent._choose_group_topic_reply(
                bot,
                [elsewhere, follow_up],
            )
        self.assertEqual(
            result,
            group_reply.GroupTopicReply(follow_up, "第二种先查引用。", "FOLLOW_UP"),
        )
        complete.assert_awaited_once()
        review.assert_not_awaited()
        messages = complete.await_args.kwargs["messages"]
        self.assertEqual(
            [item["role"] for item in messages], ["system", "assistant", "user"]
        )
        self.assertEqual(messages[1]["content"], "我会试两种办法。")
        first, second = json.loads(messages[-1]["content"])
        self.assertFalse(first["可选目标"])
        self.assertEqual(first["@对象QQ"], ["999"])
        self.assertEqual(second["发送者QQ"], 555)
        self.assertEqual(second["@对象QQ"], [])
        self.assertTrue(second["可选目标"])
        self.assertTrue(second["小黎刚回复过此人"])

    async def test_group_topic_review_requires_explicit_send_verdict(self) -> None:
        event = GroupMessageEvent.model_construct(self_id=123, message_id=11)
        selected = group_reply.GroupTopicReply(event, "答复旧问题", "INTEREST")
        context = {
            "近期群聊资料": [{"role": "user", "content": "旧问题"}],
            "本轮候选消息": [{"编号": 2, "消息": "现在聊别的"}],
        }
        complete = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="<DROP>"))]
                ),
                SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="<SEND>"))]
                ),
            ]
        )
        model = Mock()
        model.with_options.return_value.chat.completions.create = complete
        self.assertFalse(
            await agent._review_group_topic_reply(model, context, selected, 2)
        )
        self.assertTrue(
            await agent._review_group_topic_reply(model, context, selected, 2)
        )
        payload = json.loads(complete.await_args.kwargs["messages"][1]["content"])
        self.assertEqual(payload["所选编号"], 2)
        self.assertEqual(payload["候选回复"], "答复旧问题")

    async def test_untagged_reply_reopens_public_group_conversation(
        self,
    ) -> None:
        now = int(time())

        def event(
            number: int,
            sender: int,
            text: str,
            at: int | None = None,
        ) -> GroupMessageEvent:
            message = Message(text)
            return GroupMessageEvent.model_construct(
                self_id=123,
                group_id=20,
                user_id=sender,
                message_id=number,
                time=now,
                message=message,
                original_message=MessageSegment.at(at) + message if at else message,
            )

        addressed_elsewhere = event(1, 555, "你刚才怎么看的", at=777)
        other_member_answers = event(2, 888, "我觉得这个没问题")
        continuation = event(3, 555, "这句是跟刚才那位说的")
        new_public_question = event(4, 555, "大家觉得可以怎么验证？")
        direct_question = event(5, 555, "来帮我看一下", at=123)
        with (
            patch.object(agent, "_recent_group_replies", {}),
            patch.object(agent, "client", Mock()),
            patch.object(agent.config, "group_proactive_reply_enabled", new=True),
            patch.object(agent, "_run_group_topic", new_callable=AsyncMock) as decide,
            patch.object(agent, "_reply_directly", new_callable=AsyncMock) as direct,
        ):
            for item in (addressed_elsewhere, other_member_answers, continuation):
                await agent.close_previous_group_turn(item)
            self.assertEqual(agent._group_audience(addressed_elsewhere), "other")
            self.assertEqual(agent._group_audience(continuation), "open")
            await agent.handle_chat(Mock(), continuation, {})
            decide.assert_awaited_once()
            direct.assert_not_awaited()

            await agent.close_previous_group_turn(new_public_question)
            self.assertEqual(agent._group_audience(new_public_question), "open")
            self.assertEqual(agent._group_audience(continuation), "open")
            self.assertTrue(agent._is_directed_group_message(direct_question))

    async def test_untagged_short_reaction_enters_group_intent_judgment(self) -> None:
        message = Message("哈哈")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        key = "123:group:20"
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_run_group_topic", new_callable=AsyncMock) as decide,
        ):
            await agent._handle_group_topic(Mock(), event, {}, key)
        decide.assert_awaited_once()

    async def test_group_intent_can_use_the_meaning_of_an_untagged_meme(self) -> None:
        image = MessageSegment.image("celebrate.gif")
        message = Message(image) + "大家来看看这个"
        event = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        follow_up = event.model_copy(
            update={
                "user_id": 777,
                "message_id": 11,
                "message": Message("我来了"),
                "original_message": Message("我来了"),
            }
        )
        reply = "恭喜呀，平时练习没白费"
        model = Mock()
        complete = AsyncMock(
            return_value=SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=f"<JOIN:INTEREST:1:PUBLIC> {reply}"
                        ),
                    )
                ]
            )
        )
        model.with_options.return_value.chat.completions.create = complete
        visual = AsyncMock(return_value="配字：终于通过啦。可能是在分享喜讯。")
        bot = Mock()
        with (
            patch.object(agent, "client", model),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=Mock(hints=tuple)),
            ),
            patch.object(
                agent,
                "_format_context_message",
                side_effect=lambda _, text: text,
            ),
            patch.object(agent, "describe_sticker", visual),
            patch.object(agent, "random", return_value=0.99),
            patch.object(
                agent, "_review_group_topic_reply", AsyncMock(return_value=True)
            ),
        ):
            result = await agent._choose_group_topic_reply(bot, [event, follow_up])

        self.assertEqual(result, group_reply.GroupTopicReply(event, reply, "INTEREST"))
        visual.assert_awaited_once()
        self.assertEqual(visual.await_args.args, (bot, image))
        messages = complete.await_args.kwargs["messages"]
        self.assertIn("表情包也可以代替发言人说完一句话", messages[0]["content"])
        first, second = json.loads(messages[-1]["content"])
        self.assertTrue(first["面向全群"])
        self.assertIn("终于通过啦", first["消息"])
        self.assertNotIn("终于通过啦", second["消息"])

    async def test_untagged_context_rejects_an_answer_addressed_to_someone_else(
        self,
    ) -> None:
        batch = []
        for index, (sender, text) in enumerate(
            (
                (555, "这个问题怎么验证"),
                (777, "覆盖这两个用例就行"),
                (555, "第二个用例怎么写"),
            ),
            start=1,
        ):
            message = Message(text)
            batch.append(
                GroupMessageEvent.model_construct(
                    self_id=123,
                    group_id=20,
                    user_id=sender,
                    message_id=index,
                    time=int(time()),
                    message=message,
                    original_message=message,
                )
            )
        complete = AsyncMock(
            return_value=SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="<JOIN:ABOUT_ME:3:777> 我来写。"
                        ),
                    )
                ]
            )
        )
        model = Mock()
        model.with_options.return_value.chat.completions.create = complete
        with (
            patch.object(agent, "client", model),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent, "load_personality", AsyncMock(return_value=Mock(hints=tuple))
            ),
            patch.object(
                agent, "_format_context_message", side_effect=lambda _, text: text
            ),
            patch.object(agent, "random", return_value=0.99),
        ):
            self.assertIsNone(await agent._choose_group_topic_reply(Mock(), batch))

        supplied = json.loads(complete.await_args.kwargs["messages"][-1]["content"])
        self.assertEqual([item["发送者QQ"] for item in supplied], [555, 777, 555])
        self.assertTrue(all(not item["@对象QQ"] for item in supplied))

    async def test_large_group_traffic_directed_at_other_people_skips_model_work(
        self,
    ) -> None:
        event = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            time=int(time()),
            message=Message("给我发个链接"),
            original_message=MessageSegment.at(888) + Message("给我发个链接"),
        )
        key = "123:group:20"
        run = AsyncMock()
        topics = {}
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_group_topics", topics),
            patch.object(agent, "_run_group_topic", run),
        ):
            for i in range(300):
                await agent._handle_group_topic(
                    Mock(),
                    event.model_copy(update={"user_id": 1000 + i, "message_id": i}),
                    {},
                    key,
                )
        run.assert_not_awaited()
        self.assertEqual(topics, {})

    async def test_silent_group_decision_starts_intent_pause(self) -> None:
        message = Message("大家怎么安排今天的活动？")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        run = AsyncMock()
        key = "123:group:20"
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_group_topics", {}),
            patch.object(agent, "_run_group_topic", run),
            patch.object(agent.config, "group_intent_pause_seconds", 4),
        ):
            await agent._handle_group_topic(Mock(), event, {}, key)
            await agent._handle_group_topic(
                Mock(), event.model_copy(update={"message_id": 11}), {}, key
            )
        self.assertEqual(run.await_count, 1)
        self.assertEqual(
            run.await_args.args[4],
            min(
                agent.config.group_reply_timeout_seconds,
                agent.config.group_optional_reply_timeout_seconds,
            ),
        )

    async def test_follow_up_can_enter_during_intent_pause(self) -> None:
        message = Message("大家怎么安排今天的活动？")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        key = "123:group:20"
        run = AsyncMock()
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_group_topics", {}),
            patch.object(agent, "_run_group_topic", run),
            patch.object(agent, "_recent_group_replies", {}),
            patch.object(agent.config, "group_intent_pause_seconds", 4),
        ):
            await agent._handle_group_topic(Mock(), event, {}, key)
            agent._recent_group_replies[(123, 20, 555)] = agent._RecentGroupReply(
                monotonic() + 10
            )
            await agent._handle_group_topic(
                Mock(), event.model_copy(update={"message_id": 11}), {}, key
            )
        self.assertEqual(run.await_count, 2)
        self.assertTrue(run.await_args.args[3].followups_only)

    async def test_direct_group_message_bypasses_optional_cooldown(self) -> None:
        message = Message("帮我看一下")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            group_id=20,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=MessageSegment.at(123) + message,
        )
        key = "123:group:20"
        with (
            patch.object(agent, "_group_topic_cooldowns", {key}),
            patch.object(agent, "_group_intent_cooldowns", {key}),
            patch.object(agent, "_reply_directly", AsyncMock()) as direct,
            patch.object(chat_matcher, "finish", AsyncMock()),
        ):
            await agent.handle_chat(Mock(), event, {})
        direct.assert_awaited_once()

    def test_short_reply_parts_respect_one_line_and_numbered_steps(self) -> None:
        for text in (
            "在呢，咋啦",
            "1. 打开设置\n2. 点退出",
            "读到「好久不见，你好吗」",
            "收到！😄",
        ):
            with self.subTest(text=text):
                self.assertEqual(agent._text_reply_parts(text), (text, [text], False))
        text = "你这也太拼了，先吃点东西吧"
        self.assertEqual(
            agent._text_reply_parts(text),
            (text, ["你这也太拼了", "先吃点东西吧"], True),
        )

    async def test_group_reply_uses_one_message_even_with_multiple_sentences(
        self,
    ) -> None:
        parts = [
            "我刚看到你说「终于忙完啦！」。",
            "今天也太拼了。",
            "先吃点东西吧。",
            "明天再看也来得及",
        ]
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=Message("终于忙完啦"),
            original_message=Message("终于忙完啦"),
        )
        bot = Bot(Mock(), "123")
        send = AsyncMock()
        with (
            patch.object(bot, "call_api", send),
            patch.object(agent, "random", return_value=0.01) as draw,
            patch.object(agent, "_remaining", side_effect=[0.1] + [0.0] * 6),
            patch.object(agent.asyncio, "sleep", AsyncMock()),
        ):
            messages = await agent._reply_messages(
                "".join(parts),
                [],
                speak=False,
                deadline=1.0,
            )
            await agent._send_reply(bot, event, {}, messages, 1.0)

        draw.assert_not_called()
        calls = send.await_args_list
        self.assertEqual([call.args for call in calls], [("send_msg",)])
        self.assertEqual(
            [call.kwargs["message"].extract_plain_text() for call in calls],
            ["".join(parts)],
        )
        self.assertEqual(
            [call.kwargs["_timeout"] for call in calls],
            [0.1],
        )

    async def test_private_replies_can_skip_reactions_and_empty_probes(self) -> None:
        sticker = Message(MessageSegment("mface", {"summary": "笑哭"}))
        probe = Message("来来来，又要验身份了")
        question = Message("你喜欢哪个？") + sticker
        bot = Mock(send=AsyncMock())
        answer = AsyncMock(
            side_effect=[("<NO_REPLY>", [], None)] * 2 + [("第一个呀", [], None)],
        )
        personality = Mock(hints=Mock(return_value=()))
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_answer", answer),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=personality),
            ),
            patch.object(agent, "is_admin_private", return_value=False),
            patch.object(
                agent,
                "_format_context_message",
                side_effect=lambda _, text: text,
            ),
            patch.object(agent, "random", return_value=0.75),
        ):
            for message in (sticker, probe, question):
                event = PrivateMessageEvent.model_construct(
                    self_id=123,
                    user_id=555,
                    message_id=10,
                    time=int(time()),
                    message=message,
                    original_message=message,
                    sub_type="friend",
                )
                await agent._reply_directly(bot, [event], {}, "private:555")

        reaction, probe, question = (call.args[1] for call in answer.await_args_list)
        self.assertIn("<NO_REPLY>", reaction[0]["content"])
        self.assertIn("[表情包：笑哭]", reaction[-1]["content"])
        self.assertIn("只是随口试探", probe[0]["content"])
        self.assertIn("实际问题、请求和正常交流照常回复", question[0]["content"])
        self.assertIn("你喜欢哪个？", question[-1]["content"])
        bot.send.assert_awaited_once()
        self.assertEqual(bot.send.await_args.args[1].extract_plain_text(), "第一个呀")

    async def test_plain_private_chat_does_not_wait_for_reply_review(self) -> None:
        message = Message("你在做什么")
        event = PrivateMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
            sub_type="friend",
        )
        draft = "刚到家，准备弄点吃的"
        with (
            patch.object(agent, "_answer", AsyncMock(return_value=(draft, [], None))),
            patch.object(agent, "_review_reply", AsyncMock()) as review,
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(agent, "is_admin_private", return_value=False),
            patch.object(agent, "_format_context_message", return_value="你在做什么"),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=Mock(hints=tuple)),
            ),
        ):
            result = await agent._reply_to_messages(
                Mock(),
                event,
                [event],
                agent._ReplyOptions(mode="text"),
            )

        self.assertEqual(result, (draft, [], None))
        review.assert_not_awaited()

    async def test_no_canned_message_when_private_generation_returns_no_draft(
        self,
    ) -> None:
        message = Message("你在做什么")
        event = PrivateMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
            sub_type="friend",
        )
        bot = Mock(send=AsyncMock())
        with (
            patch.object(agent, "client", Mock()),
            patch.object(
                agent,
                "_reply_to_messages",
                AsyncMock(return_value=(None, [], None)),
            ) as generate,
        ):
            await agent._reply_directly(bot, [event], {}, "private:555")
        generate.assert_awaited_once()
        bot.send.assert_not_awaited()

    async def test_missing_voice_transcript_reaches_the_chat_model(self) -> None:
        message = Message(MessageSegment.record("voice"))
        event = PrivateMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
            sub_type="friend",
        )
        draft = "刚没听清，能再讲一遍吗"
        answer = AsyncMock(return_value=(draft, [], None))
        with (
            patch.object(agent, "_answer", answer),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(agent, "is_admin_private", return_value=False),
            patch.object(agent, "transcribe_voice", AsyncMock(return_value=None)),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=Mock(hints=tuple)),
            ),
            patch.object(
                agent, "_format_context_message", side_effect=lambda _, text: text
            ),
        ):
            result = await agent._reply_to_messages(
                Mock(),
                event,
                [event],
                agent._ReplyOptions(mode="text"),
            )
        self.assertEqual(result, (draft, [], None))
        self.assertIn("[语音未识别]", answer.await_args.args[1][-1]["content"])

    async def test_native_face_name_and_vision_reach_the_agent(self) -> None:
        face = MessageSegment("face", {"id": "351", "raw": {"faceText": "[敲敲]"}})
        question = Message("这个表情包什么意思")
        message = face + question
        event = PrivateMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
            sub_type="friend",
        )
        quoted = event.model_copy(
            update={
                "message": question,
                "original_message": question,
                "reply": SimpleNamespace(message=Message(face)),
            }
        )
        answer = AsyncMock(return_value=("像是轻轻敲一下，提醒你看消息", [], None))
        description = "视觉模型识别出的动作"
        visual = AsyncMock(side_effect=[description, None])
        personality = Mock(hints=Mock(return_value=()))
        with (
            patch.object(agent, "_answer", answer),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent, "load_personality", AsyncMock(return_value=personality)
            ),
            patch.object(agent, "is_admin_private", return_value=False),
            patch.object(
                agent,
                "_format_context_message",
                side_effect=lambda _, text: text,
            ),
            patch.object(agent, "describe_sticker", visual),
        ):
            for current in (event, quoted):
                await agent._reply_to_messages(
                    Mock(),
                    current,
                    [current],
                    agent._ReplyOptions(mode="text"),
                )

        self.assertEqual(visual.await_count, 2)
        for call in visual.await_args_list:
            self.assertEqual(call.args[1], face)
        self.assertEqual(answer.await_count, 2)
        for call in answer.await_args_list:
            self.assertIn("[QQ表情：敲敲]", call.args[1][-1]["content"])
            self.assertIn("这个表情包什么意思", call.args[1][-1]["content"])
        self.assertIn(description, answer.await_args_list[0].args[1][-1]["content"])
        self.assertNotIn(description, answer.await_args_list[1].args[1][-1]["content"])

    async def test_group_aliases_stay_in_conversation_data(self) -> None:
        alias = "测试称呼甲"
        message = Message(f"{alias}在吗")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        answer = AsyncMock(return_value=("我听见了", [], None))
        with (
            patch.object(agent, "_answer", answer),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=Mock(hints=tuple)),
            ),
            patch.object(agent.group_people, "names", return_value={alias: {777}}),
            patch.object(
                agent,
                "_format_context_message",
                side_effect=lambda _, text: text,
            ),
        ):
            await agent._reply_to_messages(
                Mock(),
                event,
                [event],
                agent._ReplyOptions(mode="text", must_reply=True),
            )
        messages = answer.await_args.args[1]
        self.assertNotIn(alias, messages[0]["content"])
        self.assertIn(f'"{alias}": [777]', messages[-1]["content"])

    async def test_meme_reply_is_checked_and_completed_before_sending(self) -> None:
        image = MessageSegment.image("https://example.test/cat.png")
        original = Message(image) + MessageSegment.at(123)
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=Message(image),
            original_message=original,
        )
        final = "你也太会挑表情包了，这张猫猫和你一样可爱"
        complete = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="<ASK_CALLER>这只猫的眼神都在等夸了，你找我什么事？",
                                tool_calls=[],
                            )
                        )
                    ]
                ),
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=f"<GOAL>给发图人一句夸奖\n<FINAL>{final}</FINAL>",
                            ),
                            finish_reason="stop",
                        )
                    ]
                ),
            ]
        )
        model = Mock()
        model.with_options.return_value.chat.completions.create = complete
        bot = Mock(send=AsyncMock())
        with (
            patch.object(agent, "client", model),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=Mock(hints=tuple)),
            ),
            patch.object(
                agent, "_format_context_message", side_effect=lambda _, text: text
            ),
            patch.object(
                agent,
                "_describe_latest_media",
                AsyncMock(
                    return_value=(
                        event,
                        "猫躺着望向镜头，配字是等待被夸",
                    )
                ),
            ),
            patch.object(agent, "collect_image_text", AsyncMock(return_value={})),
            patch.object(agent, "_choose_reply_mode", return_value="text"),
            patch.object(agent, "random", return_value=0.1),
            patch.object(agent.chat, "finish", new=AsyncMock()),
        ):
            await agent.handle_chat(bot, event, {})

        draft, review = complete.await_args_list
        self.assertIn("等待被夸", draft.kwargs["messages"][-1]["content"])
        review_prompt = review.kwargs["messages"][0]["content"]
        self.assertTrue(review_prompt.startswith("系统安全边界\n"))
        self.assertIn("QQ 555", review_prompt)
        self.assertIn(
            "这只猫的眼神都在等夸了", review.kwargs["messages"][-1]["content"]
        )
        self.assertNotIn("tools", review.kwargs)
        bot.send.assert_awaited_once()
        self.assertEqual(bot.send.await_args.args[1].extract_plain_text(), final)

    async def test_reply_review_does_not_use_the_time_reserved_for_sending(
        self,
    ) -> None:
        model = Mock()
        messages = [{"role": "system", "content": "你是小黎"}]
        with patch.object(agent, "client", model):
            final = await agent._review_reply(
                Mock(),
                messages,
                "先把这句发出去",
                agent._ReviewOptions(has_sticker=False, mentions=[], deadline=0),
            )
        self.assertEqual(final, "先把这句发出去")
        model.with_options.assert_not_called()

    async def test_reply_review_can_correct_a_claim_after_a_failed_tool(self) -> None:
        message = Message("帮我艾特小林")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=MessageSegment.at(123) + message,
        )
        call = SimpleNamespace(
            type="function",
            id="find-small-lin",
            function=SimpleNamespace(
                name=agent.MENTION_TOOL_NAME, arguments='{"target":"小林"}'
            ),
        )
        finished = "群里有两个小林，你说的是哪个？"
        complete = AsyncMock(
            side_effect=[
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=Mock(
                                content=None,
                                tool_calls=[call],
                                model_dump=Mock(return_value={"role": "assistant"}),
                            )
                        )
                    ]
                ),
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="我已经帮你艾特小林了",
                                tool_calls=[],
                            )
                        )
                    ]
                ),
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=f"<FINAL>{finished}"),
                            finish_reason="stop",
                        )
                    ]
                ),
            ]
        )
        model = Mock()
        model.with_options.return_value.chat.completions.create = complete
        observation = '{"error":"有两位同名成员"}'
        resolve = AsyncMock(return_value=(observation, None))
        with (
            patch.object(agent, "client", model),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=Mock(hints=tuple)),
            ),
            patch.object(
                agent, "_format_context_message", side_effect=lambda _, text: text
            ),
            patch.object(agent, "_call_tool", resolve),
        ):
            result = await agent._reply_to_messages(
                Mock(),
                event,
                [event],
                agent._ReplyOptions(mode="text", must_reply=True),
            )
        resolve.assert_awaited_once()
        self.assertEqual(complete.await_count, 3)
        self.assertEqual(
            complete.await_args.kwargs["messages"][-3]["content"], observation
        )
        self.assertEqual(result, (finished, [], None))

    async def test_busy_admin_gets_a_reply_when_the_model_remains_silent(self) -> None:
        message = Message(MessageSegment.face(182))
        event = PrivateMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
            sub_type="friend",
        )
        state = {agent.ADMIN_BUSY_REPLY_KEY: True}
        bot = Mock(send=AsyncMock())
        generate = AsyncMock(return_value=("<NO_REPLY>", [], None))
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_collect_messages", AsyncMock()) as collect,
            patch.object(agent, "_reply_to_messages", generate),
            patch.object(
                agent,
                "_draft_acknowledgement",
                AsyncMock(return_value="刚看到哈"),
            ) as acknowledge,
            patch.object(agent, "random", return_value=0.75),
            patch.object(chat_matcher, "finish", AsyncMock()),
        ):
            await agent.handle_chat(bot, event, state)

        collect.assert_not_awaited()
        generate.assert_awaited_once_with(
            bot,
            event,
            [event],
            agent._ReplyOptions(mode="text", must_reply=True, deadline=ANY),
        )
        bot.send.assert_awaited_once()
        acknowledge.assert_awaited_once()
        self.assertEqual(bot.send.await_args.args[1].extract_plain_text(), "刚看到哈")

    async def test_urgent_call_uses_model_without_joining_conversation_queue(
        self,
    ) -> None:
        group = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=0,
            message=Message("快来快来"),
            original_message=Message("快来快来"),
        )
        private = PrivateMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            message=Message("/快来"),
        )
        state = {agent.URGENT_CALL_KEY: True, agent.FOCUS_WINDOW_KEY: True}
        with (
            patch.object(agent, "_generate_reply", new_callable=AsyncMock) as draft,
            patch.object(
                agent,
                "draft_short_reply",
                AsyncMock(side_effect=["我在这", "看到了呀"]),
            ) as generate,
            patch.object(agent, "should_quote_group_reply", return_value=True),
            patch.object(agent, "_reply_slot") as slot,
        ):
            for event, text in ((group, "我在这"), (private, "看到了呀")):
                bot = Mock(send=AsyncMock())
                await agent.reply_to_urgent_call(bot, event, state)
                bot.send.assert_awaited_once()
                self.assertEqual(
                    bot.send.await_args.args[1].extract_plain_text(),
                    text,
                )
                self.assertEqual(
                    bot.send.await_args.kwargs,
                    {"at_sender": True} if event is group else {},
                )
        draft.assert_not_awaited()
        self.assertEqual(generate.await_count, 2)
        slot.assert_not_called()

    async def test_model_decides_whether_same_speaker_is_continuing(self) -> None:
        def event(
            number: int,
            text: str,
            *,
            mention: int | None = None,
        ) -> GroupMessageEvent:
            message = Message(text)
            original = MessageSegment.at(mention) + message if mention else message
            return GroupMessageEvent.model_construct(
                self_id=123,
                user_id=555,
                group_id=20,
                message_id=number,
                time=int(time()),
                message=message,
                original_message=original,
            )

        bot = Mock(send=AsyncMock())
        answer = AsyncMock(
            side_effect=[
                ("<ASK_CALLER>在呢，咋啦", [], None),
                ("<CONTINUE>\n你好呀，我在呢", [], None),
                ("我在整理资料助手", [], None),
            ]
        )
        optional = AsyncMock()
        with (
            patch.object(agent.chat, "finish", new=AsyncMock()),
            patch.object(agent, "_recent_group_replies", {}),
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_answer", answer),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=Mock(hints=tuple)),
            ),
            patch.object(
                agent,
                "_format_context_message",
                side_effect=lambda _, text: text,
            ),
            patch.object(agent, "_choose_reply_mode", return_value="text"),
            patch.object(agent, "_handle_group_topic", optional),
            patch.object(agent.config, "group_proactive_reply_enabled", new=False),
        ):
            await agent.handle_chat(bot, event(1, "", mention=123), {})
            bot.send.assert_awaited_once()
            self.assertTrue(bot.send.await_args.kwargs["at_sender"])
            start = monotonic()
            with patch.object(agent, "monotonic", return_value=start + 10):
                followup = event(2, "你好")
                self.assertTrue(agent._should_answer(followup))
                await agent.handle_chat(bot, followup, {})
                self.assertTrue(agent._should_answer(event(3, "你在做什么")))
                addressed = event(4, "你在做什么", mention=123)
                self.assertTrue(agent._should_answer(addressed))
                await agent.handle_chat(bot, addressed, {})
            other = event(8, "请算 2 加 3", mention=777)
            await agent.close_previous_group_turn(other)
            self.assertFalse(agent._should_answer(other))
            self.assertFalse(agent._should_answer(event(9, "你觉得呢")))

        self.assertEqual(
            [call.args[1].extract_plain_text() for call in bot.send.await_args_list],
            [
                "在呢，咋啦",
                "你好呀，我在呢",
                "我在整理资料助手",
            ],
        )
        self.assertEqual(answer.await_count, 3)
        first_prompt = answer.await_args_list[1].args[1][-1]["content"]
        self.assertIn("在呢，咋啦", first_prompt)
        self.assertTrue(first_prompt.endswith("你好"))
        optional.assert_not_awaited()

    async def test_group_call_chance_applies_during_recent_conversation(self) -> None:
        message = Message("都出来聊会儿呗")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        previous = agent._RecentGroupReply(monotonic() + 120, "在吗", "我在呀")
        answer = AsyncMock(return_value=("<GROUP_CALL>我冒个泡", [], None))
        with (
            patch.object(agent, "_reply_to_messages", answer),
            patch.object(agent, "client", Mock()),
            patch.object(agent.config, "group_proactive_reply_enabled", new=True),
            patch.object(
                agent,
                "random",
                side_effect=[
                    agent.config.group_public_topic_reply_chance - 0.001,
                    agent.config.group_public_topic_reply_chance,
                ],
            ),
        ):
            first = await agent._generate_reply(
                Mock(),
                [event],
                agent._ReplyOptions(mode="text", group_turn=previous),
            )
            second = await agent._generate_reply(
                Mock(),
                [event],
                agent._ReplyOptions(mode="text", group_turn=previous),
            )
        self.assertEqual(first, ("我冒个泡", [], False, None))
        self.assertIsNone(second)

    def test_group_continuation_uses_the_same_group_and_same_speaker(self) -> None:
        message = Message("你在做什么")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            message=message,
            original_message=message,
        )
        now = monotonic()
        with (
            patch.object(
                agent,
                "_recent_group_replies",
                {
                    (123, 20, 555): agent._RecentGroupReply(now + 10),
                },
            ),
            patch.object(agent, "monotonic", return_value=now) as clock,
        ):
            self.assertTrue(agent._can_continue_group_turn(event))
            for change in ({"group_id": 21}, {"user_id": 777}):
                other = event.model_copy(update=change)
                self.assertFalse(agent._can_continue_group_turn(other))
            clock.return_value = now + 11
            self.assertFalse(agent._can_continue_group_turn(event))

    async def test_group_continuation_keeps_context_for_another_turn(self) -> None:
        message = Message("再说一句")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
        )
        recent = {(123, 20, 555): agent._RecentGroupReply(monotonic() + 10)}
        bot = Bot(Mock(), "123")
        with (
            patch.object(bot, "call_api", AsyncMock()),
            patch.object(agent, "_recent_group_replies", recent),
            patch.object(agent, "_is_directed_group_message", return_value=False),
            patch.object(agent, "sleeping_for", return_value=None),
        ):
            self.assertTrue(agent._can_continue_group_turn(event))
            await agent._send_reply(bot, event, {}, [message], None)
            self.assertTrue(agent._can_continue_group_turn(event))

    async def test_ordinary_mention_must_reply_only_outside_focus(self) -> None:
        message = Message("今天是星期几？")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=MessageSegment.at(123) + message,
        )
        bot = Mock(send=AsyncMock())
        reply = AsyncMock(
            side_effect=[("<NO_REPLY>", [], None), TimeoutError, TimeoutError]
        )
        with (
            patch.object(agent.chat, "finish", new=AsyncMock()),
            patch.object(agent, "_recent_group_replies", {}),
            patch.object(agent, "client", Mock()),
            patch.object(agent, "_reply_to_messages", reply),
            patch.object(
                agent,
                "_draft_acknowledgement",
                AsyncMock(side_effect=["今天周二呀", "刚看到，今天周二", None]),
            ) as acknowledge,
        ):
            await agent.handle_chat(bot, event, {agent.FOCUS_WINDOW_KEY: True})
            reply.assert_not_awaited()
            bot.send.assert_not_awaited()

            await agent.handle_chat(bot, event, {})
            self.assertTrue(reply.await_args.args[3].must_reply)
            sent_text = "".join(
                call.args[1].extract_plain_text() for call in bot.send.await_args_list
            )
            self.assertEqual(sent_text, "今天周二呀")

            await agent.handle_chat(bot, event, {})
            self.assertEqual(
                bot.send.await_args.args[1].extract_plain_text(),
                "刚看到，今天周二",
            )
            self.assertTrue(bot.send.await_args.kwargs["at_sender"])
            await agent.handle_chat(bot, event, {})
            self.assertEqual(
                bot.send.await_args.args[1].extract_plain_text(),
                "在呢，刚刚没来得及回。",
            )
            self.assertEqual(acknowledge.await_count, 3)

    async def test_mention_gets_an_ack_when_no_draft_is_generated(self) -> None:
        message = Message("在吗？")
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=MessageSegment.at(123) + message,
        )
        bot = Mock(send=AsyncMock())
        with (
            patch.object(agent.chat, "finish", new=AsyncMock()),
            patch.object(agent, "sleeping_for", return_value=None),
            patch.object(agent, "_generate_reply", AsyncMock(return_value=None)),
        ):
            await agent.handle_chat(bot, event, {})
        bot.send.assert_awaited_once()
        self.assertEqual(
            bot.send.await_args.args[1].extract_plain_text(),
            "在呢，刚刚没来得及回。",
        )

    async def test_a_sticker_selected_by_the_model_can_be_the_entire_reply(
        self,
    ) -> None:
        message = Message("很好笑哈哈")
        event = PrivateMessageEvent.model_construct(
            message=message,
            original_message=message,
        )
        sticker = MessageSegment.image(b"sticker bytes")
        with (
            patch.object(agent, "client", Mock()),
            patch.object(
                agent,
                "_reply_to_messages",
                AsyncMock(return_value=("<NO_REPLY>", [], sticker)),
            ),
        ):
            draft = await agent._generate_reply(
                Mock(), [event], agent._ReplyOptions(mode="sticker")
            )
        self.assertEqual(draft, ("", [], False, sticker))

    async def test_proactive_group_reply_can_send_the_selected_sticker(self) -> None:
        event = GroupMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            group_id=20,
            message_id=10,
            time=int(time()),
            message=Message("我刚做了个项目"),
            original_message=Message("我刚做了个项目"),
        )
        bot = Bot(Mock(), "123")
        send = AsyncMock()
        sticker = MessageSegment.image(b"sticker bytes")
        select = AsyncMock(return_value=sticker)
        choice = AsyncMock(
            return_value=group_reply.GroupTopicReply(
                event,
                "好厉害 <STICKER:meme_praise|厉害>",
                "INTEREST",
            )
        )
        topic = Mock(
            collect=AsyncMock(return_value=[event]),
            events=[],
            interrupted=False,
        )
        with (
            patch.object(bot, "call_api", send),
            patch.object(agent, "_choose_group_topic_reply", choice),
            patch.object(agent, "sticker_catalog", return_value={}),
            patch.object(agent, "select_sticker", select),
            patch.object(agent, "random", return_value=0.69),
        ):
            await agent._run_group_topic(bot, {}, "123:group:20", topic, 8)
        select.assert_awaited_once_with({}, "meme_praise", event=event, caption="厉害")
        message = send.await_args.kwargs["message"]
        self.assertEqual(message.extract_plain_text(), "好厉害")
        self.assertEqual(message[-1], sticker)

    def test_reaction_requires_stickers_without_mentions(self) -> None:
        self.assertTrue(agent.is_sticker_reaction(Message(MessageSegment.face(182))))
        self.assertFalse(
            agent.is_sticker_reaction(Message(MessageSegment.image("a.jpg")))
        )
        directed = MessageSegment.at(123) + MessageSegment.face(182)
        self.assertFalse(agent.is_sticker_reaction(directed))

    async def test_private_reply_preserves_multiline_code_and_links(self) -> None:
        event = PrivateMessageEvent.model_construct(
            message_id=10,
            message=Message(),
            original_message=Message(),
        )
        bot = Mock(send=AsyncMock())
        text = "可以这样写。\n\n```py\nprint('你好！')\n```\nhttps://example.com/?a=1"
        draft = AsyncMock(return_value=(text, [], False, None))
        with (
            patch.object(agent, "_generate_reply", draft),
            patch.object(agent, "random", return_value=0.75) as draw,
        ):
            await agent._reply_directly(bot, [event], {}, "private:10")

        draw.assert_called_once_with()
        bot.send.assert_awaited_once()
        self.assertEqual(list(bot.send.await_args.args[1]), [MessageSegment.text(text)])

    async def test_voice_sends_once_or_falls_back_to_ordered_text(self) -> None:
        event = PrivateMessageEvent.model_construct(
            message_id=10,
            message=Message(),
            original_message=Message(),
        )
        record = MessageSegment.record("speech-id")
        draft = AsyncMock(return_value=(BURST, [], True, None))
        synthesize = AsyncMock(return_value=record)
        with (
            patch.object(agent, "_generate_reply", draft),
            patch.object(agent, "synthesize_voice", synthesize),
            patch.object(agent, "random", return_value=0.75),
            patch.object(agent.asyncio, "sleep", AsyncMock()),
        ):
            bot = Mock(send=AsyncMock())
            await agent._reply_directly(bot, [event], {}, "private:10")
            bot.send.assert_awaited_once()
            self.assertEqual(list(bot.send.await_args.args[1]), [record])
            synthesize.assert_awaited_once_with(
                "你这也太拼了\n先吃点东西吧",
                timeout=None,
            )

            bot = Mock(send=AsyncMock(side_effect=[ActionFailed(), None, None]))
            await agent._reply_directly(bot, [event], {}, "private:10")

        audio, first, second = bot.send.await_args_list
        self.assertEqual(list(audio.args[1]), [record])
        self.assertEqual(list(first.args[1]), [MessageSegment.text("你这也太拼了")])
        self.assertEqual(list(second.args[1]), [MessageSegment.text("先吃点东西吧")])

    async def test_random_media_only_offers_the_selected_format(self) -> None:
        event = PrivateMessageEvent.model_construct(
            message_id=10,
            message=Message(),
            original_message=Message(),
        )
        record = MessageSegment.record("speech-id")
        sticker = MessageSegment.face(182)
        for draws, draft, expected, mode in (
            ([0.5, 0.5], "好呀", [MessageSegment.text("好呀")], "text"),
            ([0.5, 0.05], "好呀", [MessageSegment.text("好呀"), sticker], "sticker"),
            ([0.02], "<VOICE_REPLY>\n好呀", [record], "auto_voice"),
        ):
            with self.subTest(draws=draws):
                bot = Mock(send=AsyncMock())
                generate = AsyncMock(
                    return_value=(draft, [], sticker if mode == "sticker" else None),
                )
                with (
                    patch.object(agent, "client", Mock()),
                    patch.object(agent.voice_config, "voice_reply_mode", "auto"),
                    patch.object(agent, "random", side_effect=draws),
                    patch.object(agent, "_reply_to_messages", generate),
                    patch.object(
                        agent,
                        "synthesize_voice",
                        AsyncMock(return_value=record),
                    ),
                ):
                    await agent._reply_directly(bot, [event], {}, "private:10")

                generate.assert_awaited_once_with(
                    bot,
                    event,
                    [event],
                    agent._ReplyOptions(mode=mode),
                )
                bot.send.assert_awaited_once()
                self.assertEqual(list(bot.send.await_args.args[1]), expected)

    async def test_voice_command_uses_voice_without_a_random_draw(self) -> None:
        message = Message("/语音 你好")
        event = PrivateMessageEvent.model_construct(
            message_id=10,
            message=message,
            original_message=message,
        )
        bot = Mock(send=AsyncMock())
        record = MessageSegment.record("speech-id")
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent, "random") as draw,
            patch.object(
                agent,
                "_reply_to_messages",
                AsyncMock(return_value=("好呀", [], None)),
            ),
            patch.object(agent, "synthesize_voice", AsyncMock(return_value=record)),
        ):
            await agent._reply_directly(bot, [event], {}, "private:10")

        draw.assert_not_called()
        bot.send.assert_awaited_once()
        self.assertEqual(list(bot.send.await_args.args[1]), [record])

    async def test_voice_invitation_leaves_the_choice_to_xiaoli(self) -> None:
        message = Message("可以语音吗")
        event = PrivateMessageEvent.model_construct(
            self_id=123,
            user_id=555,
            message_id=10,
            time=int(time()),
            message=message,
            original_message=message,
            sub_type="friend",
        )
        bot = Mock(send=AsyncMock())
        record = MessageSegment.record("speech-id")
        answer = AsyncMock(
            side_effect=[
                ("<VOICE_REPLY>\n在呢，听得见嘛", [], None),
                ("我这会儿不方便开口", [], None),
            ]
        )
        personality = Mock(hints=Mock(return_value=()))
        synthesize = AsyncMock(return_value=record)
        with (
            patch.object(agent, "client", Mock()),
            patch.object(agent.voice_config, "voice_reply_mode", "auto"),
            patch.object(agent, "random") as draw,
            patch.object(agent, "_answer", answer),
            patch.object(agent, "load_history", AsyncMock(return_value=[])),
            patch.object(
                agent,
                "load_personality",
                AsyncMock(return_value=personality),
            ),
            patch.object(agent, "is_admin_private", return_value=False),
            patch.object(
                agent,
                "_format_context_message",
                side_effect=lambda _, text: text,
            ),
            patch.object(agent, "synthesize_voice", synthesize),
        ):
            await agent._reply_directly(bot, [event], {}, "private:555")
            await agent._reply_directly(bot, [event], {}, "private:555")

        draw.assert_not_called()
        self.assertIn("熟悉程度", answer.await_args.args[1][0]["content"])
        synthesize.assert_awaited_once_with("在呢，听得见嘛", timeout=None)
        first, second = bot.send.await_args_list
        self.assertEqual(list(first.args[1]), [record])
        self.assertEqual(second.args[1].extract_plain_text(), "我这会儿不方便开口")
