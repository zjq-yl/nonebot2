"""Administrator QQ commands for status, fixed persona, and project progress."""

import asyncio
from datetime import datetime

from nonebot import get_plugin_config, on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent, MessageSegment
from nonebot.params import CommandArg

from .config import Config
from .life.life_project import latest_project_report
from .life.life_routine import focus_window
from .life.life_sleep import BEIJING_TIME
from .memory.persona_memory import config as persona_config
from .memory.persona_memory import is_admin_private
from .personality import load_personality

_USAGE = "可用命令：/小黎管理 状态、/小黎管理 风格"
config = get_plugin_config(Config)
admin = on_command("小黎管理", priority=7, block=True)
project = on_command("项目进展", priority=7, block=True)


async def run_admin_command(event: MessageEvent, command: str) -> str:
    if not is_admin_private(event):
        return "这个命令仅供管理员在好友私聊使用。"
    if command == "状态":
        group = "允许主动接话" if config.group_proactive_reply_enabled else "只回应点名"
        schedule = (
            "定时生活记录已开启"
            if persona_config.muse_auto_life_enabled
            else "定时生活记录已关闭"
        )
        focus = "专注已关闭"
        if persona_config.muse_auto_life_enabled:
            now = datetime.now(BEIJING_TIME)
            window = focus_window(str(event.self_id), now)
            if window is None:
                focus = "今天没有专注时段"
            elif window.start <= now < window.end:
                focus = f"正在专注，预计 {window.end:%H:%M} 结束"
            elif now < window.start:
                focus = f"今天 {window.start:%H:%M}—{window.end:%H:%M} 专注"
            else:
                focus = "今天的专注已结束"
        return f"群聊{group}。{focus}。{schedule}。小黎的人格和风格不会因聊天改变。"
    if command == "风格":
        profile = await load_personality(event.self_id)
        return "\n".join(profile.hints()) or "小黎使用固定的人格和风格。"
    if command == "重置风格":
        return "小黎的人格和风格不会因聊天改变，无需重置。"
    return _USAGE


@admin.handle()
async def handle_admin(event: MessageEvent, args: Message = CommandArg()) -> None:
    result = await run_admin_command(event, args.extract_plain_text().strip())
    await admin.finish(MessageSegment.text(result))


@project.handle()
async def handle_project(event: MessageEvent) -> None:
    if not is_admin_private(event):
        await project.finish("这个命令仅供管理员在好友私聊使用。")
        return
    report = await asyncio.to_thread(latest_project_report, str(event.self_id))
    if report is None:
        await project.finish("我的资料助手还没跑过演示，下一次项目时间会产出结果。")
    result = await asyncio.to_thread(report.read_text, encoding="utf-8")
    await project.finish(result)
