"""Production HTTP entrypoint thin shell for ``taki-http`` (FR-R1-01..04, INV-07)."""

from __future__ import annotations

import logging
import os
import sys
import uuid
from typing import Any

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (_BASE_DIR, os.path.dirname(_BASE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fastapi import FastAPI, HTTPException, Request  # noqa: E402

from api.v1.chat_http import ChatRequest, build_chat_http_router  # noqa: E402
from api.v1.history_media import build_history_media_router  # noqa: E402
from api.v1.memory_settings import (  # noqa: E402
    CityRequest,
    MemoryCorrectionRequest,
    MemoryPermissionRequest,
    ProactiveSettingsRequest,
    build_memory_settings_router,
)
from core.config import load_dotenv_if_present, load_settings, missing_required_tokens  # noqa: E402
from core.container import (  # noqa: E402
    ControlledJSONResponse,
    build_http_generator,
    compute_facade_debounce,
    extract_timer_instruction,
    get_role_container,
    register_entrypoint_module,
    resolve_facade_auth,
    timeline_backend,
)
from services.chat.chat_runtime import get_chat_runtime  # noqa: E402
from services.http_errors import install_http_errors  # noqa: E402
from services.chat.input_budget import error_data  # noqa: E402
from services.security.privacy_logging import install_privacy_logging  # noqa: E402

_self = sys.modules[__name__]
register_entrypoint_module("http_api", _self)
load_dotenv_if_present(_BASE_DIR)

logger = logging.getLogger("http_api")
app = FastAPI(title="TakiShiina Bot HTTP API")
install_http_errors(app)
_reliable_runtime_provider: Any = None


async def _no_live_delivery(_delivery: Any) -> None:
    raise ConnectionError("no live transport; inbox remains durable")


_no_live_delivery.available = lambda owner: False  # type: ignore[attr-defined]
_no_live_delivery.worker_enabled = False  # type: ignore[attr-defined]


def response_body(code: int, message: str, data: dict[str, Any] | None, trace_id: str) -> dict[str, Any]:
    return {"code": code, "message": message, "data": error_data(code, data), "traceId": trace_id}


def parse_timer_instruction(raw_reply: str) -> tuple[str, str | None, str | None]:
    return extract_timer_instruction(raw_reply)


def calc_debounce_window(user_id: str) -> float:
    return compute_facade_debounce(_self.state, user_id)


def _require_http_auth(authorization: str | None, trace_id: str) -> Any:
    default_uid = getattr(_self, "AUTH_USER_ID", "") or _self.DEFAULT_USER_ID
    auth = resolve_facade_auth(
        authorization or "",
        jwt_secret=_self.AUTH_JWT_SECRET,
        device_allowlist=_self.DEVICE_ALLOWLIST,
        legacy_token_map=_self.DEVICE_TOKEN_MAP,
        fallback_tokens=[_self.BOT_HTTP_TOKEN, _self.BOT_WS_TOKEN],
        default_user_id=default_uid,
    )
    if not auth:
        raise HTTPException(status_code=401, detail=response_body(40101, "鉴权失败", None, trace_id))
    return auth


def get_reliable_runtime() -> Any:
    if _reliable_runtime_provider is not None:
        return _reliable_runtime_provider()
    generator = build_http_generator(_self)
    return _self.get_chat_runtime(load_settings().data_dir, generator, generator.extract, _no_live_delivery)


def _missing_required_tokens() -> list[str]:
    return missing_required_tokens(_self.AUTH_JWT_SECRET, _self.DEVICE_TOKEN_ERROR)


async def _load_timeline_async() -> list[dict[str, Any]]:
    return await timeline_backend(_self.timeline_store, _self.TIMELINE_FILE, logger).snapshot_async()


async def append_timeline(items: list[dict[str, Any]]) -> None:
    await timeline_backend(_self.timeline_store, _self.TIMELINE_FILE, logger).append_async(items)


async def _load_memory_timeline_async() -> list[dict[str, Any]]:
    return await timeline_backend(_self.memory_timeline_store, _self.MEMORY_TIMELINE_FILE, logger).snapshot_async()


async def append_memory_timeline(items: list[dict[str, Any]]) -> None:
    await timeline_backend(_self.memory_timeline_store, _self.MEMORY_TIMELINE_FILE, logger).append_async(items)


async def extract_user_facts(user_id: str, message: str) -> None:
    return None


@app.on_event("startup")
async def validate_security_config() -> None:
    install_privacy_logging()
    missing = _self._missing_required_tokens()
    if missing:
        joined = ", ".join(missing)
        logger.critical("[SECURITY] 缺少必填鉴权配置: %s，服务拒绝启动", joined)
        raise RuntimeError(f"Missing required token env(s): {joined}")
    reliable = _self.get_reliable_runtime() if os.getenv("FOUNDATION_ENABLED", "1") == "1" else None
    if reliable:
        reliable.start()


@app.on_event("shutdown")
async def stop_reliable_runtime() -> None:
    reliable = _self.get_reliable_runtime() if os.getenv("FOUNDATION_ENABLED", "1") == "1" else None
    if reliable:
        await reliable.stop()


@app.middleware("http")
async def trace_middleware(request: Request, call_next: Any) -> Any:
    trace_id = request.headers.get("x-trace-id") or f"trace_{uuid.uuid4().hex}"
    request.state.trace_id = trace_id
    response = await call_next(request)
    response.headers["x-trace-id"] = trace_id
    return response


@app.get("/healthz")
async def healthz(request: Request) -> dict[str, Any]:
    return response_body(0, "ok", {"status": "up"}, request.state.trace_id)


for _builder in (build_chat_http_router, build_history_media_router, build_memory_settings_router):
    _router, _exports = _builder(_self)
    app.router.routes.extend(_router.routes)
    globals().update(_exports)

_CONTAINER_MAP = {
    "state": "state", "db": "db", "weather_service": "weather_service", "history_store": "history_store",
    "client": "client", "prompt_service": "prompt_service", "timeline_store": "timeline_store",
    "memory_timeline_store": "memory_timeline_store", "TIMELINE_FILE": "timeline_file",
    "MEMORY_TIMELINE_FILE": "memory_timeline_file",
}
_SETTINGS_MAP = {
    "DEEPSEEK_API_KEY": "deepseek_api_key", "DEEPSEEK_BASE_URL": "deepseek_base_url",
    "QWEATHER_API_KEY": "qweather_api_key", "MY_LAT": "my_lat", "MY_LON": "my_lon",
    "BOT_HTTP_TOKEN": "bot_http_token", "BOT_WS_TOKEN": "bot_ws_token", "APP_USER_ID": "app_user_id",
    "AUTH_USERNAME": "auth_username", "AUTH_USER_ID": "auth_user_id", "DEFAULT_USER_ID": "default_user_id",
    "DEBUG_REPLY_TRACE": "debug_reply_trace", "AUTH_JWT_SECRET": "auth_jwt_secret",
    "BOT_DEVICE_TOKENS": "bot_device_tokens", "DEVICE_TOKEN_ERROR": "device_token_error",
    "DEVICE_TOKEN_MAP": "device_token_map", "DEVICE_ALLOWLIST": "device_allowlist",
}


def __getattr__(name: str) -> Any:
    if name in _CONTAINER_MAP:
        return getattr(get_role_container("http"), _CONTAINER_MAP[name])
    if name in _SETTINGS_MAP:
        return getattr(load_settings(), _SETTINGS_MAP[name])
    raise AttributeError(name)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.getenv("BOT_HTTP_HOST", "127.0.0.1"), port=int(os.getenv("BOT_HTTP_PORT", "8000")), reload=False)
