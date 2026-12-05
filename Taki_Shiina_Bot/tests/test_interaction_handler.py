"""互动发送处理器单测（PRD 4.1 / 4.2 / 6.3 / FR-1 ~ FR-9 / EDGE-2）。"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from support.gamification_fixture import TEST_USER, d, make_rig  # noqa: F401
from services.contracts import ChatCommand
from services.chat_store.file_lock import FileLockTimeoutError
from services.gamification.progress_store import (
    REASON_DAILY_FIRST_CHAT,
    REASON_ITEM_REFUND,
    REASON_ITEM_SEND,
    PointsStore,
)

FAST_RETRY = {"max_retries": 2, "total_timeout_seconds": 1.5, "attempt_timeout_seconds": 0.2}


def run(coro):
    return asyncio.run(coro)


class InteractionHandlerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp, self.rig = make_rig(ai_outcomes=["啧，谁让你买的。\n……收下了。"], retry_rules=FAST_RETRY)
        self.addCleanup(self._tmp.cleanup)

    def set_balance(self, amount: int):
        with self.rig.gamification.points_store.transaction() as data:
            account = PointsStore.ensure_account(data, TEST_USER)
            account["balance"] = amount

    def ledger_reasons(self):
        return [entry["reason_code"] for entry in self.rig.ledger()]

    # ---------- 菜单（FR-1 / FR-4 / FR-5） ----------
    def test_list_items_sorted_with_cost_and_affordability(self):
        self.set_balance(9)
        payload = self.rig.handler.list_items(TEST_USER)
        self.assertEqual(payload["balance"], 9)
        self.assertEqual(
            [item["id"] for item in payload["items"]],
            ["coffee", "noodles", "gamepad", "white_dragon", "energy_bar"],
        )
        self.assertEqual(
            [item["costPoints"] for item in payload["items"]], [5, 7, 13, 16, 10]
        )
        affordable = {item["id"]: item["affordable"] for item in payload["items"]}
        self.assertTrue(affordable["coffee"])
        self.assertTrue(affordable["noodles"])
        self.assertFalse(affordable["gamepad"])
        self.assertFalse(affordable["white_dragon"])
        # 能量棒 10 分 > 余额 9：同样应判为积分不足（US-1 置灰）
        self.assertFalse(affordable["energy_bar"])
        # FR-4：互动菜单不设每日发送次数上限
        self.assertIsNone(payload["dailyLimit"])

    # ---------- 成功链路（6.3 / FR-3 / FR-7 / FR-8） ----------
    def test_send_success_deducts_and_pushes_reply(self):
        self.set_balance(20)
        result = run(self.rig.handler.send(TEST_USER, "coffee", request_id="req-1"))

        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.charged, 5)
        self.assertEqual(result.attempts, 1)
        self.assertIn("谁让你买的", result.reply)
        self.assertEqual(result.balance, 16)  # 20 - 5 + 1（每日首次）
        self.assertIn(REASON_ITEM_SEND, self.ledger_reasons())
        self.assertIn(REASON_DAILY_FIRST_CHAT, self.ledger_reasons())

        sent = next(e for e in self.rig.ledger() if e["reason_code"] == REASON_ITEM_SEND)
        self.assertEqual(sent["change_amount"], -5)
        self.assertEqual(sent["related_item_id"], "coffee")
        self.assertEqual(sent["balance_after"], 15)

        events = self.rig.event_types()
        self.assertIn("points.changed", events)
        self.assertIn("chat.typing", events)
        self.assertIn("chat.reply.stream", events)
        reply_event = self.rig.events_of("chat.reply.stream")[-1]["payload"]
        self.assertEqual(reply_event["messageKind"], "interaction")
        self.assertEqual(reply_event["interactionItemId"], "coffee")
        self.assertTrue(reply_event["done"])

        # 可靠存储写入用户侧动作与 Taki 回复，走与普通聊天一致的历史通道（FR-8），不写旧 JSON
        history = self.rig.store.history(TEST_USER)
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["role"], "user")
        self.assertEqual(history[0]["itemId"], "coffee")
        self.assertEqual(history[1]["role"], "bot")
        self.assertEqual(self.rig.timeline, [])

    def test_send_retries_then_succeeds(self):
        self.set_balance(20)
        self.rig.client.completions.outcomes = [asyncio.TimeoutError(), "哈？行吧。"]
        result = run(self.rig.handler.send(TEST_USER, "noodles", request_id="req-retry"))
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.attempts, 2)
        self.assertIn("行吧", result.reply)

    # ---------- 余额不足（FR-3） ----------
    def test_send_with_insufficient_points_returns_error_code(self):
        self.set_balance(3)
        result = run(self.rig.handler.send(TEST_USER, "white_dragon", request_id="req-poor"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 40201)
        self.assertEqual(result.balance, 3)
        self.assertEqual(self.ledger_reasons(), [])
        self.assertNotIn("chat.reply.stream", self.rig.event_types())

    def test_send_unknown_or_inactive_item(self):
        self.set_balance(100)
        result = run(self.rig.handler.send(TEST_USER, "not-exist", request_id="req-x"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 40202)
        # 下架物品同样拒绝（FR-5：新增/下架走后台配置）
        self.rig.gamification.config.update_sections(
            {
                "interaction_items": [
                    {**item, "is_active": item["id"] != "coffee"}
                    for item in self.rig.gamification.config.get_config()["interaction_items"]
                ]
            }
        )
        offline = run(self.rig.handler.send(TEST_USER, "coffee", request_id="req-off"))
        self.assertFalse(offline.ok)
        self.assertEqual(offline.error_code, 40202)

    # ---------- 失败退款（FR-9 / EDGE-2） ----------
    def test_ai_failure_refunds_points_and_records_ledger(self):
        self.set_balance(20)
        rules = self.rig.gamification.config.get_points_rules()
        self.rig.gamification.config.update_sections(
            {"points_rules": {**rules, "deepseek_retry": {**FAST_RETRY, "max_retries": 0}}}
        )
        self.rig.client.completions.outcomes = [
            asyncio.TimeoutError(),
            RuntimeError("boom"),
            asyncio.TimeoutError(),
        ]
        result = run(self.rig.handler.send(TEST_USER, "coffee", request_id="req-fail"))

        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 40204)
        self.assertTrue(result.refunded)
        self.assertEqual(result.balance, 20)  # 失败不是有效对话，只退回原扣款。
        self.assertNotIn(REASON_DAILY_FIRST_CHAT, self.ledger_reasons())
        self.assertEqual(self.rig.gamification.progress_store.snapshot()["daily_activity_log"], {})
        self.assertEqual(self.rig.client.completions.calls, 3)

        reasons = self.ledger_reasons()
        self.assertIn(REASON_ITEM_SEND, reasons)
        self.assertIn(REASON_ITEM_REFUND, reasons)
        refund = next(e for e in self.rig.ledger() if e["reason_code"] == REASON_ITEM_REFUND)
        self.assertEqual(refund["change_amount"], 5, "退回记录记为正数")
        self.assertEqual(refund["related_item_id"], "coffee")

        error_event = self.rig.events_of("bot.error")[-1]["payload"]
        self.assertEqual(error_event["errorCode"], "AI_FAILED_REFUNDED")
        self.assertEqual(result.fallback_text, "这次没能完成，请稍后再试。")
        self.assertEqual(self.rig.store.history(TEST_USER), [])
        self.assertTrue(self.rig.alerts, "最终失败应触发飞书告警（PRD 九·可观测性）")
        self.assertNotIn(TEST_USER, self.rig.alerts[-1])

    def test_refund_is_idempotent(self):
        self.set_balance(20)
        self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "same-key")
        refund = self.rig.points.refund_item(TEST_USER, "coffee", 5, "same-key")
        again = self.rig.points.refund_item(TEST_USER, "coffee", 5, "same-key")
        self.assertTrue(refund.created)
        self.assertFalse(again.created)
        refunds = [e for e in self.rig.ledger() if e["reason_code"] == REASON_ITEM_REFUND]
        self.assertEqual(len(refunds), 1)

    def test_timeline_failure_refunds_once_and_never_sends_done(self):
        self.set_balance(20)
        self.rig.client.completions.outcomes = ["啧，谁让你买的。\n……收下了。"] * 3
        with patch.object(self.rig.store, "commit_reply", side_effect=OSError("disk unavailable")):
            result = run(self.rig.handler.send(TEST_USER, "coffee", request_id="storage-fail"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 40205)
        self.assertTrue(result.refunded)
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 20)
        self.assertNotIn(REASON_DAILY_FIRST_CHAT, self.ledger_reasons())
        self.assertEqual(self.rig.store.history(TEST_USER), [])
        self.assertFalse(any(event.get("payload", {}).get("done") is True for _user, event in self.rig.events))
        self.assertEqual(self.rig.events_of("bot.error")[-1]["payload"]["errorCode"], "STORAGE_FAILED_REFUNDED")
        self.assertGreater(self.rig.events_of("bot.error")[-1]["payload"]["timestamp"], 0)

        replay = run(self.rig.handler.send(TEST_USER, "coffee", request_id="storage-fail"))
        self.assertTrue(replay.duplicate)
        refunds = [e for e in self.rig.ledger() if e["reason_code"] == REASON_ITEM_REFUND]
        self.assertEqual(len(refunds), 1)

    # ---------- 幂等与并发（FR-13 / EDGE-1） ----------
    def test_history_failure_refunds_and_never_reports_success(self):
        self.set_balance(20)
        original = dict(self.rig.state.user_chat_history)
        with patch.object(self.rig.store, "confirm_interaction", side_effect=FileLockTimeoutError("synthetic disk full")):
            result = run(self.rig.handler.send(TEST_USER, "coffee", request_id="history-fail"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, 40205)
        self.assertTrue(result.refunded)
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 20)
        self.assertNotIn(REASON_DAILY_FIRST_CHAT, self.ledger_reasons())
        self.assertEqual(self.rig.state.user_chat_history, original)
        self.assertEqual(self.rig.store.history(TEST_USER), [])
        self.assertEqual(self.rig.events_of("bot.error")[-1]["payload"]["errorCode"], "STORAGE_FAILED_REFUNDED")
        self.assertFalse(any(event.get("payload", {}).get("done") is True for _user, event in self.rig.events))

    def test_duplicate_request_is_not_charged_twice(self):
        self.set_balance(20)
        first = run(self.rig.handler.send(TEST_USER, "coffee", request_id="dup-1"))
        second = run(self.rig.handler.send(TEST_USER, "coffee", request_id="dup-1"))
        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertTrue(second.duplicate)
        sends = [e for e in self.rig.ledger() if e["reason_code"] == REASON_ITEM_SEND]
        self.assertEqual(len(sends), 1)
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 16)

    def test_sequential_concurrent_deductions_never_go_negative(self):
        """EDGE-1：余额 12 时连续两次 7 分物品，只允许扣成功一次。"""
        self.set_balance(12)

        async def scenario():
            return await asyncio.gather(
                self.rig.handler.send(TEST_USER, "noodles", request_id="c-1"),
                self.rig.handler.send(TEST_USER, "noodles", request_id="c-2"),
            )

        results = run(scenario())
        successes = [r for r in results if r.ok]
        self.assertEqual(len(successes), 1)
        self.assertGreaterEqual(self.rig.points.get_balance(TEST_USER), 0)

    # ---------- 计入每日有效对话（需求方确认） ----------
    def test_interaction_counts_as_daily_activity(self):
        self.set_balance(50)
        result = run(self.rig.handler.send(TEST_USER, "energy_bar", request_id="act-1"))
        self.assertTrue(result.ok)

        snapshot = self.rig.gamification.progress_store.snapshot()
        entries = [
            entry
            for entry in snapshot["daily_activity_log"].values()
            if entry["user_id"] == TEST_USER
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "INTERACTION")

        level = self.rig.gamification.get_level_status(TEST_USER)
        self.assertEqual(level["continuousDays"], 1)
        self.assertIn(REASON_DAILY_FIRST_CHAT, self.ledger_reasons())

    # ---------- 配置热更新（EDGE-9 / US-3） ----------
    def test_item_cost_change_takes_effect_for_new_requests(self):
        items = self.rig.gamification.config.get_config()["interaction_items"]
        updated = [
            {**item, "cost_points": 1} if item["id"] == "coffee" else item for item in items
        ]
        self.rig.gamification.config.update_sections({"interaction_items": updated})
        self.set_balance(10)
        result = run(self.rig.handler.send(TEST_USER, "coffee", request_id="hot-1"))
        self.assertTrue(result.ok)
        self.assertEqual(result.charged, 1)

    # ---------- 时段注入（服务端判定） ----------
    def test_prompt_carries_server_decided_period(self):
        preview = run(self.rig.handler.build_prompt_preview(TEST_USER, "coffee"))
        system_message = preview["messages"][0]["content"]
        self.assertIn("【当前北京时间】：", system_message)
        self.assertIn("【当前时段】：", system_message)
        self.assertIn("系统已判定", system_message)
        # 互动指令里引导模型读【当前时段】，而不是自己按小时猜
        self.assertIn("【当前时段】", preview["promptTemplate"])
        self.assertNotIn("23:00–05:00", preview["promptTemplate"], "不应再写死时间阈值")

    # ---------- 模板与图标 ----------
    def test_all_items_render_without_leftover_placeholders(self):
        for item in self.rig.gamification.config.get_active_items():
            with self.subTest(item=item["id"]):
                rendered = self.rig.gamification.config.render_prompt(item)
                self.assertNotIn("{", rendered)
                self.assertNotIn("}", rendered)
                self.assertIn(item["name"], rendered)

    def test_white_dragon_is_cigarette_with_smoking_icon(self):
        item = self.rig.gamification.config.get_item("white_dragon")
        self.assertEqual(item["icon"], "🚬", "白龙图标应改为香烟 emoji")
        self.assertEqual(item["name"], "白龙", "名称维持原样（PRD v0.8：无内容审查需求）")
        template = self.rig.gamification.config.render_prompt(item)
        self.assertIn("白龙是烟的代称", template)
        self.assertIn("嘴炮", template)
        self.assertIn("关心", template)
        self.assertIn("只写一种", template)

    def test_coffee_and_energy_bar_reference_mood(self):
        for item_id in ("coffee", "energy_bar"):
            with self.subTest(item=item_id):
                template = self.rig.gamification.config.render_prompt(
                    self.rig.gamification.config.get_item(item_id)
                )
                self.assertIn("情绪底色", template)
                self.assertIn("【当前时段】", template)
                self.assertIn("收下", template)

    # ---------- O5：文字 + 送礼 ----------
    def test_attachment_text_is_merged_into_interaction_turn(self):
        self.set_balance(50)
        result = run(
            self.rig.handler.send(
                TEST_USER, "coffee", request_id="o5-1", attachment="今天好累啊"
            )
        )
        self.assertTrue(result.ok)

        preview = run(
            self.rig.handler.build_prompt_preview(TEST_USER, "coffee", attachment="今天好累啊")
        )
        self.assertIn("今天好累啊", preview["messages"][-1]["content"])
        self.assertEqual(preview["messages"][-1]["role"], "user")
        self.assertEqual(preview["attachment"], "今天好累啊")

        # 模型输入与可靠存储历史都要带上附言，保证模型与客户端看到同一条
        history = self.rig.store.history(TEST_USER)
        self.assertIn("今天好累啊", str(self.rig.client.completions.recorded_messages[-1]))
        self.assertIn("今天好累啊", history[0]["content"])
        self.assertEqual(history[0]["attachment"], "今天好累啊")

    def test_without_attachment_turn_is_plain_item(self):
        self.set_balance(50)
        run(self.rig.handler.send(TEST_USER, "coffee", request_id="o5-2"))
        preview = run(self.rig.handler.build_prompt_preview(TEST_USER, "coffee"))
        self.assertEqual(preview["messages"][-1]["content"], "（☕咖啡）")
        self.assertIsNone(self.rig.store.history(TEST_USER)[0]["attachment"])

    def test_pending_buffer_text_is_visible_to_gift_reply(self):
        """先发文字、防抖没到就送礼：礼物回复也要知道那句话（客户端零改动兜底）。"""
        buffer = {TEST_USER: ["今天好累啊", "陪我一会儿"]}
        self._tmp.cleanup()
        self._tmp, self.rig = make_rig(
            ai_outcomes=["行吧。"],
            retry_rules=FAST_RETRY,
            pending_text_provider=lambda uid: list(buffer.get(uid, [])),
        )
        self.set_balance(50)

        preview = run(self.rig.handler.build_prompt_preview(TEST_USER, "coffee"))
        anchor = preview["messages"][-2]["content"]
        self.assertIn("【他刚刚还说】", anchor)
        self.assertIn("今天好累啊", anchor)
        self.assertIn("陪我一会儿", anchor)

        # 有附言时优先用附言，不再追加缓冲内容（避免同一句话重复出现）
        with_attachment = run(
            self.rig.handler.build_prompt_preview(TEST_USER, "coffee", attachment="在忙")
        )
        self.assertIn("在忙", with_attachment["messages"][-1]["content"])
        self.assertNotIn("【他刚刚还说】", with_attachment["messages"][-2]["content"])

    # ---------- B 方案：文字 + 礼物合并成一条回复 ----------
    def _rig_with_merge(self, merged_items: list[dict], outcomes=None, *, delay: float = 20):
        self._tmp.cleanup()
        self._merge_waiter_calls = 0

        async def waiter(_user_id: str):
            self._merge_waiter_calls += 1
            return list(merged_items)

        self._tmp, self.rig = make_rig(
            ai_outcomes=outcomes or ["行吧，收下了。"],
            retry_rules=FAST_RETRY,
            pending_flush_waiter=waiter,
        )
        for m in merged_items:
            self.rig.store.accept(
                [ChatCommand(TEST_USER, m["requestId"], m["requestId"], "ws", m["content"], channel="ws")],
                delay=delay,
                merge_pending=True,
            )

    def test_buffered_messages_are_merged_into_single_interaction_reply(self):
        self._rig_with_merge(
            [
                {"requestId": "chat-1", "content": "今天好累啊"},
                {"requestId": "chat-2", "content": "陪我一会儿"},
            ]
        )
        self.set_balance(50)
        result = run(self.rig.handler.send(TEST_USER, "coffee", request_id="merge-1"))

        self.assertTrue(result.ok)
        self.assertEqual(result.merged_request_ids, ["chat-1", "chat-2"])

        # 客户端据此把「文字」气泡标记为已发送（否则会一直停在发送中）
        reply_event = self.rig.events_of("chat.reply.stream")[-1]["payload"]
        self.assertEqual(set(reply_event["requestIds"]), {"merge-1", "chat-1", "chat-2"})
        self.assertEqual(reply_event["messageKind"], "interaction")
        self.assertEqual(result.to_http_data()["mergedCount"], 2)

        # 合并进来的文字进入模型上下文（模型据此一起回答）
        model_input = str(self.rig.client.completions.recorded_messages[-1])
        self.assertIn("今天好累啊", model_input)
        self.assertIn("陪我一会儿", model_input)

        # 可靠存储中的礼物气泡只标物品，被合并的文字各自写一行
        history = self.rig.store.history(TEST_USER)
        gift_row = next(x for x in history if x["messageId"] == "interaction_user_merge-1")
        self.assertEqual(gift_row["content"], "☕ 咖啡")
        self.assertIsNone(gift_row.get("attachment"))

        merged_rows = [x for x in history if x["messageId"] in ("chat-1", "chat-2")]
        self.assertEqual(
            [(x["messageId"], x["content"]) for x in merged_rows],
            [("chat-1", "今天好累啊"), ("chat-2", "陪我一会儿")],
            "被合并的消息必须各写一行，且内容是该条自己的文本",
        )
        # 时序：被摘消息 < 礼物行 < Bot 回复，且不得出现时间戳并列
        stamps = [x["timestamp"] for x in history]
        self.assertEqual(len(stamps), len(set(stamps)), f"历史时间戳不得并列: {stamps}")
        self.assertLess(
            next(x["timestamp"] for x in history if x["messageId"] == "chat-2"),
            gift_row["timestamp"],
            "被摘走的文字在时序上必须早于礼物行",
        )
        self.assertLess(gift_row["timestamp"], max(stamps), "礼物行必须早于 Bot 回复行")

    def test_no_merge_when_client_sends_attachment(self):
        """客户端已把输入框内容作为附言送出时，不再去摘缓冲（两者不叠加）。"""
        self._rig_with_merge(
            [{"requestId": "chat-1", "content": "不该被用到的文字"}],
            outcomes=["文字回复。", "行吧，收下了。"],
            delay=0.05,
        )
        self.set_balance(50)
        result = run(
            self.rig.handler.send(TEST_USER, "coffee", request_id="merge-2", attachment="在忙")
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.merged_request_ids, [])
        self.assertEqual(self._merge_waiter_calls, 0)
        self.assertNotEqual(
            self.rig.store.request(TEST_USER, "chat-1")["turn_id"],
            self.rig.store.request(TEST_USER, "merge-2")["turn_id"],
        )
        reply_event = self.rig.events_of("chat.reply.stream")[-1]["payload"]
        self.assertEqual(reply_event["requestIds"], ["merge-2"])
        history = self.rig.store.history(TEST_USER)
        gift_row = next(x for x in history if x["messageId"] == "interaction_user_merge-2")
        self.assertIn("在忙", gift_row["content"])
        self.assertNotIn("不该被用到的文字", gift_row["content"])
        self.assertIn("在忙", self.rig.client.completions.recorded_messages[-1][-1]["content"])
        self.assertNotIn("不该被用到的文字", self.rig.client.completions.recorded_messages[-1][-1]["content"])

    def test_merge_failure_falls_back_to_immediate_reply(self):
        self._tmp.cleanup()

        async def broken_waiter(_user_id: str):
            raise RuntimeError("boom")

        self._tmp, self.rig = make_rig(
            ai_outcomes=["行吧。"], retry_rules=FAST_RETRY, pending_flush_waiter=broken_waiter
        )
        self.set_balance(50)
        result = run(self.rig.handler.send(TEST_USER, "coffee", request_id="merge-3"))
        self.assertTrue(result.ok, "等待失败不应影响互动本身")
        self.assertEqual(result.merged_request_ids, [])


class InteractionBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_generation_can_use_twenty_seconds_not_fifteen(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from services.chat.text_generation import TextGenerator

        generator = TextGenerator(None, None, None, None, None, None)
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="收下了。"))])
        invoke = AsyncMock(return_value=response)
        actual_wait_for = asyncio.wait_for
        timeouts = []

        async def wait_for(coro, *, timeout):
            timeouts.append(timeout)
            return await actual_wait_for(coro, timeout=timeout)

        with patch("services.chat.text_generation.asyncio.wait_for", side_effect=wait_for):
            result, attempts = await generator._interaction_response(
                [],
                AsyncMock(),
                invoke,
                {"max_retries": 5, "total_timeout_seconds": 60, "attempt_timeout_seconds": 20},
            )
        self.assertIs(result, response)
        self.assertEqual(attempts, 1)
        self.assertEqual(timeouts, [20])


if __name__ == "__main__":
    unittest.main()
