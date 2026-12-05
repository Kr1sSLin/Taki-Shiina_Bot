"""HTTP v1 chat history pagination/fallback and encrypted original image routes (FR-R1-03)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from core.secure_storage import DataCorruptionError, DataDecryptError
from services.chat_store.file_lock import FileLockTimeoutError
from services.chat_store.foundation_store import PermissionDenied, StorageBusy
from services.reliable_chat_store import HistoryCursorReset

if TYPE_CHECKING:
    from core.container import HttpApiContext
    from services.chat.chat_runtime import ChatRuntime

_PRIVATE_IMAGE_HEADERS: dict[str, str] = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
}


async def _cursor_history_response(
    ctx: HttpApiContext,
    user_id: str,
    items: list[dict[str, Any]],
    reliable: ChatRuntime | None,
    cursor: str,
    limit: int,
    trace_id: str,
) -> JSONResponse | dict[str, Any]:
    if reliable is None:
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(
                50301,
                "历史分页暂不可用",
                {"reason": "history_sync_unavailable"},
                trace_id,
            ),
        )
    try:
        page, pending = await asyncio.to_thread(
            reliable.store.history_page,
            user_id,
            items,
            cursor=cursor,
            limit=limit,
        )
    except HistoryCursorReset:
        return JSONResponse(
            status_code=409,
            content=ctx.response_body(
                40910,
                "历史检查点已失效，请保留本地记录并重新同步",
                {"reason": "cursor_reset_required"},
                trace_id,
            ),
        )
    page["operations"] = await asyncio.to_thread(reliable.store.failed_operations, user_id)
    if pending:
        return ctx.ControlledJSONResponse(
            ctx.response_body(0, "ok", page, trace_id),
            store=reliable.store,
            owner=user_id,
            results=pending,
        )
    return ctx.response_body(0, "ok", page, trace_id)


async def _since_history_response(
    ctx: HttpApiContext,
    user_id: str,
    items: list[dict[str, Any]],
    reliable: ChatRuntime | None,
    since: int,
    limit: int,
    trace_id: str,
) -> JSONResponse | dict[str, Any]:
    pending: list[dict[str, Any]] = []
    operations: list[dict[str, Any]] = []
    merged_items = list(items)
    if reliable:
        reliable_items, pending = await asyncio.to_thread(
            reliable.store.history_delivery, user_id, limit=3000
        )
        operations = await asyncio.to_thread(reliable.store.failed_operations, user_id)
        merged_items.extend(reliable_items)
        merged_items = list({str(item.get("messageId")): item for item in merged_items}.values())
        merged_items.sort(key=lambda item: int(item.get("timestamp", 0)))
    filtered = [
        item
        for item in merged_items
        if int(item.get("timestamp", 0)) > since and str(item.get("userId", "")) == user_id
    ]
    filtered = filtered[-max(1, min(limit, 500)) :]
    included = {item["messageId"] for item in filtered}
    pending = [result for result in pending if result["messageId"] in included]
    body = ctx.response_body(0, "ok", {"items": filtered, "operations": operations}, trace_id)
    if pending and reliable is not None:
        return ctx.ControlledJSONResponse(
            body, store=reliable.store, owner=user_id, results=pending
        )
    return body


async def _chat_history_impl(
    ctx: HttpApiContext,
    request: Request,
    since: int,
    limit: int,
    authorization: str | None,
    cursor: str | None,
) -> JSONResponse | dict[str, Any]:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    try:
        if cursor is not None and since != 0:
            return JSONResponse(
                status_code=400,
                content=ctx.response_body(
                    40001, "cursor 不能与非零 since 同时使用", None, trace_id
                ),
            )
        items = await ctx._load_timeline_async()
        reliable: ChatRuntime | None = ctx.get_reliable_runtime()
        if cursor is not None:
            return await _cursor_history_response(
                ctx, auth.user_id, items, reliable, cursor, limit, trace_id
            )
        return await _since_history_response(
            ctx, auth.user_id, items, reliable, since, limit, trace_id
        )
    except (FileLockTimeoutError, StorageBusy, PermissionDenied):
        ctx.logger.exception("history timeline lock timeout")
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
        )
    except Exception:
        ctx.logger.exception("history failed")
        return JSONResponse(
            status_code=500,
            content=ctx.response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


async def _chat_image_impl(
    ctx: HttpApiContext,
    request: Request,
    request_id: str,
    index: int,
    authorization: str | None,
) -> Response:
    trace_id: str = request.state.trace_id
    private_headers = dict(_PRIVATE_IMAGE_HEADERS)
    try:
        auth = ctx._require_http_auth(authorization, trace_id)
    except HTTPException as exc:
        exc.headers = private_headers
        raise
    try:
        reliable: ChatRuntime | None = ctx.get_reliable_runtime()
        if reliable is None:
            raise PermissionDenied("reliable image store unavailable")
        image = await asyncio.to_thread(
            reliable.store.read_image, auth.user_id, request_id, index
        )
        if image is None:
            return JSONResponse(
                status_code=404,
                content=ctx.response_body(40401, "图片不存在", None, trace_id),
                headers=private_headers,
            )
        mime, raw = image
        return Response(content=raw, media_type=mime, headers=private_headers)
    except (StorageBusy, PermissionDenied, DataCorruptionError, DataDecryptError):
        ctx.logger.exception("image source unavailable")
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
            headers=private_headers,
        )
    except Exception:
        ctx.logger.exception("image retrieval failed")
        return JSONResponse(
            status_code=500,
            content=ctx.response_body(5000, "系统异常，请稍后重试", None, trace_id),
            headers=private_headers,
        )


def build_history_media_router(ctx: HttpApiContext) -> tuple[APIRouter, dict[str, Callable[..., Any]]]:
    router = APIRouter()

    @router.get("/api/v1/chat/history")
    async def chat_history(
        request: Request,
        since: int = 0,
        limit: int = 200,
        authorization: str | None = Header(default=None),
        cursor: str | None = None,
    ) -> Any:
        return await _chat_history_impl(ctx, request, since, limit, authorization, cursor)

    @router.get("/api/v1/chat/images/{request_id}/{index}")
    async def chat_image(
        request: Request,
        request_id: str,
        index: int,
        authorization: str | None = Header(default=None),
    ) -> Any:
        """Fetch one original image using the owner's authenticated request ID."""
        return await _chat_image_impl(ctx, request, request_id, index, authorization)

    return router, {"chat_history": chat_history, "chat_image": chat_image}
