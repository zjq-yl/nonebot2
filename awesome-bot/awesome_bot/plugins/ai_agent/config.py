from __future__ import annotations

from pydantic import Field, SecretStr, model_validator

from .minimax import MiniMaxConfig


class Config(MiniMaxConfig):
    chat_api_key: str = Field(default="", repr=False)
    chat_base_url: str = ""
    chat_model: str = ""
    # 可在 .env 中用 CHAT_HISTORY_LIMIT / CHAT_HISTORY_MAX_CHARS 覆盖。
    chat_history_limit: int = Field(default=30, ge=1, le=100)
    chat_history_max_chars: int = Field(default=12000, ge=1000, le=100000)
    chat_sticker_chance: float = Field(default=0.10, ge=0, le=1)
    single_message_chance: float = Field(default=0.50, ge=0, le=1)
    chat_typing_characters_per_second: float = Field(default=7.5, gt=0, le=100)
    private_batch_quiet_seconds: float = Field(default=0.8, ge=0, le=10)
    group_reply_timeout_seconds: float = Field(default=12.0, ge=1, le=120)
    group_optional_reply_timeout_seconds: float = Field(default=8.0, ge=1, le=120)
    group_proactive_reply_enabled: bool = False
    group_public_topic_reply_chance: float = Field(default=0.70, ge=0, le=1)
    group_call_reply_chance: float = Field(default=0.30, ge=0, le=1)
    group_topic_quiet_seconds: float = Field(default=0.8, ge=0, le=10)
    group_topic_max_wait_seconds: float = Field(default=2.0, ge=0, le=20)
    group_topic_cooldown_seconds: float = Field(default=30.0, ge=0, le=600)
    group_intent_pause_seconds: float = Field(default=4.0, ge=0, le=60)
    group_followup_seconds: float = Field(default=120.0, ge=0, le=300)
    group_idle_chat_seconds: float = Field(default=0.0, ge=0, le=86400)
    group_idle_open_chance: float = Field(default=0.20, ge=0, le=1)
    group_idle_open_cooldown_seconds: float = Field(default=1800.0, ge=0, le=86400)
    poke_reply_chance: float = Field(default=0.70, ge=0, le=1)
    poke_send_cooldown_seconds: float = Field(default=10.0, ge=0, le=300)
    poke_busy_window_seconds: float = Field(default=30.0, ge=0, le=300)
    poke_busy_incoming_messages: int = Field(default=4, ge=1, le=100)
    memory_auto_enabled: bool = True
    # 记忆智能体检查新聊天记录的间隔；默认每两小时。
    memory_review_interval_seconds: int = Field(default=7200, ge=60, le=86400)
    memory_structured_output: bool = False
    minimax_web_search_enabled: bool = True
    minimax_web_search_api_key: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def use_minimax(self) -> Config:
        # 共用聊天客户端，启用 MiniMax 后以统一的供应商配置为准。
        if self.minimax_enabled:
            self.chat_api_key = self.minimax_api_key.get_secret_value()
            self.chat_base_url = f"{self.minimax_base_url}/v1"
            self.chat_model = self.minimax_chat_model
            self.memory_structured_output = False
        return self
