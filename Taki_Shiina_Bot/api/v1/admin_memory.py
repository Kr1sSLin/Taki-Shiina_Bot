"""本机环回专属记忆手术台管理路由（NEXUS-TUI PRD v1.1 §3.4 & §4）。

仅允许本机直连（127.0.0.1 / ::1 / localhost，且严禁携带任何反向代理转发头），
并同时强制普通 JWT/令牌鉴权与独立 ``X-Admin-Token`` 共享密钥校验。
"""

from __future__ import annotations

import asyncio
import hmac
import os
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from api.v1.deps import (
    CODE_CONFLICT,
    CODE_FORBIDDEN,
    CODE_INVALID_PARAM,
    CODE_NOT_FOUND,
    CODE_NOT_READY,
    business_error,
    get_reliable_memory_store,
    ok,
    require_auth,
    response_body,
    resolve_trace_id,
)
from core.auth_utils import AuthContext
from services.chat_store.file_lock import FileLockTimeoutError
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.memory import memory_admin_service

_NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}
_ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_PROXY_FORWARD_HEADERS: tuple[str, ...] = ("x-forwarded-for", "x-real-ip", "forwarded")


def require_loopback_admin(
    request: Request,
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> AuthContext:
    """Enforce direct loopback origin (zero proxy forwarding) + JWT + X-Admin-Token."""
    trace_id = resolve_trace_id(request)
    for hdr in _PROXY_FORWARD_HEADERS:
        if (request.headers.get(hdr) or "").strip():
            raise HTTPException(
                status_code=403,
                detail=response_body(CODE_FORBIDDEN, "记忆管理面禁止经反向代理转发访问", None, trace_id),
            )
    client_host = ((request.client.host if request.client is not None else "") or "").strip().lower()
    if client_host not in _ALLOWED_LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=403,
            detail=response_body(CODE_FORBIDDEN, "记忆管理面仅允许本机环回地址直连", None, trace_id),
        )
    auth = require_auth(authorization, trace_id)
    expected = (os.getenv("ADMIN_API_TOKEN", "") or "").strip()
    supplied = (x_admin_token or "").strip()
    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=403,
            detail=response_body(CODE_FORBIDDEN, "管理员鉴权失败", None, trace_id),
        )
    return auth


class TemporalValidityPayload(BaseModel):
    from_time: str | None = Field(default=None, alias="from")
    until: str | None = None
    expression: str = ""
    timezone: str | None = None
    precision: str = "unknown"

    model_config = {"populate_by_name": True}


class MemoryImplantPayload(BaseModel):
    domain: Literal["user_fact", "official_lore"] = "user_fact"
    subject: str = "user"
    text: str = Field(min_length=1, max_length=2000)
    weight: int = Field(default=7, ge=0, le=10, strict=True)
    stage: Literal["candidate", "formal"] = "formal"
    truthStatus: Literal["pending", "accepted", "disputed", "rejected"] = "accepted"
    temporalType: Literal["past_event", "current_state", "preference", "plan"] = "preference"
    temporalValidity: TemporalValidityPayload = Field(default_factory=TemporalValidityPayload)
    identityAliases: list[str] = Field(default_factory=list)
    enabled: StrictBool = True
    operationId: str = Field(min_length=1, max_length=128)


class MemorySurgicalUpdatePayload(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    weight: int = Field(ge=0, le=10, strict=True)
    stage: Literal["candidate", "formal"]
    truthStatus: Literal["pending", "accepted", "disputed", "rejected"]
    temporalType: Literal["past_event", "current_state", "preference", "plan"]
    temporalValidity: TemporalValidityPayload = Field(default_factory=TemporalValidityPayload)
    identityAliases: list[str] = Field(default_factory=list)
    expectedRevision: int = Field(ge=1, strict=True)
    operationId: str = Field(min_length=1, max_length=128)


class MemoryAdminPermissionPayload(BaseModel):
    enabled: StrictBool
    expectedRevision: int = Field(ge=1, strict=True)
    operationId: str | None = Field(default=None, min_length=1, max_length=128)


class MemoryRollbackPayload(BaseModel):
    targetRevision: int = Field(ge=1, strict=True)
    expectedRevision: int = Field(ge=1, strict=True)
    operationId: str = Field(min_length=1, max_length=128)


class MemoryRetractPayload(BaseModel):
    expectedRevision: int = Field(ge=1, strict=True)
    operationId: str = Field(min_length=1, max_length=128)


class QuarantineResolvePayload(BaseModel):
    sourceId: str = Field(min_length=1, max_length=256)
    identity: str = Field(min_length=1, max_length=256)
    action: Literal["approve", "drop", "block_alias"]
    weight: int = Field(default=6, ge=0, le=10, strict=True)
    stage: Literal["candidate", "formal"] = "formal"
    temporalType: Literal["past_event", "current_state", "preference", "plan"] = "preference"
    temporalValidity: TemporalValidityPayload = Field(default_factory=TemporalValidityPayload)
    operationId: str = Field(min_length=1, max_length=128)


def _json_ok(data: Any, trace_id: str, message: str = "ok") -> JSONResponse:
    return JSONResponse(content=ok(data, trace_id, message=message), headers=dict(_NO_STORE_HEADERS))


def _map_memory_error(exc: Exception, trace_id: str) -> JSONResponse:
    if isinstance(exc, KeyError):
        return JSONResponse(
            status_code=404,
            content=response_body(CODE_NOT_FOUND, "目标记忆或待审条目不存在", None, trace_id),
            headers=dict(_NO_STORE_HEADERS),
        )
    if isinstance(exc, VersionConflict):
        return JSONResponse(
            status_code=409,
            content=response_body(
                CODE_CONFLICT,
                "记忆版本已更新，请刷新后重试",
                {"retryable": False, "recoveryAction": "refresh_then_retry"},
                trace_id,
            ),
            headers=dict(_NO_STORE_HEADERS),
        )
    if isinstance(exc, PermissionDenied):
        return JSONResponse(
            status_code=403,
            content=response_body(CODE_FORBIDDEN, str(exc) or "当前操作被权限规则拒绝", None, trace_id),
            headers=dict(_NO_STORE_HEADERS),
        )
    if isinstance(exc, ValueError):
        return JSONResponse(
            status_code=400,
            content=response_body(CODE_INVALID_PARAM, str(exc) or "参数校验未通过", None, trace_id),
            headers=dict(_NO_STORE_HEADERS),
        )
    if isinstance(exc, (FileLockTimeoutError, StorageBusy)):
        return business_error(
            CODE_NOT_READY,
            "记忆存储繁忙，请使用原请求重试",
            {"retryable": True, "recoveryAction": "retry_same_request"},
            trace_id,
            http_status=503,
        )
    return business_error(CODE_NOT_READY, "记忆服务暂不可用", None, trace_id, http_status=503)


router = APIRouter()


@router.get("/admin/memory/facts")
async def admin_list_memory_facts(
    request: Request,
    domain: str = "",
    statusFilter: str = "all",
    query: str = "",
    limit: int = Query(default=200, ge=1, le=500),
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        items = await asyncio.to_thread(
            memory_admin_service.list_admin_facts,
            store,
            target,
            domain=domain,
            status_filter=statusFilter,
            query=query,
            limit=limit,
        )
        return _json_ok({"items": items}, trace_id)
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.get("/admin/memory/facts/{fact_id}")
async def admin_get_memory_fact_detail(
    fact_id: str,
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        detail = await asyncio.to_thread(memory_admin_service.get_admin_fact_detail, store, target, fact_id)
        return _json_ok(detail, trace_id)
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.post("/admin/memory/facts")
async def admin_implant_memory_fact(
    payload: MemoryImplantPayload,
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        created = await asyncio.to_thread(
            memory_admin_service.implant_fact,
            store,
            target,
            payload.model_dump(by_alias=True),
        )
        return _json_ok(created, trace_id, message="记忆已植入")
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.put("/admin/memory/facts/{fact_id}")
async def admin_update_memory_fact(
    fact_id: str,
    payload: MemorySurgicalUpdatePayload,
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        updated = await asyncio.to_thread(
            memory_admin_service.update_fact_surgical,
            store,
            target,
            fact_id,
            payload.model_dump(by_alias=True),
        )
        return _json_ok(updated, trace_id, message="记忆修订已保存")
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.patch("/admin/memory/facts/{fact_id}/permission")
async def admin_set_memory_permission(
    fact_id: str,
    payload: MemoryAdminPermissionPayload,
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        rev = await asyncio.to_thread(
            memory_admin_service.set_fact_permission,
            store,
            target,
            fact_id,
            enabled=payload.enabled,
            expected_revision=payload.expectedRevision,
            operation_id=payload.operationId,
        )
        return _json_ok(
            {"factId": fact_id, "revision": rev, "modelPermission": "allowed" if payload.enabled else "blocked"},
            trace_id,
            message="记忆权限已更新",
        )
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.post("/admin/memory/facts/{fact_id}/rollback")
async def admin_rollback_memory_fact(
    fact_id: str,
    payload: MemoryRollbackPayload,
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        restored = await asyncio.to_thread(
            memory_admin_service.rollback_fact,
            store,
            target,
            fact_id,
            target_revision=payload.targetRevision,
            expected_revision=payload.expectedRevision,
            operation_id=payload.operationId,
        )
        return _json_ok(restored, trace_id, message="已回滚至目标修订版本")
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.post("/admin/memory/facts/{fact_id}/retract")
async def admin_retract_memory_fact(
    fact_id: str,
    payload: MemoryRetractPayload,
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        retracted = await asyncio.to_thread(
            memory_admin_service.retract_fact,
            store,
            target,
            fact_id,
            expected_revision=payload.expectedRevision,
            operation_id=payload.operationId,
        )
        return _json_ok(retracted, trace_id, message="记忆已软撤回并保留防复活墓碑")
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.delete("/admin/memory/facts/{fact_id}")
async def admin_purge_memory_fact(
    fact_id: str,
    request: Request,
    expectedRevision: int = Query(ge=1),
    confirmSuffix: str = Query(min_length=1, max_length=16),
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        result = await asyncio.to_thread(
            memory_admin_service.purge_fact_cascade,
            store,
            target,
            fact_id,
            expected_revision=expectedRevision,
            confirm_suffix=confirmSuffix,
        )
        return _json_ok(result, trace_id, message="记忆已从 SQLite 级联抹除")
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.get("/admin/memory/pending")
async def admin_list_pending_quarantine(
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        items = await asyncio.to_thread(memory_admin_service.list_pending_quarantine, store, target)
        return _json_ok({"items": items}, trace_id)
    except Exception as exc:
        return _map_memory_error(exc, trace_id)


@router.post("/admin/memory/pending/resolve")
async def admin_resolve_pending_quarantine(
    payload: QuarantineResolvePayload,
    request: Request,
    userId: str | None = None,
    auth: AuthContext = Depends(require_loopback_admin),
) -> JSONResponse:
    trace_id = resolve_trace_id(request)
    store = get_reliable_memory_store()
    target = (userId or "").strip() or auth.user_id
    try:
        outcome = await asyncio.to_thread(
            memory_admin_service.resolve_pending_quarantine,
            store,
            target,
            payload.model_dump(by_alias=True),
        )
        return _json_ok(outcome, trace_id, message="隔离待审项已处理")
    except Exception as exc:
        return _map_memory_error(exc, trace_id)
