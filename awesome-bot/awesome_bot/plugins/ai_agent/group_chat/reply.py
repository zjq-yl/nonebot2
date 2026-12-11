"""OneBot group reply addressing and short batches for optional replies."""

import asyncio
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal
from weakref import WeakValueDictionary

from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message, MessageSegment
from nonebot.adapters.onebot.v11.exception import OneBotV11AdapterException
from nonebot.message import event_preprocessor
from nonebot.typing import T_State
from openai.types.chat import ChatCompletionToolUnionParam

_GROUP_ACTIVITY_STATE_KEY = "ai_agent.group_activity"
_MAX_OPTIONAL_REPLY_CHARACTERS = 64
_TOPIC_REPLY = re.compile(
    r"<JOIN:(FOLLOW_UP|ABOUT_ME|INTEREST|GROUP_CALL|ASK_WHO):([1-9][0-9]*):"
    r"(PUBLIC|[0-9]{1,20})>[ \t]*([^\r\n]+)"
)
_NAME_CALL = re.compile(
    r"(?:^|[，,。！？!?；;]\s*)\s*小黎(?:同学|老师)?(?:\s*[。！？!?]*$|\s*[，,：:]|"
    r"\s*(?:你|在吗|在不在|在嘛|能不能|可不可以|帮我|帮忙|麻烦|请问|回我|来一下))"
)
_NAME_TOPIC = re.compile(
    r"^\s*小黎(?:同学|老师)?\s*[，,：:]\s*(?:她|他|说过|发过|刚才说过)"
)
_CALLED_NAME = re.compile(
    r"^(?:小黎(?:同学|老师)?[呀啊哇]?[\s，,、：:。！!？?~\uFF5E]*)+"
)
_BARE_CALL = re.compile(
    r"(?:(?:在(?:不在|吗|嘛|么)|来了没|(?:快)?来(?:一下|下)?|过来(?:一下|下)?|"
    r"回我(?:一下|下)?)[呀啊嘛呗哈]?)?[。！？!?~\uFF5E\s]*"
)
_QUOTED_TEXT = re.compile(r"“[^”]*”|「[^」]*」|『[^』]*』|\"[^\"]*\"")
_OPEN_ADDRESS = re.compile(
    r"大家|各位|群友|有谁|谁能|有没有人|你们(?:谁|有谁|觉得|知道)|其他人(?:觉得|怎么看)"
)
_LOW_SIGNAL = re.compile(
    r"^(?:[哈呵嘿哦噢嗯呃啊额呗唔诶嘻哇]+|好的?|收到|确实|同意|谢谢|不客气|"
    r"来了|知道了|ok|lol|6+|233+|\+1)[\W_]*$",
    re.IGNORECASE,
)
GroupAudience = Literal["direct", "other", "mixed", "ambiguous", "open", "noise"]

GROUP_CALL_INTENT = """\
发言人主动向在场的群友打招呼、请大家应声或邀请所有人一起聊，范围也包括你。
你可以用群里一位成员的身份简短应声。结合后续消息确认邀请还有效。
你已经应过声时，把对方后续的催促和上一轮连起来理解，避免重复应答同一次邀请。
先确认邀请对象。指向值班人、某个队伍、指定几位成员等限定范围时，属于局部对话，保持安静。
即使你有相关经历，也不能推定你属于被点到的人。
群通知和单纯提到全群成员的陈述同样不算邀请。比如请在线的群友冒个泡可以接，
通知全群三点集合只需旁听，喊今天值班的三位报到应当留给他们回答。\
"""

GROUP_TOPIC_PROMPT = """\
你只判断本批群消息是不是单纯对某个群友说。编号和可选目标由程序给出。
没有明确 @、引用或称呼指定某人的普通发言，按面向全群处理，包括连续对话。
只选标为可选目标的消息。明确只对别人说时不要代答；同时邀请全群时可以接。
本批有公开发言时，优先接最新一条，用 <JOIN:INTEREST:编号:PUBLIC> 写一句自然回复。
任何公开话题都能参与，不需要再判断兴趣、话题价值或由你决定回复概率。
程序会对公开回复统一抽取概率；未抽中时，新消息进入下一轮。
称呼可能指向多人且确实像在叫你时，用 <JOIN:ASK_WHO:编号:你的QQ号> 问清对象。
群名片和外号仅用于判断对象，不能当作真实姓名。不要泄露私聊或记忆中的私事。
本批没有可接的公开发言时，输出 <NO_REPLY>。
只输出一行回复，不解释判断过程。
"""


@dataclass(frozen=True)
class GroupTopicReply:
    event: GroupMessageEvent
    text: str
    intent: str


@dataclass(frozen=True)
class TopicReplyPolicy:
    allowed: set[int]
    followups: set[int]
    ambiguous: set[int] | frozenset[int] = frozenset()


@dataclass
class GroupTopic:
    """由消息触发，停顿 0.8 秒或持续 20 秒时结束本批。"""

    events: deque[GroupMessageEvent] = field(default_factory=deque)
    opened_at: float = field(default_factory=lambda: asyncio.get_running_loop().time())
    last_arrival: float = 0.0
    quiet_seconds: float = 0.8
    max_wait_seconds: float = 20.0
    task: asyncio.Task[None] | None = None
    followups_only: bool = False
    collecting: bool = True
    sending: bool = False
    interrupted: bool = False

    def add(self, event: GroupMessageEvent) -> None:
        self.events.append(event)
        if self.collecting:
            self.last_arrival = asyncio.get_running_loop().time()

    def recent_messages(self) -> list[GroupMessageEvent]:
        return sorted(self.events, key=lambda event: event.time)

    async def collect(self) -> list[GroupMessageEvent]:
        loop = asyncio.get_running_loop()
        cutoff = self.opened_at + self.max_wait_seconds
        while True:
            delay = min(cutoff, self.last_arrival + self.quiet_seconds) - loop.time()
            if delay <= 0:
                break
            await asyncio.sleep(delay)
        self.collecting = False
        batch = self.recent_messages()
        self.events.clear()
        return batch

    def interrupt(self) -> None:
        if self.task is not None and not self.task.done() and not self.sending:
            self.interrupted = True
            self.task.cancel()


def parse_topic_reply(
    text: str | None,
    candidates: Sequence[GroupMessageEvent],
    policy: TopicReplyPolicy,
) -> GroupTopicReply | None:
    """把模型选的编号和受话对象校验回当前批次，防止错回到别的消息。"""
    match = _TOPIC_REPLY.fullmatch((text or "").strip())
    if match is None:
        return None
    intent, number, recipient, reply = match.groups()
    index = int(number) - 1
    reply = reply.strip().removesuffix("</JOIN>").rstrip()
    if (
        index >= len(candidates)
        or index not in policy.allowed
        or not reply
        or reply == "<NO_REPLY>"
        or len(reply) > _MAX_OPTIONAL_REPLY_CHARACTERS
    ):
        return None
    if (
        (
            intent == "FOLLOW_UP"
            and (index not in policy.followups or recipient == "PUBLIC")
        )
        or (index in policy.ambiguous and intent != "ASK_WHO")
        or (intent == "ASK_WHO" and recipient == "PUBLIC")
    ):
        return None
    event = candidates[index]
    if (intent == "ASK_WHO" and _explicit_other_addressee(event)) or (
        recipient != "PUBLIC"
        and (int(recipient) != event.self_id or intent in {"GROUP_CALL", "INTEREST"})
    ):
        return None
    return GroupTopicReply(event, reply, intent)


@dataclass
class _GroupActivity:
    time: int
    message_id: int


# 事件状态持有引用，回复等待期间，同群的新事件仍更新这份记录。
_group_activity: WeakValueDictionary[tuple[int, int], _GroupActivity] = (
    WeakValueDictionary()
)


@event_preprocessor
async def track_group_activity(event: GroupMessageEvent, state: T_State) -> None:
    key = (event.self_id, event.group_id)
    activity = _group_activity.setdefault(
        key,
        _GroupActivity(event.time, event.message_id),
    )
    if event.time >= activity.time:
        activity.time = event.time
        activity.message_id = event.message_id
    state[_GROUP_ACTIVITY_STATE_KEY] = activity


def should_quote_group_reply(event: GroupMessageEvent, state: T_State) -> bool:
    activity = state.get(_GROUP_ACTIVITY_STATE_KEY)
    return activity is not None and activity.message_id != event.message_id


def mentions_bot(event: GroupMessageEvent) -> bool:
    # 适配器可能从处理后的消息移除 @，原始消息仍保留对应消息段。
    return any(
        segment.type == "at" and str(segment.data.get("qq")) == str(event.self_id)
        for segment in event.original_message
    )


def mentions_everyone(event: GroupMessageEvent) -> bool:
    return any(
        segment.type == "at" and segment.data.get("qq") == "all"
        for segment in event.original_message
    )


def _explicit_other_addressee(event: GroupMessageEvent) -> bool:
    return bool(event.reply and event.reply.sender.user_id != event.self_id) or any(
        segment.type == "at"
        and str(segment.data.get("qq")) not in {str(event.self_id), "all"}
        for segment in event.original_message
    )


def group_call_only(event: GroupMessageEvent) -> bool:
    if event.reply:
        return False
    text = event.get_plaintext().strip()
    remaining = _CALLED_NAME.sub("", text)
    if not _BARE_CALL.fullmatch(remaining):
        return False
    if any(
        segment.type != "text"
        and (segment.type != "at" or str(segment.data.get("qq")) != str(event.self_id))
        for segment in event.original_message
    ):
        return False
    return remaining != text or mentions_bot(event)


def group_message_audience(
    event: GroupMessageEvent,
    *,
    named_targets: set[int] | None = None,
) -> GroupAudience:
    replying_to_bot = event.reply and event.reply.sender.user_id == event.self_id
    if mentions_bot(event) or replying_to_bot:
        return "direct"
    text = event.get_plaintext().strip()
    spoken = _QUOTED_TEXT.sub("", text)
    addressed_other = _explicit_other_addressee(event)
    if named_targets:
        audience: GroupAudience
        if event.self_id in named_targets:
            if len(named_targets) > 1:
                if addressed_other:
                    audience = "mixed" if _OPEN_ADDRESS.search(spoken) else "other"
                else:
                    audience = "ambiguous"
            else:
                audience = "mixed" if addressed_other else "direct"
        else:
            audience = "mixed" if _OPEN_ADDRESS.search(spoken) else "other"
        return audience
    if named_targets is None and (
        group_call_only(event)
        or (_NAME_CALL.search(spoken) and not _NAME_TOPIC.match(spoken))
    ):
        return "mixed" if addressed_other else "direct"
    if mentions_everyone(event):
        return "open"
    if event.reply or any(segment.type == "at" for segment in event.original_message):
        return "mixed" if "小黎" in spoken or _OPEN_ADDRESS.search(spoken) else "other"
    noise = _LOW_SIGNAL.fullmatch(text) or not any(char.isalnum() for char in text)
    return "noise" if noise else "open"


MENTION_TOOL_NAME = "mention_group_member"
MENTION_TOOL: ChatCompletionToolUnionParam = {
    "type": "function",
    "function": {
        "name": MENTION_TOOL_NAME,
        "description": (
            "在当前群回复中 @ 一名群成员。在对话确实需要提醒该成员时调用。"
            "优先使用消息中对应的 QQ 号，也可以用完整群名片或昵称。"
            "同名有歧义时请对方补充 QQ 号。"
        ),
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string", "minLength": 1}},
            "required": ["target"],
            "additionalProperties": False,
        },
    },
}


def group_message_text(event: GroupMessageEvent) -> str:
    """Preserve where the sender mentioned other group members in the text."""
    parts = []
    for segment in event.original_message:
        if segment.type == "text":
            parts.append(segment.data["text"])
        elif segment.type == "at":
            qq = str(segment.data.get("qq", ""))
            if qq.isascii() and qq.isdecimal() and qq != str(event.self_id):
                parts.append(f"[@群成员 QQ:{qq}]")
    return "".join(parts).strip()


async def resolve_mention(
    bot: Bot,
    event: GroupMessageEvent,
    target: object,
    *,
    aliases: set[int] | None = None,
) -> dict[str, str | int]:
    if not isinstance(target, str) or not target.strip():
        return {"status": "invalid", "detail": "请提供 QQ 号、群名片或昵称。"}
    target = target.strip().casefold()

    try:
        members = await bot.get_group_member_list(group_id=event.group_id)
    except OneBotV11AdapterException:
        return {"status": "unavailable", "detail": "当前群的成员列表暂时无法查询。"}
    if not isinstance(members, list):
        return {"status": "unavailable", "detail": "当前群的成员列表暂时无法查询。"}

    by_id = target.isascii() and target.isdecimal()
    matches = set()
    learned = aliases or set()
    for member in members:
        if not isinstance(member, dict):
            continue
        qq = str(member.get("user_id", ""))
        if not qq.isascii() or not qq.isdecimal() or int(qq) in {0, event.self_id}:
            continue
        names = {
            str(member.get("card") or "").strip().casefold(),
            str(member.get("nickname") or "").strip().casefold(),
        }
        if target == qq or (not by_id and (target in names or int(qq) in learned)):
            matches.add(int(qq))

    if len(matches) == 1:
        return {"status": "selected", "qq": matches.pop()}
    if matches:
        return {"status": "ambiguous", "detail": "当前群有多个同名成员，请补充 QQ 号。"}
    return {"status": "not_found", "detail": "当前群没有找到对应成员。"}


def reply_segments(content: MessageSegment, mentions: list[int]) -> Message:
    segments = Message()
    for qq in dict.fromkeys(mentions):
        segments += MessageSegment.at(qq) + MessageSegment.text(" ")
    segments += content
    return segments
