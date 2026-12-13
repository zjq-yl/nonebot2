"""Hold directed messages while Xiaoli sleeps and answer after waking."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nonebot import get_bots, get_driver, logger, require
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageEvent,
    MessageSegment,
    PokeNotifyEvent,
)
from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError
from openai import AsyncOpenAI

from ..short_reply import draft_short_reply  # noqa: TID252
from .life_routine import schedule_config, sleeping_until

BEIJING_TIME = timezone(timedelta(hours=8))
_DATABASE = Path(__file__).resolve().parents[4] / "data" / "xiaoli-sleep-inbox.sqlite3"


def sleeping_for(
    event: MessageEvent | PokeNotifyEvent, now: datetime | None = None
) -> datetime | None:
    if not schedule_config.life_sleep_enabled:
        return None
    if not hasattr(event, "user_id") or not hasattr(event, "self_id"):
        return None
    try:
        superusers = get_driver().config.superusers
    except ValueError:
        superusers = set()
    if str(event.user_id) in superusers:
        return None
    return sleeping_until(str(event.self_id), now or datetime.now(BEIJING_TIME))


def _connect() -> sqlite3.Connection:
    _DATABASE.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(_DATABASE, timeout=2)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS pending ("
        "bot INTEGER, kind TEXT, target INTEGER, sender INTEGER, "
        "message_id INTEGER, text TEXT, wake_at INTEGER, "
        "PRIMARY KEY (bot, kind, target, sender))"
    )
    return connection


def _remember(event: MessageEvent, wake_at: datetime) -> None:
    group = isinstance(event, GroupMessageEvent)
    kind = "group" if group else "private"
    target = event.group_id if group else event.user_id
    text = event.get_plaintext()[:1000]
    with closing(_connect()) as connection, connection:
        connection.execute(
            "INSERT INTO pending VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(bot, kind, target, sender) DO UPDATE SET "
            "message_id=excluded.message_id, text=excluded.text, "
            "wake_at=excluded.wake_at",
            (
                event.self_id,
                kind,
                target,
                event.user_id,
                event.message_id,
                text,
                int(wake_at.timestamp()),
            ),
        )


async def remember_sleep_message(event: MessageEvent, wake_at: datetime) -> None:
    try:
        await asyncio.to_thread(_remember, event, wake_at)
    except sqlite3.Error as error:
        logger.warning("睡眠期间的消息未能暂存 ({})", type(error).__name__)


def _ready(bot: int, now: datetime) -> list[tuple[str, int, int, int, str, int]]:
    with closing(_connect()) as connection:
        return connection.execute(
            "SELECT kind, target, sender, message_id, text, wake_at FROM pending "
            "WHERE bot=? AND wake_at<=? ORDER BY wake_at, message_id LIMIT 20",
            (bot, int(now.timestamp())),
        ).fetchall()


def _forget(bot: int, kind: str, target: int, sender: int, message_id: int) -> None:
    with closing(_connect()) as connection, connection:
        connection.execute(
            "DELETE FROM pending WHERE bot=? AND kind=? AND target=? "
            "AND sender=? AND message_id=?",
            (bot, kind, target, sender, message_id),
        )


def clear_sleep_messages(bot: int, kind: str, target: int) -> None:
    with closing(_connect()) as connection, connection:
        connection.execute(
            "DELETE FROM pending WHERE bot=? AND kind=? AND target=?",
            (bot, kind, target),
        )


async def _deliver_one(
    adapter_bot: Bot,
    row: tuple[str, int, int, int, str, int],
    client: AsyncOpenAI | None,
    model: str,
    fixed_now: datetime | None,
) -> None:
    kind, target, sender, message_id, original, wake_at = row
    current = fixed_now or datetime.now(BEIJING_TIME)
    text = await draft_short_reply(
        client,
        model,
        "收到睡眠期间未回复的消息，当前已醒。",
        {
            "收到的消息": original,
            "睡眠结束时间": datetime.fromtimestamp(wake_at, BEIJING_TIME).isoformat(),
            "现在北京时间": current.isoformat(),
        },
        timeout=8,
    )
    bot_id = int(adapter_bot.self_id)
    if not text or sleeping_until(str(bot_id), fixed_now or datetime.now(BEIJING_TIME)):
        return
    try:
        if kind == "private":
            await adapter_bot.send_private_msg(user_id=target, message=text)
        else:
            message = Message(MessageSegment.at(sender))
            message += MessageSegment.text(f" {text}")
            await adapter_bot.send_group_msg(group_id=target, message=message)
    except (ActionFailed, NetworkError) as error:
        logger.warning("醒来后的补回消息未确认发送 ({})", type(error).__name__)
        return
    await asyncio.to_thread(_forget, bot_id, kind, target, sender, message_id)


async def deliver_wake_replies(
    client: AsyncOpenAI | None, model: str, now: datetime | None = None
) -> None:
    current = now or datetime.now(BEIJING_TIME)
    for adapter_bot in get_bots().values():
        if not isinstance(adapter_bot, Bot):
            continue
        bot_id = int(adapter_bot.self_id)
        try:
            pending = await asyncio.to_thread(_ready, bot_id, current)
        except sqlite3.Error as error:
            logger.warning("无法读取睡眠期间的消息 ({})", type(error).__name__)
            continue
        for row in pending:
            if sleeping_until(str(bot_id), now or datetime.now(BEIJING_TIME)):
                break
            await _deliver_one(adapter_bot, row, client, model, now)


def install_sleep_wake(client: AsyncOpenAI | None, model: str) -> None:
    if not schedule_config.life_sleep_enabled:
        return
    require("nonebot_plugin_apscheduler")
    from nonebot_plugin_apscheduler import scheduler

    scheduler.add_job(
        deliver_wake_replies,
        "interval",
        minutes=1,
        args=[client, model],
        id="xiaoli-wake-replies",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
