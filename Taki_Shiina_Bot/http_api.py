import sys

# 项目目录和包入口共用同一模块，不能重复创建仓储与任务。
sys.modules.setdefault("http_api", sys.modules[__name__])
sys.modules.setdefault("Taki_Shiina_Bot.http_api", sys.modules[__name__])

from services.public_policy import public_messages, checked_completion
import asyncio
import os
import uuid
import logging
import json
from datetime import datetime, timezone, timedelta

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from openai import AsyncOpenAI
from pydantic import BaseModel, Field, StrictBool

from auth_utils import AuthContext, DeviceEntry, parse_device_tokens, resolve_auth_context
from app_constants import EMOTIONAL_TRIGGERS, LORE_TRIGGERS, USER_MEMO
from app_state import AppState
from services.history_store import HistoryStore
from services.application_service import ChatApplicationService
from services.chat_runtime import ChatFailed, get_chat_runtime
from services.controlled_response import ControlledJSONResponse
from services.contracts import ChatCommand
from services.input_budget import BODY_BYTES, InputTooLong, validate_text, edit_input, error_data
from services.http_errors import install_http_errors
from services.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.text_generation import TextGenerator
from services.vision_generation import describe_images
from services.privacy_logging import install_privacy_logging
from services.privacy import redact_locations, scrub_locations
from services.memory_service import MemoryService
from services.prompt_service import PromptService
from services.timeline_store import TimelineStore
from services.file_lock import FileLockTimeoutError
from services.weather_service import WeatherService
from secure_storage import DataCorruptionError, DataDecryptError
from text_utils import (
    compute_debounce_window,
    extract_timer_instruction,
    clean_short_term_history,
    inject_emojis,
    is_repetitive_reply,
    sanitize_taki_reply,
    strip_polluted_tail,
    with_history_timestamp,
)
from time_utils import build_time_block

_base_dir = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_base_dir, ".env"))
_data_dir = os.path.abspath(os.getenv("BOT_DATA_DIR") or _base_dir)
os.makedirs(_data_dir, exist_ok=True)

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_BASE_URL = (os.getenv("DEEPSEEK_BASE_URL") or "").strip() or "https://api.deepseek.com"
QWEATHER_API_KEY = os.getenv("QWEATHER_API_KEY")
MY_LAT = float(os.getenv("MY_LAT", "0"))
MY_LON = float(os.getenv("MY_LON", "0"))
BOT_HTTP_TOKEN = (os.getenv("BOT_HTTP_TOKEN", "") or "").strip()
BOT_WS_TOKEN = (os.getenv("BOT_WS_TOKEN", "") or "").strip()
APP_USER_ID = os.getenv("APP_USER_ID", "default-user").strip() or "default-user"
AUTH_USERNAME = (os.getenv("AUTH_USERNAME", "") or "").strip()
AUTH_USER_ID = (os.getenv("AUTH_USER_ID", "") or "").strip()
DEFAULT_USER_ID = AUTH_USER_ID or AUTH_USERNAME or APP_USER_ID
DEBUG_REPLY_TRACE = os.getenv("DEBUG_REPLY_TRACE", "0") == "1"
AUTH_JWT_SECRET = (os.getenv("AUTH_JWT_SECRET", "") or "").strip()
BOT_DEVICE_TOKENS = (os.getenv("BOT_DEVICE_TOKENS", "") or "").strip()
MAX_DEVICE_COUNT = 4
DEVICE_TOKEN_ERROR: str | None = None
DEVICE_TOKEN_MAP: dict[str, AuthContext] = {}
DEVICE_ALLOWLIST: dict[str, DeviceEntry] = {}
try:
    DEVICE_TOKEN_MAP, DEVICE_ALLOWLIST = parse_device_tokens(
        BOT_DEVICE_TOKENS, DEFAULT_USER_ID, max_devices=MAX_DEVICE_COUNT
    )
    if BOT_DEVICE_TOKENS and not DEVICE_ALLOWLIST:
        raise ValueError("BOT_DEVICE_TOKENS 为空")
except ValueError as exc:
    DEVICE_TOKEN_ERROR = str(exc)

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)
install_privacy_logging()

state = AppState(history_file=os.path.join(_data_dir, "chat_history.json"))
db = MemoryService(_data_dir)
weather_service = WeatherService(_data_dir, QWEATHER_API_KEY, MY_LAT, MY_LON)
history_store = HistoryStore(state.history_file)
state.user_chat_history.update(history_store.load())

client = AsyncOpenAI(
    api_key=DEEPSEEK_API_KEY,
    base_url=DEEPSEEK_BASE_URL,
    timeout=httpx.Timeout(120.0, connect=60.0),
)

prompt_service = PromptService(
    client=client,
    memory_service=db,
    notify_owner=lambda *_args, **_kwargs: None,
    scene_cache=state.scene_cache,
    user_memo=USER_MEMO,
    logger=logger,
)

app = FastAPI(title="TakiShiina Bot HTTP API")
install_http_errors(app)
TIMELINE_FILE = os.path.join(_data_dir, "chat_timeline.json")
MEMORY_TIMELINE_FILE = os.path.join(_data_dir, "memory_timeline.json")

timeline_store = TimelineStore(TIMELINE_FILE, logger)
memory_timeline_store = TimelineStore(MEMORY_TIMELINE_FILE, logger)
_reliable_runtime_provider = None


async def _no_live_delivery(_delivery):
    raise ConnectionError("no live transport; inbox remains durable")


_no_live_delivery.available = lambda owner: False
_no_live_delivery.worker_enabled = False


def get_reliable_runtime():
    if _reliable_runtime_provider is not None:
        return _reliable_runtime_provider()
    generator = TextGenerator(state, history_store, prompt_service, weather_service, client, parse_timer_instruction, vision_provider=describe_images)
    return get_chat_runtime(_data_dir, generator, generator.extract, _no_live_delivery)



def configure_unified_runtime(runtime) -> None:
    """Bind HTTP handlers to the canonical ws_api runtime in unified mode only."""
    global state, db, weather_service, history_store, client, prompt_service
    global timeline_store, memory_timeline_store
    global _reliable_runtime_provider
    state = runtime.state
    db = runtime.db
    weather_service = runtime.weather_service
    history_store = runtime.history_store
    client = runtime.client
    prompt_service = runtime.prompt_service
    timeline_store = runtime.timeline_store
    memory_timeline_store = runtime.memory_timeline_store
    _reliable_runtime_provider = runtime.get_reliable_runtime

def _missing_required_tokens() -> list[str]:
    if DEVICE_TOKEN_ERROR:
        return [f"BOT_DEVICE_TOKENS({DEVICE_TOKEN_ERROR})"]
    missing: list[str] = []
    if not AUTH_JWT_SECRET:
        missing.append("AUTH_JWT_SECRET")
    return missing


@app.on_event("startup")
async def validate_security_config():
    install_privacy_logging()
    missing = _missing_required_tokens()
    if missing:
        joined = ", ".join(missing)
        logger.critical(f"[SECURITY] 缺少必填鉴权配置: {joined}，服务拒绝启动")
        raise RuntimeError(f"Missing required token env(s): {joined}")
    reliable = get_reliable_runtime() if os.getenv("FOUNDATION_ENABLED", "1") == "1" else None
    if reliable:
        reliable.start()


@app.on_event("shutdown")
async def stop_reliable_runtime():
    reliable = get_reliable_runtime() if os.getenv("FOUNDATION_ENABLED", "1") == "1" else None
    if reliable:
        await reliable.stop()


def _trace_text(label: str, user_id: str, text: str):
    if not DEBUG_REPLY_TRACE:
        return
    logger.info("[TRACE] %s chars=%d", label, len(text or ""))


def _timeline_backend(store, path: str) -> TimelineStore:
    """Return the shared backend; tolerate legacy tests injecting SecureJsonStore."""
    if isinstance(store, TimelineStore) and store.path == path:
        return store
    return TimelineStore(path, logger)


def _load_timeline() -> list[dict]:
    """Strict consistent snapshot; corruption and key mismatch propagate."""
    return _timeline_backend(timeline_store, TIMELINE_FILE).snapshot()


async def _load_timeline_async() -> list[dict]:
    return await _timeline_backend(timeline_store, TIMELINE_FILE).snapshot_async()

async def append_timeline(items: list[dict]):
    """Cross-process atomic strict load → extend → trim → save."""
    try:
        await _timeline_backend(timeline_store, TIMELINE_FILE).append_async(items)
    except Exception:
        logger.exception("读取或保存时间线失败，未写回")
        raise

def _load_memory_timeline() -> list[dict]:
    """Strict consistent memory snapshot."""
    return _timeline_backend(memory_timeline_store, MEMORY_TIMELINE_FILE).snapshot()


async def _load_memory_timeline_async() -> list[dict]:
    return await _timeline_backend(memory_timeline_store, MEMORY_TIMELINE_FILE).snapshot_async()


async def append_memory_timeline(items: list[dict]):
    try:
        await _timeline_backend(memory_timeline_store, MEMORY_TIMELINE_FILE).append_async(items)
    except Exception:
        logger.exception("读取或保存记忆时间线失败，未写回")
        raise


async def extract_user_facts(user_id: str, message: str):
    """异步提取用户消息中的事实并存入 user_memories.json"""
    message = redact_locations(message)
    logger.info("开始提取用户事实 chars=%d", len(message))
    extraction_prompt = (
        "你是一个信息提取助手。从用户消息中提取关于用户自身的客观事实（如习惯、计划、状态、偏好等）。\n"
        "规则：\n"
        "1. 只提取关于「用户」的事实，忽略闲聊、问候、对他人的描述\n"
        "2. 每条事实以「用户」开头，简洁表述\n"
        "3. 若无可提取事实，返回空数组\n"
        "4. 严格返回JSON数组格式，如：[\"用户今天感冒了\", \"用户计划明天出门\"]\n\n"
        f"用户消息：{message}"
    )
    try:
        resp = await checked_completion(client,
            model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
            messages=public_messages([{"role": "user", "content": extraction_prompt}], 'http_api.py'),
            temperature=0.3,
        )
        raw = resp.choices[0].message.content or "[]"
        logger.info("事实提取返回 chars=%d", len(raw))
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        facts = json.loads(raw)
        logger.info("事实解析完成 count=%d", len(facts))
        if isinstance(facts, list):
            timestamp = int(datetime.now(timezone.utc).timestamp() * 1000)
            memory_items = []
            for fact in facts:
                if isinstance(fact, str) and fact.strip():
                    clean_fact = fact.strip()
                    db.update_profile(user_id, clean_fact)
                    logger.info("事实写入完成")
                    memory_items.append(
                        {
                            "factId": f"fact_{uuid.uuid4().hex}",
                            "userId": user_id,
                            "fact": clean_fact,
                            "timestamp": timestamp,
                        }
                    )
            if memory_items:
                await append_memory_timeline(memory_items)
    except json.JSONDecodeError as e:
        logger.warning("事实提取 JSON 解析失败")
    except Exception as e:
        logger.error(f"事实提取异常: {e}")


class ChatRequest(BaseModel):
    requestId: str | None = None
    clientMessageId: str | None = None
    conversationId: str | None = None
    userId: str | None = None
    message: str
    stream: bool | None = False
    meta: dict | None = None
    traceId: str | None = None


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


def response_body(code: int, message: str, data: dict | None, trace_id: str):
    return {"code": code, "message": message, "data": error_data(code, data), "traceId": trace_id}


def _require_http_auth(authorization: str | None, trace_id: str) -> AuthContext:
    auth = resolve_auth_context(
        token=authorization or "",
        jwt_secret=AUTH_JWT_SECRET,
        device_allowlist=DEVICE_ALLOWLIST,
        legacy_token_map=DEVICE_TOKEN_MAP,
        fallback_tokens=[BOT_HTTP_TOKEN, BOT_WS_TOKEN],
        default_user_id=DEFAULT_USER_ID,
    )
    if not auth:
        raise HTTPException(status_code=401, detail=response_body(40101, "鉴权失败", None, trace_id))
    return auth


def parse_timer_instruction(raw_reply: str):
    return extract_timer_instruction(raw_reply)


def calc_debounce_window(user_id: str):
    return compute_debounce_window(
        state.last_bot_response_time.get(user_id), datetime.now(timezone.utc),
        8.0, 20.0, 40.0,
    )


@app.middleware("http")
async def trace_middleware(request: Request, call_next):
    trace_id = request.headers.get("x-trace-id") or f"trace_{uuid.uuid4().hex}"
    request.state.trace_id = trace_id
    response = await call_next(request)
    response.headers["x-trace-id"] = trace_id
    return response


@app.get("/healthz")
async def healthz(request: Request):
    trace_id = request.state.trace_id
    return response_body(0, "ok", {"status": "up"}, trace_id)


@app.get("/api/v1/chat/history")
async def chat_history(
    request: Request,
    since: int = 0,
    limit: int = 200,
    authorization: str | None = Header(default=None),
    cursor: str | None = None,
):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)

    try:
        if cursor is not None and since != 0:
            return JSONResponse(status_code=400, content=response_body(40001, "cursor 不能与非零 since 同时使用", None, trace_id))
        items = await _load_timeline_async()
        reliable = get_reliable_runtime()
        if cursor is not None:
            from services.reliable_chat_store import HistoryCursorReset
            if reliable is None:
                return JSONResponse(status_code=503, content=response_body(50301, "历史分页暂不可用", {"reason": "history_sync_unavailable"}, trace_id))
            try:
                page, pending = await asyncio.to_thread(reliable.store.history_page, auth.user_id, items, cursor=cursor, limit=limit)
            except HistoryCursorReset:
                return JSONResponse(status_code=409, content=response_body(40910, "历史检查点已失效，请保留本地记录并重新同步", {"reason": "cursor_reset_required"}, trace_id))
            page["operations"] = await asyncio.to_thread(reliable.store.failed_operations, auth.user_id)
            if pending:
                return ControlledJSONResponse(response_body(0, "ok", page, trace_id), store=reliable.store, owner=auth.user_id, results=pending)
            return response_body(0, "ok", page, trace_id)
        pending = []
        operations = []
        if reliable:
            reliable_items, pending = await asyncio.to_thread(reliable.store.history_delivery, auth.user_id, limit=3000)
            operations = await asyncio.to_thread(reliable.store.failed_operations, auth.user_id)
            items += reliable_items
            items = list({str(item.get("messageId")): item for item in items}.values())
            items.sort(key=lambda item: int(item.get("timestamp", 0)))
        filtered = [
            x
            for x in items
            if int(x.get("timestamp", 0)) > since and str(x.get("userId", "")) == auth.user_id
        ]
        filtered = filtered[-max(1, min(limit, 500)) :]
        included = {item["messageId"] for item in filtered}
        pending = [result for result in pending if result["messageId"] in included]
        if pending:
            return ControlledJSONResponse(response_body(0, "ok", {"items": filtered, "operations": operations}, trace_id), store=reliable.store, owner=auth.user_id, results=pending)
        return response_body(0, "ok", {"items": filtered, "operations": operations}, trace_id)
    except (FileLockTimeoutError, StorageBusy, PermissionDenied):
        logger.exception("history timeline lock timeout")
        return JSONResponse(
            status_code=503,
            content=response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
        )
    except Exception:
        logger.exception("history failed")
        return JSONResponse(
            status_code=500,
            content=response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


@app.get("/api/v1/chat/requests/{request_id}")
async def chat_request_status(request_id: str, request: Request, authorization: str | None = Header(default=None)):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)
    headers = {"Cache-Control": "private, no-store"}
    try:
        runtime = get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("request journal unavailable")
        existing = await runtime.request(auth.user_id, request_id)
        if existing is None:
            return JSONResponse(status_code=404, content=response_body(40401, "请求不存在", None, trace_id), headers=headers)
        return JSONResponse(content=response_body(0, "ok", {"requestId": request_id, **existing["operation"]}, trace_id), headers=headers)
    except (StorageBusy, PermissionDenied, DataCorruptionError, DataDecryptError):
        return JSONResponse(status_code=503, content=response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id), headers=headers)


@app.get("/api/v1/chat/images/{request_id}/{index}")
async def chat_image(
    request: Request,
    request_id: str,
    index: int,
    authorization: str | None = Header(default=None),
):
    """Fetch one original image using the owner's authenticated request ID."""
    trace_id = request.state.trace_id
    private_headers = {"Cache-Control": "private, no-store", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"}
    try:
        auth = _require_http_auth(authorization, trace_id)
    except HTTPException as exc:
        exc.headers = private_headers
        raise
    try:
        reliable = get_reliable_runtime()
        if reliable is None:
            raise PermissionDenied("reliable image store unavailable")
        image = await asyncio.to_thread(reliable.store.read_image, auth.user_id, request_id, index)
        if image is None:
            return JSONResponse(status_code=404, content=response_body(40401, "图片不存在", None, trace_id), headers=private_headers)
        mime, raw = image
        return Response(content=raw, media_type=mime, headers=private_headers)
    except (StorageBusy, PermissionDenied, DataCorruptionError, DataDecryptError):
        logger.exception("image source unavailable")
        return JSONResponse(status_code=503, content=response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id), headers=private_headers)
    except Exception:
        logger.exception("image retrieval failed")
        return JSONResponse(status_code=500, content=response_body(5000, "系统异常，请稍后重试", None, trace_id), headers=private_headers)


@app.get("/api/v1/memory/facts")
async def memory_facts(
    request: Request,
    since: int = 0,
    limit: int = 200,
    userId: str | None = None,
    authorization: str | None = Header(default=None),
    cursor: int | None = None,
):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)

    try:
        items = [] if cursor is not None else await _load_memory_timeline_async()
        reliable = get_reliable_runtime()
        page = None
        if reliable:
            page = await asyncio.to_thread(reliable.store.fact_page, auth.user_id, cursor=cursor or 0, since=since, limit=max(1,min(limit,500)))
            items += page["items"]
        target_user = auth.user_id
        filtered = [
            x for x in items
            if int(x.get("timestamp", 0)) >= since and str(x.get("userId", "")) == target_user
        ]
        filtered = filtered[-max(1, min(limit, 500)) :]
        data = {"items": filtered}
        if page is not None:
            data.update(nextCursor=page["nextCursor"], hasMore=page["hasMore"])
        return response_body(0, "ok", data, trace_id)
    except (FileLockTimeoutError, StorageBusy, PermissionDenied):
        logger.exception("memory timeline lock timeout")
        return JSONResponse(
            status_code=503,
            content=response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
        )
    except Exception:
        logger.exception("memory facts failed")
        return JSONResponse(
            status_code=500,
            content=response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


@app.patch("/api/v1/memory/facts/{fact_id}/permission")
async def memory_permission(fact_id: str, payload: MemoryPermissionRequest, request: Request,
                            authorization: str | None = Header(default=None)):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)
    try:
        runtime = get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable memory store unavailable")
        revision = await asyncio.to_thread(runtime.store.set_permission, auth.user_id, fact_id,
                                          enabled=payload.enabled, expected_revision=payload.expectedRevision,
                                          operation_id=payload.operationId)
        return response_body(0, "ok", {"factId": fact_id, "revision": revision,
                                      "modelPermission": "allowed" if payload.enabled else "blocked"}, trace_id)
    except VersionConflict:
        return JSONResponse(status_code=409, content=response_body(40901, "记忆版本已更新，请刷新后重试", None, trace_id))
    except PermissionDenied:
        return JSONResponse(status_code=403, content=response_body(40301, "当前无法操作这条记忆", None, trace_id))
    except Exception:
        logger.exception("memory permission update failed")
        return JSONResponse(status_code=503, content=response_body(50301, "记忆未更新，请稍后重试", None, trace_id))


@app.get("/api/v1/memory/facts/{fact_id}")
async def memory_fact_detail(fact_id: str, request: Request, authorization: str | None = Header(default=None)):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)
    try:
        runtime = get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable memory store unavailable")
        detail = await asyncio.to_thread(runtime.store.fact_detail, auth.user_id, fact_id)
        return JSONResponse(content=response_body(0, "ok", detail, trace_id), headers={"Cache-Control": "no-store"})
    except PermissionDenied:
        return JSONResponse(status_code=403, content=response_body(40301, "当前无法读取这条记忆", None, trace_id))
    except Exception:
        logger.exception("memory detail unavailable")
        return JSONResponse(status_code=503, content=response_body(50301, "记忆暂时无法读取，请稍后重试", None, trace_id))


@app.patch("/api/v1/memory/facts/{fact_id}/correction")
async def memory_correction(fact_id: str, payload: MemoryCorrectionRequest, request: Request,
                            authorization: str | None = Header(default=None)):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)
    try:
        runtime = get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable memory store unavailable")
        revision = await asyncio.to_thread(runtime.store.correct_fact, auth.user_id, fact_id,
                                           content=payload.content, expected_revision=payload.expectedRevision,
                                           operation_id=payload.operationId)
        return JSONResponse(content=response_body(0, "ok", {"factId": fact_id, "revision": revision}, trace_id),
                            headers={"Cache-Control": "no-store"})
    except VersionConflict:
        return JSONResponse(status_code=409, content=response_body(40901, "记忆版本已更新，请刷新后重试", None, trace_id))
    except PermissionDenied:
        return JSONResponse(status_code=403, content=response_body(40301, "当前无法纠正这条记忆", None, trace_id))
    except ValueError:
        return JSONResponse(status_code=400, content=response_body(40001, "请输入与原记忆不同的明确内容", None, trace_id))
    except Exception:
        logger.exception("memory correction failed")
        return JSONResponse(status_code=503, content=response_body(50301, "记忆未更新，请稍后重试", None, trace_id))


@app.get("/api/v1/settings/proactive")
async def get_proactive_settings(request: Request, authorization: str | None = Header(default=None)):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)
    try:
        runtime = get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable proactive store unavailable")
        status = await asyncio.to_thread(runtime.store.proactive_status, auth.user_id)
        return JSONResponse(content=response_body(0, "ok", status, trace_id), headers={"Cache-Control": "no-store"})
    except (StorageBusy, PermissionDenied):
        return JSONResponse(status_code=503, content=response_body(50301, "主动消息设置暂不可用", None, trace_id))


@app.put("/api/v1/settings/proactive")
async def put_proactive_settings(payload: ProactiveSettingsRequest, request: Request,
                                 authorization: str | None = Header(default=None)):
    trace_id = request.state.trace_id
    auth = _require_http_auth(authorization, trace_id)
    try:
        runtime = get_reliable_runtime()
        if runtime is None:
            raise PermissionDenied("reliable proactive store unavailable")
        status = await asyncio.to_thread(runtime.store.set_proactive_enabled, auth.user_id, payload.enabled)
        return JSONResponse(content=response_body(0, "ok", status, trace_id), headers={"Cache-Control": "no-store"})
    except (StorageBusy, PermissionDenied):
        return JSONResponse(status_code=503, content=response_body(50301, "主动消息设置未更新，请稍后重试", None, trace_id))


@app.get("/api/v1/settings/city")
async def get_city(
    request: Request,
    authorization: str | None = Header(default=None),
):
    trace_id = request.state.trace_id
    _require_http_auth(authorization, trace_id)

    try:
        city = weather_service.get_current_city()
        return response_body(0, "ok", {"city": city}, trace_id)
    except Exception:
        logger.exception("get city failed")
        return JSONResponse(
            status_code=500,
            content=response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


@app.put("/api/v1/settings/city")
async def set_city(
    payload: CityRequest,
    request: Request,
    authorization: str | None = Header(default=None),
):
    trace_id = request.state.trace_id
    _require_http_auth(authorization, trace_id)

    city = (payload.city or "").strip()
    if not city:
        return JSONResponse(
            status_code=400,
            content=response_body(40002, "city 不能为空", None, trace_id),
        )

    try:
        weather_service.set_city(city)
        return response_body(0, "ok", {"city": city}, trace_id)
    except ValueError as error:
        return JSONResponse(
            status_code=400,
            content=response_body(40002, str(error), None, trace_id),
        )
    except Exception:
        logger.exception("set city failed")
        return JSONResponse(
            status_code=500,
            content=response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


@app.post("/api/v1/chat")
async def chat(
    payload: ChatRequest,
    request: Request,
    authorization: str | None = Header(default=None),
):
    trace_id = payload.traceId or request.state.trace_id

    auth = _require_http_auth(authorization, trace_id)

    if not payload.message or not payload.message.strip():
        return JSONResponse(
            status_code=400,
            content=response_body(40001, "message 不能为空", None, trace_id),
        )

    user_id = auth.user_id
    message_text = redact_locations(payload.message.strip())
    try:
        reliable = get_reliable_runtime()
        if reliable:
            request_id = payload.requestId or f"http_{uuid.uuid4().hex}"
            if not await reliable.request(user_id, request_id):
                validate_text(payload.message)
                if getattr(request.state, "body_size", 0) > BODY_BYTES:
                    raise InputTooLong("请求体最多 64 KiB，请编辑后发送")
            command = ChatCommand(user_id, request_id, payload.clientMessageId or request_id, auth.device_id, message_text, channel="http")
            result, = await reliable.submit([command])
            state.last_activity[user_id] = datetime.now(timezone.utc)
            state.last_bot_response_time[user_id] = datetime.now(timezone.utc)
            data = {**result, "conversationId": payload.conversationId or f"conv_{user_id}", "debounceWindowSec": calc_debounce_window(user_id)}
            return ControlledJSONResponse(response_body(0, "ok", data, trace_id), store=reliable.store, owner=user_id, results=[result])
        validate_text(payload.message)
        if getattr(request.state, "body_size", 0) > BODY_BYTES:
            raise InputTooLong("请求体最多 64 KiB，请编辑后发送")
    except InputTooLong as error:
        return JSONResponse(status_code=400, content=response_body(40001, str(error), edit_input(payload.requestId), trace_id))
    except VersionConflict:
        return JSONResponse(status_code=409, content=response_body(40901, "请求标识与已保存内容冲突", None, trace_id))
    except (StorageBusy, PermissionDenied):
        return JSONResponse(status_code=503, content=response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id))
    except (ChatFailed, TimeoutError):
        existing = await reliable.request(user_id, request_id)
        operation = {"requestId": request_id, **existing["operation"]} if existing else None
        message = "本批次处理失败，请重新发送" if operation and operation["status"] == "failed" else "仍在处理，请查询原请求状态"
        return JSONResponse(status_code=503, content=response_body(50302, message, operation, trace_id))
    except Exception:
        logger.exception("reliable chat failed")
        return JSONResponse(status_code=500, content=response_body(5000, "系统异常，请稍后重试", None, trace_id))
    async with state.sessions.session(user_id):
        return await _chat_turn(payload, trace_id, user_id, message_text)


async def _chat_turn(payload, trace_id, user_id, message_text):
    service = ChatApplicationService(state, history_store, prompt_service, weather_service)

    try:
        history = state.user_chat_history.setdefault(user_id, [])
        utc_now = datetime.now(timezone.utc)
        beijing_now = utc_now + timedelta(hours=8)
        system_prompt, system_content = await service.system_context(user_id, at=beijing_now)
        _trace_text("SYS_PROMPT", user_id, system_prompt)

        emotional_prompt = ""
        for keyword, instruction in EMOTIONAL_TRIGGERS.items():
            if keyword in message_text:
                emotional_prompt = f"\n\n💝 {instruction}"
                break

        trigger_prompt = ""
        for keyword, (reaction, _intensity) in LORE_TRIGGERS.items():
            if keyword.lower() in message_text.lower():
                trigger_prompt = f"\n\n🛑【突发状态】：{reaction}"
                break

        anchor_prompt = (
            "【强制提醒】：保持“酷但笨拙”人设；禁止动作叙事；回复长短跟随内容。"
            "\n【去重要求】：避免复用最近10次回复的开头词、句式骨架和结尾口头禅。"
            "\n【禁止时间戳】：历史消息中的【时间】标记仅供你理解时间线，绝对禁止在回复中输出时间戳或时刻标记（如 [8-22 17:22]、【14:32】）。"
            f"{emotional_prompt}{trigger_prompt}"
        )

        short_history, polluted_tails = service.history_context(history, limit=20, after_separator=False)
        if DEBUG_REPLY_TRACE:
            recent_assistant_count = sum(1 for m in short_history if m.get("role") == "assistant")
            logger.info(
                f"[TRACE][{user_id}] SHORT_HISTORY size={len(short_history)} assistant={recent_assistant_count} tails={len(polluted_tails)}"
            )

        messages = service.messages(system_content, short_history, anchor_prompt, {"role": "user", "content": message_text})

        response = await checked_completion(client,
            model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
            messages=public_messages(messages, 'http_api.py'),
            temperature=0.75,
        )
        raw_reply = response.choices[0].message.content or ""
        _trace_text("A_RAW", user_id, raw_reply)
        cleaned_reply, timer_at, timer_text = parse_timer_instruction(raw_reply)
        _trace_text("B_PARSED", user_id, cleaned_reply)
        cleaned_reply = strip_polluted_tail(cleaned_reply, polluted_tails)
        _trace_text("C_STRIPPED", user_id, cleaned_reply)
        recent_assistant_replies = [m.get("content", "") for m in short_history if m.get("role") == "assistant"]
        if is_repetitive_reply(cleaned_reply, recent_assistant_replies, threshold=0.88):
            logger.info(f"[去重] HTTP命中重复回复，触发重采样: user={user_id}")
            dedupe_messages = list(messages)
            dedupe_messages.append(
                {
                    "role": "system",
                    "content": "【去重重采样】：禁止复用最近10条回复的开头、句式和收尾，保持人设但换一种自然表达。",
                }
            )
            retry_response = await checked_completion(client,
                model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
                messages=public_messages(dedupe_messages, 'http_api.py'),
                temperature=1.0,
            )
            retry_raw = retry_response.choices[0].message.content or cleaned_reply
            _trace_text("A_RETRY_RAW", user_id, retry_raw)
            cleaned_retry, timer_at_retry, timer_text_retry = parse_timer_instruction(retry_raw)
            cleaned_reply = strip_polluted_tail(cleaned_retry or cleaned_reply, polluted_tails)
            _trace_text("C_RETRY_STRIPPED", user_id, cleaned_reply)
            if timer_at_retry and timer_text_retry:
                timer_at, timer_text = timer_at_retry, timer_text_retry

        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        final_reply = inject_emojis(sanitize_taki_reply(cleaned_reply))
        _trace_text("D_FINAL", user_id, final_reply)

        # 写入时间线，客户端才能通过 GET /chat/history 把本地状态修复为 sent。
        # 用户项的 messageId 必须是客户端的 requestId（与 ws_api 一致）。
        user_message_id = payload.requestId or f"http_{uuid.uuid4().hex}"
        # ⚠️ Bot 回复的 messageId 必须**回给客户端**（见下方 data["messageId"]）：
        #    客户端本地插入 bot 气泡时用的是这个 id，两边主键口径必须一致，
        #    否则下一次 GET /chat/history 会因为 `delivered_bot_messages` 里没有这个 id
        #    而把同一条回复再插一遍 —— 界面出现重复气泡，且是永久性的。
        bot_message_id = str(uuid.uuid4())
        await append_timeline(
            [
                {
                    "messageId": user_message_id,
                    "userId": user_id,
                    "role": "user",
                    "content": message_text,
                    "timestamp": now_ms - 1,
                },
                {
                    "messageId": bot_message_id,
                    "userId": user_id,
                    "role": "bot",
                    "content": final_reply,
                    "timestamp": now_ms,
                },
            ]
        )

        # Timeline is the durable delivery record. Do not update conversational
        # context or extract facts from a request whose timeline write failed.
        service.commit_history(user_id, [
            {"role": "user", "content": message_text, "ts": now_ms - 1},
            {"role": "assistant", "content": cleaned_reply, "ts": now_ms},
        ])
        state.last_activity[user_id] = datetime.now(timezone.utc)
        state.last_bot_response_time[user_id] = datetime.now(timezone.utc)
        asyncio.create_task(extract_user_facts(user_id, message_text))

        usage = response.usage
        usage_data = {
            "promptTokens": getattr(usage, "prompt_tokens", 0),
            "completionTokens": getattr(usage, "completion_tokens", 0),
            "totalTokens": getattr(usage, "total_tokens", 0),
        }
        data = {
            "conversationId": payload.conversationId or f"conv_{user_id}",
            "reply": final_reply,
            # 与时间线行同源的 bot messageId（客户端据此落库，避免同步时重复插入）
            "messageId": bot_message_id,
            "model": os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
            "usage": usage_data,
            "debounceWindowSec": calc_debounce_window(user_id),
        }
        if timer_at and timer_text:
            beijing_now = datetime.now(timezone.utc) + timedelta(hours=8)
            data["timerInstruction"] = {"target": timer_at, "text": timer_text, "at": beijing_now.isoformat()}

        return JSONResponse(status_code=200, content=response_body(0, "ok", data, trace_id))
    except HTTPException:
        raise
    except FileLockTimeoutError:
        logger.exception("chat timeline lock timeout")
        return JSONResponse(
            status_code=503,
            content=response_body(50301, "服务暂时不可用，请稍后重试", None, trace_id),
        )
    except Exception:
        logger.exception("chat failed")
        return JSONResponse(
            status_code=500,
            content=response_body(5000, "系统异常，请稍后重试", None, trace_id),
        )


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("BOT_HTTP_HOST", "127.0.0.1")
    port = int(os.getenv("BOT_HTTP_PORT", "8000"))
    uvicorn.run(app, host=host, port=port, reload=False)
