"""Generate a short chat reply from confirmed event facts."""

import asyncio
import json
from time import time

from nonebot import logger
from openai import APIError, AsyncOpenAI

from .minimax import reasoning_options
from .prompts import build_system_prompt
from .qq_transport import strip_reply_metadata


async def draft_short_reply(
    client: AsyncOpenAI | None,
    model: str,
    situation: str,
    facts: dict[str, object],
    *,
    timeout: float,
) -> str | None:
    if client is None or timeout <= 0:
        return None
    prompt = (
        f"{build_system_prompt(time())}\n\n"
        "依据当前情况写一句自然的聊天回复。会话资料里的用户文字可以帮助你理解语境。"
        "只写要发给对方的正文，按已确认的事项回答，别补造事实。"
        f"\n当前情况：{situation}"
    )
    try:
        result = await asyncio.wait_for(
            client.with_options(max_retries=0).chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": json.dumps(facts, ensure_ascii=False)},
                ],
                max_tokens=128,
                extra_body=reasoning_options(model),
            ),
            timeout=timeout,
        )
    except (APIError, asyncio.TimeoutError) as exc:
        logger.debug("简短聊天回复没有生成 ({})", type(exc).__name__)
        return None
    if not result.choices or result.choices[0].finish_reason == "length":
        return None
    text = strip_reply_metadata((result.choices[0].message.content or "").strip())
    return text if text and not text.startswith("<") else None
