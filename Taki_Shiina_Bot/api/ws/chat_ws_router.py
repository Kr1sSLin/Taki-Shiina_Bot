"""WebSocket /ws/chat frame router, reliable debounce worker, and scene refresh (FR-R1-03, FR-R1-04)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hmac
import ipaddress
import random
import time
from typing import TYPE_CHECKING, Any
import uuid

from fastapi import APIRouter, Header, HTTPException, Request, WebSocket, WebSocketDisconnect

from api.ws.connection_manager import decode_ws_frame, extract_ws_auth, parse_ws_images, reject_ws_auth
from core.auth_utils import AuthContext, resolve_auth_context
from services.chat_store.async_storage import gamification_call, store_call
from services.chat.chat_runtime import ChatFailed
from services.contracts import ChatCommand
from services.chat.debounce_merge import collect_pending_after_quiet_window
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.chat.input_budget import BODY_BYTES, InputTooLong, edit_input, validate_text
from services.gamification.points_events import level_changed_event, makeup_card_changed_event, points_changed_event
from services.security.privacy import redact_locations
from services.gamification.progress_store import SOURCE_CHAT
from core.time_utils import describe_business_period

if TYPE_CHECKING:
    from core.container import WsApiContext
    from services.chat.chat_runtime import ChatRuntime

WORKER_IDLE_TIMEOUT = 600
MAX_INTERACTION_MERGE_WAIT = 25.0
SCENE_REFRESH_MAX_OFFSET_SECONDS = 300
_ERROR_NOTICE_TTL_SECONDS = 300.0
_error_notices: dict[str, dict[str, float]] = {}
_FAILURE_MESSAGES: dict[str, str] = {
    "rejected": "这次回复没通过内容校验，换个说法再发一次",
    "budget": "这一轮要改的地方太多，分成一条一条发",
    "vision_timeout": "识图失败，请稍后重试",
    "vision_unavailable": "识图失败，请稍后重试",
}


def _make_ws_command(user_id: str, item: dict[str, Any]) -> ChatCommand:
    images = item.get("images")
    source_imgs = [{"mimeType": i["mimeType"], "dataBase64": i["dataBase64"], "sha256": i["sha256"]} for i in images] if images else None
    return ChatCommand(
        user_id, item["requestId"], item.get("clientMessageId") or item["requestId"],
        item.get("deviceId") or "ws", item["content"] or "[图片]", channel="ws",
        metadata={"images": source_imgs} if source_imgs else None,
    )


def _claim_error_notice(turn_id: str, kind: str) -> bool:
    """同一 turn 的同类错误只上报一次；terminal 优先于 pending。"""
    now = time.monotonic()
    if len(_error_notices) > 4096:
        stale = [k for k, v in _error_notices.items() if not v or min(v.values()) < now - _ERROR_NOTICE_TTL_SECONDS]
        for key in stale:
            _error_notices.pop(key, None)
    kinds = _error_notices.setdefault(turn_id, {})
    for key in [k for k, at in kinds.items() if at < now - _ERROR_NOTICE_TTL_SECONDS]:
        kinds.pop(key)
    if (kind == "pending" and "terminal" in kinds) or kind in kinds:
        return False
    kinds[kind] = now
    return True


async def _handle_turn_wait_failure(
    ctx: WsApiContext, reliable: ChatRuntime, user_id: str, turn_id: str, request_ids: list[str]
) -> bool:
    existing = await reliable.request(user_id, request_ids[-1])
    operation = existing["operation"] if existing else None
    status = operation["status"] if operation else None
    if status == "failed":
        if _claim_error_notice(turn_id, "terminal"):
            msg = _FAILURE_MESSAGES.get(operation.get("failureCategory") or "", "本批次处理失败，请重新发送")
            await ctx.send_error(user_id, "CHAT_RETRY", msg, request_ids[-1], operation["requestIds"], operation)
        return False
    if status == "expired":
        if _claim_error_notice(turn_id, "pending"):
            await ctx.send_error(
                user_id, "AI_TIMEOUT", "仍在处理中，请稍后查询结果", request_ids[-1], operation["requestIds"], operation
            )
        return False
    return status == "completed"


async def _wait_for_ws_turn_impl(
    ctx: WsApiContext, reliable: ChatRuntime, user_id: str, turn_id: str, request_ids: list[str]
) -> None:
    try:
        completed = True
        try:
            await reliable.wait(user_id, turn_id)
        except (ChatFailed, TimeoutError):
            completed = await _handle_turn_wait_failure(ctx, reliable, user_id, turn_id, request_ids)
        if completed:
            now = datetime.now(timezone.utc)
            ctx.state.last_activity[user_id] = now
            ctx.state.last_bot_response_time[user_id] = now
    except StorageBusy:
        ctx.logger.warning("[WS] 等待批次结果时持久化暂忙，交由 outbox 继续投递")
    except Exception:
        ctx.logger.exception("reliable ws chat status unavailable")


async def _accept_ws_batch(reliable: ChatRuntime, user_id: str, buffered: list[dict[str, Any]]) -> dict[str, list[str]]:
    turn_requests: dict[str, list[str]] = {}
    for item in buffered:
        command = _make_ws_command(user_id, item)
        (receipt,) = await reliable.accept([command], merge_pending=True)
        turn_requests.setdefault(receipt["turn_id"], []).append(command.request_id)
    await reliable.ready(user_id, list(turn_requests))
    return turn_requests


async def _process_buffered_messages_impl(ctx: WsApiContext, user_id: str) -> None:
    buffered: list[dict[str, Any]] = ctx.message_buffer.pop(user_id, [])
    if not buffered:
        return
    request_ids = [item["requestId"] for item in buffered]
    try:
        reliable: ChatRuntime | None = ctx.get_reliable_runtime()
        if reliable is None:
            raise PermissionDenied("reliable runtime unavailable")
        turn_requests = await _accept_ws_batch(reliable, user_id, buffered)
    except VersionConflict:
        await ctx.send_error(user_id, "REQUEST_CONFLICT", "请求标识与已保存内容冲突", request_ids[-1], request_ids)
        return
    except PermissionDenied:
        await ctx.send_error(user_id, "SERVICE_UNAVAILABLE", "服务暂时不可用，请稍后重试", request_ids[-1], request_ids)
        return
    except StorageBusy:
        ctx.logger.warning("[WS] 持久化暂忙，批次已保存，回复交由 outbox 投递: user=%s, requests=%s", user_id, request_ids)
        return
    except Exception:
        ctx.logger.exception("reliable ws chat accept failed")
        await ctx.send_error(user_id, "INTERNAL_ERROR", "处理失败，请稍后重试", request_ids[-1], request_ids)
        return
    await asyncio.gather(*(ctx._wait_for_ws_turn(reliable, user_id, tid, ids) for tid, ids in turn_requests.items()))


async def _validate_chat_payload(
    ctx: WsApiContext, websocket: WebSocket, user_id: str, request_id: str, message: dict[str, Any]
) -> dict[str, Any] | None:
    payload = message.get("payload", {})
    if not isinstance(payload, dict) or not isinstance(payload.get("content") or "", str):
        await ctx.send_error(user_id, "EMPTY_MESSAGE", "消息格式无效", request_id, websocket=websocket)
        return None
    raw_content: str = payload.get("content") or ""
    content = redact_locations(raw_content.strip())
    raw_images = payload.get("images") or []
    if not isinstance(raw_images, list):
        await ctx.send_error(user_id, "VISION_INVALID_MIME", "图片格式无效", request_id, websocket=websocket)
        return None
    if raw_images and not ctx.GEMINI_API_KEY:
        await ctx.send_error(user_id, "GEMINI_NOT_CONFIGURED", "服务端未配置 Gemini Key", request_id, websocket=websocket)
        return None
    ctx.logger.info("[WS] 收到消息 chars=%d", len(content))
    if not content and not raw_images:
        await ctx.send_error(user_id, "EMPTY_MESSAGE", "消息内容不能为空", request_id, websocket=websocket)
        return None
    try:
        parsed_images = await store_call(parse_ws_images, ctx, raw_images)
    except ValueError as error:
        await ctx.send_error(user_id, *error.args, request_id, websocket=websocket)
        return None
    return {
        "clientMessageId": payload.get("clientMessageId") or request_id, "rawContent": raw_content,
        "content": content, "rawImages": raw_images, "images": parsed_images,
    }


async def _submit_ws_command(
    ctx: WsApiContext, websocket: WebSocket, reliable: ChatRuntime, user_id: str, request_id: str, command: ChatCommand
) -> bool:
    try:
        receipts = await reliable.accept([command], delay=ctx.calc_debounce_window(user_id), merge_pending=True)
        if receipts[0]["duplicate"]:
            previous = await asyncio.to_thread(reliable.store.turn_result, user_id, receipts[0]["turn_id"])
            if previous["status"] == "completed":
                await reliable.replay(user_id, previous["result"])
                return False
    except InputTooLong as error:
        await ctx.send_error(user_id, "INPUT_TOO_LONG", str(error), request_id, operation=edit_input(request_id), websocket=websocket)
        return False
    except VersionConflict:
        await ctx.send_error(user_id, "REQUEST_CONFLICT", "请求标识与已保存内容冲突", request_id, websocket=websocket)
        return False
    except Exception:
        await ctx.send_error(user_id, "SERVICE_UNAVAILABLE", "消息暂未保存，请使用原请求重试", request_id, websocket=websocket)
        return False
    return True


async def _accept_ws_message(
    ctx: WsApiContext, websocket: WebSocket, user_id: str, raw_message: str, entry: dict[str, Any]
) -> bool:
    request_id: str = entry["requestId"]
    try:
        reliable: ChatRuntime | None = ctx.get_reliable_runtime()
    except PermissionDenied:
        await ctx.send_error(user_id, "SERVICE_UNAVAILABLE", "服务暂时不可用，请稍后重试", request_id, websocket=websocket)
        return False
    try:
        if not reliable or not await reliable.request(user_id, request_id):
            validate_text(entry["rawContent"])
            if not entry["rawImages"] and len(raw_message.encode("utf-8")) > BODY_BYTES:
                raise InputTooLong("请求体最多 64 KiB，请编辑后发送")
    except InputTooLong as error:
        await ctx.send_error(user_id, "INPUT_TOO_LONG", str(error), request_id, operation=edit_input(request_id), websocket=websocket)
        return False
    except (StorageBusy, PermissionDenied):
        await ctx.send_error(user_id, "SERVICE_UNAVAILABLE", "服务暂时不可用，请稍后重试", request_id, websocket=websocket)
        return False
    if reliable is None:
        await ctx.send_error(user_id, "SERVICE_UNAVAILABLE", "服务暂时不可用，请稍后重试", request_id, websocket=websocket)
        return False
    return await _submit_ws_command(ctx, websocket, reliable, user_id, request_id, _make_ws_command(user_id, entry))


async def _handle_chat_message_frame(
    ctx: WsApiContext, websocket: WebSocket, user_id: str, device_id: str, request_id: str, raw_message: str, message: dict[str, Any]
) -> None:
    entry = await _validate_chat_payload(ctx, websocket, user_id, request_id, message)
    if entry is None:
        return
    entry.update(requestId=request_id, deviceId=device_id)
    if not await _accept_ws_message(ctx, websocket, user_id, raw_message, entry):
        return
    ctx.message_buffer.setdefault(user_id, []).append(
        {"requestId": request_id, "clientMessageId": entry["clientMessageId"], "deviceId": device_id, "content": entry["content"], "images": entry["images"]}
    )
    now = datetime.now(timezone.utc)
    ctx.last_message_at[user_id] = now
    echo = {
        "content": entry["content"], "imageCount": len(entry["images"]),
        "clientMessageId": entry["clientMessageId"], "timestamp": int(now.timestamp() * 1000), "originDeviceId": device_id,
    }
    await ctx.broadcast_json(user_id, {"type": "chat.message.echo", "requestId": request_id, "payload": echo})
    await ctx.broadcast_json(user_id, {"type": "chat.queued", "requestId": request_id, "payload": {"debounceWindowSec": ctx.calc_debounce_window(user_id)}})
    await ctx.record_chat_activity(user_id)
    ctx.schedule_debounce(user_id)


async def _dispatch_ws_frame(ctx: WsApiContext, websocket: WebSocket, user_id: str, device_id: str, raw_message: str) -> None:
    decoded = await decode_ws_frame(ctx, websocket, user_id, raw_message)
    if decoded is None:
        return
    message, ping_timestamp = decoded
    msg_type = message.get("type", "")
    request_id = message.get("requestId") or str(uuid.uuid4())
    if msg_type == "ping":
        await ctx.send_pong(websocket, ping_timestamp)
        return
    if msg_type == "chat.message":
        await _handle_chat_message_frame(ctx, websocket, user_id, device_id, request_id, raw_message, message)
        return
    await ctx.send_error(user_id, "UNKNOWN_TYPE", "未知的消息类型", request_id, websocket=websocket)


async def _websocket_chat_impl(ctx: WsApiContext, websocket: WebSocket) -> None:
    token, subprotocol = extract_ws_auth(ctx, websocket)
    auth = ctx._resolve_ws_context(token)
    if not auth:
        await reject_ws_auth(ctx, websocket, subprotocol)
        return
    if subprotocol:
        await websocket.accept(subprotocol=subprotocol)
    else:
        await websocket.accept()
    user_id, device_id = auth.user_id, auth.device_id
    ctx.ACTIVE_CONNECTIONS.setdefault(user_id, set()).add(websocket)
    ctx.logger.info("[WS] 连接建立: user=%s, device=%s", user_id, device_id)
    try:
        while True:
            await _dispatch_ws_frame(ctx, websocket, user_id, device_id, await websocket.receive_text())
    except WebSocketDisconnect:
        ctx.logger.info("[WS] 连接断开: user=%s, device=%s", user_id, device_id)
    except Exception:
        ctx.logger.exception("[WS] 连接异常")
    finally:
        ctx.ACTIVE_CONNECTIONS.get(user_id, set()).discard(websocket)


async def _record_chat_activity_impl(ctx: WsApiContext, user_id: str) -> None:
    try:
        gamification = ctx.gamification
        await gamification_call(gamification.touch_user, user_id)
        result = await gamification_call(gamification.points.record_user_activity, user_id, source=SOURCE_CHAT)
    except Exception as exc:
        ctx.logger.exception("[积分] 记录有效对话失败: user=%s, err=%s", user_id, exc)
        return
    try:
        for entry in result.rewards:
            await ctx.broadcast_json(user_id, points_changed_event(entry))
        if result.level is not None and result.level.level_changed:
            await ctx.broadcast_json(user_id, level_changed_event(result.level))
        if await gamification_call(gamification.makeup.ensure_initial_grant, user_id):
            summary = await gamification_call(gamification.makeup.get_summary, user_id)
            await ctx.broadcast_json(user_id, makeup_card_changed_event(summary, "MONTHLY_GRANT"))
    except Exception as exc:
        ctx.logger.warning("[积分] 事件推送失败: user=%s, err=%s", user_id, exc)


def _scene_target_user_ids(ctx: WsApiContext) -> list[str]:
    users = set(ctx.gamification.known_user_ids())
    users.update(str(uid) for uid in ctx.state.user_chat_history.keys())
    users.add(ctx.DEFAULT_USER_ID)
    return sorted(uid for uid in users if uid)


async def _refresh_all_scenes_impl(ctx: WsApiContext) -> int:
    targets = await gamification_call(_scene_target_user_ids, ctx)
    succeeded = 0
    for uid in targets:
        try:
            if await ctx.prompt_service.refresh_scene(uid):
                succeeded += 1
        except Exception as exc:
            ctx.logger.warning("[心情] 刷新失败: user=%s, err=%s", uid, exc)
    if succeeded:
        ctx.logger.info("[心情] 已刷新 %d/%d 个用户（当前时段：%s）", succeeded, len(targets), describe_business_period())
    return succeeded


def _notify_scene_alert(ctx: WsApiContext, exc: Exception) -> None:
    alert_sender = ctx.ALERT_SENDER
    if not alert_sender:
        return
    try:
        alert_sender(f"❗ 心情整点刷新异常: {exc}")
    except (OSError, RuntimeError, ValueError) as alert_err:
        ctx.logger.debug("[心情] 告警发送跳过: %s", type(alert_err).__name__)


async def _scene_refresh_scheduler_impl(ctx: WsApiContext) -> None:
    current_hour: str | None = None
    pending_offset: int | None = None
    while True:
        try:
            beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
            hour_key = beijing_now.strftime("%Y-%m-%dT%H")
            if hour_key != current_hour:
                current_hour = hour_key
                pending_offset = random.randint(0, SCENE_REFRESH_MAX_OFFSET_SECONDS)
                ctx.logger.info("[心情] %s 进入新整点，%ds 后刷新立希当前状态", beijing_now.strftime("%H:%M"), pending_offset)
            if pending_offset is not None and beijing_now.minute * 60 + beijing_now.second >= pending_offset:
                pending_offset = None
                await ctx.refresh_all_scenes()
        except Exception as exc:
            ctx.logger.exception("[心情] 整点刷新调度异常: %s", exc)
            _notify_scene_alert(ctx, exc)
        await asyncio.sleep(30)


_INTERNAL_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_PROXY_HEADERS: frozenset[str] = frozenset({"x-forwarded-for", "x-real-ip", "forwarded"})


def _is_loopback_host(host: str) -> bool:
    candidate = host.strip().lower()
    if candidate in _INTERNAL_LOOPBACK_HOSTS:
        return True
    try:
        return bool(candidate) and ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


async def _internal_scene_refresh_impl(
    ctx: WsApiContext, request: Request, x_internal_token: str | None, user_id: str | None
) -> dict[str, Any]:
    if any(name.lower() in _PROXY_HEADERS for name in request.headers.keys()):
        raise HTTPException(status_code=403, detail="内部接口禁止经反向代理转发访问")
    client_host = (request.client.host if request.client is not None else "") or ""
    if not _is_loopback_host(client_host):
        raise HTTPException(status_code=403, detail="仅允许本机调用")
    supplied = (x_internal_token or "").strip()
    allowed = [str(token) for token in (ctx.BOT_WS_TOKEN, ctx.BOT_HTTP_TOKEN) if token]
    if not supplied or not allowed or not any(
        hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")) for token in allowed
    ):
        raise HTTPException(status_code=401, detail="内部 token 无效")
    if user_id:
        scene = await ctx.prompt_service.refresh_scene(user_id)
        return {"code": 0, "message": "ok", "data": {"userId": user_id, "scene": scene, "period": describe_business_period()}}
    count = await ctx.refresh_all_scenes()
    targets = await gamification_call(_scene_target_user_ids, ctx)
    scenes = {uid: ctx.state.scene_cache.get(uid, {}).get("scene") for uid in targets}
    return {"code": 0, "message": "ok", "data": {"refreshedUsers": count, "userIds": targets, "period": describe_business_period(), "scenes": scenes}}


def build_ws_router(ctx: WsApiContext) -> tuple[APIRouter, dict[str, Any]]:
    router = APIRouter()

    def _resolve_ws_context(token: str) -> AuthContext | None:
        return resolve_auth_context(
            token=token, jwt_secret=ctx.AUTH_JWT_SECRET, device_allowlist=ctx.DEVICE_ALLOWLIST,
            legacy_token_map=ctx.DEVICE_TOKEN_MAP, fallback_tokens=[ctx.BOT_WS_TOKEN, ctx.BOT_HTTP_TOKEN],
            default_user_id=ctx.DEFAULT_USER_ID,
        )

    async def record_chat_activity(user_id: str) -> None:
        await _record_chat_activity_impl(ctx, user_id)

    async def wait_and_collect_pending_texts(user_id: str) -> list[dict[str, Any]]:
        return await collect_pending_after_quiet_window(
            user_id, buffer=ctx.message_buffer, last_message_at=ctx.last_message_at,
            window_seconds=lambda uid: ctx.calc_debounce_window(uid),
            max_wait_seconds=MAX_INTERACTION_MERGE_WAIT, logger=ctx.logger,
        )

    async def _wait_for_ws_turn(reliable: ChatRuntime, user_id: str, turn_id: str, request_ids: list[str]) -> None:
        await _wait_for_ws_turn_impl(ctx, reliable, user_id, turn_id, request_ids)

    async def process_buffered_messages(user_id: str) -> None:
        await _process_buffered_messages_impl(ctx, user_id)

    async def _run_buffered(uid: str) -> None:
        await ctx.process_buffered_messages(uid)

    def schedule_debounce(user_id: str) -> None:
        ctx.ws_sessions.ensure_worker(user_id, _run_buffered, lambda uid: ctx.calc_debounce_window(uid), WORKER_IDLE_TIMEOUT)
        ctx.message_events[user_id].set()
        ctx.logger.info(
            "[防抖] 收到消息，等待静默窗口: user=%s, window=%ss, buffered=%s",
            user_id, ctx.calc_debounce_window(user_id), len(ctx.message_buffer.get(user_id, [])),
        )

    async def refresh_all_scenes() -> int:
        return await _refresh_all_scenes_impl(ctx)

    async def scene_refresh_scheduler() -> None:
        await _scene_refresh_scheduler_impl(ctx)

    @router.websocket("/ws/chat")
    async def websocket_chat(websocket: WebSocket) -> None:
        await _websocket_chat_impl(ctx, websocket)

    @router.post("/internal/scene/refresh")
    async def internal_scene_refresh(
        request: Request, x_internal_token: str | None = Header(default=None), userId: str | None = None
    ) -> dict[str, Any]:
        return await _internal_scene_refresh_impl(ctx, request, x_internal_token, userId)

    return router, {
        "_error_notices": _error_notices, "_resolve_ws_context": _resolve_ws_context,
        "record_chat_activity": record_chat_activity, "wait_and_collect_pending_texts": wait_and_collect_pending_texts,
        "_wait_for_ws_turn": _wait_for_ws_turn, "process_buffered_messages": process_buffered_messages,
        "schedule_debounce": schedule_debounce, "refresh_all_scenes": refresh_all_scenes,
        "scene_refresh_scheduler": scene_refresh_scheduler, "websocket_chat": websocket_chat,
        "internal_scene_refresh": internal_scene_refresh,
    }
