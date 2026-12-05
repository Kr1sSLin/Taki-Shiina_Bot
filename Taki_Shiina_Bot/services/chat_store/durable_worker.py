"""Lease-based execution; model calls never run inside a storage transaction.

Handlers with durable business effects must commit those effects and job completion
in one repository transaction, then return ``CommittedJob``. Other handlers must be
idempotent: losing a process after an external effect can cause a later retry.
Only explicitly registered kinds are claimed; importing this module starts nothing.
"""
from __future__ import annotations
from services.chat_store.async_storage import retry_store_call, store_call
from services.chat_store.foundation_store import StorageBusy, VersionConflict
from services.security.privacy_logging import sqlite_error_code

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable, Mapping

current_job = ContextVar("durable_job", default=None)


@dataclass(frozen=True)
class CommittedJob:
    """The repository already committed the business result and terminal status.

    This also covers an atomic permission-based cancellation with no effect.
    """

    result: object = None


@dataclass(frozen=True)
class DeferredJob:
    pass


def log_job_failure(logger: Any, phase: str, error: BaseException, job: dict[str, Any] | None = None):
    code = sqlite_error_code(error)
    kind = (job or {}).get("payload", {}).get("kind")
    kind = kind if kind in {"chat", "extract", "deliver", "daily", "proactive", "interaction_reconcile"} else "unknown"
    identity = (job or {}).get("job_id", "")
    identity = identity if isinstance(identity, str) and re.fullmatch(r"[0-9a-f]{32}", identity) else "unknown"
    attempt = (job or {}).get("attempt", 0)
    attempt = attempt if type(attempt) is int and 0 <= attempt <= 10 else 0
    phase = phase if phase in {"claim", "unregistered kind", "renewal", "handler", "finish"} else "unknown"
    logger.warning("worker_failure phase=%s exception=%s sqlite=%s kind=%s job=%s attempt=%s", phase, type(error).__name__, code, kind, identity, attempt)


class DurableWorker:
    def __init__(
        self,
        store: Any,
        handlers: Mapping[str, Callable[[dict], Awaitable[object]]],
        *,
        lease_seconds: float = 30,
        renew_interval: float | None = None,
        poll_interval: float = 1,
        retry_delay: float = 1,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        logger: Any = None,
    ):
        renew_interval = lease_seconds / 3 if renew_interval is None else renew_interval
        for value in (lease_seconds, renew_interval, poll_interval, retry_delay):
            if not math.isfinite(value):
                raise ValueError("worker timing must be finite")
        if not 0 < lease_seconds <= 300 or not 0 < renew_interval < lease_seconds:
            raise ValueError("renewal must occur within the bounded lease")
        if poll_interval <= 0 or not 0 <= retry_delay <= 3600:
            raise ValueError("invalid worker wait duration")
        if any(not isinstance(kind, str) or not kind or not callable(handler) for kind, handler in handlers.items()):
            raise ValueError("worker requires named callable handlers")
        self.store = store
        self.handlers = dict(handlers)
        self.lease_seconds = lease_seconds
        self.renew_interval = renew_interval
        self.poll_interval = poll_interval
        self.retry_delay = retry_delay
        self.sleep = sleep
        self.clock = clock
        self.logger = logger or logging.getLogger(__name__)
        self.can_deliver = None
        self._task = None
        self._stopping = asyncio.Event()
        self._run_lock = asyncio.Lock()

    def _log_failure(self, phase: str, error: BaseException, job: dict[str, Any] | None = None):
        log_job_failure(self.logger, phase, error, job)

    def start(self):
        """Start once in the current event loop and return its background task."""
        if self._task is None or self._task.done():
            self._stopping.clear()
            self._task = asyncio.create_task(self._run(), name="durable-worker")
        return self._task

    async def stop(self, *, timeout: float = 5):
        """Cancel local work and wait at most timeout; its lease remains retryable.

        Returns False if an uncooperative handler still needs to finish cancelling.
        A cancelled to_thread operation may finish its short transaction; no new
        success is requested for a cancelled handler.
        """
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("invalid worker shutdown timeout")
        self._stopping.set()
        task = self._task
        if task is None:
            return True
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=timeout)
        if task.done() and not task.cancelled():
            task.exception()  # Retrieve any unexpected runner exception.
        return task.done()

    async def _run(self):
        while not self._stopping.is_set():
            try:
                claimed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self._log_failure("claim", error)
                claimed = False
            if not claimed and not self._stopping.is_set():
                await self.sleep(self.poll_interval)

    async def run_once(self):
        """Run at most one eligible job; return False when no registered job exists."""
        if not self.handlers:
            return False
        async with self._run_lock:
            claim_started = self.clock()
            options = {"kinds": tuple(self.handlers), "lease_seconds": self.lease_seconds}
            if self.can_deliver is not None:
                options["can_deliver"] = self.can_deliver
            job = await store_call(self.store.claim, **options)
            if job is None:
                return False
            handler = self.handlers.get(job["payload"].get("kind"))
            if handler is None:
                # A repository contract violation must never acknowledge unknown work.
                self._log_failure("unregistered kind", ValueError(), job)
                return True
            await self._execute(job, handler, lease_deadline=claim_started + self.lease_seconds)
            return True

    async def _renew(self, job: dict[str, Any], lease_deadline: float):
        while True:
            deadline = min(self.clock() + self.renew_interval, lease_deadline - min(1, self.lease_seconds / 10))
            await self.sleep(max(0, deadline - self.clock()))
            logged_busy = False
            while True:
                remaining = lease_deadline - self.clock() - min(1, self.lease_seconds / 10)
                if remaining <= 0:
                    raise VersionConflict("worker lease renewal deadline exceeded")
                started = self.clock()
                renewal = asyncio.create_task(store_call(self.store.renew, job["job_id"], job["lease_token"], lease_seconds=self.lease_seconds))
                try:
                    done, _ = await asyncio.wait({renewal}, timeout=remaining)
                    if not done:
                        raise VersionConflict("worker lease renewal deadline exceeded")
                    renewal.result()
                except StorageBusy as error:
                    if not logged_busy:
                        self._log_failure("renewal", error, job)
                        logged_busy = True
                    await self.sleep(min(0.1, max(0, lease_deadline - self.clock() - min(1, self.lease_seconds / 10))))
                    continue
                finally:
                    if not renewal.done():
                        renewal.cancel()
                        renewal.add_done_callback(lambda task: None if task.cancelled() else task.exception())
                lease_deadline = started + self.lease_seconds
                break

    @staticmethod
    async def _cancel_tasks(*tasks: asyncio.Task[Any]):
        for task in tasks:
            if not task.done():
                task.cancel()
        return await asyncio.gather(*tasks, return_exceptions=True)

    async def _execute(self, job: dict[str, Any], handler: Callable[[dict[str, Any]], Awaitable[object]], *, lease_deadline: float | None = None):
        if lease_deadline is not None and self.clock() >= lease_deadline - min(1, self.lease_seconds / 10):
            self._log_failure("renewal", VersionConflict("worker lease renewal deadline exceeded"), job)
            return
        async def invoke():
            token = current_job.set((job.get("job_id"), job.get("attempt")))
            try:
                return await handler(job)
            finally:
                current_job.reset(token)

        work = asyncio.create_task(invoke(), name="durable-handler")
        renewal = asyncio.create_task(self._renew(job, lease_deadline if lease_deadline is not None else self.clock() + self.lease_seconds), name="durable-renewal")
        try:
            done, _ = await asyncio.wait({work, renewal}, return_when=asyncio.FIRST_COMPLETED)
            if work not in done:
                # Every renewal failure closes this local execution. In particular,
                # a stale token must not commit or mark a new worker's job failed.
                try:
                    renewal.result()
                except Exception as error:
                    self._log_failure("renewal", error, job)
                return
            error = None
            try:
                result = work.result()
            except asyncio.CancelledError:
                raise
            except Exception as failure:
                error = failure
                result = None
            if isinstance(result, CommittedJob):
                return
            if error is not None:
                self._log_failure("handler", error, job)
            try:
                if isinstance(result, DeferredJob):
                    await retry_store_call(self.store.defer_delivery, job["job_id"], job["lease_token"], retry_delay=self.retry_delay)
                else:
                    await retry_store_call(self.store.finish, job["job_id"], job["lease_token"], succeeded=error is None, retry_delay=self.retry_delay)
            except Exception as failure:
                # Includes lost lease, lock/disk failure, or uncertain completion.
                # Recovery and retry budget remain the repository's responsibility.
                self._log_failure("finish", failure, job)
        finally:
            await self._cancel_tasks(work, renewal)
