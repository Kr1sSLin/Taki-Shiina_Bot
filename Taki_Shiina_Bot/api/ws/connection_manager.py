"""WebSocket active connection pool, handshake/frame envelope, and reliable push helpers (FR-R1-03)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any
import uuid

from fastapi import WebSocket

from services.chat_store.async_storage import store_call
from services.chat.input_budget import edit_input
from services.chat.ws_transport import parse_images, validate_frame

if TYPE_CHECKING:
    from core.container import WsApiContext

_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    ("CHAT_RETRY", "SERVICE_UNAVAILABLE", "AI_TIMEOUT", "INTERNAL_ERROR")
)


def _recovery_action_for(error_code: str) -> str:
    if error_code == "CHAT_RETRY":
        return "resend_new_request"
    if error_code == "SERVICE_UNAVAILABLE":
        return "retry_same_request"
    if error_code in ("AI_TIMEOUT", "INTERNAL_ERROR"):
        return "poll_status"
    return "edit_input"


def extract_ws_auth(ctx: WsApiContext, websocket: WebSocket) -> tuple[str, str | None]:
    auth_header = websocket.headers.get("authorization")
    if auth_header:
        return auth_header, None
    protocol_header = websocket.headers.get("sec-websocket-protocol") or ""
    if protocol_header:
        for item in (part.strip() for part in protocol_header.split(",") if part.strip()):
            lower = item.lower()
            if lower.startswith("auth."):
                return item[5:], item
            if lower.startswith("bearer "):
                return item, item
    if websocket.query_params.get("token"):
        ctx.logger.warning("[WS] token 出现在 URL query，已拒绝该连接")
    return "", None


async def reject_ws_auth(ctx: WsApiContext, websocket: WebSocket, subprotocol: str | None) -> None:
    if subprotocol:
        await websocket.accept(subprotocol=subprotocol)
    else:
        await websocket.accept()
    payload = {
        "type": "auth.expired",
        "payload": {
            "reason": "invalid_token",
            "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
        },
    }
    await websocket.send_text(json.dumps(payload, ensure_ascii=False))
    await websocket.close(code=4001, reason="Invalid token")
    ctx.logger.warning("[WS] 连接被拒绝: token 无效")


async def decode_ws_frame(
    ctx: WsApiContext,
    websocket: WebSocket,
    user_id: str,
    raw_message: str,
) -> tuple[dict[str, Any], int | float | None] | None:
    if len(raw_message.encode("utf-8")) > ctx.VISION_WS_MAX_SIZE:
        await ctx.send_error(
            user_id,
            "INVALID_JSON",
            "请求体过大，请编辑后发送",
            operation=edit_input(),
            websocket=websocket,
        )
        return None
    try:
        message = await store_call(json.loads, raw_message)
        ping_timestamp = validate_frame(message)
    except (json.JSONDecodeError, ValueError, OverflowError):
        await ctx.send_error(user_id, "INVALID_JSON", "无效的 JSON 格式", websocket=websocket)
        return None
    return message, ping_timestamp


def parse_ws_images(ctx: WsApiContext, raw_images: list[Any]) -> list[dict[str, Any]]:
    return parse_images(
        raw_images,
        max_count=ctx.VISION_MAX_IMAGE_COUNT,
        max_image_mb=ctx.VISION_MAX_IMAGE_MB,
        max_total_bytes=ctx.MAX_INLINE_IMAGE_BYTES,
        allowed_mime=ctx.VISION_ALLOWED_MIME,
    )


def _build_chat_delivery_event(result: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "delta": "",
        "done": True,
        "messageId": result["messageId"],
        "finalContent": result["reply"],
        "timestamp": result["timestamp"],
        "requestIds": result["requestIds"],
        "contentType": result.get("contentType", "text"),
        "modelProvider": "deepseek",
        "eventId": result["eventId"],
        "deliveryId": result["deliveryId"],
        **result.get("interaction", {}),
    }
    message_kind = result.get("messageKind")
    if message_kind == "proactive":
        payload.update(
            messageKind="proactive",
            topicId=result["topicId"],
            notificationText="立希发来一条消息",
        )
    elif message_kind == "greeting":
        payload.update(
            messageKind="greeting",
            greetingScenario=result.get("greetingScenario"),
            topicId=result["topicId"],
            notificationText="立希发来一条消息",
        )
    interaction = result.get("interaction")
    if interaction:
        payload.update(
            {
                "messageKind": "interaction",
                "interactionItemId": interaction.get("itemId"),
                "interactionItemName": interaction.get("itemName"),
                "interactionItemIcon": interaction.get("itemIcon"),
            }
        )
    if "timerInstruction" in result:
        payload["timerInstruction"] = result["timerInstruction"]
    event: dict[str, Any] = {"type": "chat.reply.stream", "payload": payload}
    if result["requestIds"]:
        event["requestId"] = result["requestIds"][-1]
    elif message_kind not in ("proactive", "greeting"):
        raise ValueError("ordinary reply has no request identity")
    return event


async def _broadcast_json_impl(ctx: WsApiContext, user_id: str, data: dict[str, Any]) -> int:
    payload = json.dumps(data, ensure_ascii=False)
    connections = ctx.ACTIVE_CONNECTIONS
    dead: list[Any] = []
    for ws in list(connections.get(user_id, set())):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    if dead and user_id in connections:
        for ws in dead:
            connections[user_id].discard(ws)
    return len(connections.get(user_id, ()))


async def _deliver_reliable_impl(ctx: WsApiContext, delivery: dict[str, Any]) -> None:
    owner = delivery.get("owner")
    if not owner:
        raise ConnectionError("delivery owner unavailable")
    if delivery["target"] == "chat":
        event = _build_chat_delivery_event(delivery["result"])
    else:
        event = {
            "type": "memory.changed",
            "eventId": delivery["event_id"],
            "payload": delivery["event"],
        }
    if not await ctx.broadcast_json(owner, event):
        raise ConnectionError("no live recipient; durable inbox retains the event")


async def _send_error_impl(
    ctx: WsApiContext,
    user_id: str,
    error_code: str,
    message: str,
    request_id: str | None = None,
    request_ids: list[str] | None = None,
    operation: dict[str, Any] | None = None,
    websocket: WebSocket | None = None,
) -> None:
    frame: dict[str, Any] = {
        "type": "bot.error",
        "traceId": uuid.uuid4().hex,
        "requestId": request_id,
        "payload": {
            "errorCode": error_code,
            "message": message,
            "requestIds": request_ids or [],
            "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
            "retryable": error_code in _RETRYABLE_ERROR_CODES,
            "recoveryAction": _recovery_action_for(error_code),
            **(operation or {}),
        },
    }
    if websocket is not None:
        await websocket.send_text(json.dumps(frame, ensure_ascii=False))
    else:
        await ctx.broadcast_json(user_id, frame)


async def _send_pong_impl(websocket: WebSocket, ping_timestamp: int | float | None) -> None:
    pong: dict[str, Any] = {
        "type": "pong",
        "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
    }
    if ping_timestamp is not None:
        pong["pingTimestamp"] = ping_timestamp
    await websocket.send_text(json.dumps(pong))


def build_connection_helpers(ctx: WsApiContext) -> dict[str, Callable[..., Any]]:
    async def broadcast_json(user_id: str, data: dict[str, Any]) -> int:
        return await _broadcast_json_impl(ctx, user_id, data)

    async def deliver_reliable(delivery: dict[str, Any]) -> None:
        await _deliver_reliable_impl(ctx, delivery)

    async def send_error(
        user_id: str,
        error_code: str,
        message: str,
        request_id: str | None = None,
        request_ids: list[str] | None = None,
        operation: dict[str, Any] | None = None,
        websocket: WebSocket | None = None,
    ) -> None:
        await _send_error_impl(
            ctx,
            user_id,
            error_code,
            message,
            request_id=request_id,
            request_ids=request_ids,
            operation=operation,
            websocket=websocket,
        )

    async def send_pong(websocket: WebSocket, ping_timestamp: int | float | None) -> None:
        await _send_pong_impl(websocket, ping_timestamp)

    return {
        "broadcast_json": broadcast_json,
        "deliver_reliable": deliver_reliable,
        "send_error": send_error,
        "send_pong": send_pong,
    }
