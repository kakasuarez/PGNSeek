"""
app/config.py

Single source of truth for all runtime configuration.
All values come from environment variables (or .env file).
Never import a raw env var anywhere else in the codebase — always use `settings`.
"""

from pydantic_settings import BaseSettings
from pydantic import field_validator
from functools import lru_cache
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    # MongoDB
    MONGODB_URI: str = ""
    MONGODB_DB: str = "pgnseek"

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"

    # Supabase Storage
    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""
    SUPABASE_BUCKET: str = "pgn-uploads"

    # Ingestion
    PGN_DATA_DIR: str = "./data/pgn"
    INGESTION_STATE_FILE: str = "./data/json/ingestion_state.json"
    ECO_TO_OPENING_FILE: str = "./data/json/eco_to_opening.json"
    MIN_YEAR: int = 2010
    INGESTION_BATCH_SIZE: int = 500

    # Feature extraction thresholds
    AGGRESSION_THRESHOLD: float = 3.0
    SACRIFICE_DELTA: int = 3
    ENDGAME_MAX_PIECES: int = 12

    # API
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    DEFAULT_PAGE_SIZE: int = 20
    MAX_PAGE_SIZE: int = 100
    RATE_LIMIT_PER_MINUTE: int = 60
    REVIEW_RATE_LIMIT_PER_MINUTE: int = 5
    REVIEW_MAX_UPLOAD_BYTES: int = 5_000_000
    ALLOWED_ORIGINS: str = "http://127.0.0.1:5173,http://localhost:5173"

    # Caching
    CACHE_TTL_SECONDS: int = 300
    CACHE_MAX_SIZE: int = 1000

    # Engine / opening review
    STOCKFISH_PATH: str | None = None
    OPENING_REVIEW_ENGINE_DEPTH: int = 12
    OPENING_REVIEW_MAX_PLIES: int = 20
    REVIEW_TTL_SECONDS: int = 604_800
    LOCAL_TIMEOUT_SECONDS: float = 30.0
    # Review worker reliability: see app/review/tasks.py
    REVIEW_JOB_TIMEOUT_SECONDS: int = 10_800
    REVIEW_HEARTBEAT_SECONDS: int = 30
    REVIEW_STALE_SECONDS: int = 180
    REVIEW_MAX_ATTEMPTS: int = 3
    REVIEW_REDELIVERY_SECONDS: int = 900
    CLOUD_TIMEOUT_SECONDS: float = 10.0

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"
    ENV: str = "development"

    @property
    def allowed_origins(self) -> list[str]:
        return [
            origin.strip()
            for origin in self.ALLOWED_ORIGINS.split(",")
            if origin.strip()
        ]

    @field_validator("LOG_LEVEL")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if v.upper() not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {allowed}")
        return v.upper()

    @field_validator("ENV")
    @classmethod
    def validate_env(cls, v: str) -> str:
        if v not in {"development", "production"}:
            raise ValueError("ENV must be 'development' or 'production'")
        return v

    @field_validator("REVIEW_STALE_SECONDS")
    @classmethod
    def validate_review_stale_seconds(cls, v: int, info) -> int:
        heartbeat = info.data.get("REVIEW_HEARTBEAT_SECONDS", 30)
        # Several heartbeats must be missed before a live job looks dead
        if v < 3 * heartbeat:
            raise ValueError(
                "REVIEW_STALE_SECONDS must be at least 3 x REVIEW_HEARTBEAT_SECONDS"
            )
        return v

    @field_validator("REVIEW_REDELIVERY_SECONDS")
    @classmethod
    def validate_review_redelivery_seconds(cls, v: int, info) -> int:
        # Tasks waiting out the stale window must not be redelivered meanwhile
        if v <= info.data.get("REVIEW_STALE_SECONDS", 180):
            raise ValueError(
                "REVIEW_REDELIVERY_SECONDS must be greater than REVIEW_STALE_SECONDS"
            )
        return v

    @field_validator("OPENING_REVIEW_ENGINE_DEPTH")
    @classmethod
    def validate_opening_review_engine_depth(cls, v: int) -> int:
        if v < 1:
            raise ValueError("OPENING_REVIEW_ENGINE_DEPTH must be >= 1")
        return v

    class Config:
        env_file = ROOT_DIR / ".env"
        env_file_encoding = "utf-8"
        case_sensitive = True


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    Cached settings singleton. Call get_settings() everywhere —
    the lru_cache ensures the .env file is only read once.
    """
    return Settings()


# Convenience shortcut — `from app.config import settings`
settings = get_settings()
