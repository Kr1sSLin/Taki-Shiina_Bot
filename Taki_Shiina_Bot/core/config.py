"""Centralized environment and runtime configuration for Taki_Shiina_Bot.

Follows INV-07 (zero import-time I/O side effects) and FR-R1-02 / FR-R1-05:
- Importing this module never loads ``.env`` files or creates directories;
- ``load_settings()`` dynamically reads ``os.environ`` on demand so unit tests
  using ``monkeypatch.setenv`` or ``patch.dict(os.environ, ...)`` always take
  effect immediately, while systemd drop-ins override ``.env`` cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import sys

_PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_DIR = os.path.dirname(_PACKAGE_DIR)
for _p in (_PACKAGE_DIR, _REPO_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.auth_utils import AuthContext, DeviceEntry, parse_device_tokens  # noqa: E402
from services.chat.vision_limits import MAX_INLINE_IMAGE_BYTES  # noqa: E402

DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_MODEL = "deepseek-v4-pro"
DEFAULT_VISION_MODEL = "gemini-3.5-flash-lite"
MAX_DEVICE_COUNT = 4
VISION_WS_MAX_SIZE = max(16 * 1024 * 1024, ((MAX_INLINE_IMAGE_BYTES + 2) // 3) * 4 + 256 * 1024)


class Settings:
    """Backward-compatible lightweight settings object used by auth/main apps."""

    APP_NAME: str = "TakiShiina-Bot API"
    API_PREFIX: str = "/api/v1"

    @property
    def CORS_ORIGINS(self) -> list[str]:
        raw = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
        return [item.strip() for item in raw.split(",") if item.strip()]


settings = Settings()


@dataclass
class BackendSettings:
    """Typed snapshot of runtime environment configuration."""

    base_dir: str
    data_dir: str
    deepseek_api_key: str | None
    deepseek_base_url: str
    deepseek_model: str
    qweather_api_key: str | None
    my_lat: float
    my_lon: float
    bot_http_token: str
    bot_ws_token: str
    app_user_id: str
    auth_username: str
    auth_user_id: str
    default_user_id: str
    debug_reply_trace: bool
    gemini_api_key: str
    gemini_model: str
    vision_max_image_mb: int
    vision_max_image_count: int
    vision_allowed_mime: set[str]
    vision_ws_max_size: int
    auth_jwt_secret: str
    bot_device_tokens: str
    device_token_map: dict[str, AuthContext] = field(default_factory=dict)
    device_allowlist: dict[str, DeviceEntry] = field(default_factory=dict)
    device_token_error: str | None = None
    turn_draft_budget: int = 5
    turn_max_rewrites: int = 1
    auth_access_ttl_minutes: int = 15
    foundation_enabled: bool = True
    cors_origins: list[str] = field(default_factory=list)


def load_dotenv_if_present(base_dir: str | None = None) -> bool:
    """Load package ``.env`` without overriding existing process environment variables."""
    import dotenv

    pkg_dir = os.path.abspath(base_dir or _PACKAGE_DIR)
    return bool(dotenv.load_dotenv(os.path.join(pkg_dir, ".env")))


def parse_device_token_settings(
    raw_tokens: str,
    default_user_id: str,
    max_devices: int = MAX_DEVICE_COUNT,
) -> tuple[dict[str, AuthContext], dict[str, DeviceEntry], str | None]:
    """Parse ``BOT_DEVICE_TOKENS`` with strict empty-allowlist validation."""
    try:
        token_map, allowlist = parse_device_tokens(
            raw_tokens, default_user_id, max_devices=max_devices
        )
        if raw_tokens and not allowlist:
            raise ValueError("BOT_DEVICE_TOKENS 为空")
        return token_map, allowlist, None
    except ValueError as exc:
        return {}, {}, str(exc)


def missing_required_tokens(jwt_secret: str, device_token_error: str | None) -> list[str]:
    """Return missing or invalid security token configuration descriptors."""
    if device_token_error:
        return [f"BOT_DEVICE_TOKENS({device_token_error})"]
    missing: list[str] = []
    if not jwt_secret:
        missing.append("AUTH_JWT_SECRET")
    return missing


def _env_str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    cleaned = raw.strip() if raw is not None else ""
    return cleaned if cleaned else default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    cleaned = raw.strip() if raw is not None else ""
    return int(cleaned) if cleaned else default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    cleaned = raw.strip() if raw is not None else ""
    return float(cleaned) if cleaned else default


def _env_csv_list(name: str, default: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


def _parse_int(raw: str | None, default: int) -> int:
    cleaned = raw.strip() if raw is not None else ""
    return int(cleaned) if cleaned else default


def _parse_csv_set(raw: str) -> set[str]:
    return {item.strip() for item in raw.split(",") if item.strip()}


def load_settings(base_dir: str | None = None, *, load_env_file: bool = False) -> BackendSettings:
    """Build ``BackendSettings`` from current ``os.environ`` (zero disk writes)."""
    pkg_dir = os.path.abspath(base_dir or _PACKAGE_DIR)
    if load_env_file:
        load_dotenv_if_present(pkg_dir)

    data_dir = os.path.abspath(_env_str("BOT_DATA_DIR", pkg_dir))
    app_user_id = _env_str("APP_USER_ID", "default-user")
    auth_username = _env_str("AUTH_USERNAME")
    auth_user_id = _env_str("AUTH_USER_ID")
    default_user_id = _env_str("AUTH_USER_ID", _env_str("AUTH_USERNAME", app_user_id))
    bot_device_tokens = _env_str("BOT_DEVICE_TOKENS")
    token_map, allowlist, token_error = parse_device_token_settings(
        bot_device_tokens, default_user_id, max_devices=MAX_DEVICE_COUNT
    )

    return BackendSettings(
        base_dir=pkg_dir,
        data_dir=data_dir,
        deepseek_api_key=os.getenv("DEEPSEEK_API_KEY"),
        deepseek_base_url=_env_str("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE_URL),
        deepseek_model=_env_str("DEEPSEEK_MODEL", DEFAULT_DEEPSEEK_MODEL),
        qweather_api_key=os.getenv("QWEATHER_API_KEY"),
        my_lat=_env_float("MY_LAT", 0.0),
        my_lon=_env_float("MY_LON", 0.0),
        bot_http_token=_env_str("BOT_HTTP_TOKEN"),
        bot_ws_token=_env_str("BOT_WS_TOKEN"),
        app_user_id=app_user_id,
        auth_username=auth_username,
        auth_user_id=auth_user_id,
        default_user_id=default_user_id,
        debug_reply_trace=os.getenv("DEBUG_REPLY_TRACE", "0") == "1",
        gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
        gemini_model=_env_str("GEMINI_MODEL", DEFAULT_VISION_MODEL),
        vision_max_image_mb=_parse_int(os.getenv("VISION_MAX_IMAGE_MB", "20"), 20),
        vision_max_image_count=_parse_int(os.getenv("VISION_MAX_IMAGE_COUNT", "3"), 3),
        vision_allowed_mime=_parse_csv_set(os.getenv("VISION_ALLOWED_MIME", "image/jpeg,image/png")),
        vision_ws_max_size=VISION_WS_MAX_SIZE,
        auth_jwt_secret=_env_str("AUTH_JWT_SECRET"),
        bot_device_tokens=bot_device_tokens,
        device_token_map=token_map,
        device_allowlist=allowlist,
        device_token_error=token_error,
        turn_draft_budget=_env_int("TURN_DRAFT_BUDGET", 5),
        turn_max_rewrites=_env_int("TURN_MAX_REWRITES", 1),
        auth_access_ttl_minutes=_env_int("AUTH_ACCESS_TTL_MINUTES", 15),
        foundation_enabled=os.getenv("FOUNDATION_ENABLED", "1") == "1",
        cors_origins=_env_csv_list("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"),
    )
