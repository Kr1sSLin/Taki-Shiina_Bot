"""积分机制与等级体系单测（PRD 4.3 / 4.4 / FR-10 ~ FR-17 / 5.1a / EDGE-3 / EDGE-4）。"""

from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from datetime import date, timedelta

from support.gamification_fixture import TEST_USER, d, make_rig  # noqa: F401  (夹具已处理 sys.path)
from services.gamification.progress_store import (
    PointsStore,
    REASON_ANNIVERSARY,
    REASON_DAILY_FIRST_CHAT,
    REASON_STREAK_3_DAY,
    SOURCE_CHAT,
)
from services.gamification.points_service import InteractionLimitError, LedgerReconciliationError


class PointsLevelTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp, self.rig = make_rig()
        self.addCleanup(self._tmp.cleanup)

    # ---------- 工具 ----------
    def chat_days(self, start: str, count: int, skip_last: int = 0):
        """从 start 起连续 count 天每天发生一次用户对话。"""
        begin = d(start)
        results = []
        for offset in range(count - skip_last):
            results.append(
                self.rig.points.record_user_activity(
                    TEST_USER, source=SOURCE_CHAT, today=begin + timedelta(days=offset)
                )
            )
        return results

    def reasons(self):
        return [entry["reason_code"] for entry in self.rig.ledger()]

    def test_atomic_daily_limit_owner_isolation_and_original_retry(self):
        with self.rig.gamification.points_store.transaction() as data:
            for owner in (TEST_USER, "other"):
                PointsStore.ensure_account(data, owner)["balance"] = 100
        rules = self.rig.gamification.config.get_points_rules()
        self.rig.gamification.config.update_sections({"points_rules": {**rules, "interaction_daily_limit": 2}})
        def charge(index):
            try:
                return self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, f"concurrent-{index}", "2026-10-22")
            except InteractionLimitError:
                return None
        with ThreadPoolExecutor(max_workers=5) as pool:
            approved = [result for result in pool.map(charge, range(5)) if result]
        self.assertEqual(len(approved), 2)
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 90)
        original = approved[0].entry["idempotency_key"].split(f"item_send:{TEST_USER}:", 1)[1]
        self.assertFalse(self.rig.points.deduct_for_item(TEST_USER, "coffee", 99, original, "2026-10-23").created)
        self.assertTrue(self.rig.points.deduct_for_item("other", "coffee", 5, "other", "2026-10-22").created)
        self.assertEqual({result.entry["daily_limit"] for result in approved}, {2})

    def test_cross_day_refund_limit_changes_and_failed_refund(self):
        with self.rig.gamification.points_store.transaction() as data:
            PointsStore.ensure_account(data, TEST_USER)["balance"] = 100
        self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "old", "2026-10-21")
        rules = self.rig.gamification.config.get_points_rules()
        self.rig.gamification.config.update_sections({"points_rules": {**rules, "interaction_daily_limit": 1}})
        with self.assertRaises(InteractionLimitError):
            self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "blocked", "2026-10-21")
        with patch.object(self.rig.gamification.points_store, "_save", side_effect=OSError("合成退款落盘失败")):
            with self.assertRaises(OSError):
                self.rig.points.refund_item(TEST_USER, "coffee", 5, "old", "2026-10-22")
        with self.assertRaises(InteractionLimitError):
            self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "still-blocked", "2026-10-21")
        refund = self.rig.points.refund_item(TEST_USER, "coffee", 5, "old", "2026-10-22")
        self.assertEqual(refund.entry["business_date"], "2026-10-21")
        self.assertGreater(refund.entry["created_at"], 0)
        # 模拟旧版退款记在实际发生日；关联仍应释放原扣款名额。
        with self.rig.gamification.points_store.transaction() as data:
            PointsStore.find_by_idempotency(data, f"item_refund:{TEST_USER}:old")["business_date"] = "2026-10-22"
        self.assertTrue(self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "released", "2026-10-21").created)
        self.assertTrue(self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "today", "2026-10-22").created)
        with self.assertRaises(LedgerReconciliationError):
            self.rig.points.refund_item(TEST_USER, "coffee", 6, "today")

    def test_ambiguous_legacy_ledger_blocks_only_new_limited_charges(self):
        with self.rig.gamification.points_store.transaction() as data:
            PointsStore.ensure_account(data, TEST_USER)["balance"] = 100
        original = self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "legacy")
        with self.rig.gamification.points_store.transaction() as data:
            PointsStore.find_by_idempotency(data, original.entry["idempotency_key"])["business_date"] = None
        rules = self.rig.gamification.config.get_points_rules()
        self.rig.gamification.config.update_sections({"points_rules": {**rules, "interaction_daily_limit": 2}})
        with self.assertRaises(LedgerReconciliationError):
            self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "new")
        self.assertFalse(self.rig.points.deduct_for_item(TEST_USER, "coffee", 5, "legacy").created)
        self.assertTrue(self.rig.points.refund_item(TEST_USER, "coffee", 5, "legacy").created)

    # ---------- 每日首次对话 +1 ----------
    def test_daily_first_chat_awards_once_per_day(self):
        first = self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-01"))
        second = self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-01"))

        self.assertTrue(first.new_activity)
        self.assertFalse(second.new_activity)
        self.assertEqual(first.balance, 1)
        self.assertEqual(second.balance, 1)
        self.assertEqual(self.reasons().count(REASON_DAILY_FIRST_CHAT), 1)
        self.assertEqual(len(first.rewards), 1)
        self.assertEqual(first.rewards[0]["change_amount"], 1)

    def test_daily_first_chat_resets_next_day(self):
        self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-01"))
        self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-02"))
        self.assertEqual(self.reasons().count(REASON_DAILY_FIRST_CHAT), 2)

    # ---------- 连续 3 天 +3（循环） ----------
    def test_streak_reward_fires_every_three_days(self):
        self.chat_days("2026-09-01", 9)
        streak_entries = [e for e in self.rig.ledger() if e["reason_code"] == REASON_STREAK_3_DAY]
        self.assertEqual(len(streak_entries), 3, "9 天应触发 3 次（第 3/6/9 天）")
        self.assertTrue(all(entry["change_amount"] == 3 for entry in streak_entries))
        # 每日首次 9 次 ×1 + 连续奖励 3 次 ×3 = 18
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 18)

    def test_streak_reward_not_duplicated_on_same_milestone(self):
        self.chat_days("2026-09-01", 3)
        before = len([e for e in self.rig.ledger() if e["reason_code"] == REASON_STREAK_3_DAY])
        self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-03"))
        after = len([e for e in self.rig.ledger() if e["reason_code"] == REASON_STREAK_3_DAY])
        self.assertEqual(before, after)

    # ---------- 等级阈值（4.4） ----------
    def test_level_thresholds(self):
        cases = [
            (0, "NONE"),
            (2, "NONE"),
            (3, "PANDA_LV1"),
            (6, "PANDA_LV1"),
            (7, "PANDA_LV2"),
            (14, "PANDA_LV2"),
            (15, "PANDA_LV3"),
            (29, "PANDA_LV3"),
            (30, "PANDA_LV4"),
            (59, "PANDA_LV4"),
            (60, "PANDA_LV5"),
            (99, "PANDA_LV5"),
            (100, "PANDA_LV6"),
            (199, "PANDA_LV6"),
            (200, "PANDA_LV7"),
            (365, "PANDA_LV7"),
        ]
        for days, expected in cases:
            with self.subTest(days=days):
                self.assertEqual(self.rig.level.resolve_level(days)["level_code"], expected)

    def test_level_upgrade_event_and_progress(self):
        self.chat_days("2026-09-01", 3)
        status = self.rig.gamification.get_level_status(TEST_USER, today=d("2026-09-03"))
        self.assertEqual(status["levelCode"], "PANDA_LV1")
        self.assertEqual(status["continuousDays"], 3)
        self.assertEqual(status["nextLevelCode"], "PANDA_LV2")
        self.assertEqual(status["daysToNextLevel"], 4)
        self.assertFalse(status["isDefaultLevel"])

    def test_default_level_has_no_dedicated_copy(self):
        """EDGE-7：未达阈值时等级默认态不设专属文案。"""
        status = self.rig.gamification.get_level_status(TEST_USER, today=d("2026-09-01"))
        self.assertEqual(status["levelCode"], "NONE")
        self.assertEqual(status["levelName"], "")
        self.assertTrue(status["isDefaultLevel"])
        self.assertEqual(status["continuousDays"], 0)

    # ---------- 5.1a 推算规则 ----------
    def test_gap_under_threshold_keeps_level(self):
        self.chat_days("2026-09-01", 10)
        current = self.rig.gamification.get_level_status(TEST_USER, today=d("2026-09-10"))
        self.assertEqual(current["levelCode"], "PANDA_LV2")
        # 3 天未来对话：连续天数仍按最后一条记录向过去推算
        preview = self.rig.level.recompute(TEST_USER, today=d("2026-09-13"), persist=False)
        self.assertEqual(preview.continuous_days, 10)
        self.assertEqual(preview.gap_days, 3)
        self.assertEqual(preview.level_code, "PANDA_LV2")
        self.assertTrue(preview.break_pending)
        self.assertEqual(preview.break_deadline_date, "2026-09-15")

    def test_missing_single_day_breaks_streak_on_next_chat(self):
        """5.1a：向过去回溯遇到第一个缺失自然日即中断（补签卡即用于填补该缺口）。"""
        self.chat_days("2026-09-01", 5)
        # 跳过 09-06，09-07 再来
        result = self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-07"))
        self.assertEqual(result.level.continuous_days, 1)
        self.assertEqual(result.level.level_code, "NONE")
        self.assertEqual(result.level.change_type, "RESET")

    # ---------- 断签（FR-17 / FR-13） ----------
    def test_break_resets_level_but_keeps_balance(self):
        self.chat_days("2026-09-01", 10)
        balance_before = self.rig.points.get_balance(TEST_USER)
        ledger_before = len(self.rig.ledger())
        self.assertEqual(
            self.rig.gamification.get_level_status(TEST_USER, today=d("2026-09-10"))["levelCode"],
            "PANDA_LV2",
        )

        # 连续 5 天未对话
        status = self.rig.level.recompute(TEST_USER, today=d("2026-09-15"), persist=True)
        self.assertEqual(status.level_code, "NONE")
        self.assertEqual(status.continuous_days, 0)
        self.assertTrue(status.level_changed)
        self.assertEqual(status.change_type, "RESET")

        self.assertEqual(self.rig.points.get_balance(TEST_USER), balance_before)
        self.assertEqual(len(self.rig.ledger()), ledger_before, "断签不得产生任何积分流水")
        self.assertNotIn("RESET", [e.get("reason_code") for e in self.rig.ledger()])

    def test_gap_of_four_days_still_keeps_level(self):
        self.chat_days("2026-09-01", 7)  # 最后有效对话 09-07
        status = self.rig.level.recompute(TEST_USER, today=d("2026-09-10"), persist=False)
        self.assertEqual(status.gap_days, 3)
        self.assertEqual(status.level_code, "PANDA_LV2")
        status = self.rig.level.recompute(TEST_USER, today=d("2026-09-11"), persist=False)
        self.assertEqual(status.gap_days, 4)
        self.assertEqual(status.level_code, "PANDA_LV2")

    # ---------- 纪念日（4.3 / EDGE-4） ----------
    def test_anniversary_grant_is_idempotent_and_stacks(self):
        first = self.rig.points.grant_anniversary(
            TEST_USER, d("2026-12-26"), name="纪念日", points=100
        )
        again = self.rig.points.grant_anniversary(
            TEST_USER, d("2026-12-26"), name="纪念日", points=100
        )
        self.assertTrue(first.created)
        self.assertFalse(again.created)

        activity = self.rig.points.record_user_activity(TEST_USER, today=d("2026-12-26"))
        self.assertEqual(activity.balance, 101)
        entries = self.rig.ledger()
        self.assertEqual(
            sorted(entry["reason_code"] for entry in entries),
            sorted([REASON_ANNIVERSARY, REASON_DAILY_FIRST_CHAT]),
        )
        anniversary = next(e for e in entries if e["reason_code"] == REASON_ANNIVERSARY)
        self.assertEqual(anniversary["change_amount"], 100)
        self.assertEqual(anniversary["balance_after"], 100)

    def test_taki_birthday_is_configured(self):
        rules = self.rig.gamification.config.get_points_rules()
        dates = {entry["date"]: entry for entry in rules["anniversaries"]}
        self.assertIn("12-26", dates)
        self.assertIn("08-09", dates)
        self.assertEqual(dates["08-09"]["points"], 100)

    # ---------- 幂等（FR-13） ----------
    def test_ledger_idempotency_key_blocks_replay(self):
        self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-01"))
        keys = [entry["idempotency_key"] for entry in self.rig.ledger()]
        self.assertEqual(len(keys), len(set(keys)), "流水幂等键必须唯一")
        self.assertIn(f"daily_first_chat:{TEST_USER}:2026-09-01", keys)


class BusinessDateTestCase(unittest.TestCase):
    def test_business_timezone_defaults_to_utc8(self):
        import datetime as _dt

        from core.time_utils import business_date_from_ms, get_business_tz_offset_hours, iter_dates

        self.assertEqual(get_business_tz_offset_hours(), 8.0)
        # UTC 15:30 == 北京时间 23:30（当天）；UTC 16:30 == 北京时间次日 00:30
        utc_dt = _dt.datetime(2026, 9, 1, 15, 30, tzinfo=_dt.timezone.utc)
        self.assertEqual(
            business_date_from_ms(int(utc_dt.timestamp() * 1000)).isoformat(), "2026-09-01"
        )
        utc_dt2 = _dt.datetime(2026, 9, 1, 16, 30, tzinfo=_dt.timezone.utc)
        self.assertEqual(
            business_date_from_ms(int(utc_dt2.timestamp() * 1000)).isoformat(), "2026-09-02"
        )
        self.assertEqual(
            [value.isoformat() for value in iter_dates(d("2026-09-01"), d("2026-09-03"))],
            ["2026-09-01", "2026-09-02", "2026-09-03"],
        )


class BusinessPeriodTestCase(unittest.TestCase):
    """时段判定由服务端完成（确定性），不再让模型按 HH:MM 自己猜。"""

    def test_period_boundaries(self):
        import datetime as _dt

        from core.time_utils import build_time_block, describe_business_period

        cases = [
            ("23:00", "深夜"),
            ("00:30", "深夜"),
            ("04:59", "深夜"),
            ("05:00", "清晨"),
            ("08:59", "清晨"),
            ("09:00", "上午"),
            ("11:59", "上午"),
            ("12:00", "下午"),
            ("17:59", "下午"),
            ("18:00", "晚上"),
            ("22:59", "晚上"),
        ]
        for text, expected in cases:
            hour, minute = (int(part) for part in text.split(":"))
            moment = _dt.datetime(2026, 9, 10, hour, minute)
            with self.subTest(time=text):
                self.assertEqual(describe_business_period(moment), expected)

    def test_time_block_contains_both_lines(self):
        import datetime as _dt

        from core.time_utils import build_time_block

        block = build_time_block(_dt.datetime(2026, 9, 10, 2, 14))
        self.assertIn("【当前北京时间】：02:14", block)
        self.assertIn("【当前时段】：深夜", block)
        self.assertIn("系统已判定", block)


class MakeupCardTestCase(unittest.TestCase):
    """补签卡单测（PRD 4.5 / 5.4 / 6.2 / FR-19 ~ FR-22 / EDGE-5 / EDGE-6）。"""

    def setUp(self):
        self._tmp, self.rig = make_rig()
        self.addCleanup(self._tmp.cleanup)

    def chat_days(self, start: str, count: int):
        from services.gamification.progress_store import SOURCE_CHAT

        begin = d(start)
        for offset in range(count):
            self.rig.points.record_user_activity(
                TEST_USER, source=SOURCE_CHAT, today=begin + timedelta(days=offset)
            )

    def test_first_seen_grants_current_month_card(self):
        card = self.rig.makeup.ensure_initial_grant(TEST_USER)
        self.assertIsNotNone(card)
        self.assertEqual(card["status"], "AVAILABLE")
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 1)
        self.assertIsNone(self.rig.makeup.ensure_initial_grant(TEST_USER))

    def test_monthly_grant_and_cross_month_carryover(self):
        self.rig.makeup.grant_for_month(TEST_USER, "2026-01")
        self.rig.makeup.grant_for_month(TEST_USER, "2026-02")
        self.rig.makeup.grant_for_month(TEST_USER, "2026-03")
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 3)
        self.assertIsNone(self.rig.makeup.grant_for_month(TEST_USER, "2026-03"))
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 3)

    def test_accumulation_cap_is_twelve(self):
        for month in range(1, 15):
            self.rig.makeup.grant_for_month(TEST_USER, f"2026-{month:02d}")
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 12)

    def test_grant_resumes_after_consumption_within_same_month(self):
        for month in range(1, 14):
            self.rig.makeup.grant_for_month(TEST_USER, f"2026-{month:02d}")
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 12)
        self.assertNotEqual(
            self.rig.makeup.get_summary(TEST_USER)["lastGrantedMonth"], "2026-13"
        )
        self.rig.makeup.use_card(TEST_USER, "2026-01-05", today=d("2026-01-10"))
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 11)
        card = self.rig.makeup.grant_for_month(TEST_USER, "2026-13")
        self.assertIsNotNone(card)
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 12)

    def test_use_card_restores_level_after_break(self):
        self.chat_days("2026-09-01", 10)
        self.assertEqual(
            self.rig.gamification.get_level_status(TEST_USER, today=d("2026-09-10"))["levelCode"],
            "PANDA_LV2",
        )
        result = self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-12"))
        self.assertEqual(result.level.level_code, "NONE")
        self.assertEqual(result.level.change_type, "RESET")

        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 1)
        use = self.rig.makeup.use_card(TEST_USER, "2026-09-11", today=d("2026-09-12"))
        self.assertTrue(use.ok, use.message)
        self.assertEqual(use.target_date, "2026-09-11")
        self.assertEqual(use.level.continuous_days, 12)
        self.assertEqual(use.level.level_code, "PANDA_LV2")
        self.assertEqual(use.level.change_type, "RESTORE")
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 0)

        snapshot = self.rig.gamification.progress_store.snapshot()
        entries = [e for e in snapshot["daily_activity_log"].values() if e["user_id"] == TEST_USER]
        sources = {e["activity_date"]: e["source"] for e in entries}
        self.assertEqual(sources["2026-09-11"], "MAKEUP_CARD")
        self.assertEqual(sources["2026-09-12"], "CHAT")

    def test_use_card_does_not_create_points_ledger(self):
        self.rig.makeup.ensure_initial_grant(TEST_USER)
        self.chat_days("2026-09-01", 4)
        balance_before = self.rig.points.get_balance(TEST_USER)
        ledger_before = len(self.rig.ledger())

        use = self.rig.makeup.use_card(TEST_USER, "2026-09-05", today=d("2026-09-06"))
        self.assertTrue(use.ok, use.message)
        self.assertEqual(self.rig.points.get_balance(TEST_USER), balance_before)
        self.assertEqual(len(self.rig.ledger()), ledger_before)

    def test_use_card_backfills_milestone_reward_once(self):
        self.chat_days("2026-09-01", 2)
        self.rig.makeup.ensure_initial_grant(TEST_USER)
        self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-04"))

        before = len([e for e in self.rig.ledger() if e["reason_code"] == "STREAK_3_DAY"])
        use = self.rig.makeup.use_card(TEST_USER, "2026-09-03", today=d("2026-09-04"))
        self.assertTrue(use.ok, use.message)
        self.assertEqual(use.level.continuous_days, 4)
        created = [entry for entry in use.rewards if entry["reason_code"] == "STREAK_3_DAY"]
        self.assertEqual(len(created), 1)
        after = len([e for e in self.rig.ledger() if e["reason_code"] == "STREAK_3_DAY"])
        self.assertEqual(after - before, 1)

    def test_use_card_without_card_fails(self):
        result = self.rig.makeup.use_card(TEST_USER, "2026-09-01", today=d("2026-09-10"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "MAKEUP_CARD_NOT_ENOUGH")

    def test_use_card_rejects_date_with_existing_activity(self):
        self.rig.makeup.ensure_initial_grant(TEST_USER)
        self.rig.points.record_user_activity(TEST_USER, today=d("2026-09-01"))
        result = self.rig.makeup.use_card(TEST_USER, "2026-09-01", today=d("2026-09-10"))
        self.assertFalse(result.ok)
        self.assertEqual(result.error_code, "DATE_ALREADY_ACTIVE")
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 1)

    def test_use_card_rejects_future_and_bad_format(self):
        self.rig.makeup.ensure_initial_grant(TEST_USER)
        future = self.rig.makeup.use_card(TEST_USER, "2026-09-30", today=d("2026-09-10"))
        self.assertFalse(future.ok)
        self.assertEqual(future.error_code, "TARGET_DATE_IN_FUTURE")

        bad = self.rig.makeup.use_card(TEST_USER, "2026/09/01", today=d("2026-09-10"))
        self.assertFalse(bad.ok)
        self.assertEqual(bad.error_code, "INVALID_TARGET_DATE")

    def test_history_and_summary(self):
        self.rig.makeup.grant_for_month(TEST_USER, "2026-01")
        self.rig.makeup.grant_for_month(TEST_USER, "2026-02")
        self.rig.makeup.use_card(TEST_USER, "2026-01-03", today=d("2026-02-10"))
        history = self.rig.makeup.get_history(TEST_USER)
        self.assertEqual(history["total"], 2)
        self.assertEqual(history["summary"]["available"], 1)
        self.assertEqual(history["summary"]["used"], 1)
        used = next(card for card in history["items"] if card["status"] == "USED")
        self.assertEqual(used["used_for_date"], "2026-01-03")
        self.assertEqual(used["granted_month"], "2026-01")

    def test_cap_config_is_twelve_by_default(self):
        rules = self.rig.gamification.config.get_points_rules()
        self.assertEqual(rules["makeup_card"]["max_available"], 12)
        self.assertEqual(rules["makeup_card"]["monthly_grant"], 1)


class PointsJobsTestCase(unittest.TestCase):
    """定时任务单测（PRD 6.2 / FR-18 / FR-19 / 4.3 / EDGE-8）。"""

    def setUp(self):
        self._tmp, self.rig = make_rig()
        self.addCleanup(self._tmp.cleanup)

    @staticmethod
    def _run(coro):
        import asyncio

        return asyncio.run(coro)

    def chat_days(self, start: str, count: int):
        from services.gamification.progress_store import SOURCE_CHAT

        begin = d(start)
        for offset in range(count):
            self.rig.points.record_user_activity(
                TEST_USER, source=SOURCE_CHAT, today=begin + timedelta(days=offset)
            )

    def test_warning_pushed_at_three_and_four_days_gap_only_once_per_day(self):
        self.chat_days("2026-09-01", 7)
        result = self._run(self.rig.jobs.scan_breaks(today=d("2026-09-10")))
        self.assertEqual(result["warned"], [TEST_USER])

        warnings = self.rig.events_of("streak.warning")
        self.assertEqual(len(warnings), 1)
        payload = warnings[0]["payload"]
        self.assertEqual(payload["gapDays"], 3)
        self.assertEqual(payload["remainingDays"], 2)
        self.assertEqual(payload["levelCode"], "PANDA_LV2")
        self.assertEqual(payload["deadlineDate"], "2026-09-12")
        self._run(self.rig.jobs.scan_breaks(today=d("2026-09-10")))
        self.assertEqual(len(self.rig.events_of("streak.warning")), 1)

    def test_warning_again_on_next_gap_day(self):
        self.chat_days("2026-09-01", 7)
        self._run(self.rig.jobs.scan_breaks(today=d("2026-09-10")))
        result = self._run(self.rig.jobs.scan_breaks(today=d("2026-09-11")))
        self.assertEqual(result["warned"], [TEST_USER])
        self.assertEqual(len(self.rig.events_of("streak.warning")), 2)
        self.assertEqual(self.rig.events_of("streak.warning")[-1]["payload"]["remainingDays"], 1)

    def test_break_scan_resets_level_and_notifies_all_connections(self):
        self.chat_days("2026-09-01", 7)
        balance_before = self.rig.points.get_balance(TEST_USER)
        result = self._run(self.rig.jobs.scan_breaks(today=d("2026-09-13")))
        self.assertEqual(result["broken"], [TEST_USER])

        events = self.rig.events_of("level.changed")
        self.assertTrue(events)
        payload = events[-1]["payload"]
        self.assertEqual(payload["levelCode"], "NONE")
        self.assertEqual(payload["prevLevelCode"], "PANDA_LV2")
        self.assertEqual(payload["changeType"], "RESET")
        self.assertEqual([user for user, _event in self.rig.events], [TEST_USER] * len(self.rig.events))

        stored = self.rig.gamification.progress_store.snapshot()["user_progress"][TEST_USER]
        self.assertEqual(stored["level_code"], "NONE")
        self.assertEqual(stored["continuous_days"], 0)
        self.assertEqual(self.rig.points.get_balance(TEST_USER), balance_before)

        self._run(self.rig.jobs.scan_breaks(today=d("2026-09-14")))
        self.assertEqual(len(self.rig.events_of("level.changed")), 1)

    def test_no_notice_for_user_without_level(self):
        self.chat_days("2026-09-01", 1)
        self._run(self.rig.jobs.scan_breaks(today=d("2026-09-10")))
        self.assertEqual(self.rig.events_of("level.changed"), [])

    def test_monthly_makeup_card_granted_once_per_month(self):
        result = self._run(self.rig.jobs.grant_monthly_makeup_cards(today=d("2026-10-01")))
        self.assertEqual(result["granted"], [TEST_USER])
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 1)
        again = self._run(self.rig.jobs.grant_monthly_makeup_cards(today=d("2026-10-20")))
        self.assertEqual(again["granted"], [])
        next_month = self._run(self.rig.jobs.grant_monthly_makeup_cards(today=d("2026-11-01")))
        self.assertEqual(next_month["granted"], [TEST_USER])
        self.assertEqual(self.rig.makeup.get_available_count(TEST_USER), 2)

    def test_anniversary_granted_unconditionally_on_configured_dates(self):
        from services.gamification.progress_store import REASON_ANNIVERSARY

        result = self._run(self.rig.jobs.grant_anniversaries(today=d("2026-12-26")))
        self.assertEqual(len(result["granted"]), 1)
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 100)
        entry = self.rig.ledger()[0]
        self.assertEqual(entry["reason_code"], REASON_ANNIVERSARY)
        self.assertEqual(entry["note"], "纪念日")

        self._run(self.rig.jobs.grant_anniversaries(today=d("2026-12-26")))
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 100)

        self._run(self.rig.jobs.grant_anniversaries(today=d("2027-12-26")))
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 200)

    def test_taki_birthday_granted_on_august_ninth(self):
        result = self._run(self.rig.jobs.grant_anniversaries(today=d("2026-08-09")))
        self.assertEqual(len(result["granted"]), 1)
        self.assertEqual(result["granted"][0]["name"], "Taki生日")
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 100)

    def test_no_grant_on_ordinary_day(self):
        result = self._run(self.rig.jobs.grant_anniversaries(today=d("2026-09-10")))
        self.assertEqual(result["granted"], [])
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 0)

    def test_anniversary_stacks_with_daily_first_chat(self):
        from services.gamification.progress_store import REASON_ANNIVERSARY

        self._run(self.rig.jobs.grant_anniversaries(today=d("2026-12-26")))
        self.rig.points.record_user_activity(TEST_USER, today=d("2026-12-26"))
        reasons = [entry["reason_code"] for entry in self.rig.ledger()]
        self.assertEqual(sorted(reasons), sorted([REASON_ANNIVERSARY, "DAILY_FIRST_CHAT"]))
        self.assertEqual(self.rig.points.get_balance(TEST_USER), 101)


_LOCK_CHILD_SOURCE = r"""
import os

os.environ["DATA_ENC_KEY"] = os.environ["LOCK_TEST_ENC_KEY"]
import sys

sys.path.insert(0, os.environ["LOCK_TEST_PACKAGE_ROOT"])

from services.gamification.progress_store import acquire_file_lock, release_file_lock

fd = os.open(os.environ["LOCK_TEST_LOCK_PATH"], os.O_CREAT | os.O_RDWR, 0o600)
try:
    acquire_file_lock(fd, exclusive=True)
    with open(os.environ["LOCK_TEST_MARKER"], "w", encoding="utf-8") as fh:
        fh.write("acquired")
    release_file_lock(fd)
finally:
    os.close(fd)
"""


class FileLockSemanticsTestCase(unittest.TestCase):
    """跨进程文件锁单测（PRD EDGE-1「多设备并发超扣」防护）。"""

    def setUp(self):
        import base64
        import logging
        import os
        import tempfile
        import threading
        from services.gamification.progress_store import ProgressStore

        self._os = os
        self._threading = threading
        self._test_key = base64.urlsafe_b64encode(b"7" * 32).decode("utf-8").rstrip("=")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base_dir = tmp.name
        self.data_path = os.path.join(self.base_dir, "progress_data.json")
        self.lock_path = f"{self.data_path}.lock"

        self._prev_env = {
            key: os.environ.get(key)
            for key in ("DATA_ENC_KEY", "DATA_AUTO_MIGRATE", "DATA_BACKUP_ON_MIGRATE")
        }
        self.addCleanup(self._restore_env)
        os.environ["DATA_ENC_KEY"] = self._test_key
        os.environ["DATA_AUTO_MIGRATE"] = "0"
        os.environ["DATA_BACKUP_ON_MIGRATE"] = "0"

        self.logger = logging.getLogger("test-progress-store-file-lock")
        self.store_a = ProgressStore(self.data_path, self.logger)
        self.store_b = ProgressStore(self.data_path, self.logger)

        self._fds: list[int] = []
        self._threads: list = []
        self.addCleanup(self._close_fds)

    def _restore_env(self) -> None:
        for key, value in self._prev_env.items():
            if value is None:
                self._os.environ.pop(key, None)
            else:
                self._os.environ[key] = value

    def _open_lock_fd(self) -> int:
        fd = self._os.open(self.lock_path, self._os.O_CREAT | self._os.O_RDWR, 0o600)
        self._fds.append(fd)
        return fd

    def _close_fds(self) -> None:
        for thread in self._threads:
            thread.join(timeout=10)
        for fd in self._fds:
            try:
                self._os.close(fd)
            except OSError:
                pass

    def _start(self, target):
        thread = self._threading.Thread(target=target, daemon=True)
        self._threads.append(thread)
        thread.start()
        return thread

    def test_transaction_excludes_other_instance(self):
        held = self._threading.Event()
        let_go = self._threading.Event()
        second_entered = self._threading.Event()

        def holder():
            with self.store_a.transaction() as data:
                data["user_progress"]["u1"] = {"continuous_days": 1}
                held.set()
                let_go.wait(10)

        def waiter():
            with self.store_b.transaction() as data:
                data["user_progress"]["u2"] = {"continuous_days": 2}
                second_entered.set()

        self._start(holder)
        self.assertTrue(held.wait(10))
        self._start(waiter)
        self.assertFalse(second_entered.wait(0.6))
        let_go.set()
        self.assertTrue(second_entered.wait(10))
        self.assertIn("u2", self.store_a.snapshot()["user_progress"])

    def test_lock_primitive_blocks_second_handle(self):
        from services.gamification.progress_store import acquire_file_lock, release_file_lock

        fd_holder = self._open_lock_fd()
        acquire_file_lock(fd_holder, exclusive=True)
        acquired = self._threading.Event()
        fd_other = self._open_lock_fd()

        def contender():
            acquire_file_lock(fd_other, exclusive=True)
            acquired.set()
            release_file_lock(fd_other)

        self._start(contender)
        self.assertFalse(acquired.wait(0.5))
        release_file_lock(fd_holder)
        self.assertTrue(acquired.wait(10))

    def test_other_process_cannot_lock_while_held(self):
        import subprocess
        import sys
        import time

        package_root = self._os.path.dirname(self._os.path.dirname(self._os.path.abspath(__file__)))
        marker = self._os.path.join(self.base_dir, "child-acquired.marker")
        env = self._os.environ.copy()
        env.update(
            {
                "LOCK_TEST_PACKAGE_ROOT": package_root,
                "LOCK_TEST_ENC_KEY": self._test_key,
                "LOCK_TEST_LOCK_PATH": self.lock_path,
                "LOCK_TEST_MARKER": marker,
            }
        )

        child = None
        try:
            with self.store_a.transaction():
                child = subprocess.Popen(
                    [sys.executable, "-c", _LOCK_CHILD_SOURCE],
                    cwd=package_root,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                time.sleep(1.0)
                self.assertFalse(self._os.path.exists(marker))
            stdout, stderr = child.communicate(timeout=30)
            self.assertEqual(child.returncode, 0, f"子进程失败: {stderr}\n{stdout}")
            self.assertTrue(self._os.path.exists(marker))
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.communicate(timeout=10)

    def test_lock_released_on_exception_and_reacquirable(self):
        with self.assertRaises(RuntimeError):
            with self.store_a.transaction() as data:
                data["meta"]["should_be_discarded"] = True
                raise RuntimeError("boom")

        acquired = self._threading.Event()

        def reacquire():
            with self.store_b.transaction() as data:
                data["meta"]["reacquired"] = True
            acquired.set()

        self._start(reacquire)
        self.assertTrue(acquired.wait(10))
        self.assertNotIn("should_be_discarded", self.store_a.snapshot()["meta"])
        self.assertTrue(self.store_a.snapshot()["meta"].get("reacquired"))

    def test_lock_is_reusable_after_release(self):
        for index in range(20):
            with self.store_a.transaction() as data:
                data["meta"]["round"] = index
            self.assertEqual(self.store_a.snapshot()["meta"]["round"], index)

        acquired = self._threading.Event()

        def alternate():
            with self.store_b.transaction():
                pass
            acquired.set()

        self._start(alternate)
        self.assertTrue(acquired.wait(10))

    def test_shared_request_does_not_bypass_exclusive_holder(self):
        from services.gamification.progress_store import acquire_file_lock, release_file_lock

        fd_holder = self._open_lock_fd()
        acquire_file_lock(fd_holder, exclusive=True)
        fd_shared = self._open_lock_fd()
        shared_acquired = self._threading.Event()

        def shared_requester():
            acquire_file_lock(fd_shared, exclusive=False)
            shared_acquired.set()
            release_file_lock(fd_shared)

        self._start(shared_requester)
        self.assertFalse(shared_acquired.wait(0.5))
        release_file_lock(fd_holder)
        self.assertTrue(shared_acquired.wait(10))

    def test_snapshot_lock_is_acquired_and_released(self):
        for _ in range(5):
            self.assertIsInstance(self.store_a.snapshot(), dict)

        done = self._threading.Event()

        def other_snapshot():
            self.store_b.snapshot()
            done.set()

        self._start(other_snapshot)
        self.assertTrue(done.wait(10))


class StagingSettingsTests(unittest.TestCase):
    """Regression cases for interaction config, refund degradation, and weather city validation."""

    def test_config_recovery_restart_manual_revision_and_snapshot_isolation(self):
        import json
        import logging
        from pathlib import Path
        from services.gamification.interaction_config_service import ConfigRevisionConflict, InteractionConfigService

        tmp, rig = make_rig()
        with tmp:
            service = rig.gamification.config
            original = service.get_config()
            changed = service.update_sections(
                {"interaction_items": [{**item, "cost_points": 17} for item in original["interaction_items"]]},
                expected_revision=original["revision"],
            )
            detached = service.get_config()
            detached["interaction_items"][0]["cost_points"] = 99
            Path(service.path).write_text("{损坏", encoding="utf-8")
            for candidate in (service, InteractionConfigService(service.config_dir, logging.getLogger("test"))):
                self.assertEqual(candidate.get_item("coffee")["cost_points"], 17)
                self.assertTrue(candidate.degraded)
            manual = {**changed, "interaction_items": [{**item, "cost_points": 19} for item in changed["interaction_items"]]}
            Path(service.path).write_text(json.dumps(manual), encoding="utf-8")
            current = service.get_config()
            self.assertGreater(current["revision"], changed["revision"])
            self.assertEqual(current["interaction_items"][0]["cost_points"], 19)
            with self.assertRaises(ConfigRevisionConflict):
                service.update_sections({"points_rules": original["points_rules"]}, expected_revision=changed["revision"])

    def test_config_rejects_templates_and_parallel_stale_writes(self):
        import logging
        from services.gamification.interaction_config_service import ConfigRevisionConflict, ConfigValidationError, InteractionConfigService

        tmp, rig = make_rig()
        with tmp:
            service = rig.gamification.config
            original = service.get_config()
            for template in ("{unknown}", "{item_name", "{item_name.__class__}", "{cost_points:wrong}", "{}", "{cost_points:{item_name}}"):
                with self.subTest(template=template), self.assertRaises(ConfigValidationError):
                    service.update_sections({"prompt_templates": {**original["prompt_templates"], "coffee": template}})
            other = InteractionConfigService(service.config_dir, logging.getLogger("test"))

            def update(candidate):
                try:
                    return candidate.update_sections({"points_rules": original["points_rules"]}, expected_revision=original["revision"])
                except ConfigRevisionConflict:
                    return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(update, (service, other)))
            self.assertEqual(sum(result is not None for result in results), 1)
            self.assertEqual(service.get_config()["revision"], original["revision"] + 1)

    def test_unrecoverable_config_stops_new_gifts_but_keeps_refunds(self):
        import logging
        from pathlib import Path
        from services.gamification.interaction_config_service import ConfigUnavailableError, InteractionConfigService

        tmp, rig = make_rig()
        with tmp:
            rig.points.adjust_balance(TEST_USER, 20)
            rig.points.deduct_for_item(TEST_USER, "coffee", 5, "old-paid")
            service = rig.gamification.config
            for path in (service.path, service.last_good_path):
                Path(path).write_text("{损坏", encoding="utf-8")
            restarted = InteractionConfigService(service.config_dir, logging.getLogger("test"))
            rig.points.config_service = restarted
            with self.assertRaises(ConfigUnavailableError):
                restarted.get_config()
            with self.assertRaises(ConfigUnavailableError):
                rig.points.deduct_for_item(TEST_USER, "coffee", 5, "new")
            self.assertTrue(rig.points.refund_item(TEST_USER, "coffee", 5, "old-paid").created)
            self.assertEqual(rig.points.get_balance(TEST_USER), 20)
            self.assertEqual(restarted.get_points_rules()["daily_first_chat_points"], 1)

    def test_config_dual_write_failure_is_not_reported_as_publication_success(self):
        from unittest.mock import patch

        tmp, rig = make_rig()
        with tmp:
            service = rig.gamification.config
            original = service.get_config()
            write = service._write_atomic

            def fail_current(config, path=None):
                if path is None:
                    raise OSError("合成当前配置同步失败")
                write(config, path)

            with patch.object(service, "_write_atomic", side_effect=fail_current), self.assertRaises(OSError):
                service.update_sections({"points_rules": {**original["points_rules"], "interaction_daily_limit": 2}})

    def test_default_budget_and_invalid_configuration(self):
        from services.gamification.interaction_config_service import ConfigValidationError, default_config, validate_points_rules

        rules = default_config()["points_rules"]
        self.assertEqual(rules["deepseek_retry"]["total_timeout_seconds"], 60)
        self.assertEqual(rules["deepseek_retry"]["attempt_timeout_seconds"], 20)
        for field in ("total_timeout_seconds", "attempt_timeout_seconds"):
            for value in (0, -1, "nan", "inf", "invalid", None):
                with self.subTest(field=field, value=value), self.assertRaises(ConfigValidationError):
                    validate_points_rules({**rules, "deepseek_retry": {**rules["deepseek_retry"], field: value}})

    def test_invalid_city_never_overwrites_previous_setting(self):
        from pathlib import Path
        import tempfile
        from services.persona.weather_service import WeatherService

        with tempfile.TemporaryDirectory() as directory:
            service = WeatherService(directory, "", "", "")
            service.set_city("北京")
            for city in ("", "39。9042116，4。074", "39.9042,116.4074", "91,181", "NaN,Infinity", "北京，", "1234", "北京\n上海"):
                with self.subTest(city=city), self.assertRaises(ValueError):
                    service.set_city(city)
                self.assertEqual(Path(service.city_file).read_text(encoding="utf-8"), "北京")
            for city in ("上海", "New York", "St. Louis", "Xi'an", "101010100", "auto_ip"):
                service.set_city(city)
                self.assertEqual(service.get_current_city(), city)


if __name__ == "__main__":
    unittest.main()
