"""CHAT_RETRY semantics regression: expired vs failed, fixed budget, drafts, failure labels.

Final contract (Lead's fix for "slow reply judged failed / debounce window eaten out of
the generation budget / transient checker outage treated as terminal"):

1. ``ReliableChatStore._operation`` distinguishes processing / expired / failed.
2. A new turn's deadline is ``now + TURN_GENERATION_BUDGET`` (default 120s, the
   debounce silence window is inside that total). ``begin_turn`` never extends it and
   a merged re-run keeps the original deadline.
3. The whole-turn draft budget is ``TURN_DRAFT_BUDGET`` (product decision: 3–5
   generations, default 5) and survives merged re-runs without a per-attempt reset.
   Every draft must still pass the same content check; exhaustion stays fail_closed.
4. ``ChatRuntime._chat`` keeps fail_closed terminal semantics but records a
   distinguishable reason: ``CheckerFault``/``CheckerUnavailable`` -> "checker",
   plain ``ReplyRejected`` -> "rejected", ``DraftBudgetExceeded``/``ModelBudgetExceeded``
   -> "budget". Every case consumes one draft and one generator call.
5. An expired turn that was never claimed is failed by ``claim`` and never revived.
6. A message accepted in the window where the job is claimed (job running, turn still
   pending) still merges into the same turn instead of forking a second one.

Runtime failure-classification tests use the real clock: ``finish`` schedules retries
from ``store.clock()``, so a frozen fake clock would skew worker behaviour.
"""
import asyncio
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services.chat.chat_runtime import ChatFailed, ChatRuntime
from services.contracts import ChatCommand
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.foundation_store import VersionConflict
from services.chat.input_budget import ModelBudgetExceeded
from services.reliable_chat_store import (
    TURN_DRAFT_BUDGET,
    TURN_GENERATION_BUDGET,
    ReliableChatStore,
)
from services.chat.reply_check import (
    CheckerFault,
    CheckerUnavailable,
    DraftBudgetExceeded,
    ReplyRejected,
)

OWNER = "owner"


def command(identity, *, text=None):
    return ChatCommand(
        OWNER,
        f"request-{identity}",
        f"client-{identity}",
        "ws-device",
        text or f"synthetic input {identity}",
    )


class StoreTestHelpers:
    """Shared fake-clock ReliableChatStore construction (not a test case itself)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-retry-semantics-")
        self.addCleanup(self.temp.cleanup)
        self.cipher = DomainCipher(b"a" * 32)
        self.now = 1000.0
        self.store = self.open_store("default")

    def open_store(self, name):
        return ReliableChatStore(
            os.path.join(self.temp.name, f"{name}.sqlite3"),
            self.cipher,
            busy_timeout=1,
            clock=lambda: self.now,
        )

    def accepted_turn(self, identity="1", *, delay=0):
        return self.store.accept([command(identity)], merge_pending=True, delay=delay)[0]

    def turn_body(self, turn_id):
        with self.store._transaction(write=False) as conn:
            _, body = self.store._turn(conn, turn_id)
        return body

    def chat_turn_count(self):
        key = self.store.cipher.index("owner", OWNER)
        with self.store._transaction(write=False) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM chat_turns WHERE owner=?", (key,)
            ).fetchone()[0]


class OperationStatusSemanticsTests(StoreTestHelpers, unittest.TestCase):
    """``_operation`` must not collapse "slow" into "failed"."""

    def test_processing_while_turn_and_job_are_in_flight(self):
        self.accepted_turn()
        operation = self.store.request(OWNER, "request-1")["operation"]
        self.assertEqual(operation["status"], "processing")
        self.assertEqual(operation["retryable"], True)
        self.assertEqual(operation["recoveryAction"], "poll_status")
        self.assertIsNone(operation["failureCategory"])
        self.assertEqual(operation["requestIds"], ["request-1"])

    def test_expired_when_deadline_passed_but_not_terminal(self):
        receipt = self.accepted_turn()
        deadline = self.store.turn_result(OWNER, receipt["turn_id"])["deadline"]
        self.now = deadline + 1
        operation = self.store.request(OWNER, "request-1")["operation"]
        self.assertEqual(operation["status"], "expired")
        self.assertEqual(operation["retryable"], True)
        self.assertEqual(operation["recoveryAction"], "poll_status")
        self.assertIsNone(operation["failureCategory"])

    def test_failed_after_retry_budget_is_exhausted(self):
        self.accepted_turn()
        finish_status = None
        for expected_attempt in (1, 2, 3):
            job = self.store.claim(kinds=("chat",))
            self.assertIsNotNone(job)
            self.assertEqual(job["attempt"], expected_attempt)
            finish_status = self.store.finish(
                job["job_id"], job["lease_token"], succeeded=False, retry_delay=0
            )
        self.assertEqual(finish_status, "failed")
        operation = self.store.request(OWNER, "request-1")["operation"]
        self.assertEqual(operation["status"], "failed")
        # 上游契约：failed 仍是「可换新请求重试」的终态（retryable=True + resend_new_request）。
        self.assertEqual(operation["retryable"], True)
        self.assertEqual(operation["recoveryAction"], "resend_new_request")
        self.assertEqual(operation["failureCategory"], "generation")

    def test_failed_when_turn_is_cancelled(self):
        receipt = self.accepted_turn()
        self.store.cancel(OWNER, receipt["turn_id"])
        operation = self.store.request(OWNER, "request-1")["operation"]
        self.assertEqual(operation["status"], "failed")
        self.assertEqual(operation["retryable"], True)
        self.assertEqual(operation["recoveryAction"], "resend_new_request")
        self.assertEqual(operation["failureCategory"], "generation")


class GenerationBudgetTests(StoreTestHelpers, unittest.TestCase):
    """The budget is fixed at accept time and never extended or reset."""

    def test_debounce_delay_is_inside_the_fixed_total_budget(self):
        # 静默窗口算在同一个总预算里：连续输入/防抖都不能把 120s 顺延。
        receipt = self.accepted_turn("1", delay=3)
        turn = self.store.turn_result(OWNER, receipt["turn_id"])
        self.assertEqual(turn["deadline"], self.now + TURN_GENERATION_BUDGET)
        self.assertEqual(turn["status"], "pending")

    def test_zero_delay_keeps_the_default_generation_budget(self):
        receipt = self.accepted_turn("1")
        turn = self.store.turn_result(OWNER, receipt["turn_id"])
        self.assertEqual(turn["deadline"], self.now + TURN_GENERATION_BUDGET)

    def test_worker_retry_does_not_extend_the_deadline(self):
        receipt = self.accepted_turn()
        job = self.store.claim(kinds=("chat",))
        first = self.store.begin_turn(job)
        self.assertEqual(self.store.finish(job["job_id"], job["lease_token"],
                                           succeeded=False, retry_delay=0), "retry_wait")
        retried = self.store.claim(kinds=("chat",))
        self.assertEqual(retried["attempt"], 2)
        resumed = self.store.begin_turn(retried)
        self.assertEqual(resumed["deadline"], first["deadline"])
        self.assertEqual(
            self.store.turn_result(OWNER, receipt["turn_id"])["deadline"],
            first["deadline"],
        )

    def test_begin_turn_never_extends_an_expired_deadline(self):
        receipt = self.accepted_turn()
        # A long lease keeps the job claimable past the turn deadline, so the
        # expiry check (not the lease check) is what rejects begin_turn.
        job = self.store.claim(kinds=("chat",), lease_seconds=300)
        deadline = self.store.turn_result(OWNER, receipt["turn_id"])["deadline"]
        self.now = deadline + 1
        with self.assertRaises(VersionConflict):
            self.store.begin_turn(job)
        self.assertEqual(
            self.store.turn_result(OWNER, receipt["turn_id"])["deadline"], deadline
        )

    def test_merge_restart_keeps_the_original_deadline(self):
        turn_id = self.store.accept([command("1")], merge_pending=True)[0]["turn_id"]
        self.store.ready(OWNER, [turn_id])
        job = self.store.claim(kinds=("chat",))
        first = self.store.begin_turn(job)
        merged = self.store.accept([command("2", text="补充")], merge_pending=True)
        self.assertEqual(merged[0]["turn_id"], turn_id)
        self.assertTrue(self.store.restart_changed_turn(job, first))
        retried = self.store.claim(kinds=("chat",))
        self.assertEqual(retried["attempt"], 2)
        second = self.store.begin_turn(retried)
        self.assertEqual(second["deadline"], first["deadline"])
        self.assertEqual(len(second["sources"]), 2)


class DraftBudgetAcrossRestartsTests(StoreTestHelpers, unittest.TestCase):
    """The whole-turn draft budget is TURN_DRAFT_BUDGET and survives a merged re-run."""

    def test_draft_budget_is_not_reset_by_a_merged_restart(self):
        turn_id = self.store.accept([command("1")], merge_pending=True)[0]["turn_id"]
        self.store.ready(OWNER, [turn_id])

        job = self.store.claim(kinds=("chat",))
        first = self.store.begin_turn(job)
        self.store.reserve_draft(first)
        self.assertEqual(self.turn_body(turn_id)["draft_count"], 1)

        # A second message merges into the in-flight turn and bumps its generation,
        # so the first attempt's snapshot/commit becomes stale.
        merged = self.store.accept([command("2", text="补充")], merge_pending=True)
        self.assertEqual(merged[0]["turn_id"], turn_id)
        with self.assertRaises(VersionConflict):
            self.store.commit_reply(job, first, {"reply": "synthetic stale draft"})
        self.assertTrue(self.store.restart_changed_turn(job, first))

        retried = self.store.claim(kinds=("chat",))
        self.assertIsNotNone(retried)
        self.assertEqual(retried["attempt"], 2)
        second = self.store.begin_turn(retried)
        # No per-attempt reset: the first draft is still on the turn's budget.
        self.assertEqual(self.turn_body(turn_id)["draft_count"], 1)
        while self.turn_body(turn_id)["draft_count"] < TURN_DRAFT_BUDGET:
            self.store.reserve_draft(second)
        with self.assertRaises(DraftBudgetExceeded):
            self.store.reserve_draft(second)

    def test_merged_restart_keeps_enough_budget_for_a_second_rewrite(self):
        # 产品裁决允许整轮 3–5 次生成：第二条消息在生成中到达并作废第一稿后，
        # 重启的尝试仍须能完成「正稿 + 重写」，不能因旧上限 2 直接预算耗尽。
        turn_id = self.store.accept([command("1")], merge_pending=True)[0]["turn_id"]
        self.store.ready(OWNER, [turn_id])
        job = self.store.claim(kinds=("chat",))
        first = self.store.begin_turn(job)
        self.store.reserve_draft(first)              # attempt 1 正稿
        self.store.accept([command("2", text="补充")], merge_pending=True)
        with self.assertRaises(VersionConflict):
            self.store.commit_reply(job, first, {"reply": "synthetic stale draft"})
        self.assertTrue(self.store.restart_changed_turn(job, first))

        retried = self.store.claim(kinds=("chat",))
        second = self.store.begin_turn(retried)
        self.store.reserve_draft(second)             # attempt 2 正稿
        self.store.reserve_draft(second)             # attempt 2 重写（旧上限会在此抛）
        self.assertEqual(self.turn_body(turn_id)["draft_count"], 3)
        self.assertLessEqual(self.turn_body(turn_id)["draft_count"], TURN_DRAFT_BUDGET)


class ExpiredTurnClaimTests(StoreTestHelpers, unittest.TestCase):
    """A turn whose budget expired before it ever ran is terminal, not rebudgeted."""

    def test_expired_never_started_turn_is_failed_and_not_revived(self):
        receipt = self.accepted_turn()
        turn_id = receipt["turn_id"]
        self.store.ready(OWNER, [turn_id])
        deadline = self.store.turn_result(OWNER, turn_id)["deadline"]
        self.now = deadline + 1

        self.assertIsNone(self.store.claim(kinds=("chat",)))
        turn = self.store.turn_result(OWNER, turn_id)
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["job_status"], "failed")

        operation = self.store.request(OWNER, "request-1")["operation"]
        self.assertEqual(operation["status"], "failed")
        self.assertEqual(operation["retryable"], True)
        self.assertEqual(operation["recoveryAction"], "resend_new_request")

        # No revival: a later claim must not pick the failed job up again.
        self.assertIsNone(self.store.claim(kinds=("chat",)))


class AcceptMergeWindowTests(StoreTestHelpers, unittest.TestCase):
    """claim->begin_turn gap must not fork a second turn for a second message."""

    def test_input_during_claim_to_begin_window_merges_into_the_same_turn(self):
        turn_id = self.store.accept([command("1")], merge_pending=True)[0]["turn_id"]
        self.store.ready(OWNER, [turn_id])

        job = self.store.claim(kinds=("chat",))
        self.assertIsNotNone(job)
        # Job is running but begin_turn has not run yet: the turn is still pending.
        self.assertEqual(self.store.turn_result(OWNER, turn_id)["status"], "pending")

        merged = self.store.accept([command("2", text="补充")], merge_pending=True)
        self.assertEqual(merged[0]["turn_id"], turn_id)
        self.assertEqual(self.chat_turn_count(), 1)

        with self.store._transaction(write=False) as conn:
            row, body = self.store._turn(conn, turn_id)
        self.assertEqual(len(body["sources"]), 2)
        self.assertEqual(row["generation"], 2)

        # The already-claimed job carries on and now generates for both sources.
        snapshot = self.store.begin_turn(job)
        self.assertEqual(len(snapshot["sources"]), 2)
        self.assertEqual(snapshot["generation"], 2)

    def test_input_does_not_merge_into_a_dead_running_job(self):
        # A crashed worker leaves job=running with an expired lease / spent retry
        # budget. Folding new input into it would fail the new message without a
        # generation, so the store must fork a fresh turn instead.
        turn_id = self.store.accept([command("1")], merge_pending=True)[0]["turn_id"]
        self.store.ready(OWNER, [turn_id])
        job = self.store.claim(kinds=("chat",), lease_seconds=1)
        self.assertIsNotNone(job)
        self.now += 2  # lease expired before begin_turn

        second = self.store.accept([command("2", text="补充")], merge_pending=True)
        self.assertNotEqual(second[0]["turn_id"], turn_id)
        self.assertEqual(self.chat_turn_count(), 2)


class ChatRuntimeFailureClassificationTests(unittest.IsolatedAsyncioTestCase):
    """fail_closed stays terminal but the failure category becomes distinguishable."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-retry-runtime-")
        self.addCleanup(self.temp.cleanup)
        self.store = ReliableChatStore(
            os.path.join(self.temp.name, "foundation.sqlite3"),
            DomainCipher(b"a" * 32),
            busy_timeout=1,
        )
        self.model_calls = []
        self.deliveries = []
        self.command = command("1")

    def build_runtime(self, generate):
        async def extract(_text):
            return []

        async def deliver(item):
            self.deliveries.append(item)

        runtime = ChatRuntime(
            self.store, generate, extract, deliver, poll_interval=0.005
        )
        for worker in runtime.workers:
            worker.retry_delay = 0.01
        self.addAsyncCleanup(runtime.stop)
        return runtime

    def turn_body(self, turn_id):
        with self.store._transaction(write=False) as conn:
            _, body = self.store._turn(conn, turn_id)
        return body

    async def assert_terminal_failure(self, error, expected_category):
        async def generate(snapshot, store):
            self.model_calls.append(snapshot["turn_id"])
            # The real generator consumes one draft before the check rejects it.
            store.reserve_draft(snapshot)
            raise error

        runtime = self.build_runtime(generate)
        receipts = await runtime.accept([self.command])
        turn_id = receipts[0]["turn_id"]

        with self.assertRaises(ChatFailed) as caught:
            await runtime.wait(OWNER, turn_id, timeout=10)
        self.assertEqual(caught.exception.category, expected_category)
        # fail_closed is terminal: no second generation attempt.
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual(self.turn_body(turn_id)["draft_count"], 1)

        operation = self.store.request(OWNER, "request-1")["operation"]
        self.assertEqual(operation["status"], "failed")
        self.assertEqual(operation["retryable"], True)
        self.assertEqual(operation["recoveryAction"], "resend_new_request")
        self.assertEqual(operation["failureCategory"], expected_category)

    async def test_checker_unavailable_is_terminal_checker(self):
        await self.assert_terminal_failure(
            CheckerUnavailable("synthetic checker outage"), "checker"
        )

    async def test_checker_fault_is_terminal_checker(self):
        await self.assert_terminal_failure(
            CheckerFault("invalid_json"), "checker"
        )

    async def test_plain_content_rejection_is_terminal_rejected(self):
        await self.assert_terminal_failure(ReplyRejected("content"), "rejected")

    async def test_draft_budget_exceeded_is_terminal_budget(self):
        await self.assert_terminal_failure(
            DraftBudgetExceeded("turn draft budget exhausted"), "budget"
        )

    async def test_model_budget_exceeded_is_terminal_budget(self):
        await self.assert_terminal_failure(
            ModelBudgetExceeded("model budget exhausted"), "budget"
        )


class ChatRuntimeLockRetryTest(unittest.IsolatedAsyncioTestCase):
    """ChatRuntime transient storage-lock retries for accept/ready/wait."""

    async def asyncSetUp(self):
        import os
        from services.chat import chat_runtime as chat_runtime_module
        from services.chat_store.foundation_store import StorageBusy
        from services.chat.vision_limits import VisionTimeout

        self._chat_runtime_module = chat_runtime_module
        self._StorageBusy = StorageBusy
        self._VisionTimeout = VisionTimeout
        self.temp = tempfile.TemporaryDirectory(prefix="tks-runtime-lock-")
        self.addCleanup(self.temp.cleanup)
        self.store = ReliableChatStore(
            os.path.join(self.temp.name, "foundation.sqlite3"),
            DomainCipher(b"a" * 32),
            busy_timeout=1,
        )
        self.model_calls = []

        async def generate(snapshot, _store):
            self.model_calls.append(snapshot)
            return {"reply": "synthetic committed reply", "model": "synthetic", "usage": {"totalTokens": 1}}

        async def extract(_text):
            return []

        self.deliveries = []

        async def deliver(item):
            self.deliveries.append(item)

        self.runtime = ChatRuntime(self.store, generate, extract, deliver, poll_interval=0.005)
        for worker in self.runtime.workers:
            worker.retry_delay = 0.01
        self.addAsyncCleanup(self.runtime.stop)
        self.command = ChatCommand("owner", "request-1", "client-1", "ws-device", "synthetic input")

    def flaky_once(self, method):
        original = getattr(self.store, method)
        attempts = []
        StorageBusy = self._StorageBusy

        def flaky(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise StorageBusy("synthetic lock")
            return original(*args, **kwargs)

        return attempts, flaky

    async def test_accept_retries_a_transient_lock_busy(self):
        attempts, flaky = self.flaky_once("accept")
        with patch.object(self.store, "accept", side_effect=flaky):
            receipts = await self.runtime.accept([self.command])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(len(receipts), 1)
        self.assertIsNotNone(self.store.request("owner", "request-1"))

    async def test_accept_gives_up_after_the_retry_budget(self):
        with patch.object(self._chat_runtime_module, "ACCEPT_RETRY_SECONDS", 0.05), \
                patch.object(self.store, "accept", side_effect=self._StorageBusy("synthetic lock")):
            with self.assertRaises(self._StorageBusy):
                await self.runtime.accept([self.command])

    async def test_ready_retries_a_transient_lock_busy(self):
        receipts = await self.runtime.accept([self.command])
        turn_id = receipts[0]["turn_id"]
        attempts, flaky = self.flaky_once("ready")
        with patch.object(self.store, "ready", side_effect=flaky):
            await self.runtime.ready("owner", [turn_id])
        self.assertEqual(len(attempts), 2)
        result = await self.runtime.wait("owner", turn_id, timeout=5)
        self.assertEqual(result["reply"], "synthetic committed reply")
        operation = self.store.request("owner", "request-1")["operation"]
        self.assertEqual(operation["status"], "completed")
        self.assertEqual(operation["replyMessageId"], result["messageId"])

    async def test_vision_timeout_is_queryable_on_the_original_request(self):
        VisionTimeout = self._VisionTimeout

        async def generate(_snapshot, _store):
            raise VisionTimeout("synthetic vision timeout")

        self.runtime.generator = generate
        receipts = await self.runtime.accept([self.command])
        with self.assertRaises(ChatFailed):
            await self.runtime.wait("owner", receipts[0]["turn_id"], timeout=5)
        operation = self.store.request("owner", "request-1")["operation"]
        self.assertEqual(operation["status"], "failed")
        self.assertEqual(operation["failureCategory"], "vision_timeout")
        self.assertEqual(operation["requestIds"], ["request-1"])
        self.assertEqual(operation["refundStatus"], "none")

    async def test_wait_retries_a_transient_turn_result_lock(self):
        receipts = await self.runtime.accept([self.command])
        turn_id = receipts[0]["turn_id"]
        original = self.store.turn_result
        failures = []
        StorageBusy = self._StorageBusy

        def flaky(owner, identity):
            if not failures:
                failures.append(identity)
                raise StorageBusy("synthetic lock")
            return original(owner, identity)

        with patch.object(self.store, "turn_result", side_effect=flaky):
            result = await asyncio.wait_for(self.runtime.wait("owner", turn_id, timeout=5), 5)
        self.assertEqual(len(failures), 1)
        self.assertEqual(result["reply"], "synthetic committed reply")
        self.assertEqual(self.store.request("owner", "request-1")["operation"]["status"], "completed")

    async def test_wait_keeps_polling_through_a_lock_that_never_clears(self):
        with patch.object(self.store, "turn_result", side_effect=self._StorageBusy("synthetic lock")):
            with self.assertLogs("services.chat.chat_runtime", level="WARNING") as logs:
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(
                        self.runtime.wait("owner", "missing-turn", timeout=0.3), 5
                    )
        self.assertGreaterEqual(len(logs.records), 1)

    async def test_wait_still_raises_chat_failed_for_terminal_turns(self):
        now = self.store.clock()
        for status in ("failed", "cancelled"):
            with self.subTest(status=status):
                turn = {"status": status, "job_status": "pending", "deadline": now + 600,
                        "result": None, "failure_category": "storage"}
                with patch.object(self.store, "turn_result", return_value=turn):
                    with self.assertRaises(ChatFailed) as caught:
                        await self.runtime.wait("owner", "turn-id", timeout=1)
                self.assertEqual(caught.exception.category, "storage")


if __name__ == "__main__":
    unittest.main()
