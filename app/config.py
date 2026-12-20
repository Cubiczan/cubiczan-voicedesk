from __future__ import annotations

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    public_base_url: str = ""
    database_path: str = "./voicedesk.db"

    # Twilio configuration
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    # Optional API key credentials (used for REST calls instead of the auth token)
    twilio_api_key: str = ""
    twilio_api_secret: str = ""
    twilio_phone_number: str = ""
    twilio_validate_signature: bool = False
    twilio_escalation_number: str = ""

    # Optional ConversationRelay speech overrides (omitted from TwiML when blank)
    twilio_tts_provider: str = ""
    twilio_voice: str = ""
    twilio_transcription_provider: str = ""
    twilio_speech_model: str = ""
    twilio_welcome_greeting: str = (
        "Welcome to Cubiczan VoiceDesk, your governed operations and finance hotline. "
        "Press 1 for field incident dispatch, 2 for invoice approval checks, "
        "3 to schedule an ops review, or simply tell me how I can help."
    )

    # Pluggable LLM backend: mock | openai | anthropic | gemini
    llm_provider: str = "mock"
    llm_model: str = "gpt-4o-mini"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-3-5-sonnet-latest"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.0-flash"

    # Deterministic governance thresholds
    governance_dual_approval_threshold_usd: float = 25000.0
    governance_auto_approve_limit_usd: float = 25000.0

    @property
    def twilio_api_key_configured(self) -> bool:
        return bool(self.twilio_api_key and self.twilio_api_secret)

    @property
    def twilio_rest_auth(self) -> tuple[str, str] | None:
        """Basic-auth pair for Twilio REST calls: API key/secret preferred, else SID/auth token."""
        if self.twilio_api_key_configured:
            return (self.twilio_api_key, self.twilio_api_secret)
        if self.twilio_auth_token:
            return (self.twilio_account_sid, self.twilio_auth_token)
        return None

    @property
    def twilio_configured(self) -> bool:
        return bool(
            self.twilio_account_sid
            and self.twilio_phone_number
            and (self.twilio_auth_token or self.twilio_api_key_configured)
        )

    @property
    def twilio_phone_display(self) -> str:
        n = self.twilio_phone_number
        if len(n) == 12 and n.startswith("+1") and n[2:].isdigit():
            return f"+1 ({n[2:5]}) {n[5:8]}-{n[8:]}"
        return n


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
