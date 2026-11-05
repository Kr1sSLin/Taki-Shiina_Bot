"""Application orchestration shared by HTTP and WS, with durable recovery workers."""
from services.async_storage import retry_store_call, store_call, gamification_call
import asyncio
import inspect
import json
import logging
import os
import time

from secure_storage import DataReadError, load_encryption_config
from services.contracts import ChatCommand
from services.domain_cipher import DomainCipher
from services.durable_worker import CommittedJob, DeferredJob, DurableWorker, log_job_failure
from services.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.owner_fence import async_owner_fence, start_guarded_call
from services.reply_check import ReplyRejected, reply_digest
from services.public_policy import PUBLIC_POLICY_VERSION, PROMPT_VERSIONS
from services.memory_policy import memory_control
from services.memory_retrieval import bounded_enabled, slot_check_enabled
from services.input_budget import ModelBudgetExceeded
from services.reliable_chat_store import ReliableChatStore
from services.daily_generation import DailyGenerator
from services.daily_store import daily_enabled
from services.proactive_generation import ProactiveGenerator
from services.greeting_generation import GreetingGenerator
from services.proactive_store import greeting_enabled, proactive_enabled

# 短时 SQL 锁忙的重试预算。收帧时消息已持久化，accept/ready 的重放允许等
# 2s；等待结果阶段单次轮询最多等 1s（整体预算仍由 wait(timeout) 控制）。
ACCEPT_RETRY_SECONDS = 2.0
READY_RETRY_SECONDS = 2.0
WAIT_POLL_RETRY_SECONDS = 1.0


class ChatFailed(RuntimeError):
    def __init__(self, message, *, category="generation"):
        super().__init__(message)
        self.category = category


class ChatRuntime:
    def __init__(self, store, generator, extractor, deliver, *, poll_interval=0.05):
        self.store = store
        self.generator = generator
        self.extractor = extractor
        self.deliver = deliver
        self.poll_interval = poll_interval
        self.interaction_reconciler = None
        self.delivery_available = None
        self.workers = [DurableWorker(store, {"chat": self._chat, "extract": self._extract, "deliver": self._deliver}, poll_interval=poll_interval) for _ in range(2)]
        self.configure_delivery(deliver)
        self.daily_worker = DurableWorker(store, {"daily": self._daily}, poll_interval=max(1, poll_interval))
        self._daily_schedule_task = None
        self.proactive_worker = DurableWorker(store, {"proactive": self._proactive, "greeting": self._greeting}, poll_interval=max(1, poll_interval))
        self._proactive_schedule_task = None
        self._slot_check_task = None
        self._slot_checked = {}

    def configure_delivery(self, deliver):
        self.deliver = deliver
        self.delivery_available = getattr(deliver, "available") if inspect.getattr_static(deliver, "available", None) is not None else None
        claim_available = getattr(deliver, "claim_available") if inspect.getattr_static(deliver, "claim_available", None) is not None else None
        for worker in self.workers:
            worker.can_deliver = (lambda conn, row, payload: self.store.can_claim_delivery(conn, row, claim_available)) if hasattr(self.store, "can_claim_delivery") and claim_available is not None else None
            if getattr(deliver, "worker_enabled", True) is False:
                worker.handlers.pop("deliver", None)
            else:
                worker.handlers["deliver"] = self._deliver

    def start(self):
        for worker in self.workers:
            worker.start()
        if daily_enabled() and getattr(self.generator, "client", None) is not None:
            self.daily_worker.start()
            if self._daily_schedule_task is None or self._daily_schedule_task.done():
                self._daily_schedule_task = asyncio.create_task(self._schedule_daily(), name="daily-scheduler")
        if slot_check_enabled() and hasattr(self.store, "dispute_slot_conflicts"):
            if self._slot_check_task is None or self._slot_check_task.done():
                self._slot_check_task = asyncio.create_task(self._schedule_slot_check(), name="memory-slot-check")
        if (proactive_enabled() or greeting_enabled()) and getattr(self.generator, "client", None) is not None:
            self.proactive_worker.start()
            if self._proactive_schedule_task is None or self._proactive_schedule_task.done():
                self._proactive_schedule_task = asyncio.create_task(self._schedule_proactive(), name="proactive-scheduler")

    async def stop(self):
        for task in (self._daily_schedule_task, self._proactive_schedule_task, self._slot_check_task):
            if task is None or task.done():
                continue
            if task.get_loop() is asyncio.get_running_loop():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            elif task.get_loop().is_running():
                task.get_loop().call_soon_threadsafe(task.cancel)
        return all(await asyncio.gather(*(worker.stop() for worker in [*self.workers, self.daily_worker, self.proactive_worker])))

    async def _schedule_daily(self):
        while True:
            try:
                if daily_enabled():
                    for owner in await store_call(self.store.daily_known_owners):
                        await store_call(self.store.schedule_daily, owner)
            except Exception as error:
                logging.getLogger(__name__).warning("daily scheduling unavailable (%s)", type(error).__name__)
            await asyncio.sleep(30)

    async def check_slots_once(self):
        """Run the single-valued slot check at most once per owner per Beijing day."""
        today = time.strftime("%Y-%m-%d", time.gmtime(self.store.clock() + 8 * 3600))
        for owner in await store_call(self.store.daily_known_owners):
            if self._slot_checked.get(owner) == today:
                continue
            disputed = await retry_store_call(self.store.dispute_slot_conflicts, owner, retry_seconds=5)
            self._slot_checked[owner] = today
            if disputed:
                logging.getLogger(__name__).info("memory slot check disputed %s fact(s)", len(disputed))

    async def _schedule_slot_check(self):
        while True:
            try:
                if slot_check_enabled():
                    await self.check_slots_once()
            except Exception as error:
                logging.getLogger(__name__).warning("memory slot check unavailable (%s)", type(error).__name__)
            await asyncio.sleep(1800)

    async def _daily(self, job):
        return await DailyGenerator(self.generator.client)(job, self.store)

    async def _schedule_proactive(self):
        while True:
            try:
                if proactive_enabled() or greeting_enabled():
                    for owner in await store_call(self.store.daily_known_owners):
                        if proactive_enabled():
                            await store_call(self.store.schedule_proactive, owner)
                        if greeting_enabled() and hasattr(self.store, "schedule_greetings"):
                            await store_call(self.store.schedule_greetings, owner)
            except Exception as error:
                logging.getLogger(__name__).warning("proactive scheduling unavailable (%s)", type(error).__name__)
            await asyncio.sleep(30)

    async def _proactive(self, job):
        return await ProactiveGenerator(self.generator.client)(job, self.store)

    async def _greeting(self, job):
        return await GreetingGenerator(self.generator.client)(job, self.store)

    async def accept(self, commands, *, delay=0, merge_pending=False):
        # 收帧阶段已把消息持久化；这里若撞上短时 SQL 锁忙，应重试而不是把
        # 已保存的批次当成未保存失败（重试耗尽仍抛 StorageBusy，由调用方
        # 判定“消息未保存”的场景自行报告）。
        receipts = await retry_store_call(
            self.store.accept,
            commands,
            delay=delay,
            merge_pending=merge_pending,
            memory_first=True,
            retry_seconds=ACCEPT_RETRY_SECONDS,
        )
        self.start()
        return receipts

    async def wait(self, owner, turn_id, *, timeout=125):
        deadline = time.monotonic() + timeout
        busy_warned = False
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                value = await retry_store_call(
                    self.store.turn_result,
                    owner,
                    turn_id,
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

    async def submit(self, commands, *, delay=0, merge_pending=False, timeout=125):
        receipts = await self.accept(commands, delay=delay, merge_pending=merge_pending)
        turns = list(dict.fromkeys(receipt["turn_id"] for receipt in receipts))
        return [await self.wait(commands[0].owner, identity, timeout=timeout) for identity in turns]

    async def ready(self, owner, turn_ids):
        # 与 accept 同理：批次已经持久化，锁忙只应推迟排程，不应表现为失败。
        await retry_store_call(self.store.ready, owner, turn_ids, retry_seconds=READY_RETRY_SECONDS)
        self.start()

    async def cancel(self, owner, turn_id):
        return await store_call(self.store.cancel, owner, turn_id)

    async def request(self, owner, request_id):
        return await store_call(self.store.request, owner, request_id)

    async def record_interaction_failure(self, owner, request_id, category, refund_status, error_code=40204):
        return await store_call(self.store.record_interaction_failure, owner, request_id, category, refund_status, error_code)

    def configure_interactions(self, reconciler):
        self.interaction_reconciler = reconciler
        for worker in self.workers:
            worker.handlers["interaction_reconcile"] = self._reconcile_interaction

    async def confirm_interaction(self, owner, request_id):
        return await store_call(self.store.confirm_interaction, owner, request_id)

    async def charge_interaction(self, owner, request_id, charge):
        return await gamification_call(self.store.charge_interaction, owner, request_id, charge)

    async def _reconcile_interaction(self, job):
        source = await store_call(self.store.begin_interaction_reconciliation, job)
        if source is not None:
            await self.interaction_reconciler(source)

    async def _chat(self, job):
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
            if isinstance(error, VersionConflict) and snapshot is not None:
                if await store_call(self.store.restart_changed_turn, job, snapshot):
                    return CommittedJob()
            if isinstance(error, (ReplyRejected, ModelBudgetExceeded)):
                log_job_failure(logging.getLogger("services.durable_worker"), "handler", error, job)
                await retry_store_call(self.store.fail_closed, job, retry_seconds=snapshot["deadline"] - self.store.clock() if snapshot is not None else 5)
                return CommittedJob()
            try:
                await store_call(self.store.record_failure, job, category)
            except Exception:
                pass  # An unavailable disk cannot be used to promise diagnostics.
            raise
        return CommittedJob(committed)

    async def _extract(self, job):
        if os.getenv("MEMORY_COLLECTION_ENABLED", "0") != "1":
            return CommittedJob(await store_call(self.store.commit_extraction, job, []))
        if not await store_call(self.store.extraction_context_allowed, job):
            return CommittedJob(await store_call(self.store.commit_extraction, job, []))
        source = await store_call(self.store.source_for_job, job)
        text = (source.get("metadata") or {}).get("attachment", "") if source.get("intent") == "interaction" else source["text"]
        if (source.get("metadata") or {}).get("images") and text == "[图片]":
            text = ""  # The image placeholder is not a user assertion.
        if memory_control(text):
            return CommittedJob(await store_call(self.store.commit_extraction, job, []))
        contextual = getattr(getattr(self.extractor, "__self__", None), "extract_with_context", None)
        scanned = getattr(getattr(self.extractor, "__self__", None), "extract_scanned", None)
        if scanned and bounded_enabled():
            # Same snapshot/commit contract, but one bounded page instead of all pages.
            scanned = getattr(getattr(self.extractor, "__self__", None), "extract_bounded", None) or scanned
        candidates = []
        snapshot = None
        async def validate():
            await store_call(self.store.assert_extraction_snapshot, job, candidates)
        async def invoke(factory):
            return await start_guarded_call(self.store, source["owner"], validate, factory, retry_seconds=source.get("received_at", self.store.clock()) + 120 - self.store.clock())
        if text.strip() and contextual:
            candidates = await store_call(self.store.extraction_candidates, job, full_scan=bool(scanned))
            if not candidates.complete:
                log_job_failure(logging.getLogger("services.durable_worker"), "handler", ModelBudgetExceeded("incomplete extraction candidates"), job)
                await retry_store_call(self.store.incomplete_extraction, job)
                return CommittedJob()
            snapshot = candidates
            # Recheck after reading controlled input and immediately before call.
            if not await store_call(self.store.extraction_context_allowed, job):
                return CommittedJob(await store_call(self.store.commit_extraction, job, []))
            factory = (lambda: scanned(text, candidates, source.get("received_at"), invoke=invoke)) if scanned else (lambda: contextual(text, candidates, source.get("received_at")))
        else:
            factory = lambda: self.extractor(text)
        remaining = source.get("received_at", self.store.clock()) + 120 - self.store.clock()
        try:
            if remaining <= 0:
                raise ModelBudgetExceeded("提取持久期限已耗尽")
            facts = await asyncio.wait_for(factory() if scanned else invoke(factory), timeout=min(60, remaining)) if text.strip() else []
        except (ModelBudgetExceeded, asyncio.TimeoutError) as error:
            log_job_failure(logging.getLogger("services.durable_worker"), "handler", error, job)
            await retry_store_call(self.store.incomplete_extraction, job, retry_seconds=source.get("received_at", self.store.clock()) + 120 - self.store.clock())
            return CommittedJob()
        if not isinstance(facts, list):
            raise ValueError("fact extraction must return a list")
        if snapshot is not None:
            return CommittedJob(await retry_store_call(self.store.commit_extraction, job, facts, candidates=snapshot, retry_seconds=source.get("received_at", self.store.clock()) + 120 - self.store.clock()))
        return CommittedJob(await retry_store_call(self.store.commit_extraction, job, facts, retry_seconds=source.get("received_at", self.store.clock()) + 120 - self.store.clock()))

    async def _deliver(self, job):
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

    async def replay(self, owner, result):
        async with async_owner_fence(self.store, owner):
            available = self.delivery_available
            if available is not None and not available(owner):
                raise ConnectionError("no live recipient")
            await store_call(self.store.mark_dispatched, owner, result)
            await asyncio.wait_for(self.deliver({"owner": owner, "target": "chat", "result": result}), timeout=5)
            await store_call(self.store.mark_delivered, owner, result)


_runtimes = {}


def get_chat_runtime(base_dir, generator, extractor, deliver):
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
