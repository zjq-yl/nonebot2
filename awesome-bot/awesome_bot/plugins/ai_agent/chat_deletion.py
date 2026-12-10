"""Administrator command for erasing one locally stored conversation."""

import asyncio
import re
import sqlite3
from collections.abc import MutableMapping
from contextlib import AsyncExitStack
from typing import Literal

from nonebot import logger, on_command, require
from nonebot.adapters.onebot.v11 import Message, MessageEvent
from nonebot.params import CommandArg

from .life_sleep import clear_sleep_messages
from .long_term import hold_private_memory
from .persona_memory import is_admin_private

require("db_storage")

from awesome_bot.plugins.db_storage.chroma.connection import config as chroma_config
from awesome_bot.plugins.db_storage.chroma.memories import delete_message_index
from awesome_bot.plugins.db_storage.mysql.purge import purge_conversation
from awesome_bot.plugins.db_storage.redis.messages import clear_recent_messages
from awesome_bot.plugins.db_storage.schemas import ConversationScope

_USAGE = "用法：/delect 群 群号，或 /delect 私聊 QQ号"
_QQ_ID = re.compile(r"[1-9][0-9]{0,18}")
_MAX_QQ_ID = 2**63
_ARGUMENT_COUNT = 2
ChatKind = Literal["private", "group"]


def parse_target(arguments: str) -> tuple[ChatKind, str] | None:
    parts = arguments.split()
    if len(parts) != _ARGUMENT_COUNT:
        return None
    kind: ChatKind | None = None
    if parts[0] in {"群", "群聊"}:
        kind = "group"
    elif parts[0] in {"私聊", "好友"}:
        kind = "private"
    target_id = parts[1]
    if (
        kind is None
        or _QQ_ID.fullmatch(target_id) is None
        or int(target_id) >= _MAX_QQ_ID
    ):
        return None
    return kind, target_id


async def delete_chat(
    event: MessageEvent,
    arguments: str,
    locks: MutableMapping[str, asyncio.Lock],
) -> str:
    if not is_admin_private(event):
        return "只有管理员能在好友私聊中使用这个命令。"
    target = parse_target(arguments)
    if target is None:
        return _USAGE
    kind, target_id = target
    self_id = str(event.self_id)
    key = f"{self_id}:{kind}:{target_id}"
    lock = locks.setdefault(key, asyncio.Lock())
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(lock)
        if kind == "private":
            await stack.enter_async_context(
                hold_private_memory(int(self_id), int(target_id))
            )
        result = await purge_conversation(self_id, kind, target_id)
        if result is None:
            label = "群聊" if kind == "group" else "私聊"
            return f"没有找到这个{label}的本地聊天记录。"
        conversation_id, count = result
        scope = ConversationScope(
            self_id=self_id, conversation_id=conversation_id, message_type=kind
        )
        failures = []
        if chroma_config.chroma_enabled:
            try:
                await delete_message_index(scope)
            except Exception:  # noqa: BLE001 - Report partial deletion and allow retry.
                logger.exception("删除会话向量索引失败: {}", key)
                failures.append("向量索引")
        try:
            await clear_recent_messages(self_id, kind, target_id)
        except Exception:  # noqa: BLE001 - Redis errors vary by transport.
            logger.exception("删除会话缓存失败: {}", key)
            failures.append("近期缓存")
        try:
            await asyncio.to_thread(
                clear_sleep_messages, int(self_id), kind, int(target_id)
            )
        except (OSError, sqlite3.Error):
            logger.exception("删除睡眠待回复消息失败: {}", key)
            failures.append("睡眠待回复消息")
    label = "群聊" if kind == "group" else "私聊"
    if failures:
        return (
            f"已删除{label} {target_id} 的 {count} 条本地原始消息；"
            f"{', '.join(failures)}清理失败，请重试同一命令。"
        )
    return (
        f"已删除{label} {target_id} 的 {count} 条本地原始消息、索引和缓存；"
        "已写入的记忆保留。"
    )


def install_chat_deletion(locks: MutableMapping[str, asyncio.Lock]) -> None:
    command = on_command(
        "delect", aliases={"delete"}, rule=is_admin_private, priority=7, block=True
    )

    @command.handle()
    async def handle(event: MessageEvent, args: Message = CommandArg()) -> None:
        try:
            reply = await delete_chat(event, args.extract_plain_text(), locks)
        except Exception:  # noqa: BLE001 - Keep the command responsive on DB errors.
            logger.exception("删除聊天记录失败")
            reply = "本地聊天记录删除失败，请检查数据库后重试。"
        await command.finish(reply)
