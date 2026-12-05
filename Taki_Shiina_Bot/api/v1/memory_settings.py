"""HTTP v1 formal memory governance and proactive/city settings routes (FR-R1-03)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from services.chat_store.file_lock import FileLockTimeoutError
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict

if TYPE_CHECKING:
    from core.container import HttpApiContext
    from services.chat.chat_runtime import ChatRuntime

_NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}


class CityRequest(BaseModel):
    city: str


class MemoryPermissionRequest(BaseModel):
    enabled: StrictBool
    expectedRevision: int = Field(ge=1, strict=True)
    operationId: str | None = Field(default=None, min_length=1, max_length=128)


class MemoryCorrectionRequest(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    expectedRevision: int = Field(ge=1, strict=True)
    operationId: str = Field(min_length=1, max_length=128)


class ProactiveSettingsRequest(BaseModel):
    enabled: StrictBool


async def _memory_facts_impl(
    ctx: HttpApiContext,
    request: Request,
    since: int,
    limit: int,
    authorization: str | None,
    cursor: int | None,
) -> JSONResponse | dict[str, Any]:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    bounded_limit = max(1, min(limit, 500))
    try:
        items: list[dict[str, Any]] = (
            [] if cursor is not None else list(await ctx._load_memory_timeline_async())
        )
        reliable: ChatRuntime | None = ctx.get_reliable_runtime()
        page: dict[str, Any] | None = None
        if reliable:
            page = await asyncio.to_thread(
                reliable.store.fact_page,
                auth.user_id,
                cursor=cursor or 0,
                since=since,
                limit=bounded_limit,
            )
            items.extend(page["items"])
        target_user: str = auth.user_id
        filtered = [
            item
            for item in items
            if int(item.get("timestamp", 0)) >= since and str(item.get("userId", "")) == target_user
        ]
        filtered = filtered[-bounded_limit:]
        data: dict[str, Any] = {"items": filtered}
        if page is not None:
            data.update(nextCursor=page["nextCursor"], hasMore=page["hasMore"])
        return ctx.response_body(0, "ok", data, trace_id)
    except (FileLockTimeoutError, StorageBusy, PermissionDenied):
        ctx.logger.exception("memory timeline lock timeout")
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
        )
    except Exception:
        ctx.logger.exception("memory facts failed")
        return JSONResponse(
            status_code=500,
            content=ctx.response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


async def _memory_permission_impl(
    ctx: HttpApiContext,
    fact_id: str,
    payload: MemoryPermissionRequest,
    request: Request,
    authorization: str | None,
) -> JSONResponse | dict[str, Any]:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    try:
        runtime: ChatRuntime | None = ctx.get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable memory store unavailable")
        revision = await asyncio.to_thread(
            runtime.store.set_permission,
            auth.user_id,
            fact_id,
            enabled=payload.enabled,
            expected_revision=payload.expectedRevision,
            operation_id=payload.operationId,
        )
        return ctx.response_body(
            0,
            "ok",
            {
                "factId": fact_id,
                "revision": revision,
                "modelPermission": "allowed" if payload.enabled else "blocked",
            },
            trace_id,
        )
    except VersionConflict:
        return JSONResponse(
            status_code=409,
            content=ctx.response_body(40901, "记忆版本已更新，请刷新后重试", None, trace_id),
        )
    except PermissionDenied:
        return JSONResponse(
            status_code=403,
            content=ctx.response_body(40301, "当前无法操作这条记忆", None, trace_id),
        )
    except Exception:
        ctx.logger.exception("memory permission update failed")
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "记忆未更新，请稍后重试", None, trace_id),
        )


async def _memory_fact_detail_impl(
    ctx: HttpApiContext,
    fact_id: str,
    request: Request,
    authorization: str | None,
) -> JSONResponse:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    try:
        runtime: ChatRuntime | None = ctx.get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable memory store unavailable")
        detail = await asyncio.to_thread(runtime.store.fact_detail, auth.user_id, fact_id)
        return JSONResponse(
            content=ctx.response_body(0, "ok", detail, trace_id),
            headers=dict(_NO_STORE_HEADERS),
        )
    except PermissionDenied:
        return JSONResponse(
            status_code=403,
            content=ctx.response_body(40301, "当前无法读取这条记忆", None, trace_id),
        )
    except Exception:
        ctx.logger.exception("memory detail unavailable")
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "记忆暂时无法读取，请稍后重试", None, trace_id),
        )


async def _memory_correction_impl(
    ctx: HttpApiContext,
    fact_id: str,
    payload: MemoryCorrectionRequest,
    request: Request,
    authorization: str | None,
) -> JSONResponse:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    try:
        runtime: ChatRuntime | None = ctx.get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable memory store unavailable")
        revision = await asyncio.to_thread(
            runtime.store.correct_fact,
            auth.user_id,
            fact_id,
            content=payload.content,
            expected_revision=payload.expectedRevision,
            operation_id=payload.operationId,
        )
        return JSONResponse(
            content=ctx.response_body(
                0, "ok", {"factId": fact_id, "revision": revision}, trace_id
            ),
            headers=dict(_NO_STORE_HEADERS),
        )
    except VersionConflict:
        return JSONResponse(
            status_code=409,
            content=ctx.response_body(40901, "记忆版本已更新，请刷新后重试", None, trace_id),
        )
    except PermissionDenied:
        return JSONResponse(
            status_code=403,
            content=ctx.response_body(40301, "当前无法纠正这条记忆", None, trace_id),
        )
    except ValueError:
        return JSONResponse(
            status_code=400,
            content=ctx.response_body(40001, "请输入与原记忆不同的明确内容", None, trace_id),
        )
    except Exception:
        ctx.logger.exception("memory correction failed")
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "记忆未更新，请稍后重试", None, trace_id),
        )


async def _get_proactive_settings_impl(
    ctx: HttpApiContext,
    request: Request,
    authorization: str | None,
) -> JSONResponse:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    try:
        runtime: ChatRuntime | None = ctx.get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable proactive store unavailable")
        status = await asyncio.to_thread(runtime.store.proactive_status, auth.user_id)
        return JSONResponse(
            content=ctx.response_body(0, "ok", status, trace_id),
            headers=dict(_NO_STORE_HEADERS),
        )
    except (StorageBusy, PermissionDenied):
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "主动消息设置暂不可用", None, trace_id),
        )


async def _put_proactive_settings_impl(
    ctx: HttpApiContext,
    payload: ProactiveSettingsRequest,
    request: Request,
    authorization: str | None,
) -> JSONResponse:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    try:
        runtime: ChatRuntime | None = ctx.get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable proactive store unavailable")
        status = await asyncio.to_thread(
            runtime.store.set_proactive_enabled, auth.user_id, payload.enabled
        )
        return JSONResponse(
            content=ctx.response_body(0, "ok", status, trace_id),
            headers=dict(_NO_STORE_HEADERS),
        )
    except (StorageBusy, PermissionDenied):
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "主动消息设置未更新，请稍后重试", None, trace_id),
        )


async def _get_city_impl(
    ctx: HttpApiContext,
    request: Request,
    authorization: str | None,
) -> JSONResponse | dict[str, Any]:
    trace_id: str = request.state.trace_id
    ctx._require_http_auth(authorization, trace_id)
    try:
        city = ctx.weather_service.get_current_city()
        return ctx.response_body(0, "ok", {"city": city}, trace_id)
    except Exception:
        ctx.logger.exception("get city failed")
        return JSONResponse(
            status_code=500,
            content=ctx.response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


async def _set_city_impl(
    ctx: HttpApiContext,
    payload: CityRequest,
    request: Request,
    authorization: str | None,
) -> JSONResponse | dict[str, Any]:
    trace_id: str = request.state.trace_id
    ctx._require_http_auth(authorization, trace_id)
    city = (payload.city or "").strip()
    if not city:
        return JSONResponse(
            status_code=400,
            content=ctx.response_body(40002, "city 不能为空", None, trace_id),
        )
    try:
        ctx.weather_service.set_city(city)
        return ctx.response_body(0, "ok", {"city": city}, trace_id)
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content=ctx.response_body(40002, str(error), None, trace_id),
        )
    except Exception:
        ctx.logger.exception("set city failed")
        return JSONResponse(
            status_code=500,
            content=ctx.response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


def build_memory_settings_router(ctx: HttpApiContext) -> tuple[APIRouter, dict[str, Callable[..., Any]]]:
    router = APIRouter()

    @router.get("/api/v1/memory/facts")
    async def memory_facts(
        request: Request,
        since: int = 0,
        limit: int = 200,
        userId: str | None = None,
        authorization: str | None = Header(default=None),
        cursor: int | None = None,
    ) -> Any:
        return await _memory_facts_impl(ctx, request, since, limit, authorization, cursor)

    @router.patch("/api/v1/memory/facts/{fact_id}/permission")
    async def memory_permission(
        fact_id: str,
        payload: MemoryPermissionRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _memory_permission_impl(ctx, fact_id, payload, request, authorization)

    @router.get("/api/v1/memory/facts/{fact_id}")
    async def memory_fact_detail(
        fact_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _memory_fact_detail_impl(ctx, fact_id, request, authorization)

    @router.patch("/api/v1/memory/facts/{fact_id}/correction")
    async def memory_correction(
        fact_id: str,
        payload: MemoryCorrectionRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _memory_correction_impl(ctx, fact_id, payload, request, authorization)

    @router.get("/api/v1/settings/proactive")
    async def get_proactive_settings(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _get_proactive_settings_impl(ctx, request, authorization)

    @router.put("/api/v1/settings/proactive")
    async def put_proactive_settings(
        payload: ProactiveSettingsRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _put_proactive_settings_impl(ctx, payload, request, authorization)

    @router.get("/api/v1/settings/city")
    async def get_city(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _get_city_impl(ctx, request, authorization)

    @router.put("/api/v1/settings/city")
    async def set_city(
        payload: CityRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _set_city_impl(ctx, payload, request, authorization)

    return router, {
        "memory_facts": memory_facts,
        "memory_permission": memory_permission,
        "memory_fact_detail": memory_fact_detail,
        "memory_correction": memory_correction,
        "get_proactive_settings": get_proactive_settings,
        "put_proactive_settings": put_proactive_settings,
        "get_city": get_city,
        "set_city": set_city,
    }
