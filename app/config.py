from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "/data")))
    port: int = field(default_factory=lambda: _env_int("PORT", 8080))
    ocr_provider: str = field(
        default_factory=lambda: os.getenv("OCR_PROVIDER", "rapidocr").strip().lower() or "rapidocr"
    )
    translator_provider: str = field(
        default_factory=lambda: os.getenv("TRANSLATOR_PROVIDER", "gemini").strip().lower() or "gemini"
    )
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    gemini_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite"
    )
    google_vision_api_key: str = field(
        default_factory=lambda: os.getenv("GOOGLE_VISION_API_KEY", "").strip()
    )
    google_translate_api_key: str = field(
        default_factory=lambda: os.getenv("GOOGLE_TRANSLATE_API_KEY", "").strip()
    )
    google_application_credentials: str = field(
        default_factory=lambda: os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    )
    vision_monthly_cap: int = field(default_factory=lambda: _env_int("VISION_MONTHLY_CAP", 950))
    prefetch_count: int = field(default_factory=lambda: max(0, _env_int("PREFETCH_COUNT", 1)))
    max_cache_mb: int = field(default_factory=lambda: max(100, _env_int("MAX_CACHE_MB", 2048)))
    login_timeout_seconds: int = field(
        default_factory=lambda: max(30, _env_int("LOGIN_TIMEOUT_SECONDS", 180))
    )
    app_secret_key: str = field(default_factory=lambda: os.getenv("APP_SECRET_KEY", "").strip())
    novnc_dir: Path = field(
        default_factory=lambda: Path(os.getenv("NOVNC_DIR", "/usr/share/novnc"))
    )

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.novnc_dir = Path(self.novnc_dir)
        self.ensure_dirs()

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.models_dir.mkdir(parents=True, exist_ok=True)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "reader.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models" / "rapidocr"

    @property
    def secret_key_path(self) -> Path:
        return self.data_dir / ".secret.key"
