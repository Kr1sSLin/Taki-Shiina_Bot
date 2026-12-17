"""Unit, distribution, SQLite read-only gift lookup, and ReplyChecker tests for mood engine v3.5."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from services.chat.input_budget import json_bytes
from services.chat.reply_check import ReplyChecker, hard_violations
from services.chat.text_generation import PromptMessageAssembler, _TurnContext, _chat_temperature
from services.contracts import ChatCommand
from services.gamification.interaction_config_service import DEFAULT_PROMPT_TEMPLATES
from services.persona.mood_undercurrent import (
    ALL_MOOD_CARDS,
    HIGH_THRESHOLD,
    HYSTERESIS,
    LOW_THRESHOLD,
    MOOD_ENABLED_ENV,
    MOOD_VERSION,
    POOL_VERSION,
    TOKYO,
    ConfirmedGift,
    append_mood_if_within_budget,
    build_mood_block,
    classify_state,
    draw_hour_card,
    evaluate_gift_resonance,
    evaluate_mood,
    format_gift_echoes,
    has_completed_daily_today,
    mood_enabled,
    parse_confirmed_gifts,
    resolve_turn_moment,
    select_recent_gift_echoes,
    should_inject_mood,
)
from services.chat_store.domain_cipher import DomainCipher
from services.reliable_chat_store import ReliableChatStore


class _DummyService:
    @staticmethod
    def history_context(history, *, limit, after_separator):
        return history[-limit:], []

    @staticmethod
    def messages(system, history, anchor, user_message):
        return [
            {"role": "system", "content": system},
            *history,
            {"role": "system", "content": anchor},
            user_message,
        ]


class _DummyGenerator:
    @staticmethod
    def _select_cached_history_window(owner, exchanges):
        return list(exchanges)


def _find_hour_for(owner: str, *, state: str | None = None, card_id: str | None = None, tag: str | None = None) -> datetime:
    base = datetime(2026, 12, 15, 0, 0, tzinfo=TOKYO)
    for offset in range(720):
        candidate = base + timedelta(hours=offset)
        reading = evaluate_mood(owner, candidate)
        if state is not None and reading.state != state:
            continue
        if card_id is not None and reading.card.card_id != card_id:
            continue
        if tag is not None and reading.card.tag != tag:
            continue
        return candidate
    raise AssertionError(f"could not find hour for state={state} card_id={card_id} tag={tag}")


def _make_turn(
    *,
    owner: str = "owner-wire",
    use_llm_checker: bool = False,
    text: str = "今天天气还行",
    interactions: list[dict] | None = None,
    character_daily: list[dict] | None = None,
    recent_recall: dict | None = None,
    turn_clock_ts: float = 1797336000.0,
) -> _TurnContext:
    context = {
        "public_policy_version": "08-v0.3",
        "allowed_history": [],
        "formal_memories": [],
        "official_lore": [],
        "character_daily": character_daily or [],
        "character_time": {"character_date": "2026-12-15"},
        "current_input": [{"source_id": "source:m1", "text": text, "received_at": None, "origin": "authenticated_user"}],
    }
    if recent_recall is not None:
        context["recent_recall"] = recent_recall
    return _TurnContext(
        owner=owner,
        service=_DummyService(),
        use_llm_checker=use_llm_checker,
        system="base-system",
        static_system="static-system",
        dynamic_env="【当前北京时间】：20:00\n【当前时段】：晚上（系统已判定，直接采用，不要再自行推断时段）",
        history=[],
        tails=[],
        is_http=False,
        raw_user_text=text,
        text=text,
        memories=[],
        char_time={"character_date": "2026-12-15"},
        context=context,
        recent_users=[],
        turn_clock_ts=turn_clock_ts,
        plain_question=not bool(interactions),
        interactions=interactions or [],
    )


class MoodUndercurrentTests(unittest.TestCase):
    def test_default_flag_is_disabled(self):
        with patch.dict("os.environ", {MOOD_ENABLED_ENV: "0"}):
            self.assertFalse(mood_enabled())
        with patch.dict("os.environ", {MOOD_ENABLED_ENV: "1"}):
            self.assertTrue(mood_enabled())

    def test_chat_temperature_defaults_and_clamps(self):
        with patch.dict("os.environ", {"CHAT_TEMPERATURE": ""}):
            self.assertEqual(_chat_temperature(), 1.05)
        with patch.dict("os.environ", {"CHAT_TEMPERATURE": "1.12"}):
            self.assertEqual(_chat_temperature(), 1.12)
        with patch.dict("os.environ", {"CHAT_TEMPERATURE": "9.5"}):
            self.assertEqual(_chat_temperature(), 2.0)
        with patch.dict("os.environ", {"CHAT_TEMPERATURE": "invalid"}):
            self.assertEqual(_chat_temperature(), 1.05)

    def test_deterministic_and_timezone_invariant(self):
        utc_time = datetime(2026, 12, 15, 14, 25, tzinfo=timezone.utc)
        tokyo_time = utc_time.astimezone(TOKYO)
        beijing_time = utc_time.astimezone(timezone(timedelta(hours=8)))

        r1 = evaluate_mood("owner-alpha", utc_time)
        r2 = evaluate_mood("owner-alpha", tokyo_time)
        r3 = evaluate_mood("owner-alpha", beijing_time)
        self.assertEqual(r1, r2)
        self.assertEqual(r2, r3)
        self.assertEqual(r1, evaluate_mood("owner-alpha", tokyo_time.replace(minute=59, second=59)))

    def test_naive_datetime_rejected(self):
        with self.assertRaises(ValueError):
            evaluate_mood("owner-alpha", datetime(2026, 12, 15, 22, 0))

    def test_hysteresis_prevents_boundary_flicker(self):
        self.assertEqual(classify_state(LOW_THRESHOLD + 2.0, "low_battery"), "low_battery")
        self.assertEqual(classify_state(LOW_THRESHOLD + HYSTERESIS + 0.1, "low_battery"), "steady")
        self.assertEqual(classify_state(HIGH_THRESHOLD - 2.0, "warm_engaged"), "warm_engaged")
        self.assertEqual(classify_state(HIGH_THRESHOLD - HYSTERESIS - 0.1, "warm_engaged"), "steady")
        self.assertEqual(classify_state(LOW_THRESHOLD - 1.0, "steady"), "steady")
        self.assertEqual(classify_state(LOW_THRESHOLD - HYSTERESIS - 0.1, "steady"), "low_battery")

    def test_all_14_cards_clean_and_aligned_with_gift_templates(self):
        self.assertEqual(len(ALL_MOOD_CARDS), 14)
        self.assertEqual(len({c.card_id for c in ALL_MOOD_CARDS}), 14)
        forbidden = (
            "耐心偏低",
            "说话更冲",
            "不想被打扰",
            "正在排练",
            "刚排练",
            "去打工",
            "刚下班",
            "low_battery",
            "warm_engaged",
            "steady",
            MOOD_VERSION,
            POOL_VERSION,
        )
        for card in ALL_MOOD_CARDS:
            if card.flavor:
                self.assertEqual(hard_violations(card.flavor), [])
            for state in ("low_battery", "steady", "warm_engaged"):
                block = build_mood_block(state, card=card, is_gift_turn=False)
                if state == "steady" and not card.flavor:
                    self.assertEqual(block, "")
                    continue
                self.assertIn("【立希当前状态】", block)
                self.assertIn("情绪底色：", block)
                self.assertEqual(hard_violations(block), [])
                self.assertNotIn(card.card_id, block)
                self.assertNotIn("41.5", block)
                self.assertNotIn("58.5", block)
                for bad in forbidden:
                    self.assertNotIn(bad, block)

        for item_id in ("coffee", "energy_bar"):
            self.assertIn("【立希当前状态】", DEFAULT_PROMPT_TEMPLATES[item_id])
            self.assertIn("情绪底色", DEFAULT_PROMPT_TEMPLATES[item_id])

    def test_gift_resonance_matrix_including_white_dragon(self):
        c_tired = evaluate_gift_resonance("coffee", "tired")
        self.assertEqual(c_tired.bonus, 6.0)
        self.assertTrue(c_tired.neutralizes_card)
        self.assertTrue(c_tired.prompt_hint)

        c_sleepy = evaluate_gift_resonance("coffee", "sleepy")
        self.assertEqual(c_sleepy.bonus, -5.0)  # net +3 with base +8
        self.assertFalse(c_sleepy.neutralizes_card)

        e_focus = evaluate_gift_resonance("energy_bar", "focus_low")
        self.assertEqual(e_focus.bonus, 6.0)
        self.assertTrue(e_focus.neutralizes_card)

        g_restless = evaluate_gift_resonance("gamepad", "restless")
        self.assertEqual(g_restless.bonus, 6.0)
        self.assertTrue(g_restless.neutralizes_card)

        wd_restless = evaluate_gift_resonance("white_dragon", "restless")
        self.assertEqual(wd_restless.bonus, 4.0)
        self.assertTrue(wd_restless.neutralizes_card)
        self.assertIn("不抽烟", wd_restless.prompt_hint)

        wd_neutral = evaluate_gift_resonance("white_dragon", "neutral")
        self.assertEqual(wd_neutral.bonus, 0.0)
        self.assertIn("不抽烟", wd_neutral.prompt_hint)

        noodles = evaluate_gift_resonance("noodles", "tired")
        self.assertEqual(noodles.bonus, 0.0)
        self.assertEqual(noodles.prompt_hint, "")

    def test_p2b_unified_rolling_gift_cap_fixes_v2_day2_zero_bug_and_single_neutralize(self):
        day1_12 = datetime(2026, 12, 14, 12, 0, tzinfo=TOKYO)
        day1_14 = datetime(2026, 12, 14, 14, 0, tzinfo=TOKYO)
        day1_16 = datetime(2026, 12, 14, 16, 0, tzinfo=TOKYO)
        day2_12_05 = datetime(2026, 12, 15, 12, 5, tzinfo=TOKYO)

        gifts = [
            ConfirmedGift("req-1", "coffee", "咖啡", day1_12),
            ConfirmedGift("req-2", "coffee", "咖啡", day1_14),
            ConfirmedGift("req-3", "white_dragon", "白龙", day1_16),
            ConfirmedGift("req-4", "coffee", "咖啡", day2_12_05),
            # Duplicate request_id must be ignored.
            ConfirmedGift("req-4", "coffee", "咖啡", day2_12_05),
        ]
        base = evaluate_mood("owner-gift", day2_12_05, apply_gifts=False)
        with_gifts = evaluate_mood("owner-gift", day2_12_05, confirmed_gifts=gifts, apply_gifts=True)
        self.assertEqual(with_gifts.applied_gift_count, 3)  # req-2, req-3, req-4
        self.assertGreater(with_gifts.score, base.score)

        # Same tired hour receiving 2 coffees only gets neutralization bonus once.
        tired_dt = _find_hour_for("owner-tired", tag="tired")
        one_coffee = evaluate_mood(
            "owner-tired", tired_dt,
            confirmed_gifts=[ConfirmedGift("c1", "coffee", "咖啡", tired_dt)],
            apply_gifts=True,
        )
        two_coffees = evaluate_mood(
            "owner-tired", tired_dt,
            confirmed_gifts=[
                ConfirmedGift("c1", "coffee", "咖啡", tired_dt),
                ConfirmedGift("c2", "coffee", "咖啡", tired_dt + timedelta(minutes=1)),
            ],
            apply_gifts=True,
        )
        # First coffee adds 14*1.0=14; second gets base 8*0.6=4.8 (capped to 4.0 by 18.0 cap), NOT (8+6)*0.6.
        self.assertLessEqual(round(two_coffees.score - one_coffee.score, 2), 4.01)

    def test_echo_selection_and_formatting(self):
        now = datetime(2026, 12, 17, 23, 0, tzinfo=TOKYO)
        gifts = [
            ConfirmedGift("old", "noodles", "泡面", now - timedelta(hours=26)),  # expired >24h
            ConfirmedGift("g1", "coffee", "咖啡", now - timedelta(hours=10), source_id="gift_prev:1"),
            ConfirmedGift("g2", "energy_bar", "能量棒", now - timedelta(hours=6), source_id="gift_prev:2"),
            ConfirmedGift("g3", "gamepad", "手柄", now - timedelta(hours=4), source_id="gift_prev:3"),
            ConfirmedGift("g4", "white_dragon", "白龙", now - timedelta(hours=2), source_id="gift_prev:4"),
        ]
        echoes = select_recent_gift_echoes(now, gifts)
        self.assertEqual([g.request_id for g in echoes], ["g2", "g3", "g4"])
        text = format_gift_echoes(now, echoes)
        self.assertIn("约 6 小时前", text)
        self.assertIn("能量棒", text)
        self.assertIn("约 2 小时前", text)
        self.assertIn("白龙", text)
        self.assertIn("自己不抽", text)
        self.assertNotIn("泡面", text)
        self.assertEqual(hard_violations(text), [])

    def test_machine_guards_only_skip_system_flagged_paths(self):
        self.assertFalse(should_inject_mood(enabled=False, state="low_battery"))
        self.assertFalse(should_inject_mood(enabled=True, state="low_battery", is_direct_answer=True))
        self.assertFalse(should_inject_mood(enabled=True, state="warm_engaged", is_fact_summary=True))
        self.assertFalse(should_inject_mood(enabled=True, state="warm_engaged", has_recent_recall=True))
        self.assertFalse(should_inject_mood(enabled=True, state="low_battery", memory_clarification=True))
        self.assertFalse(should_inject_mood(enabled=True, state="steady", card_flavor="", is_gift_turn=False))
        self.assertTrue(should_inject_mood(enabled=True, state="steady", card_flavor="思路挺清楚", is_gift_turn=False))
        self.assertTrue(should_inject_mood(enabled=True, state="steady", card_flavor="", has_gift_echoes=True))
        self.assertTrue(should_inject_mood(enabled=True, state="steady", card_flavor="", is_gift_turn=True))

    def test_budget_overflow_skips_without_trimming(self):
        base_messages = [
            {"role": "system", "content": "static"},
            {"role": "system", "content": "tail"},
            {"role": "user", "content": "你好"},
        ]
        block = build_mood_block("warm_engaged")
        updated, injected = append_mood_if_within_budget(base_messages, block, mode="lightweight")
        self.assertTrue(injected)
        self.assertIn("【立希当前状态】", updated[1]["content"])

        base_size = json_bytes({"messages": base_messages})
        skipped, injected_tight = append_mood_if_within_budget(
            base_messages, block, mode="lightweight", max_input_bytes=base_size + 100
        )
        self.assertFalse(injected_tight)
        self.assertEqual(skipped, base_messages)

    def test_prompt_assembler_wiring_cards_resonance_echoes_and_controlled_checker(self):
        assembler = PromptMessageAssembler(_DummyGenerator())
        steady_plain_dt = _find_hour_for("owner-wire", state="steady", card_id="day_steady")
        restless_dt = _find_hour_for("owner-wire", tag="restless")

        snap_plain = {"sources": [{"received_at": steady_plain_dt.isoformat()}], "recent_exchanges": []}
        snap_restless = {"sources": [{"received_at": restless_dt.isoformat()}], "recent_exchanges": []}
        past_gift = {
            "request_id": "req-past-wd",
            "source_id": "gift_prev:msg-wd-1",
            "turn_id": "turn-wd-1",
            "item_id": "white_dragon",
            "item_name": "白龙",
            "received_at": (steady_plain_dt - timedelta(hours=3)).timestamp(),
            "confirmed_at": (steady_plain_dt - timedelta(hours=3)).isoformat(),
            "expires_at": (steady_plain_dt + timedelta(hours=21)).isoformat(),
        }
        snap_with_echo = {**snap_plain, "recent_confirmed_gifts": [past_gift]}

        with patch.dict("os.environ", {MOOD_ENABLED_ENV: "0"}):
            off_lw = assembler.assemble(_make_turn(), snap_with_echo)
            self.assertNotIn("【立希当前状态】", off_lw.messages[-2]["content"])

        with patch.dict("os.environ", {MOOD_ENABLED_ENV: "1"}):
            # Plain steady card + no gift/echo -> byte-identical to off.
            on_plain = assembler.assemble(_make_turn(), snap_plain)
            self.assertEqual(on_plain.messages, off_lw.messages)

            # White dragon on restless card -> injects banter_confiscate resonance hint.
            wd_src = [{"metadata": {"item": {"id": "white_dragon", "name": "白龙"}, "prompt_template": DEFAULT_PROMPT_TEMPLATES["white_dragon"]}}]
            on_wd_gift = assembler.assemble(_make_turn(interactions=wd_src), snap_restless)
            self.assertIn("本轮互动共振：", on_wd_gift.messages[-2]["content"])
            self.assertIn("不抽烟", on_wd_gift.messages[-2]["content"])

            # Non-gift turn with confirmed past gift within 24h -> injects delayed echo & controlled evidence source.
            on_echo_lw = assembler.assemble(_make_turn(), snap_with_echo)
            self.assertIn("近期小事", on_echo_lw.messages[-2]["content"])
            self.assertIn("白龙", on_echo_lw.messages[-2]["content"])

            ctrl_turn = _make_turn(use_llm_checker=True)
            on_echo_ctrl = assembler.assemble(ctrl_turn, snap_with_echo)
            self.assertIn("recent_gift_echoes", ctrl_turn.context)
            self.assertEqual(ctrl_turn.context["recent_gift_echoes"][0]["source_id"], "gift_prev:msg-wd-1")
            self.assertIn("近期小事", on_echo_ctrl.messages[-2]["content"])

            # ReplyChecker accepts gift_prev:* source_id without leaking into used_memory_ids.
            checker = ReplyChecker(client=None)
            verdict = {
                "approved": True,
                "violations": [],
                "checks": {k: True for k in ("evidence", "subject", "negation", "time", "relationship", "major_events", "style")},
                "claims": [{"text": "刚才那根烟我替你收着", "source_ids": ["gift_prev:msg-wd-1"]}],
            }
            rejection, used_mem = checker.verify_claims_and_grounding(
                verdict, {"reply": "刚才那根烟我替你收着"}, ctrl_turn.context, "刚才那根烟我替你收着",
                previous_user_ids=set(), summary_sources=set(), grounding_enabled=False,
            )
            self.assertIsNone(rejection)
            self.assertEqual(used_mem, [])

    def test_reliable_store_reads_only_completed_non_revoked_gifts_within_24h(self):
        now_box = [1797336000.0]

        def clock() -> float:
            return now_box[0]

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "foundation.sqlite3"
            store = ReliableChatStore(
                str(db_path),
                DomainCipher(b"s" * 32),
                busy_timeout=1,
                clock=clock,
                require_checks=False,
            )
            owner = "owner-store-gifts"

            # 1. Completed & dispatched coffee gift at T0 (should be returned!).
            accepted_ok = store.accept(
                [
                    ChatCommand(
                        owner, "req-ok-coffee", "cmsg-ok-coffee", "dev-1", "☕ 咖啡",
                        channel="ws", intent="interaction",
                        metadata={"item": {"id": "coffee", "name": "咖啡", "icon": "☕", "cost_points": 5}},
                    )
                ],
                delay=0,
            )
            turn_ok = accepted_ok[0]["turn_id"]
            store.confirm_interaction(owner, "req-ok-coffee")
            job_ok = store.claim(kinds={"chat"})
            snap_ok = store.begin_turn(job_ok)
            res_ok = store.commit_reply(job_ok, snap_ok, {"reply": "收到咖啡。"})
            store.mark_dispatched(owner, res_ok)

            # 2. Failed/refunded gift at T0+60 (must NOT be returned!).
            now_box[0] += 60
            store.accept(
                [
                    ChatCommand(
                        owner, "req-fail-bar", "cmsg-fail-bar", "dev-1", "🍫 能量棒",
                        channel="ws", intent="interaction",
                        metadata={"item": {"id": "energy_bar", "name": "能量棒", "icon": "🍫", "cost_points": 10}},
                    )
                ],
                delay=0,
            )
            store.confirm_interaction(owner, "req-fail-bar")
            job_fail = store.claim(kinds={"chat"})
            store.begin_turn(job_fail)
            store.fail_closed(job_fail)

            # 3. Chat turn at T0+3h: must see ONLY req-ok-coffee in recent_confirmed_gifts!
            now_box[0] += 3 * 3600
            store.accept(
                [ChatCommand(owner, "req-chat-1", "cmsg-chat-1", "dev-1", "晚上好", channel="ws")],
                delay=0,
            )
            job_chat = store.claim(kinds={"chat"})
            snap_chat = store.begin_turn(job_chat)
            gifts_3h = snap_chat.get("recent_confirmed_gifts", [])
            self.assertEqual([g["request_id"] for g in gifts_3h], ["req-ok-coffee"])
            self.assertEqual(gifts_3h[0]["source_id"], "gift_prev:cmsg-ok-coffee")
            self.assertEqual(gifts_3h[0]["item_id"], "coffee")
            res_chat = store.commit_reply(job_chat, snap_chat, {"reply": "晚上好。"})
            store.mark_dispatched(owner, res_chat)

            # 4. Chat turn at T0+25h: expired coffee must disappear!
            now_box[0] += 22 * 3600 + 120
            store.accept(
                [ChatCommand(owner, "req-chat-2", "cmsg-chat-2", "dev-1", "第二天了", channel="ws")],
                delay=0,
            )
            job_chat2 = store.claim(kinds={"chat"})
            snap_chat2 = store.begin_turn(job_chat2)
            self.assertNotIn("recent_confirmed_gifts", snap_chat2)

    def test_distribution_gate_two_years(self):
        """Verify 14-card deck maintains ~20% low_battery / ~55% steady / ~25% warm_engaged."""
        start = datetime(2026, 1, 1, 0, tzinfo=TOKYO)
        counts: Counter[str] = Counter()
        total = 365 * 2 * 24
        for step in range(0, total, 2):
            reading = evaluate_mood("gate-owner", start + timedelta(hours=step))
            counts[reading.state] += 1
        n = sum(counts.values())
        low_pct = counts["low_battery"] / n
        steady_pct = counts["steady"] / n
        warm_pct = counts["warm_engaged"] / n
        self.assertTrue(0.15 <= low_pct <= 0.26, f"low_pct out of band: {low_pct:.3f}")
        self.assertTrue(0.47 <= steady_pct <= 0.62, f"steady_pct out of band: {steady_pct:.3f}")
        self.assertTrue(0.19 <= warm_pct <= 0.31, f"warm_pct out of band: {warm_pct:.3f}")


if __name__ == "__main__":
    unittest.main()
