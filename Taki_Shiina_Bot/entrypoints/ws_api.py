"""Production WebSocket entrypoint thin shell for ``taki-ws`` (FR-R1-01..05, INV-07)."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (_BASE_DIR, os.path.dirname(_BASE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fastapi import FastAPI  # noqa: E402

from api.v1 import admin_router, interaction_router, level_router, points_router  # noqa: E402
from api.v1.deps import storage_busy_response  # noqa: E402
from api.ws.chat_ws_router import build_ws_router  # noqa: E402
from api.ws.connection_manager import build_connection_helpers  # noqa: E402
from core.config import (  # noqa: E402
    VISION_WS_MAX_SIZE,
    load_dotenv_if_present,
    load_settings,
    missing_required_tokens,
)
from core.container import (  # noqa: E402
    build_ws_generator,
    compute_facade_debounce,
    extract_timer_instruction,
    get_role_container,
    register_entrypoint_module,
    register_ws_providers,
    timeline_backend,
)
from services.chat.chat_runtime import get_chat_runtime  # noqa: E402
from services.chat_store.file_lock import FileLockTimeoutError  # noqa: E402
from services.http_errors import install_http_errors  # noqa: E402
from services.security.privacy_logging import install_privacy_logging  # noqa: E402

_self = sys.modules[__name__]
register_entrypoint_module("ws_api", _self)
load_dotenv_if_present(_BASE_DIR)

logger = logging.getLogger("ws_api")
_container = get_role_container("ws")
_container.ws_facade = _self
register_ws_providers(_self)

app = FastAPI(title="TakiShiina Bot WebSocket API")
install_http_errors(app)
app.add_exception_handler(FileLockTimeoutError, storage_busy_response)

app.include_router(interaction_router, prefix="/api/v1", tags=["interaction"])
app.include_router(points_router, prefix="/api/v1", tags=["points"])
app.include_router(level_router, prefix="/api/v1", tags=["level"])
app.include_router(admin_router, prefix="/api/v1", tags=["admin"])

_points_task: asyncio.Task[Any] | None = None


def parse_timer_instruction(raw_reply: str) -> tuple[str, str | None, str | None]:
    return extract_timer_instruction(raw_reply)


def calc_debounce_window(user_id: str) -> float:
    return compute_facade_debounce(_self.state, user_id)


def _missing_required_tokens() -> list[str]:
    return missing_required_tokens(_self.AUTH_JWT_SECRET, _self.DEVICE_TOKEN_ERROR)


async def append_timeline(items: list[dict[str, Any]]) -> None:
    await timeline_backend(_self.timeline_store, _self.TIMELINE_FILE, logger).append_async(items)


async def append_memory_timeline(items: list[dict[str, Any]]) -> None:
    await timeline_backend(_self.memory_timeline_store, _self.MEMORY_TIMELINE_FILE, logger).append_async(items)


def get_reliable_runtime() -> Any:
    _self.deliver_reliable.available = lambda owner: bool(_self.ACTIVE_CONNECTIONS.get(owner))
    _self.deliver_reliable.claim_available = _self.deliver_reliable.available
    generator = build_ws_generator(_self)
    runtime = _self.get_chat_runtime(load_settings().data_dir, generator, generator.extract, _self.deliver_reliable)
    if runtime:
        runtime.configure_interactions(_self.gamification.interaction.reconcile_reliable)
    return runtime


globals().update(build_connection_helpers(_self))
_ws_router, _ws_exports = build_ws_router(_self)
app.router.routes.extend(_ws_router.routes)
globals().update(_ws_exports)


@app.on_event("startup")
async def validate_security_config() -> None:
    missing = _self._missing_required_tokens()
    if missing:
        joined = ", ".join(missing)
        logger.critical("[SECURITY] 缺少必填鉴权配置: %s，服务拒绝启动", joined)
        raise RuntimeError(f"Missing required token env(s): {joined}")


@app.on_event("startup")
async def on_startup() -> None:
    global _points_task
    _self.ws_sessions.stopping = False
    install_privacy_logging()
    reliable = _self.get_reliable_runtime() if os.getenv("FOUNDATION_ENABLED", "1") == "1" else None
    if reliable:
        reliable.start()
    if _points_task is None or _points_task.done():
        _points_task = asyncio.create_task(_self.points_jobs.run_forever(), name="points-jobs")
        logger.info("[启动] 积分/等级定时任务已启动")


@app.on_event("shutdown")
async def stop_reliable_runtime() -> None:
    global _points_task
    if _points_task is not None:
        _points_task.cancel()
        await asyncio.gather(_points_task, return_exceptions=True)
        _points_task = None
    await _self.ws_sessions.stop()
    reliable = _self.get_reliable_runtime() if os.getenv("FOUNDATION_ENABLED", "1") == "1" else None
    if reliable:
        await reliable.stop()


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "ws_api"}


_CONTAINER_MAP = {
    "state": "state", "db": "db", "weather_service": "weather_service", "history_store": "history_store",
    "client": "client", "prompt_service": "prompt_service", "timeline_store": "timeline_store",
    "memory_timeline_store": "memory_timeline_store", "TIMELINE_FILE": "timeline_file",
    "MEMORY_TIMELINE_FILE": "memory_timeline_file", "ws_sessions": "ws_sessions",
    "gamification": "gamification", "points_jobs": "points_jobs", "ALERT_SENDER": "alert_sender",
    "describe_images": "describe_images", "MAX_INLINE_IMAGE_BYTES": "MAX_INLINE_IMAGE_BYTES",
}
_SESSION_MAP = {
    "ACTIVE_CONNECTIONS": "connections", "message_buffer": "buffer", "debounce_jobs": "jobs",
    "message_events": "events", "last_message_at": "last_message_at",
    "is_processing": "processing", "pending_flush": "pending_flush",
}
_SETTINGS_MAP = {
    "DEEPSEEK_API_KEY": "deepseek_api_key", "DEEPSEEK_BASE_URL": "deepseek_base_url",
    "QWEATHER_API_KEY": "qweather_api_key", "MY_LAT": "my_lat", "MY_LON": "my_lon",
    "BOT_WS_TOKEN": "bot_ws_token", "BOT_HTTP_TOKEN": "bot_http_token", "APP_USER_ID": "app_user_id",
    "AUTH_USERNAME": "auth_username", "AUTH_USER_ID": "auth_user_id", "DEFAULT_USER_ID": "default_user_id",
    "DEBUG_REPLY_TRACE": "debug_reply_trace", "GEMINI_API_KEY": "gemini_api_key",
    "GEMINI_MODEL": "gemini_model", "VISION_MAX_IMAGE_MB": "vision_max_image_mb",
    "VISION_MAX_IMAGE_COUNT": "vision_max_image_count", "VISION_ALLOWED_MIME": "vision_allowed_mime",
    "AUTH_JWT_SECRET": "auth_jwt_secret", "BOT_DEVICE_TOKENS": "bot_device_tokens",
    "DEVICE_TOKEN_ERROR": "device_token_error", "DEVICE_TOKEN_MAP": "device_token_map",
    "DEVICE_ALLOWLIST": "device_allowlist",
}


def __getattr__(name: str) -> Any:
    if name in _SESSION_MAP:
        return getattr(_self.ws_sessions, _SESSION_MAP[name])
    if name in _CONTAINER_MAP:
        return getattr(get_role_container("ws"), _CONTAINER_MAP[name])
    if name in _SETTINGS_MAP:
        return getattr(load_settings(), _SETTINGS_MAP[name])
    raise AttributeError(name)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("BOT_WS_HOST", "127.0.0.1"),
        port=int(os.getenv("BOT_WS_PORT", "8001")),
        reload=False,
        ws_max_size=VISION_WS_MAX_SIZE,
        ws_max_queue=4,
    )
