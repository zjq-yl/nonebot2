"""由 Muse 维护的小黎角色经历，按机器人账号共享。"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import httpx
from nonebot import get_driver, get_plugin_config, logger
from nonebot.adapters.onebot.v11 import MessageEvent, PrivateMessageEvent
from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionFunctionToolParam

    from .muse_life import MuseLifeClient


class MuseConfig(BaseModel):
    muse_api_url: str = "http://127.0.0.1:8000"
    muse_api_token: str = ""
    muse_auto_life_enabled: bool = False
    muse_life_events_enabled: bool = False
    xiaoli_trusted_qq_users: set[str] = Field(default_factory=set)


config = get_plugin_config(MuseConfig)
BEIJING_TIME = timezone(timedelta(hours=8))
TOPICS = ["家庭", "朋友", "学校", "工作", "感情", "旅行", "日常"]
PERSONA_TOOL_NAMES = {"recall_life", "recall_public_life", "remember_life"}


def life_client() -> MuseLifeClient:
    from .muse_life import MuseLifeClient

    return MuseLifeClient(config.muse_api_url, config.muse_api_token)


def life_events_enabled() -> bool:
    return bool(getattr(config, "muse_life_events_enabled", False))


PUBLIC_LIFE_TOOL: ChatCompletionFunctionToolParam = {
    "type": "function",
    "function": {
        "name": "recall_public_life",
        "description": "仅检索小黎可公开的生活事件，不返回私人经历或他人画像。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 120},
                "on_date": {"type": "string", "description": "北京时间 YYYY-MM-DD"},
            },
            "additionalProperties": False,
        },
    },
}

PERSONA_TOOLS: list[ChatCompletionFunctionToolParam] = [
    {
        "type": "function",
        "function": {
            "name": "recall_life",
            "description": (
                "查小黎自己的往事或当天的活动。查询可用人名、地点或简短事件词，"
                "也可按话题和日期查。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "maxLength": 120},
                    "topic": {"type": "string", "enum": TOPICS},
                    "on_date": {"type": "string", "description": "北京时间 YYYY-MM-DD"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember_life",
            "description": (
                "记录小黎认真定下的自己的安排，或以后有理由回想的一段角色经历。"
                "日常小事可以略过。计划和完成按实际状态保存。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "maxLength": 60},
                    "content": {"type": "string", "maxLength": 420},
                    "topics": {
                        "type": "array",
                        "items": {"type": "string", "enum": TOPICS},
                        "minItems": 1,
                        "maxItems": 3,
                    },
                    "state": {"type": "string", "enum": ["planned", "done"]},
                },
                "required": ["title", "content", "topics", "state"],
                "additionalProperties": False,
            },
        },
    },
]


def can_share_personal_details(event: MessageEvent) -> bool:
    return (
        isinstance(event, PrivateMessageEvent)
        and event.sub_type == "friend"
        and str(event.user_id) in config.xiaoli_trusted_qq_users
    )


def is_admin_message(event: MessageEvent) -> bool:
    return (
        event.user_id != event.self_id
        and str(event.user_id) in get_driver().config.superusers
    )


def is_admin_private(event: MessageEvent) -> bool:
    return (
        isinstance(event, PrivateMessageEvent)
        and event.sub_type == "friend"
        and is_admin_message(event)
    )


def available_persona_tools(
    event: MessageEvent,
    *,
    public_life: bool = False,
) -> list[ChatCompletionFunctionToolParam]:
    if not config.muse_api_token:
        return []
    if not can_share_personal_details(event):
        return [PUBLIC_LIFE_TOOL] if public_life and life_events_enabled() else []
    if is_admin_private(event):
        return PERSONA_TOOLS
    return [tool for tool in PERSONA_TOOLS if tool["function"]["name"] == "recall_life"]


async def _query_new_events(
    arguments: dict[str, Any], event: MessageEvent, *, trusted: bool
) -> dict[str, Any]:
    from .agent import LifeLookup, recall_life_events

    date_text = arguments.get("on_date")
    on_date = date.fromisoformat(date_text) if isinstance(date_text, str) else None
    lookup = LifeLookup(query=str(arguments.get("query") or ""), on_date=on_date)
    events = await recall_life_events(
        life_client(), str(event.self_id), lookup, trusted=trusted
    )
    return {
        "skill": "xiaoli-life",
        "skill_version": events.skill_version,
        "memories": [item.model_dump(mode="json") for item in events.events],
    }


async def use_persona_memory(
    name: str,
    arguments: dict[str, Any],
    event: MessageEvent,
    operation: str,
) -> str:
    # 工具执行时再次核对会话权限，避免模型自行调用未开放的读写操作。
    public_allowed = (
        name == "recall_public_life"
        and bool(config.muse_api_token)
        and life_events_enabled()
    )
    private_allowed = (
        name in {"recall_life", "remember_life"}
        and can_share_personal_details(event)
        and (name != "remember_life" or is_admin_private(event))
    )
    if not (public_allowed or private_allowed):
        return '{"status":"unavailable"}'
    try:
        if public_allowed:
            result = await _query_new_events(arguments, event, trusted=False)
        elif name == "recall_life":
            result = (
                await _query_new_events(arguments, event, trusted=True)
                if life_events_enabled()
                else await request_life(str(event.self_id), "/search", arguments)
            )
        else:
            source = (
                f"{event.message_type}:{event.user_id}:{event.time}:{event.message_id}"
            )
            event_day = datetime.fromtimestamp(event.time, BEIJING_TIME).date()
            payload = {
                **arguments,
                "on_date": event_day.isoformat(),
                # 同一条消息中的同一次写入沿用请求 ID，便于 Muse 对重试去重。
                "request_id": hashlib.sha256(
                    f"{source}:{operation}".encode()
                ).hexdigest(),
            }
            result = await request_life(str(event.self_id), "", payload)
        return json.dumps(result, ensure_ascii=False)
    except (httpx.HTTPError, ValueError) as error:
        logger.warning("小黎生活记忆调用失败 {} {}", name, type(error).__name__)
        return '{"error":"生活记忆暂时不可用，本次操作未确认。"}'


async def request_life(
    persona_id: str,
    suffix: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    async with httpx.AsyncClient(
        base_url=config.muse_api_url.rstrip("/"),
        headers={"Authorization": f"Bearer {config.muse_api_token}"},
        timeout=3,
    ) as http:
        endpoint = f"/v1/personas/xiaoli/{persona_id}/memories{suffix}"
        response = await http.post(endpoint, json=payload)
        response.raise_for_status()
        return response.json()
