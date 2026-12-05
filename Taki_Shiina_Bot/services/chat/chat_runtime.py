"""Application orchestration shared by HTTP and WS, with durable recovery workers."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import inspect
import json
import logging
import os
import sqlite3
import time
from typing import Any

from openai import APIConnectionError, APIStatusError, APITimeoutError

from core.secure_storage import DataReadError, load_encryption_config
from services.chat_store.async_storage import retry_store_call, store_call, gamification_call
from services.contracts import ChatCommand
from services.persona.daily_generation import DailyGenerator
from services.persona.daily_store import daily_enabled
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.durable_worker import CommittedJob, DeferredJob, DurableWorker, log_job_failure
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.chat.input_budget import ModelBudgetExceeded, ModelInputBudgetExceeded, ModelOutputBudgetExceeded
from services.memory.memory_extraction import ExtractionFault, should_extract_user_facts
from services.memory.memory_policy import is_temporal_recall_query, memory_control
from services.security.owner_fence import async_owner_fence, start_guarded_call
from services.persona.proactive_generation import ProactiveGenerator
from services.persona.proactive_store import proactive_enabled
from services.chat.public_policy import PUBLIC_POLICY_VERSION, PROMPT_VERSIONS
from services.reliable_chat_store import ReliableChatStore
from services.chat.reply_check import CheckerFault, CheckerUnavailable, DraftBudgetExceeded, ReplyRejected, reply_digest
from services.chat.vision_limits import VisionTimeout, VisionUnavailable

# 短时 SQL 锁忙的重试预算。收帧时消息已持久化，accept/ready 的重放允许等
# 2s；等待结果阶段单次轮询最多等 1s（整体预算仍由 wait(timeout) 控制）。
ACCEPT_RETRY_SECONDS = 2.0
READY_RETRY_SECONDS = 2.0
WAIT_POLL_RETRY_SECONDS = 1.0

_EXTRACTION_ERROR_REASONS: tuple[tuple[type[BaseException] | tuple[type[BaseException], ...], str], ...] = (
    (ModelInputBudgetExceeded, "input_budget"),
    (ModelOutputBudgetExceeded, "output_budget"),
    (ModelBudgetExceeded, "model_budget"),
    ((TimeoutError, APITimeoutError), "timeout"),
    (VersionConflict, "commit_conflict"),
    (PermissionDenied, "permission_denied"),
    ((StorageBusy, sqlite3.Error), "storage_unavailable"),
)


@dataclass
class _ExtractState:
    phase: str = "permission"
    count: int = 0
    memory_first: bool = False
    deadline: float = 0.0


def _fail_closed_category(error: Exception) -> str:
    if isinstance(error, DraftBudgetExceeded):
        return "budget"
    if isinstance(error, (CheckerFault, CheckerUnavailable)):
        return "checker"
    if isinstance(error, ReplyRejected):
        return "rejected"
    return "budget"


def _diagnostic_failure_category(error: Exception, default_category: str) -> str:
    if isinstance(error, VisionTimeout):
        return "vision_timeout"
    if isinstance(error, VisionUnavailable):
        return "vision_unavailable"
    return default_category


def _classify_extraction_error(error: BaseException, phase: str) -> str:
    if isinstance(error, ExtractionFault):
        return error.args[0]
    for exc_type, reason in _EXTRACTION_ERROR_REASONS:
        if isinstance(error, exc_type):
            return reason
    if isinstance(error, OSError):
        return "provider_unavailable" if phase == "model" else "storage_unavailable"
    return "provider_unavailable"


class ChatFailed(RuntimeError):
    def __init__(self, message: str, *, category: str = "generation") -> None:
        super().__init__(message)
        self.category = category


class ChatRuntime:
    def __init__(self, store: Any, generator: Any, extractor: Any, deliver: Any, *, poll_interval: float = 0.05) -> None:
        self.store = store
        self.generator = generator
        self.extractor = extractor
        self.deliver = deliver
        self.poll_interval = poll_interval
        self.interaction_reconciler: Callable[[Any], Awaitable[Any]] | None = None
        self.delivery_available: Callable[[str], bool] | None = None
        self.workers = [DurableWorker(store, {"chat": self._chat, "extract": self._extract, "deliver": self._deliver}, poll_interval=poll_interval) for _ in range(2)]
        self.configure_delivery(deliver)
        self.daily_worker = DurableWorker(store, {"daily": self._daily}, poll_interval=max(1, poll_interval))
        self._daily_schedule_task: asyncio.Task[None] | None = None
        self.proactive_worker = DurableWorker(store, {"proactive": self._proactive}, poll_interval=max(1, poll_interval))
        self._proactive_schedule_task: asyncio.Task[None] | None = None

    def configure_delivery(self, deliver: Any) -> None:
        self.deliver = deliver
        self.delivery_available = getattr(deliver, "available") if inspect.getattr_static(deliver, "available", None) is not None else None
        claim_available = getattr(deliver, "claim_available") if inspect.getattr_static(deliver, "claim_available", None) is not None else None
        for worker in self.workers:
            worker.can_deliver = (lambda conn, row, payload: self.store.can_claim_delivery(conn, row, claim_available)) if hasattr(self.store, "can_claim_delivery") and claim_available is not None else None
            if getattr(deliver, "worker_enabled", True) is False:
                worker.handlers.pop("deliver", None)
            else:
                worker.handlers["deliver"] = self._deliver

    def start(self) -> None:
        for worker in self.workers:
            worker.start()
        if daily_enabled() and getattr(self.generator, "client", None) is not None:
            self.daily_worker.start()
            if self._daily_schedule_task is None or self._daily_schedule_task.done():
                self._daily_schedule_task = asyncio.create_task(self._schedule_daily(), name="daily-scheduler")
        if proactive_enabled() and getattr(self.generator, "client", None) is not None:
            self.proactive_worker.start()
            if self._proactive_schedule_task is None or self._proactive_schedule_task.done():
                self._proactive_schedule_task = asyncio.create_task(self._schedule_proactive(), name="proactive-scheduler")

    async def stop(self) -> bool:
        for task in (self._daily_schedule_task, self._proactive_schedule_task):
            if task is None or task.done():
                continue
            if task.get_loop() is asyncio.get_running_loop():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            elif task.get_loop().is_running():
                task.get_loop().call_soon_threadsafe(task.cancel)
        return all(await asyncio.gather(*(worker.stop() for worker in [*self.workers, self.daily_worker, self.proactive_worker])))

    async def _schedule_daily(self) -> None:
        while True:
            try:
                if daily_enabled():
                    for owner in await store_call(self.store.daily_known_owners):
                        await store_call(self.store.schedule_daily, owner)
            except (StorageBusy, PermissionDenied, VersionConflict, OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                logging.getLogger(__name__).warning("daily scheduling unavailable (%s)", type(error).__name__)
            await asyncio.sleep(30)

    async def _daily(self, job: dict[str, Any]) -> Any:
        return await DailyGenerator(self.generator.client)(job, self.store)

    async def _schedule_proactive(self) -> None:
        while True:
            try:
                if proactive_enabled():
                    for owner in await store_call(self.store.daily_known_owners):
                        await store_call(self.store.schedule_proactive, owner)
            except (StorageBusy, PermissionDenied, VersionConflict, OSError, sqlite3.Error, ValueError, RuntimeError) as error:
                logging.getLogger(__name__).warning("proactive scheduling unavailable (%s)", type(error).__name__)
            await asyncio.sleep(30)

    async def _proactive(self, job: dict[str, Any]) -> Any:
        return await ProactiveGenerator(self.generator.client)(job, self.store)

    async def accept(self, commands: Sequence[ChatCommand], *, delay: float = 0, merge_pending: bool = False) -> list[dict[str, Any]]:
        # 收帧阶段已把消息持久化；这里若撞上短时 SQL 锁忙，应重试而不是把
        # 已保存的批次当成未保存失败（重试耗尽仍抛 StorageBusy，由调用方
        # 判定“消息未保存”的场景自行报告）。
        receipts = await retry_store_call(
            self.store.accept, commands, delay=delay, merge_pending=merge_pending,
            memory_first=(os.getenv("MEMORY_FIRST_ENABLED", "0") == "1"), retry_seconds=ACCEPT_RETRY_SECONDS,
        )
        self.start()
        return receipts

    async def wait(self, owner: str, turn_id: str, *, timeout: float = 125) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        busy_warned = False
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                value = await retry_store_call(
                    self.store.turn_result, owner, turn_id,
                    retry_seconds=min(WAIT_POLL_RETRY_SECONDS, max(0.0, remaining)),
                )
            except StorageBusy:
                # 状态暂时读不到（短时 SQLITE_BUSY）：turn 已持久化、outbox 会继续
                # 投递回复，因此这里不把锁忙当成失败向上抛，只继续在整体预算内轮询；
                # 预算耗尽仍会由下面的 TimeoutError 表达。
                if not busy_warned:
                    logging.getLogger(__name__).warning("chat wait hit transient storage busy; continuing to poll")
                    busy_warned = True
                continue
            if value["status"] == "completed":
                return value["result"]
            if value["status"] in ("failed", "cancelled") or value["job_status"] in ("failed", "cancelled") or self.store.clock() >= value["deadline"]:
                raise ChatFailed("chat did not complete within its retry/deadline budget", category=value.get("failure_category", "generation"))
            await asyncio.sleep(self.poll_interval)
        raise TimeoutError("chat wait budget exceeded; retry with the same request identity")

    async def submit(self, commands: Sequence[ChatCommand], *, delay: float = 0, merge_pending: bool = False, timeout: float = 125) -> list[dict[str, Any]]:
        receipts = await self.accept(commands, delay=delay, merge_pending=merge_pending)
        turns = list(dict.fromkeys(receipt["turn_id"] for receipt in receipts))
        return [await self.wait(commands[0].owner, identity, timeout=timeout) for identity in turns]

    async def ready(self, owner: str, turn_ids: Sequence[str]) -> None:
        # 与 accept 同理：批次已经持久化，锁忙只应推迟排程，不应表现为失败。
        await retry_store_call(self.store.ready, owner, turn_ids, retry_seconds=READY_RETRY_SECONDS)
        self.start()

    async def cancel(self, owner: str, turn_id: str) -> Any:
        return await store_call(self.store.cancel, owner, turn_id)

    async def request(self, owner: str, request_id: str) -> Any:
        return await store_call(self.store.request, owner, request_id)

    async def record_interaction_failure(self, owner: str, request_id: str, category: str, refund_status: str, error_code: int = 40204) -> Any:
        return await store_call(self.store.record_interaction_failure, owner, request_id, category, refund_status, error_code)

    def configure_interactions(self, reconciler: Callable[[Any], Awaitable[Any]]) -> None:
        self.interaction_reconciler = reconciler
        for worker in self.workers:
            worker.handlers["interaction_reconcile"] = self._reconcile_interaction

    async def confirm_interaction(self, owner: str, request_id: str) -> Any:
        return await store_call(self.store.confirm_interaction, owner, request_id)

    async def charge_interaction(self, owner: str, request_id: str, charge: Any) -> Any:
        return await gamification_call(self.store.charge_interaction, owner, request_id, charge)

    async def _reconcile_interaction(self, job: dict[str, Any]) -> None:
        source = await store_call(self.store.begin_interaction_reconciliation, job)
        if source is not None and self.interaction_reconciler is not None:
            await self.interaction_reconciler(source)

    async def _handle_chat_failure(self, job: dict[str, Any], snapshot: dict[str, Any] | None, category: str, error: Exception) -> CommittedJob | None:
        if isinstance(error, VersionConflict) and snapshot is not None:
            if await store_call(self.store.restart_changed_turn, job, snapshot):
                return CommittedJob()
        if isinstance(error, (ReplyRejected, ModelBudgetExceeded)):
            log_job_failure(logging.getLogger("services.durable_worker"), "handler", error, job)
            # 受控聊天不交付未过审内容：这里保持 fail_closed 的终结语义。
            # 但要记录可区分的原因，客户端/日志才能区分「内容被拒」「审核故障」
            # 「预算耗尽」，而不是一律显示批次失败。
            fail_category = _fail_closed_category(error)
            try:
                # 记录可区分的原因，但不覆盖已有关键首因（storage/vision_*）：
                # 本轮末尾的 DraftBudgetExceeded 往往是前几次尝试失败的后遗症。
                # record_failure 会改写 job payload，必须把新 payload 带给
                # fail_closed，否则租约校验会因 payload 不一致而失败。
                job = {**job, "payload": await store_call(self.store.record_failure, job, fail_category, preserve_first=True)}
            except (StorageBusy, PermissionDenied, VersionConflict, OSError, sqlite3.Error) as diag_err:
                logging.getLogger(__name__).debug("record_failure skipped (%s)", type(diag_err).__name__)
            await retry_store_call(self.store.fail_closed, job, retry_seconds=snapshot["deadline"] - self.store.clock() if snapshot is not None else 5)
            return CommittedJob()
        try:
            await store_call(self.store.record_failure, job, _diagnostic_failure_category(error, category))
        except (StorageBusy, PermissionDenied, VersionConflict, OSError, sqlite3.Error) as diag_err:
            logging.getLogger(__name__).debug("record_failure skipped (%s)", type(diag_err).__name__)
        return None

    async def _chat(self, job: dict[str, Any]) -> CommittedJob:
        category = job["payload"].get("failure_category", "generation")
        snapshot = None
        try:
            control = await store_call(self.store.handle_memory_control, job)
            snapshot = await store_call(self.store.begin_turn, job)
            budget = snapshot["deadline"] - self.store.clock()
            result = control or await asyncio.wait_for(self.generator(snapshot, self.store), timeout=max(0.01, budget))
            if control:
                result = {**result, "check": {"approved": True, "policy_version": PUBLIC_POLICY_VERSION, "prompt_versions": dict(PROMPT_VERSIONS), "digest": reply_digest(result), "used_memory_ids": [], "fixed_reply": True}}
            category = "storage"
            committed = await retry_store_call(self.store.commit_reply, job, snapshot, result, retry_seconds=snapshot["deadline"] - self.store.clock())
        except Exception as error:
            handled = await self._handle_chat_failure(job, snapshot, category, error)
            if handled is not None:
                return handled
            raise
        return CommittedJob(committed)

    async def _load_extraction_source(self, job: dict[str, Any], state: _ExtractState) -> tuple[dict[str, Any], str] | None:
        if os.getenv("MEMORY_COLLECTION_ENABLED", "0") != "1":
            return None
        if not await store_call(self.store.extraction_context_allowed, job):
            raise PermissionDenied("extraction permission changed")
        state.memory_first = await store_call(self.store.turn_is_memory_first, job)
        state.phase = "source"
        source = await store_call(self.store.source_for_job, job)
        state.deadline = source.get("received_at", self.store.clock()) + 120
        text = ((source.get("metadata") or {}).get("attachment") or "") if source.get("intent") == "interaction" else source["text"]
        if (source.get("metadata") or {}).get("images") and text == "[图片]":
            text = ""
        if memory_control(text) or is_temporal_recall_query(text) or (not state.memory_first and not should_extract_user_facts(text)):
            return None
        return source, text

    async def _run_extraction_model(self, job: dict[str, Any], source: dict[str, Any], text: str, state: _ExtractState) -> tuple[list[Any], Any, list[Any]]:
        extractor_owner = getattr(self.extractor, "__self__", None)
        contextual = getattr(extractor_owner, "extract_with_context", None)
        scanned = getattr(extractor_owner, "extract_scanned", None)
        candidates: Any = []
        deferred: list[Any] = []
        use_scan = bool(text.strip() and contextual and scanned and os.getenv("MEMORY_FULL_SCAN_ENABLED", "0") == "1")
        snapshot: Any = None

        async def validate() -> None:
            await store_call(self.store.assert_extraction_snapshot, job, candidates)

        async def invoke(factory: Callable[[], Awaitable[Any]]) -> Any:
            return await start_guarded_call(self.store, source["owner"], validate, factory, retry_seconds=state.deadline - self.store.clock())

        if text.strip() and contextual:
            state.phase = "candidates"
            lightweight = not use_scan and not state.memory_first
            candidates = await store_call(self.store.extraction_candidates, job, full_scan=use_scan, lexical_only=lightweight, limit=20 if lightweight else 64)
            state.count = len(candidates)
            if not candidates.complete:
                raise ExtractionFault("input_budget")
            snapshot = candidates
            factory = (lambda: scanned(text, candidates, source.get("received_at"), invoke=invoke)) if use_scan else (lambda: invoke(lambda: contextual(text, candidates, source.get("received_at"))))
        else:
            factory = lambda: invoke(lambda: self.extractor(text))
        state.phase = "model"
        remaining = state.deadline - self.store.clock()
        if remaining <= 0:
            raise TimeoutError("extraction deadline elapsed")
        facts = await asyncio.wait_for(factory(), timeout=min(60, remaining)) if text.strip() else []
        if use_scan:
            facts, deferred = facts
        if not isinstance(facts, list):
            raise ExtractionFault("invalid_fields")
        if len(facts) > 20:
            raise ExtractionFault("output_budget")
        return facts, snapshot, deferred

    async def _commit_extraction_failure(self, job: dict[str, Any], state: _ExtractState, reason: str, started: float) -> CommittedJob:
        logging.getLogger(__name__).warning("extract_fault stage=%s reason=%s count=%s ms=%s", state.phase, reason, state.count, int((time.monotonic() - started) * 1000))
        retry_seconds = state.deadline - self.store.clock()
        if state.memory_first or reason == "permission_denied":
            await retry_store_call(self.store.incomplete_extraction, job, retry_seconds=retry_seconds)
        else:
            await retry_store_call(self.store.fail_background_extraction, job, retry_seconds=retry_seconds)
        return CommittedJob()

    async def _extract(self, job: dict[str, Any]) -> CommittedJob:
        started = time.monotonic()
        state = _ExtractState(deadline=self.store.clock() + 60)
        try:
            loaded = await self._load_extraction_source(job, state)
            if loaded is None:
                return CommittedJob(await store_call(self.store.commit_extraction, job, []))
            source, text = loaded
            facts, snapshot, deferred = await self._run_extraction_model(job, source, text, state)
            state.phase = "commit"
            return CommittedJob(await retry_store_call(self.store.commit_extraction, job, facts, candidates=snapshot, deferred=deferred, retry_seconds=state.deadline - self.store.clock()))
        except (ExtractionFault, ModelBudgetExceeded, TimeoutError, APITimeoutError, VersionConflict, PermissionDenied, StorageBusy, sqlite3.Error, OSError, APIConnectionError, APIStatusError) as error:
            reason = _classify_extraction_error(error, state.phase)
        return await self._commit_extraction_failure(job, state, reason, started)

    async def _deliver(self, job: dict[str, Any]) -> Any:
        delivery = await store_call(self.store.delivery, job)
        if delivery["target"] == "chat":
            try:
                async with async_owner_fence(self.store, delivery["owner"]):
                    delivery = await store_call(self.store.delivery, job)
                    available = self.delivery_available
                    if available is not None and not available(delivery["owner"]):
                        return DeferredJob()
                    await store_call(self.store.mark_dispatched, delivery["owner"], delivery["result"])
                    try:
                        await asyncio.wait_for(self.deliver(delivery), timeout=5)
                    except ConnectionError:
                        return DeferredJob()
                    await retry_store_call(self.store.mark_delivered, delivery["owner"], delivery["result"])
            except StorageBusy:
                return DeferredJob()
        else:
            try:
                await self.deliver(delivery)
            except ConnectionError:
                return DeferredJob()

    async def replay(self, owner: str, result: dict[str, Any]) -> None:
        async with async_owner_fence(self.store, owner):
            available = self.delivery_available
            if available is not None and not available(owner):
                raise ConnectionError("no live recipient")
            await store_call(self.store.mark_dispatched, owner, result)
            await asyncio.wait_for(self.deliver({"owner": owner, "target": "chat", "result": result}), timeout=5)
            await store_call(self.store.mark_delivered, owner, result)


_runtimes: dict[str, ChatRuntime] = {}


def get_chat_runtime(base_dir: str, generator: Any, extractor: Any, deliver: Any) -> ChatRuntime:
    path = os.path.join(os.path.abspath(base_dir), "foundation.sqlite3")
    # Once the journal exists, a business switch cannot bypass its permission
    # state or resume old JSON writes. Initial opt-in never imports old files.
    if path in _runtimes and not os.path.lexists(path):
        raise DataReadError("the existing reliable journal is unavailable")
    if os.getenv("FOUNDATION_ENABLED", "1") != "1":
        raise PermissionDenied("controlled chat is disabled")
    if path not in _runtimes:
        config = load_encryption_config()
        store = ReliableChatStore(path, DomainCipher(config.key, os.getenv("FOUNDATION_KEY_ID", "primary-v1")), require_checks=True)
        _runtimes[path] = ChatRuntime(store, generator, extractor, deliver)
    runtime = _runtimes[path]
    runtime.generator, runtime.extractor = generator, extractor
    runtime.configure_delivery(deliver)
    return runtime
