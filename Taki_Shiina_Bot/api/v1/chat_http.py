"""HTTP v1 chat submission and request-status routes (FR-R1-03, FR-R1-04)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
import uuid

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from core.secure_storage import DataCorruptionError, DataDecryptError
from services.chat.chat_runtime import ChatFailed
from services.contracts import ChatCommand
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.chat.input_budget import BODY_BYTES, InputTooLong, edit_input, validate_text
from services.security.privacy import redact_locations

if TYPE_CHECKING:
    from core.container import HttpApiContext
    from services.chat.chat_runtime import ChatRuntime

_REQUEST_STATUS_HEADERS: dict[str, str] = {"Cache-Control": "private, no-store"}


class ChatRequest(BaseModel):
    requestId: str | None = None
    clientMessageId: str | None = None
    conversationId: str | None = None
    userId: str | None = None
    message: str
    stream: bool | None = False
    meta: dict[str, Any] | None = None
    traceId: str | None = None


async def _chat_request_status_impl(
    ctx: HttpApiContext,
    request_id: str,
    request: Request,
    authorization: str | None,
) -> JSONResponse:
    trace_id: str = request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    headers = dict(_REQUEST_STATUS_HEADERS)
    try:
        runtime: ChatRuntime | None = ctx.get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("request journal unavailable")
        existing = await runtime.request(auth.user_id, request_id)
        if existing is None:
            return JSONResponse(
                status_code=404,
                content=ctx.response_body(40401, "请求不存在", None, trace_id),
                headers=headers,
            )
        return JSONResponse(
            content=ctx.response_body(
                0, "ok", {"requestId": request_id, **existing["operation"]}, trace_id
            ),
            headers=headers,
        )
    except (StorageBusy, PermissionDenied, DataCorruptionError, DataDecryptError):
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
            headers=headers,
        )


async def _validate_new_http_input(
    reliable: ChatRuntime,
    user_id: str,
    request_id: str,
    payload: ChatRequest,
    request: Request,
) -> None:
    if await reliable.request(user_id, request_id):
        return
    validate_text(payload.message)
    if getattr(request.state, "body_size", 0) > BODY_BYTES:
        raise InputTooLong("请求体最多 64 KiB，请编辑后发送")


async def _build_timeout_response(
    ctx: HttpApiContext,
    reliable: ChatRuntime | None,
    user_id: str,
    request_id: str,
    trace_id: str,
) -> JSONResponse:
    try:
        if reliable is None:
            raise PermissionDenied("reliable chat runtime unavailable")
        existing = await reliable.request(user_id, request_id)
    except (StorageBusy, PermissionDenied, DataCorruptionError, DataDecryptError):
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
        )
    operation = {"requestId": request_id, **existing["operation"]} if existing else None
    message = (
        "本批次处理失败，请重新发送"
        if operation and operation["status"] == "failed"
        else "仍在处理，请查询原请求状态"
    )
    return JSONResponse(
        status_code=503,
        content=ctx.response_body(50302, message, operation, trace_id),
    )


async def _chat_impl(
    ctx: HttpApiContext,
    payload: ChatRequest,
    request: Request,
    authorization: str | None,
) -> JSONResponse:
    trace_id: str = payload.traceId or request.state.trace_id
    auth = ctx._require_http_auth(authorization, trace_id)
    if not payload.message or not payload.message.strip():
        return JSONResponse(
            status_code=400,
            content=ctx.response_body(40001, "message 不能为空", None, trace_id),
        )

    user_id: str = auth.user_id
    message_text = redact_locations(payload.message.strip())
    request_id = payload.requestId or f"http_{uuid.uuid4().hex}"
    reliable: ChatRuntime | None = None
    try:
        reliable = ctx.get_reliable_runtime()
        if reliable is None:
            raise PermissionDenied("reliable chat runtime unavailable")
        await _validate_new_http_input(reliable, user_id, request_id, payload, request)
        command = ChatCommand(
            user_id,
            request_id,
            payload.clientMessageId or request_id,
            auth.device_id,
            message_text,
            channel="http",
        )
        (result,) = await reliable.submit([command])
        now = datetime.now(timezone.utc)
        ctx.state.last_activity[user_id] = now
        ctx.state.last_bot_response_time[user_id] = now
        data = {
            **result,
            "conversationId": payload.conversationId or f"conv_{user_id}",
            "debounceWindowSec": ctx.calc_debounce_window(user_id),
        }
        return ctx.ControlledJSONResponse(
            ctx.response_body(0, "ok", data, trace_id),
            store=reliable.store,
            owner=user_id,
            results=[result],
        )
    except InputTooLong as error:
        return JSONResponse(
            status_code=400,
            content=ctx.response_body(40001, str(error), edit_input(payload.requestId), trace_id),
        )
    except VersionConflict:
        return JSONResponse(
            status_code=409,
            content=ctx.response_body(40901, "请求标识与已保存内容冲突", None, trace_id),
        )
    except (StorageBusy, PermissionDenied):
        return JSONResponse(
            status_code=503,
            content=ctx.response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
        )
    except (ChatFailed, TimeoutError):
        return await _build_timeout_response(ctx, reliable, user_id, request_id, trace_id)
    except Exception:
        ctx.logger.exception("reliable chat failed")
        return JSONResponse(
            status_code=500,
            content=ctx.response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


def build_chat_http_router(ctx: HttpApiContext) -> tuple[APIRouter, dict[str, Callable[..., Any]]]:
    router = APIRouter()

    @router.get("/api/v1/chat/requests/{request_id}")
    async def chat_request_status(
        request_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _chat_request_status_impl(ctx, request_id, request, authorization)

    @router.post("/api/v1/chat")
    async def chat(
        payload: ChatRequest,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Any:
        return await _chat_impl(ctx, payload, request, authorization)

    return router, {"chat": chat, "chat_request_status": chat_request_status}
