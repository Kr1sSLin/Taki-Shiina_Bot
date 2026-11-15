"""ChatRuntime transient storage-lock retries for accept/ready/wait."""
import asyncio
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from services import chat_runtime as chat_runtime_module
from services.chat_runtime import ChatFailed, ChatRuntime
from services.contracts import ChatCommand
from services.domain_cipher import DomainCipher
from services.foundation_store import StorageBusy
from services.reliable_chat_store import ReliableChatStore
from services.vision_limits import VisionTimeout


class ChatRuntimeLockRetryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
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
        with patch.object(chat_runtime_module, "ACCEPT_RETRY_SECONDS", 0.05), \
                patch.object(self.store, "accept", side_effect=StorageBusy("synthetic lock")):
            with self.assertRaises(StorageBusy):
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
        with patch.object(self.store, "turn_result", side_effect=StorageBusy("synthetic lock")):
            # 隐私日志边界会把消息文本改写为 event=...；这里只要求确实告警过，
            # 关键是超时仍以 TimeoutError 表达而不是把 StorageBusy 抛给调用方。
            with self.assertLogs("services.chat_runtime", level="WARNING") as logs:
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
