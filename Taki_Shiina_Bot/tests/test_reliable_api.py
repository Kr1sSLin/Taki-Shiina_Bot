"""Real HTTP/WS adapter calls over isolated SQL and synthetic async handlers."""
import asyncio
import base64
from contextlib import closing
from copy import deepcopy
from io import BytesIO
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from PIL import Image

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from support.runtime_fixture import checker_response, ensure_ws_api_env

ensure_ws_api_env()

from entrypoints import http_api
from entrypoints import ws_api
from core.app_state import AppState
from core.auth_utils import create_access_token
from fastapi import WebSocketDisconnect
from services.chat.chat_runtime import ChatRuntime
from services.contracts import ChatCommand, Domain
from services.chat_store.domain_cipher import DomainCipher
from services.reliable_chat_store import ReliableChatStore
from services.chat import vision_generation
from services.chat.input_budget import ModelBudgetExceeded
from starlette.requests import Request


class SyntheticSocket:
    def __init__(self, token, messages):
        self.headers = {"authorization": "Bearer " + token}
        self.query_params = {}
        self.messages = list(messages)
        self.sent = []
        self.accepted = False

    async def accept(self, **_kwargs):
        self.accepted = True

    async def receive_text(self):
        if self.messages:
            return json.dumps(self.messages.pop(0))
        raise WebSocketDisconnect()

    async def send_text(self, value):
        self.sent.append(json.loads(value))

    async def close(self, **_kwargs):
        pass


class ReliableApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-reliable-api-")
        self.addCleanup(self.temp.cleanup)
        self.path = str(pathlib.Path(self.temp.name) / "foundation.sqlite3")
        self.cipher = DomainCipher(b"a" * 32)
        self.store = ReliableChatStore(self.path, self.cipher, busy_timeout=1)
        self.model_calls, self.extractions, self.frames = [], [], []
        self.started, self.release, self.delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.release.set()
        self.runtime = self.new_runtime()
        self.runtimes = [self.runtime]
        self.token = create_access_token("authenticated-owner", "http-device", "synthetic-jwt-secret", 3600)
        self.ws_token = create_access_token("authenticated-owner", "ws-device", "synthetic-jwt-secret", 3600)
        shared_state = AppState(history_file=str(pathlib.Path(self.temp.name) / "unused-history.json"))
        self.real_broadcast = ws_api.broadcast_json
        replacements = (
            (http_api, "get_reliable_runtime", lambda: self.runtime),
            (ws_api, "get_reliable_runtime", lambda: self.runtime),
            (http_api, "state", shared_state),
            (ws_api, "state", shared_state),
            (ws_api, "message_buffer", {}),
            (ws_api, "ACTIVE_CONNECTIONS", {}),
            (http_api, "_load_timeline_async", AsyncMock(return_value=[])),
            (http_api, "_load_memory_timeline_async", AsyncMock(return_value=[])),
            (ws_api, "broadcast_json", AsyncMock(side_effect=self.capture_frame)),
            (ws_api, "record_chat_activity", AsyncMock()),
        )
        for module, name, value in replacements:
            self.replace(module, name, value)
        for module in (http_api, ws_api):
            for name, value in (("AUTH_JWT_SECRET", "synthetic-jwt-secret"), ("DEVICE_ALLOWLIST", {}), ("DEVICE_TOKEN_MAP", {}), ("BOT_HTTP_TOKEN", ""), ("BOT_WS_TOKEN", "")):
                self.replace(module, name, value)

    def replace(self, module, name, value):
        replacement = patch.object(module, name, value)
        replacement.start()
        self.addCleanup(replacement.stop)

    async def asyncTearDown(self):
        self.release.set()
        await asyncio.gather(*(runtime.stop() for runtime in self.runtimes))

    def new_runtime(self):
        runtime = ChatRuntime(self.store, self.generate, self.extract, ws_api.deliver_reliable, poll_interval=0.005)
        for worker in runtime.workers:
            worker.retry_delay = 0.01
        return runtime

    async def generate(self, snapshot, _store):
        self.model_calls.append(deepcopy(snapshot))
        self.started.set()
        await self.release.wait()
        return {"reply": "synthetic committed reply", "model": "synthetic", "usage": {"totalTokens": 1}}

    async def extract(self, text):
        self.extractions.append(text)
        return []

    async def test_memory_permission_api_uses_authenticated_owner_and_revision(self):
        self.store.put_fact("authenticated-owner", "private-fact", Domain.USER_FACT,
                            {"text": "synthetic memory", "enabled": True}, expected_revision=0)
        first = await http_api.memory_permission("private-fact", http_api.MemoryPermissionRequest(enabled=False, expectedRevision=1),
                                                 self.request(), authorization="Bearer " + self.token)
        self.assertEqual(self.body(first)["data"]["modelPermission"], "blocked")
        detail = await http_api.memory_fact_detail("private-fact", self.request(), authorization="Bearer " + self.token)
        self.assertEqual(detail.headers["cache-control"], "no-store")
        self.assertEqual(self.body(detail)["data"]["permissionVersion"], 2)
        stale = await http_api.memory_permission("private-fact", http_api.MemoryPermissionRequest(enabled=True, expectedRevision=1),
                                                 self.request(), authorization="Bearer " + self.token)
        self.assertEqual(stale.status_code, 409)
        other = create_access_token("other-owner", "device", "synthetic-jwt-secret", 3600)
        denied = await http_api.memory_permission("private-fact", http_api.MemoryPermissionRequest(enabled=True, expectedRevision=2),
                                                  self.request(), authorization="Bearer " + other)
        self.assertEqual(denied.status_code, 403)
        denied_detail = await http_api.memory_fact_detail("private-fact", self.request(), authorization="Bearer " + other)
        self.assertEqual(denied_detail.status_code, 403)

    async def test_unicode_thresholds_and_body_budget_reject_without_business_effects(self):
        for index, unit in enumerate(("中", "😀", "e\u0301")):
            allowed = unit * (8000 // len(unit))
            response = await self.http_chat(f"boundary-{index}", text=allowed)
            self.assertEqual(response.status_code, 200)
            await self.wait_for_jobs()
            before = self.counts()
            response = await self.http_chat(f"over-{index}", text=allowed + "中")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.body(response)["data"]["recoveryAction"], "edit_input")
            with patch.object(ws_api, "schedule_debounce"), patch.object(ws_api, "record_chat_activity") as activity:
                socket = SyntheticSocket(self.ws_token, [{"type": "chat.message", "requestId": f"ws-over-{index}", "payload": {"content": allowed + "中"}}])
                await ws_api.websocket_chat(socket)
                self.assertEqual(socket.sent[-1]["payload"]["recoveryAction"], "edit_input")
                self.assertEqual(socket.sent[-1]["payload"]["errorCode"], "INPUT_TOO_LONG")
                activity.assert_not_called()
            self.assertEqual(self.counts(), before)
        request = self.request()
        request.state.body_size = 65537
        response = await http_api.chat(self.payload("body", text="合规正文"), request, authorization="Bearer " + self.token)
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.store.request("authenticated-owner", "body"))
        with patch("services.chat.input_budget.TEXT_CODEPOINTS", 1):
            replay = await self.http_chat("boundary-0", text="中" * 8000)
            self.assertEqual(replay.status_code, 200)

    async def test_management_correction_api_scopes_owner_and_conflicts(self):
        self.store.put_fact("authenticated-owner", "correctable", Domain.USER_FACT,
                            {"text": "用户喜欢咖啡", "enabled": True}, expected_revision=0)
        payload = http_api.MemoryCorrectionRequest(content="用户喜欢茶", expectedRevision=1, operationId="ui-correction-1")
        other = create_access_token("other-owner", "device", "synthetic-jwt-secret", 3600)
        denied = await http_api.memory_correction("correctable", payload, self.request(), authorization="Bearer " + other)
        self.assertEqual(denied.status_code, 403)
        first = await http_api.memory_correction("correctable", payload, self.request(), authorization="Bearer " + self.token)
        self.assertEqual(self.body(first)["data"]["revision"], 2)
        self.assertEqual(first.headers["cache-control"], "no-store")
        replay = await http_api.memory_correction("correctable", payload, self.request(), authorization="Bearer " + self.token)
        self.assertEqual(self.body(replay)["data"]["revision"], 2)
        stale = await http_api.memory_correction("correctable", http_api.MemoryCorrectionRequest(
            content="用户喜欢水", expectedRevision=1, operationId="ui-correction-2"),
            self.request(), authorization="Bearer " + self.token)
        self.assertEqual(stale.status_code, 409)
        detail = await http_api.memory_fact_detail("correctable", self.request(), authorization="Bearer " + self.token)
        self.assertEqual(self.body(detail)["data"]["content"], "用户喜欢茶")

    async def test_runtime_commits_extraction_before_reply_context_is_built(self):
        item = {"text": "用户今天感冒", "evidence": "我今天感冒了", "subject": "user", "assertion": "explicit", "temporal_type": "current_state", "temporal_validity": {"from": None, "until": self.store.clock()+3600, "expression": "今天", "timezone": "Asia/Shanghai", "precision": "day"}}
        async def extract(_text):
            await asyncio.sleep(0.02)
            return [item]
        async def generate(snapshot, store):
            refs = store.prepare_memories(snapshot, "感冒")
            self.assertEqual(refs[0]["weight"], 6)
            return {"reply": "本轮已经可以用这条正式记忆"}
        self.runtime.extractor, self.runtime.generator = extract, generate
        with patch.dict("os.environ", {"MEMORY_FIRST_ENABLED": "1"}):
            response = await self.http_chat("promotion", text="我今天感冒了")
        self.assertEqual(self.body(response)["code"], 0)
        fact = self.store.select_memories("authenticated-owner", "感冒")[0]
        self.assertEqual(fact["weight"], 6)

    async def capture_frame(self, owner, frame):
        self.frames.append((owner, deepcopy(frame)))
        if frame.get("type") == "chat.reply.stream":
            self.delivered.set()
        return 1

    def request(self):
        request = Request({"type": "http", "method": "POST", "path": "/api/v1/chat", "headers": []})
        request.state.trace_id = "synthetic-trace"
        return request

    def payload(self, identity="shared-request", *, text="synthetic input"):
        return http_api.ChatRequest(requestId=identity, clientMessageId=identity, userId="spoofed-owner", message=text)

    async def http_chat(self, identity="shared-request", *, text="synthetic input"):
        return await http_api.chat(self.payload(identity, text=text), self.request(), authorization="Bearer " + self.token)

    def body(self, response):
        return json.loads(response.body) if hasattr(response, "body") else response

    def counts(self):
        with closing(sqlite3.connect(self.path)) as conn:
            return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("requests", "chat_turns", "chat_messages", "events", "outbox")}

    async def wait_for_jobs(self):
        async def settled():
            while True:
                with closing(sqlite3.connect(self.path)) as conn:
                    count = conn.execute("SELECT COUNT(*) FROM jobs WHERE status NOT IN ('succeeded','failed','cancelled')").fetchone()[0]
                if not count:
                    return
                await asyncio.sleep(0.005)
        await asyncio.wait_for(settled(), timeout=3)

    def queue_ws(self, identity="shared-request", *, text="synthetic input"):
        ws_api.message_buffer["authenticated-owner"] = [{"requestId": identity, "clientMessageId": identity, "deviceId": "ws-device", "content": text, "images": []}]

    async def test_same_request_concurrent_http_ws_commits_and_delivers_one_result(self):
        self.release.clear()
        http_task = asyncio.create_task(self.http_chat())
        await asyncio.wait_for(self.started.wait(), 2)
        self.queue_ws()
        ws_task = asyncio.create_task(ws_api.process_buffered_messages("authenticated-owner"))
        await asyncio.sleep(0.03)
        self.assertFalse(http_task.done())
        self.assertFalse(ws_task.done())
        self.assertEqual(self.frames, [], "unfinished model drafts must not reach clients")
        self.release.set()
        response, _ = await asyncio.wait_for(asyncio.gather(http_task, ws_task), 3)
        self.assertEqual(response.status_code, 200)
        await self.wait_for_jobs()
        self.assertEqual((len(self.model_calls), len(self.extractions)), (1, 1))
        self.assertEqual(self.counts(), {"requests": 1, "chat_turns": 1, "chat_messages": 2, "events": 1, "outbox": 1})
        with closing(sqlite3.connect(self.path)) as conn:
            kinds = [self.cipher.decrypt(Domain.JOB, row["owner"], row["id"], row["body"])["kind"] for row in self._job_rows(conn)]
        self.assertEqual(sorted(kinds), ["chat", "deliver", "extract"])
        final_frames = [frame for _, frame in self.frames if frame["type"] == "chat.reply.stream"]
        self.assertEqual(len(final_frames), 1)
        self.assertTrue(final_frames[0]["payload"]["done"])
        self.assertEqual(final_frames[0]["payload"]["delta"], "")
        self.assertEqual(final_frames[0]["payload"]["messageId"], self.body(response)["data"]["messageId"])

    async def test_http_worker_leaves_delivery_for_live_ws_worker(self):
        receipt = self.store.accept([ChatCommand("authenticated-owner", "dispatch", "dispatch", "device", "synthetic input")])[0]
        extraction = self.store.claim(kinds={"extract"})
        self.store.commit_extraction(extraction, [])
        job = self.store.claim(kinds={"chat"})
        result = self.store.commit_reply(job, self.store.begin_turn(job), {"reply": "synthetic reply"})
        http_store = ReliableChatStore(self.path, self.cipher)
        http_runtime = ChatRuntime(http_store, self.generate, self.extract, http_api._no_live_delivery)
        self.assertNotIn("deliver", http_runtime.workers[0].handlers)
        self.assertFalse(await http_runtime.workers[0].run_once())
        delivered = []
        async def send(item):
            delivered.append(item)
        send.available = lambda owner: True
        send.claim_available = send.available
        ws_store = ReliableChatStore(self.path, self.cipher)
        ws_runtime = ChatRuntime(ws_store, self.generate, self.extract, send)
        ChatRuntime(ws_store, self.generate, self.extract, http_api._no_live_delivery)
        self.assertTrue(await ws_runtime.workers[0].run_once())
        self.assertEqual(delivered[0]["result"]["messageId"], result["messageId"])
        self.assertEqual(ws_store.turn_result("authenticated-owner", receipt["turn_id"])["status"], "completed")

    async def test_history_skips_cancelled_greeting_but_keeps_failed_user_operation(self):
        owner = "authenticated-owner"
        self.store.accept([ChatCommand(owner, "completed", "completed", "device", "已完成")])
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        job = self.store.claim(kinds={"chat"})
        reply = self.store.commit_reply(job, self.store.begin_turn(job), {"reply": "已保存回复"})
        self.store.mark_dispatched(owner, reply)
        failed = self.store.accept([ChatCommand(owner, "failed", "failed", "device", "失败请求")])[0]
        self.store.cancel(owner, failed["turn_id"])
        key = self.cipher.index("owner", owner)
        with self.store._transaction() as conn:
            body = self.cipher.encrypt(Domain.DERIVED, key, "greeting", {
                "owner": owner, "proactive": True, "greeting": True, "sources": []
            })
            now = self.store.clock()
            conn.execute("INSERT INTO chat_turns VALUES (?,?,'cancelled',1,?,?,?)", ("greeting", key, now, now, body))

        async def history(**params):
            response = await http_api.chat_history(self.request(), authorization="Bearer " + self.token, **params)
            envelope = self.body(response)
            self.assertEqual(envelope["code"], 0)
            page = envelope["data"]
            self.assertEqual([item["requestIds"] for item in page["operations"]], [["failed"]])
            return page

        expected = ["completed", reply["messageId"]]
        self.assertEqual([item["messageId"] for item in (await history())["items"]], expected)
        first = await history(cursor="start", limit=1)
        self.assertTrue(first["hasMore"])
        second = await history(cursor=first["nextCursor"], limit=1)
        self.assertFalse(second["hasMore"])
        self.assertEqual(first["datasetGeneration"], second["datasetGeneration"])
        self.assertEqual([item["messageId"] for item in first["items"] + second["items"]], expected)

        with self.store._transaction() as conn:
            turn, body = self.store._turn(conn, failed["turn_id"])
            del body["job_id"]
            self.store._save_turn(conn, turn, body)
        with self.assertLogs("services.reliable_chat_store", "WARNING") as logs:
            response = await http_api.chat_history(self.request(), authorization="Bearer " + self.token)
        self.assertEqual(response.status_code, 500)
        self.assertIn("reason=missing_required_field", logs.records[0].getMessage())

    async def test_unsolicited_delivery_without_request_id_reuses_message_identity(self):
        for kind in ("greeting", "proactive"):
            with self.subTest(kind=kind):
                result = {
                    "messageKind": kind, "greetingScenario": "morning", "topicId": "topic-" + kind,
                    "messageId": "message-" + kind, "eventId": "event-" + kind,
                    "deliveryId": "delivery-" + kind, "requestIds": [], "reply": "早。", "timestamp": 1
                }
                delivery = {"owner": "authenticated-owner", "target": "chat", "result": result}
                with patch.object(ws_api, "broadcast_json", AsyncMock(return_value=0)):
                    with self.assertRaises(ConnectionError):
                        await ws_api.deliver_reliable(delivery)
                await ws_api.deliver_reliable(delivery)
                await ws_api.deliver_reliable(delivery)
                frame = self.frames[-1][1]
                self.assertEqual(frame, self.frames[-2][1])
                self.assertNotIn("requestId", frame)
                for key in ("messageKind", "messageId", "eventId", "deliveryId", "requestIds"):
                    self.assertEqual(frame["payload"][key], result[key])

    async def test_two_messages_finish_without_overlapping_same_owner_extractions(self):
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def extract(text):
            calls.append(text)
            if len(calls) == 1:
                started.set()
                await release.wait()
            return []
        self.runtime.extractor = extract
        commands = [ChatCommand("authenticated-owner", f"batch-{i}", f"batch-{i}", "device", f"synthetic-{i}") for i in range(2)]
        with patch.dict("os.environ", {"MEMORY_COLLECTION_ENABLED": "1", "MEMORY_FIRST_ENABLED": "1"}):
            receipts = await self.runtime.accept(commands, merge_pending=True)
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.sleep(0.05)
                self.assertEqual(len(calls), 1)
            finally:
                release.set()
            result = await self.runtime.wait("authenticated-owner", receipts[0]["turn_id"], timeout=5)
        self.assertEqual(calls, ["synthetic-0", "synthetic-1"])
        self.assertEqual(set(result["requestIds"]), {"batch-0", "batch-1"})
        self.assertEqual([self.store.request("authenticated-owner", command.request_id)["operation"]["status"] for command in commands], ["completed", "completed"])

    async def test_saved_result_does_not_wait_for_slow_live_delivery(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def slow_delivery(item):
            started.set()
            await release.wait()
        self.runtime.configure_delivery(slow_delivery)
        command = ChatCommand("authenticated-owner", "slow-live", "slow-live", "device", "synthetic input")
        task = asyncio.create_task(self.runtime.submit([command], timeout=2))
        try:
            await asyncio.wait_for(started.wait(), 2)
            result = await asyncio.wait_for(task, 0.5)
            self.assertEqual(result[0]["requestIds"], ["slow-live"])
        finally:
            release.set()

    async def test_disconnect_during_delivery_waits_without_spending_attempt(self):
        self.store.accept([ChatCommand("authenticated-owner", "offline", "offline", "device", "synthetic input")])
        extraction = self.store.claim(kinds={"extract"})
        self.store.commit_extraction(extraction, [])
        job = self.store.claim(kinds={"chat"})
        result = self.store.commit_reply(job, self.store.begin_turn(job), {"reply": "synthetic reply"})
        delivered, online = [], [True]
        async def send(item):
            if not delivered:
                delivered.append(None)
                online[0] = False
                raise ConnectionError("synthetic disconnect")
            delivered.append(item["result"]["messageId"])
        send.available = lambda owner: online[0]
        send.claim_available = send.available
        runtime = ChatRuntime(self.store, self.generate, self.extract, send)
        runtime.workers[0].retry_delay = 0
        self.assertTrue(await runtime.workers[0].run_once())
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT status, attempts FROM jobs WHERE id=(SELECT job_id FROM outbox WHERE event_id=?)", (result["eventId"],)).fetchone(), ("pending", 0))
        self.assertFalse(await runtime.workers[0].run_once())
        online[0] = True
        self.assertTrue(await runtime.workers[0].run_once())
        self.assertEqual(delivered[-1], result["messageId"])

    @staticmethod
    def _job_rows(conn):
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT id,owner,body FROM jobs").fetchall()

    async def test_http_authenticated_owner_overrides_payload_and_conflicts_are_409(self):
        response = await self.http_chat()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.model_calls[0]["owner"], "authenticated-owner")
        self.assertEqual(self.model_calls[0]["sources"][0]["owner"], "authenticated-owner")
        history = self.store.history("authenticated-owner")
        self.assertEqual(len(history), 2)
        self.assertTrue(all(item["userId"] == "authenticated-owner" for item in history))
        self.assertEqual(self.store.history("spoofed-owner"), [])
        conflict = await self.http_chat(text="changed input")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(len(self.model_calls), 1)

    async def test_reply_commit_failure_never_returns_success_or_publishes_draft(self):
        original = self.store._change

        def fail_after_outbox(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("synthetic disk failure after outbox")

        with patch.object(self.store, "_change", side_effect=fail_after_outbox):
            response = await asyncio.wait_for(self.http_chat(), 4)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.body(response)["data"]["status"], "failed")
        self.assertEqual(self.body(response)["data"]["recoveryAction"], "resend_new_request")
        status = await http_api.chat_request_status("shared-request", self.request(), authorization="Bearer " + self.token)
        self.assertEqual(status.status_code, 200)
        self.assertEqual(self.body(status)["data"]["requestIds"], ["shared-request"])
        other_token = create_access_token("other-owner", "device", "synthetic-jwt-secret", 3600)
        hidden = await http_api.chat_request_status("shared-request", self.request(), authorization="Bearer " + other_token)
        self.assertEqual(hidden.status_code, 404)
        self.assertEqual((self.counts()["chat_messages"], self.counts()["events"], self.counts()["outbox"]), (0, 0, 0))
        self.assertEqual(len(self.model_calls), 3)
        self.assertFalse(any(frame.get("type") == "chat.reply.stream" for _, frame in self.frames))

    async def test_retry_after_runtime_restart_replays_original_message_without_regeneration(self):
        first = await self.http_chat()
        await self.wait_for_jobs()
        original = self.body(first)["data"]
        await self.runtime.stop()
        self.store = ReliableChatStore(self.path, self.cipher, busy_timeout=1)
        self.runtime = self.new_runtime()
        self.runtimes.append(self.runtime)
        second = await self.http_chat()
        self.assertEqual(second.status_code, 200)
        replay = self.body(second)["data"]
        for identity in ("messageId", "eventId", "deliveryId"):
            self.assertEqual(replay[identity], original[identity])
        self.assertEqual((len(self.model_calls), len(self.extractions)), (1, 1))
        self.assertEqual(self.counts()["chat_messages"], 2)

    async def test_unverified_restore_is_503_for_http_and_unavailable_for_ws(self):
        self.store.mark_restored()
        response = await self.http_chat()
        self.assertEqual(response.status_code, 503)
        self.queue_ws()
        await ws_api.process_buffered_messages("authenticated-owner")
        errors = [frame for _, frame in self.frames if frame.get("type") == "bot.error"]
        self.assertEqual(errors[-1]["payload"]["errorCode"], "SERVICE_UNAVAILABLE")
        self.assertEqual(self.model_calls, [])
        self.assertEqual(self.counts()["requests"], 0)

    async def test_retired_legacy_paths_removed_and_disabled_runtime_fails_closed(self):
        self.assertFalse(hasattr(http_api, "_chat_turn"))
        self.assertFalse(hasattr(ws_api, "_process_buffered_messages"))
        self.assertFalse(hasattr(ws_api, "history_separator_scheduler"))

        json_before = set(pathlib.Path(self.temp.name).glob("*.json"))
        with patch.object(http_api, "get_reliable_runtime", return_value=None), \
             patch.object(ws_api, "get_reliable_runtime", return_value=None), \
             patch.object(http_api, "append_timeline", AsyncMock()) as http_timeline, \
             patch.object(ws_api, "append_timeline", AsyncMock()) as ws_timeline, \
             patch("services.chat_store.history_store.HistoryStore.save") as history_save, \
             patch("services.chat_store.timeline_store.TimelineStore.append_async", AsyncMock()) as timeline_append:
            response = await self.http_chat("disabled-http", text="停用态 HTTP 消息")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(self.body(response)["code"], 50301)

            socket = SyntheticSocket(
                self.ws_token,
                [{"type": "chat.message", "requestId": "disabled-ws", "payload": {"content": "停用态 WS 消息"}}],
            )
            await ws_api.websocket_chat(socket)
            ws_errors = [frame for frame in socket.sent if frame.get("type") == "bot.error"]
            self.assertTrue(ws_errors)
            self.assertEqual(ws_errors[-1]["requestId"], "disabled-ws")
            self.assertEqual(ws_errors[-1]["payload"]["errorCode"], "SERVICE_UNAVAILABLE")

            self.queue_ws("disabled-ws-buffered", text="停用态缓冲消息")
            await ws_api.process_buffered_messages("authenticated-owner")
            buffered_errors = [frame for _, frame in self.frames if frame.get("type") == "bot.error"]
            self.assertTrue(buffered_errors)
            self.assertEqual(buffered_errors[-1]["payload"]["errorCode"], "SERVICE_UNAVAILABLE")

            http_timeline.assert_not_awaited()
            ws_timeline.assert_not_awaited()
            history_save.assert_not_called()
            timeline_append.assert_not_awaited()
        self.assertEqual(self.model_calls, [])
        self.assertEqual(self.counts()["requests"], 0)
        self.assertEqual(ws_api.message_buffer, {})
        self.assertEqual(set(pathlib.Path(self.temp.name).glob("*.json")), json_before)

    async def test_restored_history_and_memory_endpoints_report_503(self):
        self.store.mark_restored()
        history = await http_api.chat_history(self.request(), authorization="Bearer " + self.token)
        facts = await http_api.memory_facts(self.request(), authorization="Bearer " + self.token)
        self.assertEqual(history.status_code, 503)
        self.assertEqual(facts.status_code, 503)

    async def test_sql_facts_are_visible_only_to_authenticated_owner_in_memory_api(self):
        self.store.put_fact("authenticated-owner", "own-fact", Domain.USER_FACT, {"text": "synthetic owned fact", "enabled": True}, expected_revision=0, targets=())
        self.store.put_fact("other-owner", "other-fact", Domain.USER_FACT, {"text": "synthetic other fact", "enabled": True}, expected_revision=0, targets=())
        response = await http_api.memory_facts(self.request(), userId="other-owner", authorization="Bearer " + self.token)
        items = self.body(response)["data"]["items"]
        self.assertEqual([item["factId"] for item in items], ["own-fact"])
        self.assertEqual(items[0]["fact"], "synthetic owned fact")

    async def test_actual_websocket_image_is_encrypted_then_replayed_from_original_source(self):
        picture = BytesIO()
        exif = Image.Exif()
        exif[270] = "synthetic EXIF GPS 12.345678,98.765432"
        Image.new("RGB", (2, 2), "white").save(picture, format="JPEG", exif=exif)
        original = picture.getvalue()
        encoded = base64.b64encode(original).decode("ascii")
        socket = SyntheticSocket(self.ws_token, [{"type": "chat.message", "requestId": "image-request", "payload": {"content": "", "userId": "spoofed-owner", "images": [{"mimeType": "image/jpeg", "dataBase64": encoded}]}}])
        with patch.object(ws_api, "GEMINI_API_KEY", "synthetic-key"), patch.object(ws_api, "schedule_debounce"):
            await ws_api.websocket_chat(socket)
        self.assertTrue(socket.accepted)
        self.assertEqual(self.counts()["requests"], 1)
        receipt = self.store.request("authenticated-owner", "image-request")
        image = receipt["source"]["metadata"]["images"][0]
        self.assertEqual(base64.b64decode(image["dataBase64"]), original)
        self.assertEqual(receipt["source"]["owner"], "authenticated-owner")
        self.assertNotIn(encoded.encode(), pathlib.Path(self.path).read_bytes())
        await self.runtime.ready("authenticated-owner", [receipt["turn_id"]])
        await asyncio.wait_for(ws_api.process_buffered_messages("authenticated-owner"), 3)
        await self.wait_for_jobs()
        self.assertEqual(len(self.model_calls), 1)
        self.assertEqual(self.model_calls[0]["sources"][0]["metadata"]["images"][0], image)
        self.assertEqual(self.extractions, [])
        final = [frame for _, frame in self.frames if frame["type"] == "chat.reply.stream"]
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0]["payload"]["contentType"], "image")

    async def test_image_base64_that_looks_like_gps_text_remains_byte_exact(self):
        picture = BytesIO()
        exif = Image.Exif()
        exif[270] = "synthetic EXIF GPS 12.345678,98.765432"
        Image.new("RGB", (2, 2), "white").save(picture, format="JPEG", exif=exif)
        original = picture.getvalue()
        original += b"\0" * (-len(original) % 3) + base64.b64decode("/GPS12/A")
        encoded = base64.b64encode(original).decode("ascii")
        self.assertTrue(encoded.endswith("/GPS12/A"))
        request = {"type": "chat.message", "requestId": "gps-looking-base64", "payload": {"content": "caption", "images": [{"mimeType": "image/jpeg", "dataBase64": encoded}]}}
        with patch.object(ws_api, "GEMINI_API_KEY", "synthetic-key"), patch.object(ws_api, "schedule_debounce"):
            await ws_api.websocket_chat(SyntheticSocket(self.ws_token, [request]))
            await ws_api.websocket_chat(SyntheticSocket(self.ws_token, [request]))
        self.assertEqual(self.counts()["requests"], 1)
        saved = self.store.request("authenticated-owner", "gps-looking-base64")["source"]["metadata"]["images"][0]
        self.assertEqual(saved["dataBase64"], encoded)
        self.assertEqual(base64.b64decode(saved["dataBase64"]), original)
        self.assertFalse(any(frame["type"] == "bot.error" for _, frame in self.frames))

    async def test_invalid_image_is_rejected_before_any_persistent_source(self):
        socket = SyntheticSocket(self.ws_token, [{"type": "chat.message", "requestId": "bad-image", "payload": {"content": "", "images": [{"mimeType": "image/jpeg", "dataBase64": base64.b64encode(b"not a JPEG").decode()}]}}])
        with patch.object(ws_api, "GEMINI_API_KEY", "synthetic-key"):
            await ws_api.websocket_chat(socket)
        self.assertEqual(self.counts()["requests"], 0)
        errors = [frame for frame in socket.sent if frame["type"] == "bot.error"]
        self.assertFalse(any(frame["type"] == "bot.error" for _, frame in self.frames))
        self.assertEqual(errors[-1]["payload"]["errorCode"], "VISION_INVALID_MIME")

    async def test_invalid_second_image_does_not_save_or_queue_first_image(self):
        picture = BytesIO()
        Image.new("RGB", (2, 2), "white").save(picture, format="JPEG")
        socket = SyntheticSocket(self.ws_token, [{"type": "chat.message", "requestId": "partial-image", "payload": {"content": "caption", "images": [
            {"mimeType": "image/jpeg", "dataBase64": base64.b64encode(picture.getvalue()).decode()},
            {"mimeType": "image/jpeg", "dataBase64": base64.b64encode(b"broken").decode()},
        ]}}])
        with patch.object(ws_api, "GEMINI_API_KEY", "synthetic-key"):
            await ws_api.websocket_chat(socket)
        self.assertEqual(self.counts()["requests"], 0)
        self.assertEqual(ws_api.message_buffer, {})
        self.assertFalse(any(frame["type"] in {"chat.message.echo", "chat.queued"} for _, frame in self.frames))
        errors = [frame for frame in socket.sent if frame["type"] == "bot.error"]
        self.assertFalse(any(frame["type"] == "bot.error" for _, frame in self.frames))
        self.assertEqual(errors[-1]["payload"]["errorCode"], "VISION_INVALID_MIME")

    async def test_inline_budget_rejects_whole_multi_image_message(self):
        picture = BytesIO()
        Image.new("RGB", (2, 2), "white").save(picture, format="JPEG")
        raw = picture.getvalue()
        payload = {"content": "caption", "images": [
            {"mimeType": "image/jpeg", "dataBase64": base64.b64encode(raw).decode()},
            {"mimeType": "image/jpeg", "dataBase64": base64.b64encode(raw).decode()},
        ]}
        socket = SyntheticSocket(self.ws_token, [{"type": "chat.message", "requestId": "over-inline-budget", "payload": payload}])
        with patch.object(ws_api, "GEMINI_API_KEY", "synthetic-key"), patch.object(ws_api, "MAX_INLINE_IMAGE_BYTES", len(raw)):
            await ws_api.websocket_chat(socket)
        self.assertEqual(self.counts()["requests"], 0)
        self.assertEqual(ws_api.message_buffer, {})
        errors = [frame for frame in socket.sent if frame["type"] == "bot.error"]
        self.assertFalse(any(frame["type"] == "bot.error" for _, frame in self.frames))
        self.assertEqual(errors[-1]["payload"]["errorCode"], "VISION_IMAGE_TOO_LARGE")

    async def test_decompression_bomb_is_reported_without_dropping_socket(self):
        socket = SyntheticSocket(self.ws_token, [{"type": "chat.message", "requestId": "oversized-pixels", "payload": {"images": [
            {"mimeType": "image/jpeg", "dataBase64": base64.b64encode(b"synthetic bytes").decode()}
        ]}}])
        with patch.object(ws_api, "GEMINI_API_KEY", "synthetic-key"), patch("services.chat.ws_transport.Image.open", side_effect=Image.DecompressionBombError("too many pixels")):
            await ws_api.websocket_chat(socket)
        self.assertEqual(self.counts()["requests"], 0)
        errors = [frame for frame in socket.sent if frame["type"] == "bot.error"]
        self.assertFalse(any(frame["type"] == "bot.error" for _, frame in self.frames))
        self.assertEqual(errors[-1]["payload"]["errorCode"], "VISION_INVALID_MIME")

    async def test_image_without_vision_key_is_rejected_before_persistence(self):
        socket = SyntheticSocket(self.ws_token, [{"type": "chat.message", "requestId": "no-key-image", "payload": {"images": [{"mimeType": "image/jpeg", "dataBase64": "YWJj"}]}}])
        with patch.object(ws_api, "GEMINI_API_KEY", ""):
            await ws_api.websocket_chat(socket)
        self.assertEqual(self.counts()["requests"], 0)
        errors = [frame for frame in socket.sent if frame["type"] == "bot.error"]
        self.assertFalse(any(frame["type"] == "bot.error" for _, frame in self.frames))
        self.assertEqual(errors[-1]["payload"]["errorCode"], "GEMINI_NOT_CONFIGURED")

    async def test_vision_adapter_sends_original_exif_bytes_to_gemini(self):
        picture = BytesIO()
        exif = Image.Exif()
        exif[270] = "synthetic EXIF GPS 12.345678,98.765432"
        Image.new("RGB", (2, 2), "white").save(picture, format="JPEG", exif=exif)
        original = picture.getvalue()
        response = MagicMock(text="synthetic picture", candidates=[])
        with patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-key"}), \
             patch.object(vision_generation.genai.models.AsyncModels, "generate_content", return_value=response) as generate:
            description = await ws_api.describe_images([{"mimeType": "image/jpeg", "raw": original}], "caption")
        self.assertEqual(description, "synthetic picture")
        parts = generate.await_args.kwargs["contents"]
        self.assertIn("caption", parts[0].text)
        self.assertEqual(parts[1].inline_data.mime_type, "image/jpeg")
        self.assertEqual(parts[1].inline_data.data, original)

    async def test_vision_rejects_truncated_description_and_respects_model_capabilities(self):
        candidate = vision_generation.types.Candidate(finish_reason="MAX_TOKENS")
        response = MagicMock(text="incomplete", candidates=[candidate])
        for model, budget in (("models/gemini-2.5-flash", 0), ("gemini-2.5-pro", None)):
            with self.subTest(model=model), patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-key", "GEMINI_MODEL": model}), \
                 patch.object(vision_generation.genai.models.AsyncModels, "generate_content", return_value=response) as generate:
                with self.assertRaisesRegex(ModelBudgetExceeded, "识图输出未完整结束"):
                    await ws_api.describe_images([{"mimeType": "image/png", "raw": b"image"}], "caption")
                thinking = generate.await_args.kwargs["config"].thinking_config
                if budget is None:
                    self.assertIsNone(thinking)
                else:
                    self.assertIsNotNone(thinking)
                    self.assertEqual(thinking.thinking_budget, budget)

        for model in ("gemini-3.5-flash-lite", "models/gemini-3.5-flash-lite"):
            with self.subTest(model=model), patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-key", "GEMINI_MODEL": model}), \
                 patch.object(vision_generation.genai.models.AsyncModels, "generate_content", return_value=response) as generate:
                with self.assertRaisesRegex(ModelBudgetExceeded, "识图输出未完整结束"):
                    await ws_api.describe_images([{"mimeType": "image/png", "raw": b"image"}], "caption")
                self.assertEqual(generate.await_args.kwargs["model"], model)
                thinking = generate.await_args.kwargs["config"].thinking_config
                self.assertIsNotNone(thinking)
                self.assertEqual(thinking.thinking_level, vision_generation.types.ThinkingLevel.MINIMAL)
                self.assertIsNone(thinking.thinking_budget)

        with self.subTest(model="default-fallback"), patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-key"}):
            os.environ.pop("GEMINI_MODEL", None)
            with patch.object(vision_generation.genai.models.AsyncModels, "generate_content", return_value=response) as generate:
                with self.assertRaisesRegex(ModelBudgetExceeded, "识图输出未完整结束"):
                    await ws_api.describe_images([{"mimeType": "image/png", "raw": b"image"}], "caption")
                self.assertEqual(generate.await_args.kwargs["model"], "gemini-3.5-flash-lite")
                thinking = generate.await_args.kwargs["config"].thinking_config
                self.assertIsNotNone(thinking)
                self.assertEqual(thinking.thinking_level, vision_generation.types.ThinkingLevel.MINIMAL)
                self.assertIsNone(thinking.thinking_budget)

    async def test_http_fact_cursor_pages_past_500_equal_timestamps_and_final_disable(self):
        self.store.clock = lambda: 1000.0
        response = await self.http_chat("fact-page-preface")
        self.assertEqual(response.status_code, 200)
        await self.wait_for_jobs()
        await self.runtime.stop()
        for index in range(507):
            self.store.put_fact("authenticated-owner", f"http-page-{index:04}", Domain.USER_FACT, {"text": f"synthetic HTTP fact {index}", "enabled": True}, expected_revision=0, targets=())
            if index % 90 == 0:
                self.store.put_fact("other-owner", f"other-page-{index}", Domain.USER_FACT, {"text": "synthetic foreign fact", "enabled": True}, expected_revision=0, targets=())
        self.store.set_permission("authenticated-owner", "http-page-0000", enabled=False, expected_revision=1, targets=())
        cursor, collected, sizes = 0, [], []
        for _ in range(4):
            response = await http_api.memory_facts(self.request(), since=1_000_000, limit=500, cursor=cursor, userId="other-owner", authorization="Bearer " + self.token)
            page = self.body(response)["data"]
            self.assertGreater(page["nextCursor"], cursor)
            cursor = page["nextCursor"]
            collected.extend(page["items"])
            sizes.append(len(page["items"]))
            if not page["hasMore"]:
                break
        else:
            self.fail("HTTP fact cursor did not terminate")
        self.assertEqual(sizes, [500, 8])
        self.assertEqual(len({item["eventId"] for item in collected}), 508)
        self.assertEqual([item["sequence"] for item in collected], sorted(item["sequence"] for item in collected))
        self.assertEqual({item["timestamp"] for item in collected}, {1_000_000})
        self.assertTrue(all(item["userId"] == "authenticated-owner" and item["action"] != "reply_completed" for item in collected))
        self.assertEqual((collected[-1]["action"], collected[-1]["enabled"], collected[-1]["fact"]), ("disabled", False, ""))
        disabled_replays = [item for item in collected if item["factId"] == "http-page-0000"]
        self.assertEqual([item["eventRevision"] for item in disabled_replays], [1, 2])
        self.assertEqual([item["revision"] for item in disabled_replays], [1, 2])
        self.assertEqual([item["action"] for item in disabled_replays], ["created", "disabled"])
        self.assertTrue(all(not item["enabled"] and item["fact"] == "" for item in disabled_replays))
        http_api._load_memory_timeline_async.assert_not_awaited()
        response = await http_api.memory_facts(self.request(), cursor=cursor, authorization="Bearer " + self.token)
        self.assertEqual(self.body(response)["data"], {"items": [], "nextCursor": cursor, "hasMore": False})


class _HttpTimelineFakeMessage:
    def __init__(self, content: str):
        self.content = content


class _HttpTimelineFakeChoice:
    def __init__(self, content: str):
        self.message = _HttpTimelineFakeMessage(content)


class _HttpTimelineFakeUsage:
    prompt_tokens = 1
    completion_tokens = 2
    total_tokens = 3


class _HttpTimelineFakeResponse:
    def __init__(self, content: str):
        self.choices = [_HttpTimelineFakeChoice(content)]
        self.usage = _HttpTimelineFakeUsage()


class _HttpTimelineFakeCompletions:
    async def create(self, **_kwargs):
        check = checker_response(_kwargs)
        if check:
            return check
        return _HttpTimelineFakeResponse("收下了。")


class _HttpTimelineFakeChatNamespace:
    completions = _HttpTimelineFakeCompletions()


class _HttpTimelineFakeClient:
    chat = _HttpTimelineFakeChatNamespace()


class HttpChatTimelineTestCase(unittest.TestCase):
    """POST /api/v1/chat → chat_timeline.json → GET /api/v1/chat/history 闭环。"""

    AUTH_HEADER = {"Authorization": "Bearer test-access-token"}

    @classmethod
    def setUpClass(cls):
        cls.http_api = http_api

    def setUp(self):
        from fastapi.testclient import TestClient
        from core.secure_storage import SecureJsonStore
        from services.chat_store.history_store import HistoryStore
        from services.chat.text_generation import TextGenerator

        api = self.http_api
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        token_patch = patch.object(api, "BOT_HTTP_TOKEN", "test-access-token")
        token_patch.start()
        self.addCleanup(token_patch.stop)
        user_patch = patch.object(api, "AUTH_USER_ID", "test_user")
        user_patch.start()
        self.addCleanup(user_patch.stop)
        history_patch = patch.object(api, "history_store", HistoryStore(os.path.join(self._tmp.name, "history.json")))
        history_patch.start()
        self.addCleanup(history_patch.stop)

        timeline_file = os.path.join(self._tmp.name, "chat_timeline.json")
        self._orig_file = api.TIMELINE_FILE
        self._orig_store = api.timeline_store
        api.TIMELINE_FILE = timeline_file
        api.timeline_store = SecureJsonStore(timeline_file, api.logger)
        self.addCleanup(lambda: setattr(api, "TIMELINE_FILE", self._orig_file))
        self.addCleanup(lambda: setattr(api, "timeline_store", self._orig_store))

        self._orig_client = api.client
        api.client = _HttpTimelineFakeClient()
        self.addCleanup(lambda: setattr(api, "client", self._orig_client))

        self._orig_extract = api.extract_user_facts

        async def _noop_extract(*_a, **_kw):
            return None

        api.extract_user_facts = _noop_extract
        self.addCleanup(lambda: setattr(api, "extract_user_facts", self._orig_extract))

        self._orig_weather = api.weather_service.get_weather_str

        async def _fake_weather(*_a, **_kw):
            return "天气：晴"

        api.weather_service.get_weather_str = _fake_weather
        self.addCleanup(lambda: setattr(api, "weather_service.get_weather_str" if False else "get_weather_str", None) if False else setattr(api.weather_service, "get_weather_str", self._orig_weather))

        self._orig_prompt = api.prompt_service.get_system_prompt

        async def _fake_prompt(*_a, **_kw):
            return "你是 Taki。"

        api.prompt_service.get_system_prompt = _fake_prompt
        self.addCleanup(lambda: setattr(api.prompt_service, "get_system_prompt", self._orig_prompt))

        self.store = ReliableChatStore(os.path.join(self._tmp.name, "foundation.sqlite3"), DomainCipher(b"t" * 32))
        generator = TextGenerator(api.state, None, api.prompt_service, api.weather_service, api.client, api.parse_timer_instruction)
        runtime = ChatRuntime(self.store, generator, AsyncMock(return_value=[]), api._no_live_delivery, poll_interval=0.005)
        runtime.delivery_available = lambda owner: False
        runtime_patch = patch.object(api, "get_reliable_runtime", return_value=runtime)
        runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        self.addCleanup(lambda: asyncio.run(runtime.stop()))

        self.client = TestClient(api.app)

    def _post_chat(self, request_id: str, message: str = "帮我记一下"):
        return self.client.post(
            "/api/v1/chat",
            json={"requestId": request_id, "message": message},
            headers=self.AUTH_HEADER,
        )

    def test_chat_writes_timeline_keyed_by_request_id(self):
        request_id = "req_client_abc123"
        response = self._post_chat(request_id)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json().get("code"), 0, response.text)

        items = self.store.history("test_user")
        roles = [x.get("role") for x in items]
        self.assertIn("user", roles, f"timeline 缺少 user 项: {items}")
        self.assertIn("bot", roles, f"timeline 缺少 bot 项: {items}")

        user_item = next(x for x in items if x.get("role") == "user")
        self.assertEqual(user_item.get("messageId"), request_id)
        self.assertTrue(user_item.get("timestamp"))

    def test_history_returns_messages_written_by_http_channel(self):
        request_id = "req_client_def456"
        self.assertEqual(self._post_chat(request_id).status_code, 200)

        history = self.client.get("/api/v1/chat/history?since=0&limit=50", headers=self.AUTH_HEADER)
        self.assertEqual(history.status_code, 200, history.text)
        payload = history.json()
        self.assertEqual(payload.get("code"), 0, history.text)
        ids = [x.get("messageId") for x in payload["data"]["items"]]
        self.assertIn(request_id, ids)

    def test_bot_and_user_items_have_distinct_ids(self):
        request_id = "req_client_ghi789"
        self.assertEqual(self._post_chat(request_id).status_code, 200)
        items = self.store.history("test_user")
        ids = [x.get("messageId") for x in items]
        self.assertEqual(len(ids), len(set(ids)), f"timeline messageId 必须唯一: {ids}")

    def test_chat_storage_failure_returns_generic_error(self):
        import copy

        before = copy.deepcopy(self.http_api.state.user_chat_history)
        with patch.object(self.store, "commit_reply", side_effect=RuntimeError("sensitive storage path")), patch.object(self.http_api, "extract_user_facts", AsyncMock()) as extract:
            response = self._post_chat("req-storage-fail")
            extract.assert_not_called()
        self.assertEqual(
            {key: value for key, value in self.http_api.state.user_chat_history.items() if value},
            {key: value for key, value in before.items() if value},
        )
        self.assertFalse(os.path.exists(os.path.join(self._tmp.name, "history.json")))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], 50302)
        self.assertEqual(self.store.history("test_user"), [])
        self.assertNotIn("sensitive storage path", response.text)


if __name__ == "__main__":
    unittest.main()
