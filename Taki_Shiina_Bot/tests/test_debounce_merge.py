"""B 方案（文字 + 礼物合并）里「等静默窗口并摘取缓冲」的逻辑单测。

注入假时钟/假 sleep，完全确定性、不真的等待。
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from support.gamification_fixture import setup_crypto_env  # noqa: F401  (夹具已处理 sys.path)
from services.chat.debounce_merge import (
    buffered_request_ids,
    collect_pending_after_quiet_window,
    merge_buffered_texts,
    WebSocketSessions,
)

USER = "u1"


class _FakeClock:
    def __init__(self, start: datetime):
        self.current = start
        self.slept: list[float] = []

    def now(self) -> datetime:
        return self.current

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.current += timedelta(seconds=seconds)

    @property
    def total_slept(self) -> float:
        return sum(self.slept)


class CollectPendingTestCase(unittest.TestCase):
    def setUp(self):
        setup_crypto_env()
        self.clock = _FakeClock(datetime(2026, 9, 10, 12, 0, 0, tzinfo=timezone.utc))

    def _run(self, **kwargs):
        return asyncio.run(
            collect_pending_after_quiet_window(
                USER,
                buffer=kwargs.pop("buffer"),
                last_message_at=kwargs.pop("last_message_at"),
                window_seconds=kwargs.pop("window_seconds", lambda _uid: 8.0),
                now=self.clock.now,
                sleep=self.clock.sleep,
                **kwargs,
            )
        )

    def test_empty_buffer_returns_immediately(self):
        buffer: dict = {USER: []}
        items = self._run(buffer=buffer, last_message_at={USER: self.clock.now()})
        self.assertEqual(items, [])
        self.assertEqual(self.clock.slept, [], "没有待回复消息时不应等待")

    def test_missing_buffer_entry_returns_immediately(self):
        items = self._run(buffer={}, last_message_at={USER: self.clock.now()})
        self.assertEqual(items, [])
        self.assertEqual(self.clock.slept, [])

    def test_waits_until_quiet_window_closes_then_takes_messages(self):
        buffer = {USER: [{"requestId": "c1", "content": "今天好累啊"}]}
        last_message_at = {USER: self.clock.now() - timedelta(seconds=2)}
        items = self._run(buffer=buffer, last_message_at=last_message_at)

        self.assertEqual(len(items), 1)
        self.assertAlmostEqual(self.clock.total_slept, 6.0, places=3, msg="应补足剩余的 6 秒静默窗口")
        # 摘取后缓冲被 pop 掉，聊天 worker 拿不到这批消息 → 不会再回第二条
        self.assertNotIn(USER, buffer)

    def test_no_buffer_left_when_worker_already_took_it(self):
        buffer = {USER: [{"requestId": "c1", "content": "在吗"}]}
        last_message_at = {USER: self.clock.now()}

        async def sleep_and_drain(seconds: float):
            buffer[USER] = []          # 模拟聊天 worker 抢先取走
            await self.clock.sleep(seconds)

        items = asyncio.run(
            collect_pending_after_quiet_window(
                USER,
                buffer=buffer,
                last_message_at=last_message_at,
                window_seconds=lambda _uid: 8.0,
                now=self.clock.now,
                sleep=sleep_and_drain,
            )
        )
        self.assertEqual(items, [])

    def test_stops_at_max_wait_when_window_keeps_resetting(self):
        buffer = {USER: [{"requestId": "c1", "content": "一"}]}
        # 窗口 20 秒 > 上限 5 秒：不应无限等下去
        items = self._run(
            buffer=buffer,
            last_message_at={USER: self.clock.now()},
            window_seconds=lambda _uid: 20.0,
            max_wait_seconds=5.0,
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(self.clock.slept, [], "超过上限时直接合并已收到消息，不再等待")

    def test_returns_immediately_without_last_message_marker(self):
        buffer = {USER: [{"requestId": "c1", "content": "嗨"}]}
        items = self._run(buffer=buffer, last_message_at={})
        self.assertEqual(len(items), 1)
        self.assertEqual(self.clock.slept, [])

    def test_helpers_merge_texts_and_request_ids(self):
        items = [
            {"requestId": "c1", "content": " 今天好累啊 "},
            {"requestId": "c2", "content": "陪我一会儿"},
            {"requestId": "c3", "content": "   "},
        ]
        self.assertEqual(merge_buffered_texts(items), "今天好累啊 陪我一会儿")
        self.assertEqual(buffered_request_ids(items), ["c1", "c2", "c3"])

    def test_worker_is_single_owner_and_shutdown_drains_accepted_text(self):
        async def exercise():
            sessions = WebSocketSessions(logging.getLogger(__name__))
            batches = []
            async def process(owner):
                batches.extend(sessions.buffer.pop(owner, []))
            sessions.buffer[USER] = [{"requestId": "accepted", "content": "保留文字"}]
            sessions.last_message_at[USER] = datetime.now(timezone.utc)
            sessions.ensure_worker(USER, process, lambda _: 20, 600)
            worker = sessions.jobs[USER]
            sessions.ensure_worker(USER, process, lambda _: 20, 600)
            self.assertIs(sessions.jobs[USER], worker)
            sessions.events[USER].set()
            await asyncio.sleep(0)
            sessions.schedule_tail(USER, 20)
            await asyncio.wait_for(sessions.stop(), 1)
            self.assertEqual(batches, [{"requestId": "accepted", "content": "保留文字"}])
            self.assertTrue(worker.done())
            for mapping in (sessions.jobs, sessions.events, sessions.buffer, sessions.last_message_at):
                self.assertEqual(mapping, {})
            self.assertFalse(sessions.tail_tasks)
        asyncio.run(exercise())


NOW_MS = 1_700_000_000_000


def _timeline_item(request_id: str, content: str) -> dict:
    return {"requestId": request_id, "content": content}


class BuildUserTimelineItemsTestCase(unittest.TestCase):
    """防抖合并批次的时间线契约：每条被合并的消息都要有自己的一行。"""

    def test_every_merged_message_gets_its_own_row_keyed_by_request_id(self):
        from services.chat.debounce_merge import build_user_timeline_items

        items = [
            _timeline_item("req-1", "今天好累"),
            _timeline_item("req-2", "想喝咖啡"),
            _timeline_item("req-3", "你陪我聊聊"),
        ]
        rows = build_user_timeline_items(items, NOW_MS, user_id=USER)

        self.assertEqual(len(rows), 3, "被合并的每一条消息都必须有一行")
        self.assertEqual(
            [r["messageId"] for r in rows],
            ["req-1", "req-2", "req-3"],
            "messageId 必须等于客户端 requestId，否则客户端无法对齐本地行",
        )
        self.assertTrue(all(r["role"] == "user" for r in rows))
        self.assertTrue(all(r["userId"] == USER for r in rows))

    def test_row_content_is_the_individual_message_not_the_merged_text(self):
        from services.chat.debounce_merge import build_user_timeline_items

        items = [_timeline_item("req-1", "第一句"), _timeline_item("req-2", "第二句")]
        rows = build_user_timeline_items(items, NOW_MS, user_id=USER)

        self.assertEqual([r["content"] for r in rows], ["第一句", "第二句"])
        for row in rows:
            self.assertNotIn(
                "\n",
                row["content"],
                "不得写入合并后的整段文本：否则同步会把客户端最后一条气泡就地改写成重复内容",
            )

    def test_timestamps_are_strictly_increasing_and_before_reply(self):
        from services.chat.debounce_merge import build_user_timeline_items

        items = [_timeline_item(f"req-{i}", f"内容{i}") for i in range(4)]
        rows = build_user_timeline_items(items, NOW_MS, user_id=USER)

        stamps = [r["timestamp"] for r in rows]
        self.assertEqual(stamps, sorted(stamps), "时间戳必须递增以保持气泡顺序")
        self.assertEqual(len(set(stamps)), len(stamps), "同一批内不得出现并列时间戳")
        self.assertTrue(
            all(s < NOW_MS for s in stamps),
            "所有用户行都必须早于回复时间戳（既有约定：user = now-1，bot = now）",
        )

    def test_single_message_keeps_original_timestamp_semantics(self):
        from services.chat.debounce_merge import build_user_timeline_items

        rows = build_user_timeline_items([_timeline_item("req-only", "只有一条")], NOW_MS, user_id=USER)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["timestamp"], NOW_MS - 1, "单条消息的既有时间戳语义不得改变")

    def test_items_without_request_id_are_skipped(self):
        from services.chat.debounce_merge import build_user_timeline_items

        items = [_timeline_item("", "没有 id"), {"content": "也没有 id"}, _timeline_item("req-ok", "正常")]
        rows = build_user_timeline_items(items, NOW_MS, user_id=USER)
        self.assertEqual([r["messageId"] for r in rows], ["req-ok"])

    def test_empty_batch_produces_no_rows(self):
        from services.chat.debounce_merge import build_user_timeline_items

        self.assertEqual(build_user_timeline_items([], NOW_MS, user_id=USER), [])

    def test_missing_content_becomes_empty_string_not_none(self):
        from services.chat.debounce_merge import build_user_timeline_items

        rows = build_user_timeline_items([{"requestId": "req-img"}], NOW_MS, user_id=USER)
        self.assertEqual(rows[0]["content"], "", "纯图片消息没有文本，不得写成 None")


class BothWritePathsUseTheSharedBuilderTestCase(unittest.IsolatedAsyncioTestCase):
    """WS 聊天与礼物合并两条可靠写入路径，都必须按 requestId 独立落盘用户行与回复行。"""

    async def test_ws_chat_path_writes_per_request_id_rows(self):
        from core.app_state import AppState
        from support.runtime_fixture import ensure_ws_api_env
        from services.chat.chat_runtime import ChatRuntime
        from services.chat_store.domain_cipher import DomainCipher
        from services.reliable_chat_store import ReliableChatStore

        ensure_ws_api_env()
        from entrypoints import ws_api

        tmp = tempfile.TemporaryDirectory(prefix="tks-debounce-ws-")
        self.addCleanup(tmp.cleanup)
        store = ReliableChatStore(
            str(pathlib.Path(tmp.name) / "foundation.sqlite3"),
            DomainCipher(b"w" * 32),
            busy_timeout=1,
        )

        async def generate(snapshot, _store):
            if len(snapshot["sources"]) < 2:
                await asyncio.sleep(0.05)
            return {"reply": "合并后的单条回复", "model": "synthetic", "usage": {"totalTokens": 1}}

        async def extract(_text):
            return []

        runtime = ChatRuntime(store, generate, extract, ws_api.deliver_reliable, poll_interval=0.005)
        self.addAsyncCleanup(runtime.stop)

        shared_state = AppState(history_file=str(pathlib.Path(tmp.name) / "unused-history.json"))
        frames = []

        async def capture_frame(owner, frame):
            frames.append((owner, frame))
            return 1

        buffered = {
            USER: [
                {
                    "requestId": "req-a",
                    "clientMessageId": "req-a",
                    "deviceId": "ws-device",
                    "content": "第一条防抖消息",
                    "images": [],
                },
                {
                    "requestId": "req-b",
                    "clientMessageId": "req-b",
                    "deviceId": "ws-device",
                    "content": "第二条防抖消息",
                    "images": [],
                },
            ]
        }
        with patch.object(ws_api, "get_reliable_runtime", return_value=runtime), \
             patch.object(ws_api, "message_buffer", buffered), \
             patch.object(ws_api, "state", shared_state), \
             patch.object(ws_api, "broadcast_json", AsyncMock(side_effect=capture_frame)):
            await asyncio.wait_for(ws_api.process_buffered_messages(USER), timeout=5)

        history = store.history(USER)
        self.assertEqual([row["role"] for row in history], ["user", "user", "bot"])
        self.assertEqual([row["messageId"] for row in history[:2]], ["req-a", "req-b"])
        self.assertEqual([row["content"] for row in history[:2]], ["第一条防抖消息", "第二条防抖消息"])
        self.assertEqual(history[2]["content"], "合并后的单条回复")
        stamps = [row["timestamp"] for row in history]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), 3)

    async def test_interaction_path_writes_per_request_id_rows(self):
        from support.gamification_fixture import TEST_USER, make_rig
        from services.contracts import ChatCommand
        from services.gamification.progress_store import PointsStore

        tmp, rig = make_rig(
            ai_outcomes=["收下咖啡了。"],
            retry_rules={"max_retries": 2, "total_timeout_seconds": 1.5, "attempt_timeout_seconds": 0.2},
        )
        self.addCleanup(tmp.cleanup)
        self.addAsyncCleanup(rig.runtime.stop)

        with rig.gamification.points_store.transaction() as data:
            PointsStore.ensure_account(data, TEST_USER)["balance"] = 50

        for request_id, content in (("chat-a", "刚写完代码"), ("chat-b", "顺手给你带杯咖啡")):
            rig.store.accept(
                [ChatCommand(TEST_USER, request_id, request_id, "ws", content, channel="ws")],
                delay=20,
                merge_pending=True,
            )

        result = await rig.handler.send(TEST_USER, "coffee", request_id="gift-merge")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.merged_request_ids, ["chat-a", "chat-b"])

        history = rig.store.history(TEST_USER)
        self.assertEqual([row["role"] for row in history], ["user", "user", "user", "bot"])
        self.assertEqual(
            [row["messageId"] for row in history[:3]],
            ["chat-a", "chat-b", "interaction_user_gift-merge"],
        )
        self.assertEqual(
            [row["content"] for row in history[:3]],
            ["刚写完代码", "顺手给你带杯咖啡", "☕ 咖啡"],
        )
        self.assertEqual(history[3]["messageId"], result.message_id)
        self.assertEqual(history[3]["content"], "收下咖啡了。")
        stamps = [row["timestamp"] for row in history]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(set(stamps)), 4)


class TestChatHandlerUtils(unittest.TestCase):
    def test_compute_debounce_window_without_last_reply(self):
        from core.text_utils import compute_debounce_window

        now_utc = datetime.now(timezone.utc)
        result = compute_debounce_window(None, now_utc, 8.0, 20.0, 40.0)
        self.assertEqual(result, 8.0)

    def test_compute_debounce_window_with_recent_reply(self):
        from core.text_utils import compute_debounce_window

        now_utc = datetime.now(timezone.utc)
        bot_last = now_utc - timedelta(seconds=10)
        result = compute_debounce_window(bot_last, now_utc, 8.0, 20.0, 40.0)
        self.assertEqual(result, 20.0)

    def test_compute_debounce_window_with_old_reply(self):
        from core.text_utils import compute_debounce_window

        now_utc = datetime.now(timezone.utc)
        bot_last = now_utc - timedelta(seconds=100)
        result = compute_debounce_window(bot_last, now_utc, 8.0, 20.0, 40.0)
        self.assertEqual(result, 8.0)

    def test_extract_timer_instruction_with_timer(self):
        from core.text_utils import extract_timer_instruction

        raw = "啧，知道了。 [[TIMER:02:00|去睡觉]]"
        cleaned, target, reminder = extract_timer_instruction(raw)
        self.assertEqual(cleaned, "啧，知道了。")
        self.assertEqual(target, "02:00")
        self.assertEqual(reminder, "去睡觉")

    def test_extract_timer_instruction_without_timer(self):
        from core.text_utils import extract_timer_instruction

        raw = "今天就先这样。"
        cleaned, target, reminder = extract_timer_instruction(raw)
        self.assertEqual(cleaned, raw)
        self.assertIsNone(target)
        self.assertIsNone(reminder)


if __name__ == "__main__":
    unittest.main()
