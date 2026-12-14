"""Role-aware dependency injection container for Taki_Shiina_Bot (FR-R1-01, INV-07).

Supports the three runtime topologies without import-time I/O or duplicate
instantiation:
- ``role="ws"``: production ``taki-ws`` process (DurableWorker with live WS
  delivery + interaction reconciler + GamificationService + PointsJobs);
- ``role="http"``: production ``taki-http`` process (shared SQLite store +
  enqueue/query ChatRuntime with ``deliver.worker_enabled = False``, zero
  PointsJobs, zero live WS state);
- ``role="unified"``: single-process local dev / compatibility assembly sharing
  one container across HTTP and WS routes.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import os
import sys
import types
from typing import Any, Literal, Protocol

_PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_DIR = os.path.dirname(_PACKAGE_DIR)
for _p in (_PACKAGE_DIR, _REPO_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx  # noqa: E402
from openai import AsyncOpenAI  # noqa: E402

from api.v1.deps import (  # noqa: E402
    AuthRuntime,
    configure_auth_provider,
    register_gamification_provider,
    register_reliable_runtime_provider,
)
from core.app_constants import USER_MEMO  # noqa: E402
from core.app_state import AppState  # noqa: E402
from core.auth_utils import AuthContext, resolve_auth_context  # noqa: E402
from core.config import BackendSettings, load_settings  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from services.gamification.interaction_handler import InteractionHandler  # noqa: E402
from services.gamification.points_jobs import PointsJobs  # noqa: E402
from services.chat.controlled_response import ControlledJSONResponse  # noqa: E402
from services.chat.debounce_merge import WebSocketSessions  # noqa: E402
from services.gamification.gamification_service import GamificationService  # noqa: E402
from services.chat_store.history_store import HistoryStore  # noqa: E402
from services.memory.memory_service import MemoryService  # noqa: E402
from services.security.privacy_logging import install_privacy_logging  # noqa: E402
from services.chat.prompt_service import PromptService  # noqa: E402
from services.chat.text_generation import TextGenerator  # noqa: E402
from services.chat_store.timeline_store import TimelineStore  # noqa: E402
from services.chat.vision_generation import describe_images  # noqa: E402
from services.chat.vision_limits import MAX_INLINE_IMAGE_BYTES  # noqa: E402
from services.persona.weather_service import WeatherService  # noqa: E402
from core.text_utils import compute_debounce_window, extract_timer_instruction  # noqa: E402

RoleType = Literal["ws", "http", "unified"]


class HttpApiContext(Protocol):
    """Dynamic facade contract consumed by extracted HTTP v1 routers."""

    logger: logging.Logger
    state: AppState
    weather_service: WeatherService
    ControlledJSONResponse: type[ControlledJSONResponse]

    def response_body(self, code: int, message: str, data: dict[str, Any] | None, trace_id: str) -> dict[str, Any]: ...
    def _require_http_auth(self, authorization: str | None, trace_id: str) -> AuthContext: ...
    def get_reliable_runtime(self) -> Any: ...
    def calc_debounce_window(self, user_id: str) -> float: ...
    async def _load_timeline_async(self) -> list[dict[str, Any]]: ...
    async def _load_memory_timeline_async(self) -> list[dict[str, Any]]: ...


class WsApiContext(Protocol):
    """Dynamic facade contract consumed by extracted WebSocket routers."""

    logger: logging.Logger
    state: AppState
    gamification: GamificationService
    prompt_service: PromptService
    ws_sessions: WebSocketSessions
    ACTIVE_CONNECTIONS: dict[str, set[Any]]
    message_buffer: dict[str, list[dict[str, Any]]]
    last_message_at: dict[str, datetime]
    message_events: dict[str, Any]
    VISION_WS_MAX_SIZE: int
    VISION_MAX_IMAGE_COUNT: int
    VISION_MAX_IMAGE_MB: int
    MAX_INLINE_IMAGE_BYTES: int
    VISION_ALLOWED_MIME: set[str]
    GEMINI_API_KEY: str
    AUTH_JWT_SECRET: str
    DEVICE_ALLOWLIST: dict[str, Any]
    DEVICE_TOKEN_MAP: dict[str, AuthContext]
    BOT_WS_TOKEN: str
    BOT_HTTP_TOKEN: str
    DEFAULT_USER_ID: str
    ALERT_SENDER: Callable[[str], Any] | None

    def get_reliable_runtime(self) -> Any: ...
    def calc_debounce_window(self, user_id: str) -> float: ...
    def _resolve_ws_context(self, token: str) -> AuthContext | None: ...
    def schedule_debounce(self, user_id: str) -> None: ...
    async def broadcast_json(self, user_id: str, data: dict[str, Any]) -> int: ...
    async def send_error(
        self, user_id: str, error_code: str, message: str, request_id: str | None = None,
        request_ids: list[str] | None = None, operation: dict[str, Any] | None = None, websocket: Any = None,
    ) -> None: ...
    async def send_pong(self, websocket: Any, ping_timestamp: int | float | None) -> None: ...
    async def record_chat_activity(self, user_id: str) -> None: ...
    async def process_buffered_messages(self, user_id: str) -> None: ...
    async def _wait_for_ws_turn(self, reliable: Any, user_id: str, turn_id: str, request_ids: list[str]) -> None: ...
    async def refresh_all_scenes(self) -> int: ...


def register_entrypoint_module(short_name: str, module: types.ModuleType) -> None:
    """Bind short, entrypoints-scoped, and package-qualified names to one singleton module."""
    for alias in (
        short_name,
        f"entrypoints.{short_name}",
        f"Taki_Shiina_Bot.{short_name}",
        f"Taki_Shiina_Bot.entrypoints.{short_name}",
    ):
        sys.modules[alias] = module
    for pkg_name in ("entrypoints", "Taki_Shiina_Bot", "Taki_Shiina_Bot.entrypoints"):
        pkg = sys.modules.get(pkg_name)
        if pkg is not None:
            setattr(pkg, short_name, module)


def _load_alert_sender(logger: logging.Logger) -> Callable[[str], Any] | None:
    try:
        from core.alert_sender import send_alert

        return send_alert
    except (ImportError, RuntimeError, ValueError, OSError) as exc:  # pragma: no cover
        logger.warning("[积分] 飞书告警不可用，已降级为仅日志: %s", exc)
        return None


class BackendContainer:
    """Lazily materialized service container scoped to a process role."""

    describe_images = staticmethod(describe_images)
    MAX_INLINE_IMAGE_BYTES: int = MAX_INLINE_IMAGE_BYTES

    def __init__(self, role: RoleType, settings: BackendSettings | None = None) -> None:
        if role not in ("ws", "http", "unified"):
            raise ValueError(f"Unsupported container role: {role!r}")
        self.role: RoleType = role
        self._explicit_settings: BackendSettings | None = settings
        self.ws_facade: Any = None

        self._core_ready: bool = False
        self._ws_ready: bool = False
        self._ws_sessions: WebSocketSessions | None = None

        self._state: AppState | None = None
        self._db: MemoryService | None = None
        self._weather_service: WeatherService | None = None
        self._history_store: HistoryStore | None = None
        self._timeline_file: str | None = None
        self._memory_timeline_file: str | None = None
        self._timeline_store: TimelineStore | None = None
        self._memory_timeline_store: TimelineStore | None = None
        self._client: AsyncOpenAI | None = None
        self._prompt_service: PromptService | None = None

        self._gamification: GamificationService | None = None
        self._points_jobs: PointsJobs | None = None
        self._alert_sender: Callable[[str], Any] | None = None

    def current_settings(self) -> BackendSettings:
        if self._explicit_settings is not None:
            return self._explicit_settings
        return load_settings()

    def _logger(self) -> logging.Logger:
        name = "http_api" if self.role == "http" else "ws_api"
        return logging.getLogger(name)

    def _ensure_core(self) -> None:
        if self._core_ready:
            return
        cfg = self.current_settings()
        os.makedirs(cfg.data_dir, exist_ok=True)
        install_privacy_logging()
        logger = self._logger()

        state = AppState(history_file=os.path.join(cfg.data_dir, "chat_history.json"))
        db = MemoryService(cfg.data_dir)
        weather = WeatherService(cfg.data_dir, cfg.qweather_api_key, cfg.my_lat, cfg.my_lon)
        history_store = HistoryStore(state.history_file)
        state.user_chat_history.update(history_store.load())

        timeline_file = os.path.join(cfg.data_dir, "chat_timeline.json")
        memory_timeline_file = os.path.join(cfg.data_dir, "memory_timeline.json")
        timeline_store = TimelineStore(timeline_file, logger)
        memory_timeline_store = TimelineStore(memory_timeline_file, logger)

        client = AsyncOpenAI(
            api_key=cfg.deepseek_api_key,
            base_url=cfg.deepseek_base_url,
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

        self._state = state
        self._db = db
        self._weather_service = weather
        self._history_store = history_store
        self._timeline_file = timeline_file
        self._memory_timeline_file = memory_timeline_file
        self._timeline_store = timeline_store
        self._memory_timeline_store = memory_timeline_store
        self._client = client
        self._prompt_service = prompt_service
        self._core_ready = True

    def _ensure_ws(self) -> None:
        if self.role == "http":
            raise RuntimeError("WS and gamification components are disabled in role='http'")
        if self._ws_ready:
            return
        self._ensure_core()
        cfg = self.current_settings()
        ws_logger = logging.getLogger("ws_api")
        gamification = GamificationService(
            base_dir=cfg.data_dir,
            logger=ws_logger,
            default_user_id=cfg.default_user_id,
        )
        alert_sender = _load_alert_sender(ws_logger)

        async def _append_timeline(items: list[dict[str, Any]]) -> None:
            if self.ws_facade is not None:
                await self.ws_facade.append_timeline(items)
            elif self._timeline_store is not None:
                await self._timeline_store.append_async(items)

        async def _broadcast(user_id: str, event: dict[str, Any]) -> Any:
            if self.ws_facade is not None:
                return await self.ws_facade.broadcast_json(user_id, event)
            return 0

        async def _wait_pending(user_id: str) -> list[dict[str, Any]]:
            if self.ws_facade is not None:
                return await self.ws_facade.wait_and_collect_pending_texts(user_id)
            return []

        def _pending_texts(uid: str) -> list[str]:
            buf = self.ws_facade.message_buffer if self.ws_facade is not None else self.ws_sessions.buffer
            return [msg.get("content", "") for msg in buf.get(uid, []) if msg.get("content")]

        def _runtime_provider() -> Any:
            if self.ws_facade is not None:
                return self.ws_facade.get_reliable_runtime()
            return None

        gamification.interaction = InteractionHandler(
            config_service=gamification.config,
            points_service=gamification.points,
            makeup_card_service=gamification.makeup,
            level_service=gamification.level,
            client=self._client,
            prompt_service=self._prompt_service,
            weather_service=self._weather_service,
            state=self._state,
            history_store=self._history_store,
            append_timeline=_append_timeline,
            broadcast_json=_broadcast,
            pending_flush_waiter=_wait_pending,
            pending_text_provider=_pending_texts,
            logger=ws_logger,
            alert_sender=alert_sender,
            runtime_provider=_runtime_provider,
        )
        points_jobs = PointsJobs(
            gamification=gamification,
            logger=ws_logger,
            broadcast_json=_broadcast,
            alert_sender=alert_sender,
        )
        self._gamification = gamification
        self._points_jobs = points_jobs
        self._alert_sender = alert_sender
        self._ws_ready = True

    @property
    def ws_sessions(self) -> WebSocketSessions:
        if self.role == "http":
            raise RuntimeError("ws_sessions is disabled in role='http'")
        if self._ws_sessions is None:
            self._ws_sessions = WebSocketSessions(logging.getLogger("ws_api"))
        return self._ws_sessions

    def _require_core_attr(self, attr: str) -> Any:
        self._ensure_core()
        val = getattr(self, attr)
        assert val is not None
        return val

    def _require_ws_attr(self, attr: str) -> Any:
        self._ensure_ws()
        val = getattr(self, attr)
        assert val is not None
        return val

    @property
    def state(self) -> AppState:
        return self._require_core_attr("_state")

    @property
    def db(self) -> MemoryService:
        return self._require_core_attr("_db")

    @property
    def weather_service(self) -> WeatherService:
        return self._require_core_attr("_weather_service")

    @property
    def history_store(self) -> HistoryStore:
        return self._require_core_attr("_history_store")

    @property
    def timeline_file(self) -> str:
        return self._timeline_file or os.path.join(self.current_settings().data_dir, "chat_timeline.json")

    @property
    def memory_timeline_file(self) -> str:
        return self._memory_timeline_file or os.path.join(self.current_settings().data_dir, "memory_timeline.json")

    @property
    def timeline_store(self) -> TimelineStore:
        return self._require_core_attr("_timeline_store")

    @property
    def memory_timeline_store(self) -> TimelineStore:
        return self._require_core_attr("_memory_timeline_store")

    @property
    def client(self) -> AsyncOpenAI:
        return self._require_core_attr("_client")

    @property
    def prompt_service(self) -> PromptService:
        return self._require_core_attr("_prompt_service")

    @property
    def gamification(self) -> GamificationService:
        return self._require_ws_attr("_gamification")

    @property
    def points_jobs(self) -> PointsJobs:
        return self._require_ws_attr("_points_jobs")

    @property
    def alert_sender(self) -> Callable[[str], Any] | None:
        self._ensure_ws()
        return self._alert_sender


_containers: dict[str, BackendContainer] = {}


def build_container(
    role: RoleType,
    settings: BackendSettings | None = None,
) -> BackendContainer:
    """Explicit factory constructing a ``BackendContainer`` for the given role."""
    return BackendContainer(role=role, settings=settings)


def get_role_container(role: RoleType) -> BackendContainer:
    """Return the singleton container for ``role`` (or unified container if bound)."""
    if "unified" in _containers:
        return _containers["unified"]
    if role not in _containers:
        _containers[role] = build_container(role)
    return _containers[role]


def register_ws_providers(ws_mod: Any) -> None:
    """Bind zero-I/O lazy auth and gamification providers to ``api.v1.deps``."""
    configure_auth_provider(
        lambda: AuthRuntime(
            jwt_secret=ws_mod.AUTH_JWT_SECRET,
            device_allowlist=ws_mod.DEVICE_ALLOWLIST,
            legacy_token_map=ws_mod.DEVICE_TOKEN_MAP,
            fallback_tokens=[ws_mod.BOT_WS_TOKEN, ws_mod.BOT_HTTP_TOKEN],
            default_user_id=ws_mod.DEFAULT_USER_ID,
        )
    )
    register_gamification_provider(lambda: get_role_container("ws").gamification)
    register_reliable_runtime_provider(lambda: ws_mod.get_reliable_runtime())


def bind_unified_container(ws_mod: Any, http_mod: Any) -> BackendContainer:
    """Bind ``ws_api`` and ``http_api`` to a single shared ``unified`` container."""
    if "unified" in _containers:
        container = _containers["unified"]
    elif "ws" in _containers:
        container = _containers["ws"]
        container.role = "unified"
    elif "http" in _containers:
        container = _containers["http"]
        container.role = "unified"
    else:
        container = build_container("unified")

    container.ws_facade = ws_mod
    _containers.clear()
    _containers["unified"] = container
    _containers["ws"] = container
    _containers["http"] = container
    http_mod._reliable_runtime_provider = lambda: ws_mod.get_reliable_runtime()
    register_ws_providers(ws_mod)
    return container


def active_container_ids() -> set[int]:
    """Return unique ``id()`` set of active role containers for test inspection."""
    return {id(c) for c in _containers.values()}


def compute_facade_debounce(state: Any, user_id: str) -> float:
    return compute_debounce_window(
        state.last_bot_response_time.get(user_id),
        datetime.now(timezone.utc),
        8.0,
        20.0,
        40.0,
    )


def resolve_facade_auth(
    token: str,
    *,
    jwt_secret: str,
    device_allowlist: Any,
    legacy_token_map: Any,
    fallback_tokens: list[str],
    default_user_id: str,
) -> AuthContext | None:
    return resolve_auth_context(
        token=token,
        jwt_secret=jwt_secret,
        device_allowlist=device_allowlist,
        legacy_token_map=legacy_token_map,
        fallback_tokens=fallback_tokens,
        default_user_id=default_user_id,
    )


def timeline_backend(store: Any, path: str, logger: logging.Logger) -> TimelineStore:
    """Return shared TimelineStore or wrap legacy test-injected SecureJsonStore path."""
    if isinstance(store, TimelineStore) and store.path == path:
        return store
    return TimelineStore(path, logger)


def build_http_generator(ctx: Any) -> TextGenerator:
    return TextGenerator(
        ctx.state,
        ctx.history_store,
        ctx.prompt_service,
        ctx.weather_service,
        ctx.client,
        ctx.parse_timer_instruction,
        vision_provider=describe_images,
    )


def build_ws_generator(ctx: Any) -> TextGenerator:
    return TextGenerator(
        ctx.state,
        ctx.history_store,
        ctx.prompt_service,
        ctx.weather_service,
        ctx.client,
        ctx.parse_timer_instruction,
        interaction_retry_provider=lambda: ctx.gamification.config.get_points_rules().get("deepseek_retry", {}),
        vision_provider=ctx.describe_images,
    )

