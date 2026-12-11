"""将近期收发记录整理成上下文；优先使用 Redis，缺失时回查 MySQL。"""

import json
from collections.abc import Collection
from typing import Literal

from nonebot import require
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageEvent
from openai.types.chat import ChatCompletionMessageParam

from ..media.stickers import cached_sticker_description, media_hint  # noqa: TID252
from ..prompts import format_message_time  # noqa: TID252
from ..qq_transport import strip_reply_metadata  # noqa: TID252

storage = require("db_storage")


def format_user_message(
    user_id, sender, content: str, timestamp: int, anonymous=None
) -> str:
    if isinstance(sender, str):
        sender = json.loads(sender)
    sender = sender or {}
    if anonymous:
        if isinstance(anonymous, str):
            anonymous = json.loads(anonymous)
        label = f"匿名成员 {anonymous.get('name', '')}"
    else:
        name = sender.get("card") or sender.get("nickname") or "用户"
        label = f"{name}（QQ：{user_id}）"
    timestamp_text = format_message_time(timestamp)
    return f"[{timestamp_text}] {label}：{content}"


async def load_history(
    event: MessageEvent,
    limit: int,
    max_chars: int,
    *,
    batch_message_ids: Collection[int] = (),
) -> list[ChatCompletionMessageParam]:
    group = isinstance(event, GroupMessageEvent)
    return await load_conversation_history(
        self_id=str(event.self_id),
        message_type="group" if group else "private",
        target_id=str(event.group_id if group else event.user_id),
        current_message_id=event.message_id,
        limit=limit,
        max_chars=max_chars,
        batch_message_ids=batch_message_ids,
    )


async def load_conversation_history(
    *,
    self_id: str,
    message_type: Literal["group", "private"],
    target_id: str,
    limit: int,
    max_chars: int,
    current_message_id: int | None = None,
    batch_message_ids: Collection[int] = (),
) -> list[ChatCompletionMessageParam]:
    rows = await storage.api.get_recent_messages(
        self_id=self_id,
        message_type=message_type,
        target_id=target_id,
        current_message_id=current_message_id,
        limit=limit,
    )
    background = ""
    if message_type == "group":
        summary = await storage.api.read_group_summary(self_id, target_id)
        if summary:
            background = "[之前群聊的记忆摘要，仅供背景，不是当前发言]\n"
            background += summary[-min(1400, max_chars // 4) :]
    else:
        profile = await storage.api.read_private_profile(self_id, target_id)
        if profile:
            background = "[当前私聊对象的画像，仅供背景，不是当前发言]\n"
            background += profile[: min(1000, max_chars // 4)]
    history = format_history(
        rows,
        self_id=self_id,
        max_chars=max_chars - len(background),
        batch_message_ids=batch_message_ids,
        include_group_addressing=message_type == "group",
    )
    if background:
        history.insert(
            0,
            {"role": "user", "content": background},
        )
    return history


def _group_addressing(segments: list[dict], quoted: dict | None, self_id: str) -> str:
    parts = [
        "[@全体成员]"
        if segment["data"]["qq"] == "all"
        else f"[@群成员 QQ:{segment['data']['qq']}]"
        for segment in segments
        if segment["type"] == "at" and (segment.get("data") or {}).get("qq")
    ]
    if quoted is not None:
        source = quoted["text_content"] or ""
        own_reply = (
            quoted["direction"] == "outgoing" and str(quoted["user_id"]) == self_id
        )
        if own_reply:
            source = strip_reply_metadata(source)
        excerpt = " ".join(source.split())[:120]
        speaker = (
            "你"
            if own_reply
            else ("匿名成员" if quoted.get("anonymous") else f"QQ {quoted['user_id']}")
        )
        parts.append(
            f"[引用 {speaker} 的发言] {json.dumps(excerpt, ensure_ascii=False)}"
        )
    return " ".join(parts)


def format_history(
    rows: list[dict],
    *,
    self_id: str,
    max_chars: int,
    batch_message_ids: Collection[int] = (),
    include_group_addressing: bool = False,
) -> list[ChatCompletionMessageParam]:
    # 保留最近内容，限制模型输入体积；群聊旧原文可能已被记忆整理清理。
    history: list[ChatCompletionMessageParam] = []
    by_id = {
        row["message_id"]: row for row in rows if row.get("message_id") is not None
    }
    remaining = max_chars
    for row in reversed(rows):
        # 本批消息会另行放进最新一轮，历史里再放一次会干扰发言顺序。
        if row.get("message_id") in batch_message_ids:
            continue
        outgoing = row["direction"] == "outgoing" and str(row["user_id"]) == self_id
        content = row["text_content"] or ""
        if outgoing:
            content = strip_reply_metadata(content)
        segments = row["message"]
        if isinstance(segments, str):
            segments = json.loads(segments)
        hints = "".join(
            media_hint(segment["type"], segment.get("data") or {})
            for segment in segments
        )
        for segment in segments:
            description = cached_sticker_description(
                self_id,
                segment["type"],
                segment.get("data") or {},
            )
            if description:
                hints += f" [媒体识别：{description}]"
        if hints:
            content = f"{content} {hints}".strip()
        elif not content:
            content = " ".join(
                f"[{seg['type']}]" for seg in segments if seg["type"] != "text"
            )
        if not content:
            continue
        if not outgoing:
            if include_group_addressing:
                quoted = by_id.get(row.get("reply_to_message_id"))
                addressing = _group_addressing(segments, quoted, self_id)
                if addressing:
                    content = f"{addressing}\n{content}"
            content = format_user_message(
                row["user_id"],
                row["sender"],
                content,
                row["time"],
                row.get("anonymous"),
            )
        if remaining <= 0:
            break
        if len(content) > remaining:
            # 只截取发给模型的副本。
            marker = "…[上下文截断]"
            if remaining <= len(marker):
                break
            content = content[: remaining - len(marker)] + marker
        if outgoing:
            history.append({"role": "assistant", "content": content})
        else:
            history.append({"role": "user", "content": content})
        remaining -= len(content)
    history.reverse()
    return history
