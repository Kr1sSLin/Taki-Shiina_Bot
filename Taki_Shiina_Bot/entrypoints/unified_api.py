"""Single-process unified entrypoint for local development and compatibility (FR-R1-01, INV-07)."""

from __future__ import annotations

import os
import sys
import uuid
from typing import Any

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _path in (_BASE_DIR, os.path.dirname(_BASE_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from core.config import VISION_WS_MAX_SIZE, load_dotenv_if_present, settings  # noqa: E402
from core.container import bind_unified_container, register_entrypoint_module  # noqa: E402

_self = sys.modules[__name__]
register_entrypoint_module("unified_api", _self)
load_dotenv_if_present(_BASE_DIR)

from entrypoints import http_api  # noqa: E402
from entrypoints import ws_api  # noqa: E402
from Taki_Shiina_Bot.api.v1.auth import router as auth_router  # noqa: E402


def configure_unified_runtime() -> None:
    """Bind HTTP and WS facades to one shared ``BackendContainer(role='unified')``."""
    bind_unified_container(ws_api, http_api)


configure_unified_runtime()

app = FastAPI(title="TakiShiina Bot Unified API")
http_api.install_http_errors(app)
app.add_exception_handler(ws_api.FileLockTimeoutError, ws_api.storage_busy_response)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def trace_middleware(request: Request, call_next: Any) -> Any:
    """Preserve trace header contract across all unified HTTP routes."""
    trace_id = request.headers.get("x-trace-id") or f"trace_{uuid.uuid4().hex}"
    request.state.trace_id = trace_id
    response = await call_next(request)
    response.headers["x-trace-id"] = trace_id
    return response


app.include_router(ws_api.interaction_router, prefix="/api/v1", tags=["interaction"])
app.include_router(ws_api.points_router, prefix="/api/v1", tags=["points"])
app.include_router(ws_api.level_router, prefix="/api/v1", tags=["level"])
app.include_router(ws_api.admin_router, prefix="/api/v1", tags=["admin"])
app.include_router(auth_router, prefix=settings.API_PREFIX, tags=["auth"])


def _mount_unique(routes: Any, *, include: Any) -> None:
    existing = {
        (getattr(route, "path", None), tuple(sorted(getattr(route, "methods", ()) or ())))
        for route in app.routes
    }
    for route in routes:
        path = getattr(route, "path", "")
        if not include(path, route):
            continue
        key = (path, tuple(sorted(getattr(route, "methods", ()) or ())))
        if key in existing:
            raise RuntimeError(f"duplicate unified route: {key}")
        app.router.routes.append(route)
        existing.add(key)


_HTTP_PATHS = {
    "/api/v1/chat/history",
    "/api/v1/chat/requests/{request_id}",
    "/api/v1/chat/images/{request_id}/{index}",
    "/api/v1/memory/facts",
    "/api/v1/memory/facts/{fact_id}",
    "/api/v1/memory/facts/{fact_id}/permission",
    "/api/v1/memory/facts/{fact_id}/correction",
    "/api/v1/settings/proactive",
    "/api/v1/settings/city",
    "/api/v1/chat",
}
_mount_unique(http_api.app.routes, include=lambda path, _r: path in _HTTP_PATHS)
_mount_unique(ws_api.app.routes, include=lambda path, _r: path in {"/ws/chat", "/internal/scene/refresh"})

app.router.add_event_handler("startup", ws_api.validate_security_config)
app.router.add_event_handler("startup", ws_api.on_startup)
app.router.add_event_handler("shutdown", ws_api.stop_reliable_runtime)


@app.get("/healthz")
async def healthz(request: Request) -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "unified_api",
        "mode": "unified",
        "subservices": {"auth": "up", "http_api": "up", "ws_api": "up", "gamification": "up"},
        "traceId": request.state.trace_id,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("BOT_UNIFIED_HOST", "127.0.0.1"),
        port=int(os.getenv("BOT_UNIFIED_PORT", "8000")),
        reload=False,
        ws_max_size=VISION_WS_MAX_SIZE,
        ws_max_queue=4,
    )
