"""Validated environment-backed settings; instantiate explicitly in tests."""

from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
        validate_assignment=True,
        enable_decoding=False,
    )

    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-4-6"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = ""
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    LLM_PROVIDER: Literal["anthropic", "openai", "gemini"] = "gemini"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = "https://api.openai.com/v1"
    LLM_MODEL: str = ""
    AGENT_MODE: Literal["classic", "tools"] = "classic"
    COMMERCE_LLM_MODEL: str = "claude-sonnet-4-6"
    CONTENT_LLM_MODEL: str = "claude-sonnet-4-6"
    ANTHROPIC_TIMEOUT_SECONDS: float = 30
    ANTHROPIC_MAX_RETRIES: int = 2
    APP_ENV: str = "production"
    USE_MOCKS: bool = False
    DATABASE_URL: str = "sqlite:///./sellerpilot_app.db"
    API_BASE_URL: str = "http://localhost:8000"
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    DEBUG: bool = False
    CORS_ORIGINS: list[str] = ["http://localhost:8000", "http://127.0.0.1:8000"]
    WEBHOOK_SECRET: str = ""
    SELLER_API_TOKEN: str = ""
    TENANT_ID: str = "default"
    TENANT_ENCRYPTION_KEY: str = ""
    PII_ENCRYPTION_KEY: str = ""
    PLATFORM_ADMIN_TOKEN: str = ""
    S3_BUCKET: str = ""
    S3_REGION: str = ""
    S3_ENDPOINT_URL: str = ""
    S3_PUBLIC_BASE_URL: str = ""
    CUSTOMER_DATA_RETENTION_DAYS: int = 365
    FREE_TRIAL_DAYS: int = 14
    LLM_DAILY_CALL_LIMIT: int = 1000
    ORDER_EXPIRY_MINUTES: int = 30
    MAX_REQUEST_BODY_BYTES: int = 8 * 1024 * 1024
    RATE_LIMIT_STORAGE_URI: str = "memory://"
    CHAT_IP_RATE_LIMIT: str = "120/minute"
    CHAT_SESSION_RATE_LIMIT: str = "30/minute"
    ORDER_IP_RATE_LIMIT: str = "30/minute"
    ORDER_SESSION_RATE_LIMIT: str = "10/minute"
    ORDER_TENANT_RATE_LIMIT: str = "60/minute"
    AUTH_IP_RATE_LIMIT: str = "10/minute"
    REGISTER_IP_RATE_LIMIT: str = "5/hour"
    STORE_NAME: str = ""
    STORE_DESCRIPTION: str = ""
    STORE_PRODUCT_LABEL: str = ""
    STORE_CURRENCY: str = "INR"
    STORE_LOCALE: str = "en-IN"
    STORE_CHECKOUT_URL: str = ""
    BRAND_VOICE_CAPTIONS_PATH: str = ""
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""
    SELLER_ALERT_EMAIL: str = ""
    SELLER_WHATSAPP_NUMBER: str = ""
    WHATSAPP_APPROVED_TEMPLATE: str = ""
    WHATSAPP_TEMPLATE_LANGUAGE: str = "en"
    INSTAGRAM_POLL_SECONDS: int = 300
    LLM_INPUT_COST_PER_MILLION: float = 0
    LLM_OUTPUT_COST_PER_MILLION: float = 0
    META_GRAPH_API_VERSION: str = "v26.0"
    META_APP_SECRET: str = ""
    META_WEBHOOK_VERIFY_TOKEN: str = ""
    META_ACCESS_TOKEN: str = ""
    META_WHATSAPP_PHONE_NUMBER_ID: str = ""
    META_INSTAGRAM_PAGE_ID: str = ""
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""
    SHIPROCKET_EMAIL: str = ""
    SHIPROCKET_PASSWORD: str = ""
    SHIPROCKET_PICKUP_LOCATION: str = ""
    ESCALATION_CONFIDENCE_THRESHOLD: float = 0.7
    ESCALATION_SLA_MINUTES: int = 30
    RUN_BACKGROUND_WORKERS: bool = True
    TELEGRAM_ASYNC_PROCESSING: bool = True
    SENTRY_DSN: str = ""
    METRICS_TOKEN: str = ""
    REDIS_URL: str = "redis://localhost:6379/0"
    WEBHOOK_QUEUE_KEY: str = "sellerpilot:webhooks"
    WEBHOOK_DLQ_KEY: str = "sellerpilot:webhooks:dlq"
    WEBHOOK_MAX_RETRIES: int = 3

    @field_validator("APP_ENV", mode="before")
    @classmethod
    def normalize_environment(cls, value: str) -> str:
        return str(value).lower()

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_origins(cls, value):
        if isinstance(value, str):
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @property
    def llm_api_key(self) -> str:
        """Return the selected provider credential without falling across providers."""
        if self.LLM_PROVIDER == "gemini":
            return self.GEMINI_API_KEY or self.LLM_API_KEY
        if self.LLM_PROVIDER == "openai":
            return self.LLM_API_KEY
        return self.LLM_API_KEY or self.ANTHROPIC_API_KEY

    @property
    def llm_base_url(self) -> str:
        """Return the selected OpenAI-compatible provider endpoint."""
        if self.LLM_PROVIDER == "gemini":
            return self.GEMINI_BASE_URL
        return self.LLM_BASE_URL

    @property
    def llm_uses_openai_compatible_api(self) -> bool:
        """Whether the selected provider uses the OpenAI chat-completions API."""
        return self.LLM_PROVIDER in {"gemini", "openai"}

    @property
    def llm_model_name(self) -> str:
        """Return the configured model for the selected provider."""
        if self.LLM_PROVIDER == "gemini":
            return self.GEMINI_MODEL or self.LLM_MODEL or "gemini-2.5-flash"
        if self.LLM_PROVIDER == "openai":
            return self.LLM_MODEL or "gpt-4o-mini"
        return self.LLM_MODEL or self.ANTHROPIC_MODEL

    def validate_production(self) -> None:
        """Called at application startup so production/staging cannot boot with weak secrets."""
        if self.APP_ENV not in ("production", "staging"):
            return
        if self.APP_ENV == "staging":
            missing = [
                name
                for name in ("TENANT_ENCRYPTION_KEY", "PII_ENCRYPTION_KEY", "PLATFORM_ADMIN_TOKEN")
                if not getattr(self, name)
            ]
        else:
            missing = [
                name
                for name in (
                    "TENANT_ENCRYPTION_KEY",
                    "PII_ENCRYPTION_KEY",
                    "METRICS_TOKEN",
                    "META_APP_SECRET",
                    "META_WEBHOOK_VERIFY_TOKEN",
                    "PLATFORM_ADMIN_TOKEN",
                )
                if not getattr(self, name)
            ]
            if not self.llm_api_key:
                required_key = {
                    "anthropic": "ANTHROPIC_API_KEY",
                    "openai": "LLM_API_KEY",
                    "gemini": "GEMINI_API_KEY",
                }[self.LLM_PROVIDER]
                missing.append(required_key)
        if missing:
            raise ValueError(
                f"{self.APP_ENV.capitalize()} configuration is missing required secrets: "
                + ", ".join(missing)
            )


settings = Settings()
