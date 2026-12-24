"""Validated environment-backed settings; instantiate explicitly in tests."""
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Anchor .env to the repository root rather than the process working directory.
# A bare ".env" is resolved against the CWD, so launching uvicorn from anywhere other
# than the repo root silently loaded no settings at all - provider keys read as empty
# and the app reported itself unconfigured while the file sat right there.
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    # utf-8-sig tolerates a byte-order mark, which Windows editors and
    # PowerShell's Set-Content -Encoding utf8 both prepend.
    model_config = SettingsConfigDict(env_file=ENV_FILE, env_file_encoding="utf-8-sig", extra="ignore", case_sensitive=True, validate_assignment=True, enable_decoding=False)

    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-4-6"
    COMMERCE_LLM_MODEL: str = "claude-sonnet-4-6"
    CONTENT_LLM_MODEL: str = "claude-sonnet-4-6"
    ANTHROPIC_TIMEOUT_SECONDS: float = 30
    ANTHROPIC_MAX_RETRIES: int = 2
    APP_ENV: str = "production"
    USE_MOCKS: bool = False
    DATABASE_URL: str = "sqlite:///./sellerpilot_app.db"
    # A seller session used to last 45 minutes from login and was never renewed,
    # so an hour of work ended in a forced re-login however busy you were. It is
    # now an idle timeout that slides while you work, under a hard cap counted
    # from login that no amount of activity extends.
    SESSION_IDLE_MINUTES: int = 720
    SESSION_MAX_HOURS: int = 168
    # Renewing on literally every request would write to the database constantly.
    SESSION_RENEW_AFTER_SECONDS: int = 60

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
    STORE_CURRENCY: str = "INR"
    STORE_LOCALE: str = "en-IN"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-1.5-flash"
    # A chat turn waits on this call. When Gemini is throttling, retrying for half a
    # minute reads as a dead bot, so give up quickly and route deterministically.
    # Ten is Gemini's minimum accepted deadline; anything lower is rejected
    # outright rather than simply timing out sooner. core.llm floors it too.
    GEMINI_TIMEOUT_SECONDS: float = 10
    GEMINI_MAX_ATTEMPTS: int = 2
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
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_POLLING_ENABLED: bool = False
    TELEGRAM_POLL_TENANT_ID: str = ""
    TELEGRAM_POLL_TIMEOUT_SECONDS: int = 25
    # Shows "typing..." while a turn is worked out. Tests turn it off so no suite
    # makes an outbound call; USE_MOCKS deliberately does not gate channel transport.
    TELEGRAM_TYPING_INDICATOR: bool = True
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
    # A merchant's own hosted Razorpay page (razorpay.me/@handle, or a Payment
    # Page). Used only when the API keys above are absent: the customer is sent
    # a page carrying their order summary and a button onto this URL. Razorpay
    # cannot report which order such a payment belongs to, so the order stays
    # "awaiting_payment" until a person confirms it.
    RAZORPAY_PAYMENT_PAGE_URL: str = ""
    SHIPROCKET_EMAIL: str = ""
    SHIPROCKET_PASSWORD: str = ""
    SHIPROCKET_PICKUP_LOCATION: str = ""
    ESCALATION_CONFIDENCE_THRESHOLD: float = 0.7
    ESCALATION_SLA_MINUTES: int = 30
    RUN_BACKGROUND_WORKERS: bool = True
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

    def validate_production(self) -> None:
        """Called at application startup so production/staging cannot boot with weak secrets."""
        if self.APP_ENV not in ("production", "staging"):
            return
        if self.APP_ENV == "staging":
            missing = [name for name in ("TENANT_ENCRYPTION_KEY", "PII_ENCRYPTION_KEY", "PLATFORM_ADMIN_TOKEN")
                       if not getattr(self, name)]
        else:
            missing = [name for name in ("TENANT_ENCRYPTION_KEY", "PII_ENCRYPTION_KEY", "METRICS_TOKEN",
                                         "ANTHROPIC_API_KEY", "META_APP_SECRET", "META_WEBHOOK_VERIFY_TOKEN",
                                         "PLATFORM_ADMIN_TOKEN")
                       if not getattr(self, name)]
        if missing:
            raise ValueError(f"{self.APP_ENV.capitalize()} configuration is missing required secrets: " + ", ".join(missing))


settings = Settings()
