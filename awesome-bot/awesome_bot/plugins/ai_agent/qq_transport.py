"""Guard chat replies when the NapCat connection changes during generation."""

import asyncio
import json
from typing import Any

from nonebot import logger
from nonebot.adapters.onebot.v11 import Adapter, Bot, Message, MessageEvent
from nonebot.adapters.onebot.v11.exception import ApiNotAvailable, NetworkError
from nonebot.exception import WebSocketClosed
from starlette.websockets import WebSocketDisconnect

_RECONNECT_GRACE_SECONDS = 3.0
_RECONNECT_POLL_SECONDS = 0.2
_REPLY_ID_FIELDS = {
    "消息ID",
    "引用消息ID",
    "message_id",
    "reply_to_message_id",
    "message_record_id",
}
_REPLY_METADATA_FIELDS = _REPLY_ID_FIELDS | {"@对象QQ"}


def strip_reply_metadata(text: str) -> str:
    """去掉位于正文开头、符合旧版消息元数据格式的对象。"""
    if not text.startswith("{"):
        return text
    try:
        metadata, end = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError:
        return text
    if not isinstance(metadata, dict) or metadata.keys() - _REPLY_METADATA_FIELDS:
        return text
    ids = _REPLY_ID_FIELDS & metadata.keys()
    if not ids or any(type(metadata[field]) is not int for field in ids):
        return text
    if end < len(text) and not text[end].isspace():
        return text
    return text[end:].lstrip()


def _has_send_route(bot: Bot) -> bool:
    adapter = bot.adapter
    if not isinstance(adapter, Adapter):
        return True
    websocket = adapter.connections.get(bot.self_id)
    if websocket is not None:
        return not websocket.closed
    return bool(adapter.onebot_config.onebot_api_roots.get(bot.self_id))


async def _wait_for_send_route(bot: Bot, deadline: float) -> bool:
    loop = asyncio.get_running_loop()
    while not _has_send_route(bot):
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(_RECONNECT_POLL_SECONDS, remaining))
    return True


async def send_chat_message(
    bot: Bot,
    event: MessageEvent,
    message: Message,
    **options: Any,
) -> bool:
    """发送前若断线，在本次预算内短暂等待路由恢复，然后尝试一次发送。"""
    if not _has_send_route(bot):
        loop = asyncio.get_running_loop()
        start = loop.time()
        timeout = options.get("_timeout", bot.config.api_timeout)
        grace = min(timeout, _RECONNECT_GRACE_SECONDS)
        if not await _wait_for_send_route(bot, start + grace):
            logger.warning("NapCat 连接未恢复，消息 {} 的回复未发送", event.message_id)
            return False
        remaining = start + timeout - loop.time()
        if remaining <= 0:
            return False
        options["_timeout"] = remaining
    try:
        await bot.send(event, message, **options)
    except (
        ApiNotAvailable,
        NetworkError,
        WebSocketClosed,
        WebSocketDisconnect,
    ) as error:
        # 连接异常时协议端可能已接收请求，重发有重复回复的风险。
        logger.warning(
            "QQ 回复 {} 未确认发送成功 ({})",
            event.message_id,
            type(error).__name__,
        )
        return False
    return True
