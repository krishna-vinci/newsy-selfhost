# config.py
import logging
import os
from dotenv import load_dotenv

load_dotenv()  # Load variables from .env


def _get_env_bool(name: str) -> bool | None:
    value = os.getenv(name)
    if value is None:
        return None
    return value.lower() == "true"


class Config:
    # Database Settings
    DB_USER = os.getenv("DB_USER")
    DB_PASSWORD = os.getenv("DB_PASSWORD")
    DB_NAME = os.getenv("DB_NAME")
    DB_HOST = os.getenv("DB_HOST")
    DB_PORT = os.getenv("DB_PORT")

    # FastAPI Settings
    FASTAPI_HOST_PORT = os.getenv("FASTAPI_HOST_PORT", "8765")

    # Redis Settings
    REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
    REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_DB = int(os.getenv("REDIS_DB", "0"))

    FEED_DISCOVERY_API_BASE_URL = os.getenv(
        "FEED_DISCOVERY_API_BASE_URL", "http://127.0.0.1:3460"
    ).rstrip("/")
    FEED_DISCOVERY_TIMEOUT_SECONDS = float(
        os.getenv("FEED_DISCOVERY_TIMEOUT_SECONDS", "20")
    )

    # Data Retention Policy
    DEFAULT_ARTICLE_RETENTION_DAYS = int(
        os.getenv("DEFAULT_ARTICLE_RETENTION_DAYS", 30)
    )

    # Search Settings
    SEARCH_SCORE_THRESHOLD = float(os.getenv("SEARCH_SCORE_THRESHOLD", "60.0"))

    # New variables for the Telegram bot and AI
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
    PUBLIC_URL = os.getenv("PUBLIC_URL")
    WEB_PUSH_VAPID_PUBLIC_KEY = os.getenv("WEB_PUSH_VAPID_PUBLIC_KEY")
    WEB_PUSH_VAPID_PRIVATE_KEY = os.getenv("WEB_PUSH_VAPID_PRIVATE_KEY")
    WEB_PUSH_SUBJECT = os.getenv("WEB_PUSH_SUBJECT")
    YOUR_SITE_URL = os.getenv("YOUR_SITE_URL", os.getenv("PUBLIC_URL", ""))
    YOUR_SITE_NAME = os.getenv("YOUR_SITE_NAME", "Newsy")
    OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")

    # AI (OpenCode Go, through the local ai-service)
    OPENCODE_API_KEY = os.getenv("OPENCODE_API_KEY")
    if OPENCODE_API_KEY in ("", "your-opencode-api-key-here"):
        OPENCODE_API_KEY = None
    AI_SERVICE_URL = os.getenv("AI_SERVICE_URL", "http://127.0.0.1:3470").rstrip("/")
    AI_CLASSIFIER_MODEL = os.getenv("AI_CLASSIFIER_MODEL", "jev-1.16")
    AI_CHAT_MODEL = os.getenv("AI_CHAT_MODEL", "deepseek-v4.1-flash")
    AI_DAILY_TOKEN_BUDGET = int(os.getenv("AI_DAILY_TOKEN_BUDGET", "200000"))
    if not OPENCODE_API_KEY and os.getenv("OPENAI_API_KEY") not in (
        None,
        "",
        "your-api-key-here",
    ):
        logging.getLogger(__name__).warning(
            "OPENAI_API_KEY is no longer used; set OPENCODE_API_KEY to enable AI features"
        )

    # CORS Settings
    CORS_ORIGINS = os.getenv(
        "CORS_ORIGINS",
        "http://localhost:3456,http://127.0.0.1:3456,http://localhost:8667,http://go-scheduler:8667",
    ).split(",")

    # Authentication Settings
    AUTH_SECRET_KEY = os.getenv("AUTH_SECRET_KEY", "change-me-in-production")
    AUTH_ACCESS_TTL_MINUTES = int(os.getenv("AUTH_ACCESS_TTL_MINUTES", "15"))
    AUTH_REFRESH_TTL_DAYS = int(os.getenv("AUTH_REFRESH_TTL_DAYS", "30"))
    AUTH_ALLOW_PUBLIC_SIGNUP = (
        os.getenv("AUTH_ALLOW_PUBLIC_SIGNUP", "true").lower() == "true"
    )
    AUTH_COOKIE_SECURE = _get_env_bool("AUTH_COOKIE_SECURE")
    if AUTH_COOKIE_SECURE is None:
        AUTH_COOKIE_SECURE = False
    AUTH_ACCESS_COOKIE_NAME = os.getenv("AUTH_ACCESS_COOKIE_NAME", "newsy_access_token")
    AUTH_REFRESH_COOKIE_NAME = os.getenv(
        "AUTH_REFRESH_COOKIE_NAME", "newsy_refresh_token"
    )
    INTERNAL_API_KEY = os.getenv("INTERNAL_API_KEY")

    # Cache Settings
    CACHE_ENABLED = os.getenv("CACHE_ENABLED", "true").lower() == "true"
    CACHE_DURATION_SECONDS = int(
        os.getenv("CACHE_DURATION_SECONDS", "300")
    )  # Default: 5 minutes
