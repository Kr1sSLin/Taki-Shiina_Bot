"""Post-acceptance storage lock contention must never be reported as a chat failure."""

import asyncio
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from support.runtime_fixture import ensure_ws_api_env

ensure_ws_api_env()
from entrypoints import ws_api
from services.chat_store.async_storage import gamification_call
from services.chat.chat_runtime import ChatRuntime
from services.contracts import ChatCommand
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.reliable_chat_store import ReliableChatStore
from services.chat_store.file_lock import acquire_file_lock, release_file_lock
from support.gamification_fixture import TEST_USER, make_rig
from fastapi import WebSocketDisconnect


class WsLockErrorTest(unittest.IsolatedAsyncioTestCase):
    """防抖 worker 重放已持久化批次时的锁忙，不能变成 bot.error。"""

    async def asyncSetUp(self):
        self.user = "lock-timeout-test"
        self.buffer = {self.user: [{"requestId": "req", "content": "hello"}]}
        self.buffer_patch = patch.object(ws_api, "message_buffer", self.buffer)
        self.buffer_patch.start()
        self.addCleanup(self.buffer_patch.stop)
        self.errors = AsyncMock()
        self.error_patch = patch.object(ws_api, "send_error", self.errors)
        self.error_patch.start()
        self.addCleanup(self.error_patch.stop)
        # 错误上报按 turn 去重；每个用例用同一批桩 turn_id，必须重置。
        ws_api._error_notices.clear()
        self.addCleanup(ws_api._error_notices.clear)

    def use_runtime(self, runtime):
        replacement = patch.object(ws_api, "get_reliable_runtime", return_value=runtime)
        replacement.start()
        self.addCleanup(replacement.stop)

    async def test_accept_lock_busy_after_receipt_does_not_report_failure(self):
        runtime = SimpleNamespace(
            accept=AsyncMock(side_effect=StorageBusy("private path")),
            ready=AsyncMock(),
            wait=AsyncMock(),
        )
        self.use_runtime(runtime)
        with self.assertLogs("ws_api", level="WARNING") as logs:
            await ws_api.process_buffered_messages(self.user)
        self.errors.assert_not_awaited()
        self.assertNotIn("private path", "\n".join(logs.output))
        self.assertNotIn(self.user, self.buffer)  # 批次已摘走，不会重复处理
        runtime.ready.assert_not_awaited()
        runtime.wait.assert_not_awaited()

    async def test_ready_lock_busy_after_receipt_does_not_report_failure(self):
        runtime = SimpleNamespace(
            accept=AsyncMock(return_value=[{"turn_id": "turn-1"}]),
            ready=AsyncMock(side_effect=StorageBusy("private path")),
            wait=AsyncMock(),
        )
        self.use_runtime(runtime)
        with self.assertLogs("ws_api", level="WARNING"):
            await ws_api.process_buffered_messages(self.user)
        self.errors.assert_not_awaited()
        runtime.wait.assert_not_awaited()

    async def test_wait_lock_busy_after_acceptance_does_not_report_failure(self):
        runtime = SimpleNamespace(
            accept=AsyncMock(return_value=[{"turn_id": "turn-1"}]),
            ready=AsyncMock(),
            wait=AsyncMock(side_effect=StorageBusy("private path")),
        )
        self.use_runtime(runtime)
        with self.assertLogs("ws_api", level="WARNING"):
            await ws_api.process_buffered_messages(self.user)
        self.errors.assert_not_awaited()

    async def test_permission_denied_still_reports_service_unavailable(self):
        runtime = SimpleNamespace(
            accept=AsyncMock(side_effect=PermissionDenied("restored permissions must be verified before business writes")),
            ready=AsyncMock(),
            wait=AsyncMock(),
        )
        self.use_runtime(runtime)
        await ws_api.process_buffered_messages(self.user)
        self.errors.assert_awaited_once()
        args = self.errors.await_args.args
        self.assertEqual(args[1], "SERVICE_UNAVAILABLE")
        self.assertNotIn("restored permissions", args[2])

    async def test_version_conflict_still_reports_request_conflict(self):
        runtime = SimpleNamespace(
            accept=AsyncMock(side_effect=VersionConflict("request identity reused for different input")),
            ready=AsyncMock(),
            wait=AsyncMock(),
        )
        self.use_runtime(runtime)
        await ws_api.process_buffered_messages(self.user)
        self.errors.assert_awaited_once()
        self.assertEqual(self.errors.await_args.args[1], "REQUEST_CONFLICT")

    async def test_wait_timeout_keeps_processing_turn_pending(self):
        runtime = SimpleNamespace(
            accept=AsyncMock(return_value=[{"turn_id": "turn-1"}]),
            ready=AsyncMock(),
            wait=AsyncMock(side_effect=TimeoutError("late")),
            request=AsyncMock(return_value={"operation": {"status": "processing"}}),
        )
        self.use_runtime(runtime)
        await ws_api.process_buffered_messages(self.user)
        self.errors.assert_not_awaited()
        runtime.request.assert_awaited_once_with(self.user, "req")

    async def test_split_batch_only_reports_failure_for_the_failed_turn(self):
        self.buffer[self.user].append({"requestId": "other", "content": "还有一条"})
        operation = {"status": "failed", "requestIds": ["req"], "recoveryAction": "resend_new_request"}
        runtime = SimpleNamespace(
            accept=AsyncMock(side_effect=[[{"turn_id": "turn-1"}], [{"turn_id": "turn-2"}]]),
            ready=AsyncMock(),
            wait=AsyncMock(side_effect=[TimeoutError("late"), None]),
            request=AsyncMock(return_value={"operation": operation}),
        )
        self.use_runtime(runtime)
        await ws_api.process_buffered_messages(self.user)
        runtime.request.assert_awaited_once_with(self.user, "req")
        self.errors.assert_awaited_once_with(self.user, "CHAT_RETRY", "本批次处理失败，请重新发送", "req", ["req"], operation)

    async def test_expired_budget_reports_poll_status_instead_of_resend(self):
        # 预算过期但 turn/job 未终态：客户端应继续轮询，不能被提示「请重新发送」。
        operation = {"status": "expired", "requestIds": ["req"], "retryable": True,
                     "recoveryAction": "poll_status", "failureCategory": None}
        runtime = SimpleNamespace(
            accept=AsyncMock(return_value=[{"turn_id": "turn-1"}]),
            ready=AsyncMock(),
            wait=AsyncMock(side_effect=TimeoutError("late")),
            request=AsyncMock(return_value={"operation": operation}),
        )
        self.use_runtime(runtime)
        await ws_api.process_buffered_messages(self.user)
        self.errors.assert_awaited_once()
        args = self.errors.await_args.args
        self.assertEqual(args[1], "AI_TIMEOUT")
        self.assertEqual(args[3], "req")
        self.assertEqual(args[5], operation)

    async def test_budget_failure_message_is_actionable(self):
        operation = {"status": "failed", "requestIds": ["req"], "recoveryAction": "resend_new_request",
                     "failureCategory": "budget", "retryable": False}
        runtime = SimpleNamespace(
            accept=AsyncMock(return_value=[{"turn_id": "turn-1"}]),
            ready=AsyncMock(),
            wait=AsyncMock(side_effect=TimeoutError("late")),
            request=AsyncMock(return_value={"operation": operation}),
        )
        self.use_runtime(runtime)
        await ws_api.process_buffered_messages(self.user)
        args = self.errors.await_args.args
        self.assertEqual(args[1], "CHAT_RETRY")
        self.assertIn("分成一条一条发", args[2])
        self.assertNotIn("重新发送", args[2])

    async def test_same_turn_terminal_error_is_reported_once(self):
        # 用户在生成中再发一条会多开一次 flush，两个 waiter 不应各发一帧错误。
        operation = {"status": "failed", "requestIds": ["req"], "recoveryAction": "resend_new_request",
                     "failureCategory": "budget"}
        runtime = SimpleNamespace(
            wait=AsyncMock(side_effect=TimeoutError("late")),
            request=AsyncMock(return_value={"operation": operation}),
        )
        for _ in range(3):
            await ws_api._wait_for_ws_turn(runtime, self.user, "turn-dup", ["req"])
        self.errors.assert_awaited_once()
        self.assertEqual(runtime.request.await_count, 3)

    async def test_pending_notice_can_be_upgraded_by_terminal_error(self):
        expired = {"status": "expired", "requestIds": ["req"], "retryable": True,
                   "recoveryAction": "poll_status", "failureCategory": None}
        failed = {"status": "failed", "requestIds": ["req"], "retryable": False,
                  "recoveryAction": "resend_new_request", "failureCategory": "rejected"}
        runtime = SimpleNamespace(wait=AsyncMock(side_effect=TimeoutError("late")),
                                  request=AsyncMock(side_effect=[{"operation": expired}, {"operation": failed}]))
        await ws_api._wait_for_ws_turn(runtime, self.user, "turn-upgrade", ["req"])
        await ws_api._wait_for_ws_turn(runtime, self.user, "turn-upgrade", ["req"])
        codes = [call.args[1] for call in self.errors.await_args_list]
        self.assertEqual(codes, ["AI_TIMEOUT", "CHAT_RETRY"])


class WsTransientLockRecoveryTest(unittest.IsolatedAsyncioTestCase):
    """真实 SQL/worker 链路：wait 撞一次锁忙后应重试并正常完成。"""

    async def asyncSetUp(self):
        self.user = "transient-lock-user"
        ws_api._error_notices.clear()
        self.addCleanup(ws_api._error_notices.clear)
        temp = tempfile.TemporaryDirectory(prefix="tks-ws-transient-lock-")
        self.addCleanup(temp.cleanup)
        self.store = ReliableChatStore(
            os.path.join(temp.name, "foundation.sqlite3"),
            DomainCipher(b"a" * 32),
            busy_timeout=1,
        )
        self.delivered = asyncio.Event()
        self.deliveries = []

        async def generate(snapshot, _store):
            return {"reply": "synthetic committed reply", "model": "synthetic", "usage": {"totalTokens": 1}}

        async def extract(_text):
            return []

        async def deliver(item):
            self.deliveries.append(item)
            self.delivered.set()

        self.runtime = ChatRuntime(self.store, generate, extract, deliver, poll_interval=0.005)
        for worker in self.runtime.workers:
            worker.retry_delay = 0.01
        self.addAsyncCleanup(self.runtime.stop)
        self.buffer = {self.user: [{"requestId": "req", "clientMessageId": "req", "deviceId": "ws", "content": "hello"}]}
        self.errors = AsyncMock()
        self.ws_state = SimpleNamespace(last_activity={}, last_bot_response_time={})
        for name, value in (
            ("get_reliable_runtime", lambda: self.runtime),
            ("message_buffer", self.buffer),
            ("send_error", self.errors),
            ("state", self.ws_state),
        ):
            replacement = patch.object(ws_api, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)

    async def test_transient_wait_lock_busy_recovers_and_completes(self):
        original = self.store.turn_result
        failures = []

        def flaky(owner, turn_id):
            if not failures:
                failures.append(turn_id)
                raise StorageBusy("synthetic lock")
            return original(owner, turn_id)

        with patch.object(self.store, "turn_result", side_effect=flaky):
            await asyncio.wait_for(ws_api.process_buffered_messages(self.user), 5)

        self.assertEqual(len(failures), 1)  # wait 明确撞过一次锁忙并恢复
        self.errors.assert_not_awaited()
        self.assertIn(self.user, self.ws_state.last_activity)
        self.assertEqual(self.store.request(self.user, "req")["operation"]["status"], "completed")
        self.assertTrue(await asyncio.wait_for(self.delivered.wait(), 5))
        self.assertTrue(self.deliveries)
        self.assertEqual(self.deliveries[0]["result"]["requestIds"], ["req"])


class SyntheticSocket:
    headers = {}
    query_params = {}

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()

    async def accept(self):
        pass

    async def receive_text(self):
        frame = await self.incoming.get()
        if frame is None:
            raise WebSocketDisconnect()
        return frame

    async def send_text(self, raw):
        self.outgoing.put_nowait(json.loads(raw))


class WsFrameTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sockets = [SyntheticSocket(), SyntheticSocket()]
        self.auth = patch.object(ws_api, "_resolve_ws_context", return_value=SimpleNamespace(user_id=TEST_USER, device_id="synthetic"))
        self.auth.start()
        self.addCleanup(self.auth.stop)
        self.connections = patch.object(ws_api, "ACTIVE_CONNECTIONS", {})
        self.connections.start()
        self.addCleanup(self.connections.stop)
        self.tasks = [asyncio.create_task(ws_api.websocket_chat(socket)) for socket in self.sockets]
        await asyncio.sleep(0)

    async def asyncTearDown(self):
        for socket in self.sockets:
            socket.incoming.put_nowait(None)
        await asyncio.gather(*self.tasks)

    async def frame(self, frame):
        self.sockets[1].incoming.put_nowait(json.dumps(frame))
        result = await asyncio.wait_for(self.sockets[1].outgoing.get(), 1)
        self.assertTrue(self.sockets[0].outgoing.empty())
        return result

    async def test_ping_is_connection_local_and_preserves_legacy_shapes(self):
        samples = json.loads((Path(__file__).resolve().parents[2] / "design/foundation-protocol-samples.json").read_text(encoding="utf-8"))["heartbeat"]
        for frame, echo in ((samples["legacyPing"], 123),
                            (samples["ping"], 123),
                            ({"type": "ping", "timestamp": 0, "payload": {"timestamp": 0}}, 0),
                            ({"type": "ping"}, None)):
            with self.subTest(frame=frame):
                pong = await self.frame(frame)
                self.assertEqual(pong["type"], "pong")
                self.assertIsInstance(pong["timestamp"], int)
                self.assertNotIn("payload", pong)
                self.assertEqual(pong.get("pingTimestamp"), echo)

    async def test_bad_frames_are_local_and_do_not_close_the_connection(self):
        self.sockets[1].incoming.put_nowait("{broken")
        malformed = await asyncio.wait_for(self.sockets[1].outgoing.get(), 1)
        self.assertEqual(malformed["payload"]["errorCode"], "INVALID_JSON")
        self.assertTrue(self.sockets[0].outgoing.empty())
        frames = [[], None, "private-marker", {"type": []}, {}, {"type": "ping", "payload": []},
                  {"type": "chat.message", "requestId": []},
                  {"type": "chat.message", "payload": {"clientMessageId": {}}},
                  {"type": "chat.message", "payload": {"content": 123}},
                  {"type": "ping", "timestamp": True}, {"type": "ping", "timestamp": "123"},
                  {"type": "ping", "timestamp": float("nan")},
                  {"type": "ping", "timestamp": 1, "payload": {"timestamp": 2}}]
        for value in frames:
            with self.subTest(frame=value):
                error = await self.frame(value)
                self.assertEqual(error["payload"]["errorCode"], "INVALID_JSON")
                self.assertNotIn("private-marker", json.dumps(error))
                self.assertEqual((await self.frame({"type": "ping"}))["type"], "pong")
        error = await self.frame({"type": "chat.message", "payload": {"content": "   "}})
        self.assertEqual(error["payload"]["errorCode"], "EMPTY_MESSAGE")
        self.assertEqual((await self.frame({"type": "unknown"}))["payload"]["errorCode"], "UNKNOWN_TYPE")

    async def test_points_file_lock_for_two_seconds_does_not_block_ping(self):
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=3))
        temp, rig = make_rig()
        with temp:
            held = threading.Event()
            def hold():
                fd = os.open(rig.gamification.points_store._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    acquire_file_lock(fd, exclusive=True, timeout=1)
                    held.set()
                    time.sleep(2)
                finally:
                    release_file_lock(fd)
                    os.close(fd)
            holder = asyncio.create_task(asyncio.to_thread(hold))
            self.assertTrue(await asyncio.to_thread(held.wait, 1))
            queries = [asyncio.create_task(gamification_call(rig.gamification.get_points_overview, TEST_USER)) for _ in range(8)]
            query = queries[0]
            await asyncio.sleep(0.02)
            self.assertFalse(query.done())
            start = time.perf_counter()
            pong = await self.frame({"type": "ping", "timestamp": 789})
            rtt = time.perf_counter() - start
            loop_start = time.perf_counter()
            await asyncio.sleep(0.01)
            lag = max(0, time.perf_counter() - loop_start - 0.01)
            print(f"P3 A3: Windows, points file lock=2s, ping RTT={rtt*1000:.2f}ms, loop lag={lag*1000:.2f}ms")
            self.assertEqual(pong["pingTimestamp"], 789)
            self.assertLess(rtt, 0.2)
            self.assertTrue(await asyncio.wait_for(asyncio.to_thread(lambda: True), 0.2))
            await holder
            self.assertTrue(all(value["balance"] >= 0 for value in await asyncio.gather(*queries)))
