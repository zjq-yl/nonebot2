"""导出提示词接口，具体提示词维护在 prompts.py 中。"""

from .prompts import (
    SYSTEM_SECURITY_BOUNDARY,
    beijing_clock_label,
    beijing_date_label,
    beijing_datetime,
    build_persona_context,
    build_system_prompt,
    chat_privacy_context,
    format_message_time,
)

__all__ = [
    "SYSTEM_SECURITY_BOUNDARY",
    "beijing_clock_label",
    "beijing_date_label",
    "beijing_datetime",
    "build_persona_context",
    "build_system_prompt",
    "chat_privacy_context",
    "format_message_time",
]
