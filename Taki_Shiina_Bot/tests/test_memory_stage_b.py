"""PRD-02 deterministic acceptance, using synthetic evidence and fake time."""
from copy import deepcopy
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from services.contracts import ChatCommand, Domain
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.foundation_store import PermissionDenied, VersionConflict
from services.reliable_chat_store import ReliableChatStore
from services.memory.temporal_weight_migration import apply_preview, preview


class MemoryStageBTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-memory-b-")
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "memory.sqlite3")
        self.now = 1000.0
        self.count = 0
        self.cipher = DomainCipher(b"m" * 32)
        self.store = self.reopen()

    def reopen(self, path=None):
        return ReliableChatStore(path or self.path, self.cipher, clock=lambda: self.now)

    def command(self, text="我喜欢咖啡", owner="owner"):
        self.count += 1
        return ChatCommand(owner, f"request-{self.count}", f"client-{self.count}", "device", text)

    def evidence(self, text="用户喜欢咖啡", fragment="我喜欢咖啡", **changes):
        return {"text": text, "evidence": fragment, "subject": "user", "assertion": "explicit", "temporal_type": "preference", **changes}

    def temporary(self, drink="咖啡"):
        return self.evidence(f"用户今天想喝{drink}", f"我今天想喝{drink}", temporal_type="current_state",
                             temporal_validity={"from": 900, "until": 2000, "expression": "今天", "timezone": "Asia/Shanghai", "precision": "day"})

    def express(self, evidence=None, *, text="我喜欢咖啡", use=False, complete=True, dispatch=True):
        self.now += 1
        receipt = self.store.accept([self.command(text)])[0]
        extract = self.store.claim(kinds={"extract"})
        ids = self.store.commit_extraction(extract, [evidence or self.evidence()])
        chat = self.store.claim(kinds={"chat"})
        snapshot = self.store.begin_turn(chat)
        if use:
            self.store.prepare_memories(snapshot, text)
        if complete:
            result = self.store.commit_reply(chat, snapshot, {"reply": "知道了。"})
            if dispatch:
                self.store.mark_dispatched("owner", result)
        return ids, receipt, chat, snapshot

    def formal(self):
        ids = []
        for _ in range(4):
            ids, *_ = self.express()
        return ids[0]

    def data(self, fact_id):
        return self.store.read_fact("owner", fact_id)["data"]

    def test_a01_temporary_expressions_start_formal_without_repeated_evidence_bonus(self):
        ids = []
        for expected in (6, 6, 6, 6):
            result, *_ = self.express(self.temporary(), text="我今天想喝咖啡")
            ids += result
            data = self.data(result[0])
            self.assertEqual(data["weight"], expected)
            self.assertEqual(data["score"], expected/10)
            self.assertEqual(data["stage"], "formal" if expected == 6 else "candidate")
            self.assertEqual(data["truth_status"], "accepted")
        self.assertEqual(len(set(ids)), 1)

    def test_a02_batch_and_duplicate_fact_never_manufacture_evidence(self):
        commands = [self.command("我今天想喝咖啡"), self.command("我今天想喝咖啡")]
        receipts = self.store.accept(commands)
        self.assertEqual(len({r["turn_id"] for r in receipts}), 1)
        all_ids = []
        for _ in commands:
            job = self.store.claim(kinds={"extract"})
            all_ids += self.store.commit_extraction(job, [self.temporary(), self.temporary()])
        self.assertEqual(len(set(all_ids)), 1)
        self.assertEqual(self.data(all_ids[0])["weight"], 6)
        self.assertTrue(all(r["duplicate"] for r in self.store.accept(commands)))
        with self.assertRaises(VersionConflict):
            self.store.commit_extraction(job, [self.evidence()])
        self.assertEqual(self.data(all_ids[0])["weight"], 6)

    def test_a03_initial_turn_cannot_also_score_usage(self):
        ids, _, _, snapshot = self.express(self.temporary(), text="我今天想喝咖啡", use=True)
        self.assertEqual(len(snapshot["memory_refs"]), 1)
        self.assertEqual(self.data(ids[0])["weight"], 6)
        self.express(self.temporary(), text="我今天想喝咖啡", use=True)
        self.assertEqual(self.data(ids[0])["weight"], 7)

    def test_permission_operation_replay_does_not_restore_or_repeat_change(self):
        fact_id = self.formal()
        original = self.store.read_fact("owner", fact_id)["revision"]
        disabled = self.store.set_permission("owner", fact_id, enabled=False,
                                             expected_revision=original, operation_id="offline-disable-1")
        self.assertEqual(disabled, original + 1)
        head = self.store.change_head()
        self.assertEqual(self.store.set_permission("owner", fact_id, enabled=False,
                                                  expected_revision=original, operation_id="offline-disable-1"), disabled)
        self.assertEqual(self.store.change_head(), head)
        with self.assertRaises(VersionConflict):
            self.store.set_permission("owner", fact_id, enabled=True,
                                      expected_revision=original, operation_id="offline-disable-1")
        with self.assertRaises(VersionConflict):
            self.store.set_permission("owner", fact_id, enabled=True,
                                      expected_revision=original, operation_id="offline-restore-2")
        self.assertFalse(self.data(fact_id)["enabled"])

    def test_management_correction_is_atomic_idempotent_and_preserves_block(self):
        fact = self.formal()
        old = self.store.read_fact("owner", fact)
        blocked = self.store.set_permission("owner", fact, enabled=False, expected_revision=old["revision"])
        head = self.store.change_head()
        with patch.object(self.store, "_change", side_effect=OSError("synthetic write failure")):
            with self.assertRaises(OSError):
                self.store.correct_fact("owner", fact, content="用户喜欢茶", expected_revision=blocked,
                                        operation_id="correct-1")
        self.assertEqual(self.store.change_head(), head)
        self.assertEqual(self.store.read_fact("owner", fact)["revision"], blocked)
        revision = self.store.correct_fact("owner", fact, content="用户喜欢茶", expected_revision=blocked,
                                           operation_id="correct-1")
        self.assertEqual(revision, blocked + 1)
        corrected = self.store.read_fact("owner", fact)["data"]
        self.assertEqual((corrected["text"], corrected["weight"], corrected["stage"]),
                         ("用户喜欢茶", 6, "formal"))
        self.assertEqual((corrected["enabled"], corrected["model_permission"]), (False, "blocked"))
        self.assertEqual(corrected["permission_version"], old["data"]["permission_version"] + 1)
        self.assertNotEqual(corrected["revision_id"], old["data"]["revision_id"])
        self.assertEqual(self.store.change_head(), head + 1)
        self.assertEqual(self.store.correct_fact("owner", fact, content="用户喜欢茶", expected_revision=blocked,
                                                operation_id="correct-1"), revision)
        self.assertEqual(self.store.change_head(), head + 1)
        self.assertEqual(self.store.fact_detail("owner", fact)["sources"][-1]["operation"], "correct")
        with self.assertRaises(VersionConflict):
            self.store.correct_fact("owner", fact, content="用户喜欢水", expected_revision=blocked,
                                    operation_id="correct-1")
        with self.assertRaises(VersionConflict):
            self.store.correct_fact("owner", fact, content="用户喜欢水", expected_revision=blocked,
                                    operation_id="correct-2")
        with self.assertRaises(PermissionDenied):
            self.store.read_fact("owner", fact, for_model=True)

    def test_management_correction_invalidates_selected_draft(self):
        fact = self.formal()
        _, _, job, snapshot = self.express(use=True, complete=False)
        self.assertEqual(len(snapshot["memory_refs"]), 1)
        current = self.store.read_fact("owner", fact)
        self.store.correct_fact("owner", fact, content="用户喜欢茶",
                                expected_revision=current["revision"], operation_id="correct-while-generating")
        with self.assertRaises(VersionConflict):
            self.store.commit_reply(job, snapshot, {"reply": "基于旧事实的草稿"})

    def test_a04_candidate_and_raw_chat_history_are_not_reply_context(self):
        with patch("services.memory.memory_store.initial_weight", return_value=3):
            for _ in range(3):
                ids, *_ = self.express(self.temporary(), text="我今天想喝咖啡")
        self.assertEqual(self.data(ids[0])["weight"], 5)
        self.assertEqual(self.store.select_memories("owner", "咖啡"), [])
        self.assertEqual(self.store.history("owner", for_model=True), [])
        self.assertEqual(len(self.store.history("owner")), 6)
        self.store.accept([self.command()])
        job = self.store.claim(kinds={"extract"})
        self.assertIn("用户今天想喝咖啡", str(self.store.extraction_candidates(job)))

    def test_a05_failed_and_unselected_drafts_do_not_score(self):
        fact = self.formal()
        ids, receipt, job, snapshot = self.express(use=True, complete=False)
        with patch.object(self.store, "_change", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                self.store.commit_reply(job, snapshot, {"reply": "草稿"})
        self.assertEqual(self.data(fact)["weight"], 6)
        self.assertEqual(self.store.turn_result("owner", receipt["turn_id"])["status"], "running")
        delivered = self.store.commit_reply(job, snapshot, {"reply": "已保存"})
        self.store.mark_dispatched("owner", delivered)
        self.assertEqual(self.data(fact)["weight"], 7)
        with self.assertRaises(VersionConflict):
            self.store.commit_reply(job, snapshot, {"reply": "重复"})
        self.express(use=False)
        self.assertEqual(self.data(fact)["weight"], 7)

    def test_a06_high_weight_cannot_override_independent_states(self):
        fact = self.formal()
        original = self.store.read_fact("owner", fact)
        for changes in ({"truth_status": "disputed"}, {"revision_status": "retracted"}, {"truth_status": "rejected"}, {"stage": "candidate"}, {"enabled": False, "model_permission": "blocked"}):
            with self.subTest(changes=changes):
                row = self.store.read_fact("owner", fact)
                data = {**original["data"], "weight": 10, **changes}
                if data["enabled"] != row["data"]["enabled"]:
                    self.store.set_permission("owner", fact, enabled=data["enabled"], expected_revision=row["revision"])
                else:
                    self.store.put_fact("owner", fact, Domain.USER_FACT, data, expected_revision=row["revision"])
                self.assertEqual(self.store.select_memories("owner", "咖啡"), [])
                with self.assertRaises(PermissionDenied):
                    self.store.read_fact("owner", fact, for_model=True)

    def test_a07_block_survives_new_id_restart_and_backup(self):
        fact = self.formal()
        row = self.store.read_fact("owner", fact)
        revision = self.store.set_permission("owner", fact, enabled=False, expected_revision=row["revision"])
        before = self.data(fact)
        self.store = self.reopen()
        self.assertEqual(self.store.select_memories("owner", "咖啡"), [])
        with self.assertRaises(PermissionDenied):
            self.store.put_fact("owner", "new-id", Domain.USER_FACT, {**before, "enabled": True, "model_permission": "allowed"}, expected_revision=0)
        ids, *_ = self.express()
        self.assertEqual(ids, [])
        self.assertEqual(self.data(fact)["weight"], 6)
        backup = str(Path(self.temp.name) / "backup.sqlite3")
        self.store.backup(backup)
        recovered = self.reopen(backup)
        with self.assertRaises(PermissionDenied):
            recovered.select_memories("owner", "咖啡")
        with self.assertRaises(PermissionDenied):
            recovered.verify_restored_permissions(self.store.change_head()+1)
        _, _, _, next_snapshot = self.express(text="换个话题", complete=False)
        self.assertNotIn("咖啡", str(next_snapshot.get("recent_exchanges", [])))
        self.store.set_permission("owner", fact, enabled=True, expected_revision=revision)
        self.assertEqual(self.data(fact)["weight"], 6)

    def test_a08_trip_dates_and_inference_stay_separate(self):
        first = self.evidence("用户去过京都", "我去过京都", temporal_type="past_event", temporal_validity={"from": 100, "until": 200})
        second = {**first, "temporal_validity": {"from": 300, "until": 400}}
        a, *_ = self.express(first, text="我去过京都")
        b, *_ = self.express(second, text="我去过京都")
        self.assertNotEqual(a, b)
        for _ in range(5):
            inferred, *_ = self.express(self.evidence("用户喜欢茶", "朋友喜欢茶", assertion="inferred", subject="friend"), text="朋友喜欢茶")
        self.assertEqual(self.data(inferred[0])["truth_status"], "pending")
        self.assertEqual(self.data(inferred[0])["weight"], 0)

    def test_a09_expired_plan_and_sickness_never_become_current_facts(self):
        for temporal in ("plan", "current_state"):
            item = self.evidence("用户明天去旅行" if temporal == "plan" else "用户今天感冒", "我喜欢咖啡", temporal_type=temporal, temporal_validity={"from": 900, "until": 1100, "expression": "明天" if temporal == "plan" else "今天", "timezone": "Asia/Shanghai", "precision": "day"})
            for _ in range(4):
                ids, *_ = self.express(item)
            self.assertEqual(len(self.store.select_memories("owner", item["text"])), 1)
            self.now = 1200
            self.assertEqual(self.store.select_memories("owner", item["text"]), [])
            self.assertEqual(self.data(ids[0])["temporal_type"], temporal)
            self.now = 1000

    def test_a10_bot_and_unsubstantiated_fragments_never_confirm_user(self):
        for _ in range(5):
            ids, *_ = self.express(self.evidence(fragment="not in source"))
        self.assertEqual(self.data(ids[0])["truth_status"], "pending")
        self.assertEqual(self.data(ids[0])["weight"], 0)
        self.assertEqual(self.store.select_memories("owner", "咖啡"), [])
        self.assertEqual(self.store.select_memories("other-owner", "咖啡"), [])

    def test_a11_stale_revision_and_transaction_failure_leave_no_half_effect(self):
        fact = self.formal()
        _, _, job, snapshot = self.express(use=True, complete=False)
        current = self.store.read_fact("owner", fact)
        self.store.set_permission("owner", fact, enabled=False, expected_revision=current["revision"])
        with self.assertRaises(VersionConflict):
            self.store.set_permission("owner", fact, enabled=True, expected_revision=current["revision"])
        with self.assertRaises(VersionConflict):
            self.store.commit_reply(job, snapshot, {"reply": "越权草稿"})
        self.assertEqual(self.data(fact)["weight"], 6)

    def test_explicit_retention_and_transient_unknown_time_fail_closed(self):
        fact = self.formal()
        row = self.store.read_fact("owner", fact)
        for changes in ({"retention_until": self.now-1}, {"temporal_type": "current_state"}, {"temporal_type": "plan"}):
            self.store.put_fact("owner", fact, Domain.USER_FACT, {**row["data"], **changes}, expected_revision=self.store.read_fact("owner", fact)["revision"])
            self.assertEqual(self.store.select_memories("owner", "咖啡"), [])

    def test_disable_after_commit_blocks_undelivered_reply(self):
        fact = self.formal()
        _, receipt, _, _ = self.express(use=True, dispatch=False)
        self.store.set_permission("owner", fact, enabled=False, expected_revision=self.store.read_fact("owner", fact)["revision"])
        result = self.store.turn_result("owner", receipt["turn_id"])
        self.assertEqual(result["status"], "cancelled")
        with self.assertRaises(PermissionDenied):
            self.store.mark_dispatched("owner", result["result"])

    def test_permission_commands_ask_on_ambiguity_and_preserve_score(self):
        fact = self.formal()
        self.store.accept([self.command("以后别再提我喜欢咖啡")])
        job = self.store.claim(kinds={"chat"})
        result = self.store.handle_memory_control(job)
        self.assertIn("不再使用", result["reply"])
        self.assertFalse(self.data(fact)["enabled"])
        self.assertEqual(self.data(fact)["weight"], 6)
        self.assertEqual(self.store.handle_memory_control(job), result)
        committed = self.store.commit_reply(job, self.store.begin_turn(job), result)
        self.store.mark_dispatched("owner", committed)
        self.store.accept([self.command("恢复使用不确定是哪件事")])
        job = self.store.claim(kinds={"chat"})
        self.assertIn("哪条", self.store.handle_memory_control(job)["reply"])
        self.assertFalse(self.data(fact)["enabled"])

    def test_lore_staging_review_publication_is_atomic_and_keeps_actors(self):
        source = {"work": "synthetic animation", "locator": "episode 1", "language": "ja", "url": "https://example.invalid/official", "acquired_at": 900, "acquisition": "synthetic test fixture"}
        entries = [{"entry_id": "scene-1", "subject": "爱音", "text": "爱音把立希叫到 RiNG", "source": source}, {"entry_id": "scene-2", "subject": "立希", "text": "待核验条目", "source": source}]
        self.store.stage_lore("owner", "v1", entries)
        with self.assertRaises(PermissionDenied):
            self.store.publish_lore("owner", "v1")
        self.assertEqual(self.store.select_memories("owner", "RiNG"), [])
        self.store.review_lore("owner", "v1", {"scene-1": "verified", "scene-2": "conflict"}, reviewer="fixture-reviewer", verification_record="fixture-only", replay=[{"case": "actor-preservation", "passed": True}])
        with patch.object(self.store, "_change", side_effect=OSError("synthetic publication failure")):
            with self.assertRaises(OSError):
                self.store.publish_lore("owner", "v1")
        self.assertEqual(self.store.select_memories("owner", "RiNG"), [])
        result = self.store.publish_lore("owner", "v1")
        self.assertEqual((result["published"], result["isolated"]), (1, 1))
        memory = self.store.select_memories("owner", "RiNG")[0]
        self.assertEqual(memory["weight"], 10)
        self.assertEqual(self.data(memory["fact_id"])["subject"], "爱音")
        with self.assertRaises(VersionConflict):
            self.store.publish_lore("owner", "v1")

    def test_explicit_unique_corrections_reset_to_six(self):
        fact = self.formal()
        for _ in range(4):
            self.express(use=True)
        self.assertEqual(self.data(fact)["weight"], 10)
        old = self.store.read_fact("owner", fact)
        statement = "之前说错了，我喜欢茶"
        correction = self.evidence("用户喜欢茶", statement, operation="correct", fact_id=fact, expected_revision=old["revision"])
        ids, _, _, snapshot = self.express(correction, text=statement, use=True)
        self.assertEqual(ids, [fact])
        self.assertEqual(self.data(fact)["weight"], 6)
        self.assertNotEqual(self.data(fact)["revision_id"], old["data"]["revision_id"])
        history = self.store.revision_history("owner", fact)
        self.assertEqual(history[0]["revisionStatus"], "superseded")
        self.assertEqual(history[-1]["revisionStatus"], "active")
        ids, *_ = self.express(self.temporary("可可"), text="我今天想喝可可")
        candidate = self.store.read_fact("owner", ids[0])
        statement = "之前说错了，我今天想喝牛奶"
        self.express({**self.temporary("牛奶"), "evidence": statement, "operation": "correct", "fact_id": ids[0], "expected_revision": candidate["revision"]}, text=statement)
        self.assertEqual(self.data(ids[0])["weight"], 6)
        self.assertEqual(self.data(ids[0])["stage"], "formal")

    def test_blocked_correction_inherits_permission_without_model_reading_body(self):
        fact = self.formal()
        row = self.store.read_fact("owner", fact)
        self.store.set_permission("owner", fact, enabled=False, expected_revision=row["revision"])
        statement = "之前说我喜欢咖啡是错的，我喜欢茶"
        correction = self.evidence("用户喜欢茶", statement, operation="correct", target_text="我喜欢咖啡")
        ids, *_ = self.express(correction, text=statement)
        self.assertEqual(ids, [fact])
        self.assertEqual(self.data(fact)["text"], "用户喜欢茶")
        self.assertEqual(self.data(fact)["model_permission"], "blocked")
        self.assertEqual(self.data(fact)["weight"], 6)
        self.assertEqual(self.store.select_memories("owner", "茶"), [])

    def test_unclear_correction_target_requests_clarification_without_rewrite(self):
        fact = self.formal()
        previous = self.store.read_fact("owner", fact)
        statement = "那件事不是周六，是周日"
        uncertain = self.evidence("那件事在周日", statement, operation="correct", target_text="那件事")
        ids, _, _, snapshot = self.express(uncertain, text=statement)
        self.assertEqual(ids, [])
        self.assertTrue(snapshot["memory_clarification"])
        self.assertEqual(self.store.read_fact("owner", fact), previous)

    def test_dispute_then_explicit_confirmation_preserves_score_stage_permission(self):
        fact = self.formal()
        old = self.store.read_fact("owner", fact)
        ambiguous = "咖啡也就那样"
        dispute = self.evidence("用户喜欢咖啡", ambiguous, operation="dispute", assertion="inferred", fact_id=fact, expected_revision=old["revision"])
        _, _, _, snapshot = self.express(dispute, text=ambiguous)
        self.assertTrue(snapshot["memory_clarification"])
        self.assertEqual(self.data(fact)["truth_status"], "disputed")
        self.assertEqual(self.store.select_memories("owner", "咖啡"), [])
        row = self.store.read_fact("owner", fact)
        statement = "我明确确认，我一直喜欢咖啡"
        confirmation = self.evidence("用户喜欢咖啡", statement, operation="confirm", fact_id=fact, expected_revision=row["revision"])
        self.express(confirmation, text=statement, use=True)
        self.assertEqual(self.data(fact)["truth_status"], "accepted")
        self.assertEqual(self.data(fact)["weight"], 6)
        self.assertEqual(self.data(fact)["stage"], "formal")

    def test_normal_stable_preference_change_keeps_past_and_starts_new_at_six(self):
        old_fact = self.formal()
        row = self.store.read_fact("owner", old_fact)
        statement = "最近我改成喜欢茶了"
        changed = self.evidence("用户喜欢茶", statement, operation="change", fact_id=old_fact, expected_revision=row["revision"], temporal_validity={"from": self.now+1, "until": None, "expression": "最近", "timezone": "Asia/Shanghai", "precision": "unknown"})
        ids, *_ = self.express(changed, text=statement)
        self.assertNotEqual(ids, [old_fact])
        self.assertEqual(self.data(old_fact)["text"], "用户喜欢咖啡")
        self.assertEqual(self.data(old_fact)["temporal_validity"]["until"], self.now)
        self.assertEqual(self.data(ids[0])["weight"], 6)
        self.assertEqual(self.store.select_memories("owner", "咖啡"), [])

    def test_failed_correction_rolls_back_revision_evidence_and_old_eligibility(self):
        fact = self.formal()
        row = self.store.read_fact("owner", fact)
        statement = "之前说错了，我喜欢茶"
        self.store.accept([self.command(statement)])
        job = self.store.claim(kinds={"extract"})
        correction = self.evidence("用户喜欢茶", statement, operation="correct", fact_id=fact, expected_revision=row["revision"])
        with patch.object(self.store, "_change", side_effect=OSError("synthetic revision failure")):
            with self.assertRaises(OSError):
                self.store.commit_extraction(job, [correction])
        self.assertEqual(self.store.read_fact("owner", fact), row)
        self.store.commit_extraction(job, [correction])
        self.assertEqual(self.data(fact)["text"], "用户喜欢茶")

    def test_existing_allowed_candidates_can_strengthen_while_unknown_ids_wait_for_review(self):
        fact = self.formal()
        with patch("services.memory.memory_store.initial_weight", return_value=3):
            ids, *_ = self.express(self.temporary("牛奶"), text="我今天想喝牛奶")
        other = ids[0]
        self.store.set_permission("owner", fact, enabled=False, expected_revision=self.store.read_fact("owner", fact)["revision"])
        self.express(self.temporary("牛奶"), text="我今天想喝牛奶")
        self.assertEqual(self.data(other)["weight"], 4)
        ids, *_ = self.express(self.evidence("用户喜欢未知饮料", "我喜欢未知饮料"), text="我喜欢未知饮料")
        self.assertEqual(ids, [])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_pending").fetchone()[0], 1)

    def test_new_user_rule_stable_explicit_starts_formal_at_six_without_same_turn_bonus(self):
        ids, _, _, snapshot = self.express(use=True)
        self.assertEqual(self.data(ids[0])["weight"], 6)
        self.assertEqual(self.data(ids[0])["stage"], "formal")
        self.assertEqual(len(snapshot["memory_refs"]), 1)
        self.express(use=True)
        self.assertEqual(self.data(ids[0])["weight"], 7)

    def test_feature_switches_stop_new_effects_but_never_permission_filters(self):
        fact = self.formal()
        with patch.dict("os.environ", {"MEMORY_COLLECTION_ENABLED": "0", "MEMORY_REINFORCEMENT_ENABLED": "0"}):
            ids, *_ = self.express(use=True)
            self.assertEqual(ids, [])
            self.assertEqual(self.data(fact)["weight"], 6)
            row = self.store.read_fact("owner", fact)
            self.store.set_permission("owner", fact, enabled=False, expected_revision=row["revision"])
            self.assertEqual(self.store.select_memories("owner", "咖啡"), [])
            with self.assertRaises(PermissionDenied):
                self.store.read_fact("owner", fact, for_model=True)

    def test_explicit_plan_starts_formal_but_is_not_yet_current(self):
        statement = "你记住我明天去京都"
        item = self.evidence("用户计划明天去京都", statement, temporal_type="plan", temporal_validity={"from": 1100, "until": 2000, "expression": "明天", "timezone": "Asia/Shanghai", "precision": "day"})
        ids, *_ = self.express(item, text=statement)
        self.assertEqual(self.data(ids[0])["weight"], 6)
        self.assertEqual(self.data(ids[0])["stage"], "formal")
        self.assertEqual(self.store.select_memories("owner", "京都"), [])

    def test_temporal_history_uses_verified_source_beyond_raw_window(self):
        location = "我在宿舍"
        plan = "我明天计划去京都"
        first, *_ = self.express(self.evidence("用户在宿舍", location, temporal_type="current_state"), text=location)
        second, *_ = self.express(self.evidence("用户计划去京都", plan, temporal_type="plan",
            temporal_validity={"from": 1100, "until": 2000, "expression": "明天", "timezone": "Asia/Shanghai",
                               "precision": "day"}), text=plan)
        self.now += 25 * 3600
        query = "我当时在哪？去京都后来怎样？"
        _, _, job, turn = self.express(text=query, complete=False)
        self.assertNotIn("recent_exchanges", turn)
        self.assertEqual(self.store.select_memories("owner", query), [])
        refs = self.store.prepare_memories(turn, query)
        self.assertEqual({r["fact_id"] for r in refs}, set(first + second))
        self.assertTrue(all(r["recall_mode"] == "historical" and r["stated_at"] for r in refs))
        self.assertEqual(sum(self.data(f)["weight"] for f in first + second), 12)
        source_id = self.data(first[0])["source"]
        with self.store._transaction() as conn:
            conn.execute("DELETE FROM requests WHERE id=?", (source_id,))
        with self.assertRaises(VersionConflict):
            self.store.assert_snapshot(turn)
        with self.assertRaises(VersionConflict):
            self.store.commit_reply(job, turn, {"reply": "不应提交"})

    def test_legacy_temporal_weight_migration_rechecks_provenance_and_permission(self):
        with patch("services.memory.memory_store.initial_weight", return_value=3):
            first, *_ = self.express(self.temporary("茶"), text="我今天想喝茶")
            second, *_ = self.express(self.temporary("牛奶"), text="我今天想喝牛奶")
            self.express(self.temporary("牛奶"), text="我今天想喝牛奶")
            third, *_ = self.express(self.temporary("咖啡"), text="我今天想喝咖啡")
            self.express(self.temporary("咖啡"), text="我今天想喝咖啡")
            self.express(self.temporary("咖啡"), text="我今天想喝咖啡")
        self.store.put_fact("owner", "unverified", Domain.USER_FACT,
            {"text": "未经验证", "stage": "candidate", "truth_status": "accepted", "subject": "user",
             "enabled": True, "weight": 3, "temporal_type": "plan"}, expected_revision=0)
        ids = [first[0], second[0], third[0]]
        before = {f: self.store.read_fact("owner", f) for f in ids}
        approved = preview(self.store, "owner")
        by_id = {row["fact_id"]: row for row in approved}
        self.assertEqual([by_id[f]["old_score"] for f in ids], [0.3, 0.4, 0.5])
        self.assertTrue(all(by_id[f]["eligible"] and by_id[f]["explicit_evidence"] for f in ids))
        self.assertFalse(by_id["unverified"]["eligible"])
        self.assertEqual({f: self.store.read_fact("owner", f) for f in ids}, before)
        self.store.set_permission("owner", second[0], enabled=False, expected_revision=before[second[0]]["revision"])
        changed = apply_preview(self.store, "owner", approved)
        self.assertCountEqual(changed["updated"], first + third)
        self.assertEqual(changed["conflicts"], second)
        keys = ("first_recorded_at", "revision_id", "source", "temporal_validity", "permission_version")
        for f in first + third:
            current = self.data(f)
            self.assertEqual((current["weight"], current["stage"]), (6, "formal"))
            self.assertEqual({k: current[k] for k in keys}, {k: before[f]["data"][k] for k in keys})
        second_pass = apply_preview(self.store, "owner", approved)
        self.assertEqual(second_pass["updated"], [])
        self.assertCountEqual(second_pass["skipped"], first + third)
        self.assertEqual(second_pass["conflicts"], second)


class MemoryEvaluationTests(unittest.TestCase):
    def test_saved_raw_predictions_replay_current_extractor_contract_offline(self):
        import asyncio
        import json
        import os
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from scripts.eval.evaluate_memory_extraction import evaluate, run_model

        root = Path(__file__).resolve().parents[2]
        corpus = json.loads((root / "design/archive/memory-semantic-cases.json").read_text(encoding="utf-8"))
        saved = json.loads((root / "design/archive/memory-fix-validation-2026-10-20.json").read_text(encoding="utf-8"))["semantic"]
        identities = {case["input"]: case["id"] for case in corpus["cases"]}

        async def respond(**kwargs):
            value = json.loads(kwargs["messages"][-1]["content"])
            payload = saved["raw_model_predictions"][identities[value["current_input"]]]
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

        create = AsyncMock(side_effect=respond)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        context = AsyncMock()
        context.__aenter__.return_value = client
        with patch("openai.AsyncOpenAI", return_value=context), patch.dict(os.environ, {"DEEPSEEK_API_KEY": "synthetic-key"}):
            predictions = asyncio.run(run_model(corpus))
        self.assertEqual(create.await_count, 12)
        self.assertEqual(predictions["S13"], [])
        report = evaluate(corpus, predictions)
        self.assertEqual(report["exact_cases"], 13)
        self.assertEqual((report["false_positive"], report["false_negative"]), (0, 0))

    def test_cli_loads_configured_env_file_without_making_real_model_calls(self):
        from contextlib import redirect_stdout
        import io
        import json
        import os
        from pathlib import Path
        from unittest.mock import AsyncMock
        from dotenv.main import load_dotenv as real_load_dotenv
        from scripts.eval.evaluate_memory_extraction import main

        with tempfile.TemporaryDirectory(prefix="tks-eval-config-") as directory:
            root = Path(directory)
            config, corpus, output = root / "model.env", root / "cases.json", root / "report.json"
            config.write_text("DEEPSEEK_API_KEY=synthetic-evaluation-key\nDEEPSEEK_MODEL=synthetic-model\n", encoding="utf-8")
            corpus.write_text(json.dumps({"cases": [{"id": "synthetic", "expected": []}]}), encoding="utf-8")

            async def model_double(_corpus):
                self.assertEqual(os.environ["DEEPSEEK_API_KEY"], "synthetic-evaluation-key")
                self.assertEqual(os.environ["DEEPSEEK_MODEL"], "synthetic-model")
                return {"synthetic": []}

            argv = ["evaluate_memory_extraction.py", "--run-model", "--env-file", str(config), "--corpus", str(corpus), "--output", str(output)]
            with patch.dict(os.environ), patch("sys.argv", argv), redirect_stdout(io.StringIO()):
                os.environ.pop("DEEPSEEK_API_KEY", None)
                os.environ.pop("DEEPSEEK_MODEL", None)
                with patch("dotenv.load_dotenv", side_effect=real_load_dotenv), patch("scripts.eval.evaluate_memory_extraction.run_model", new=AsyncMock(side_effect=model_double)):
                    main()
            self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["exact_cases"], 1)

    def test_invented_user_facts_and_missing_predictions_are_failures(self):
        from scripts.eval.evaluate_memory_extraction import evaluate

        corpus = {"annotation_status": "draft", "cases": [{"id": "friend", "expected": []}, {"id": "user", "expected": [{"text": "用户喜欢咖啡", "subject": "user"}]}]}
        report = evaluate(corpus, {"friend": [{"text": "用户喜欢咖啡", "subject": "user"}], "user": []})
        self.assertEqual(report["exact_cases"], 0)
        self.assertEqual((report["false_positive"], report["false_negative"]), (1, 1))
        with self.assertRaises(ValueError):
            evaluate(corpus, {"user": []})

    def test_wrong_subject_time_or_identity_cannot_be_counted_as_a_match(self):
        from copy import deepcopy
        from scripts.eval.evaluate_memory_extraction import evaluate

        expected = {"text": "用户旅行", "subject": "user", "fact_id": "trip-1", "temporal_validity": {"from": "2026-10-17T00:00:00+08:00"}}
        corpus = {"cases": [{"id": "trip", "expected": [expected]}]}
        for changed in ({"subject": "friend"}, {"fact_id": "trip-2"}, {"temporal_validity": {"from": "2026-10-18T00:00:00+08:00"}}):
            with self.subTest(changed=changed):
                report = evaluate(corpus, {"trip": [{**deepcopy(expected), **changed}]})
                self.assertEqual(report["exact_cases"], 0)


class MemoryStageDemoTests(unittest.TestCase):
    """The multi-turn demo must finish delivery before starting another turn."""

    def test_independent_turns_reinforce_and_permissions_preserve_scores(self):
        import os
        from scripts.eval.demo_memory_stage_b import demonstrate

        with patch.dict(os.environ, {"MEMORY_COLLECTION_ENABLED": "1", "MEMORY_REINFORCEMENT_ENABLED": "1"}):
            result = demonstrate()
        self.assertEqual(result["temporary_scores"], [0.6, 0.7, 0.8, 0.9, 1.0])
        self.assertEqual(result["stable_scores"], [0.6, 0.7])
        self.assertTrue(result["blocked_is_excluded"])
        self.assertEqual(result["restored_score"], 1.0)
        self.assertEqual(result["lore_publication"]["published"], 2)
        self.assertFalse(result["production_data_accessed"])


if __name__ == "__main__":
    unittest.main()
