"""Live-evaluation regressions: trusted versions, day windows and fast extraction."""
from copy import deepcopy
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from services.contracts import ChatCommand, Domain
from services.domain_cipher import DomainCipher
from services.foundation_store import VersionConflict
from services.memory_extraction import bind_extractions, relative_day_windows, candidate_pages, scan_matches, adjudicated_facts, ADJUDICATION_RULES
from services.input_budget import CANDIDATE_BYTES, ModelBudgetExceeded, json_bytes
from services.chat_runtime import ChatRuntime
from services.memory_policy import timestamp
from services.reliable_chat_store import ReliableChatStore
from services.text_generation import TextGenerator

NOW = timestamp("2026-10-16T12:00:00+08:00")


def temporary(expression="今天", **changes):
    return {"text": "用户今天发烧", "evidence": f"我{expression}发烧了", "subject": "user", "assertion": "explicit",
            "temporal_type": "current_state", "temporal_validity": {"from": None, "until": None,
            "expression": expression, "timezone": "Asia/Shanghai", "precision": "day"}, **changes}


class MemoryExtractionContractTests(unittest.TestCase):
    def test_adjudication_can_discard_false_relation_without_consuming_new_fact(self):
        text = "我喜欢茶"
        old = [{"fact_id": "coffee", "revision": 1, "text": "用户喜欢咖啡", "temporal_type": "preference", "temporal_validity": {}}]
        relations = [{"fact_id": "coffee", "operation": "dispute", "evidence": text}]
        facts = [{"text": "用户喜欢茶", "evidence": text, "subject": "user", "assertion": "explicit", "temporal_type": "preference"}]
        verdict = {"links": [{"fact_id": "coffee", "operation": "unrelated", "new_id": None}], "new": [{"new_id": 0, "action": "retain"}]}
        self.assertEqual(adjudicated_facts(verdict, old, relations, facts, text, {}), (facts, []))
        verdict["links"][0]["new_id"] = 0
        with self.assertRaises(ModelBudgetExceeded):
            adjudicated_facts(verdict, old, relations, facts, text, {})
        self.assertIn("json", ADJUDICATION_RULES.lower())

    def test_global_pairing_preserves_revision_new_content_and_independent_fact(self):
        text = "之前说喜欢咖啡不对，我不喜欢咖啡；另外我喜欢茶"
        old = [{"fact_id": "coffee", "revision": 7, "text": "用户喜欢咖啡", "temporal_type": "preference", "temporal_validity": {}}]
        facts = [{"text": "用户不喜欢咖啡", "evidence": "我不喜欢咖啡", "subject": "user", "assertion": "explicit", "temporal_type": "preference"},
                 {"text": "用户喜欢茶", "evidence": "我喜欢茶", "subject": "user", "assertion": "explicit", "temporal_type": "preference"}]
        for operation in ("correct", "change", "evidence"):
            with self.subTest(operation=operation):
                if operation == "evidence":
                    old[0]["text"] = facts[0]["text"]
                matches = [{"fact_id": "coffee", "operation": operation, "evidence": text.split("；")[0]}]
                payload = {"links": [{"fact_id": "coffee", "operation": operation, "new_id": 0}], "new": [{"new_id": 1, "action": "retain"}]}
                result, deferred = adjudicated_facts(payload, old, matches, facts, text, {})
                self.assertEqual(deferred, [])
                self.assertEqual(result[0]["text"], facts[0]["text"])
                self.assertEqual(result[0]["expected_revision"], 7)
                self.assertEqual(result[1], facts[1])
                for index in (True, 2, -1):
                    payload["links"][0]["new_id"] = index
                    with self.assertRaises(ModelBudgetExceeded):
                        adjudicated_facts(payload, old, matches, facts, text, {})

    def test_pages_cover_all_candidates_without_truncation(self):
        candidates = [{"fact_id": str(index), "text": "合成记忆" * 20} for index in range(1212)]
        pages = candidate_pages(candidates)
        self.assertEqual([item for page in pages for item in page], candidates)
        self.assertTrue(all(len(page) <= 64 and json_bytes(page) <= CANDIDATE_BYTES for page in pages))
        scan_pages = candidate_pages(candidates, page_bytes=48 * 1024, page_count=256)
        self.assertEqual([item for page in scan_pages for item in page], candidates)
        self.assertLessEqual(len(scan_pages), (len(pages) + 1) // 2)
        self.assertTrue(all(len(page) <= 256 and json_bytes(page) <= 48 * 1024 for page in scan_pages))
        for candidates in ([{"text": "x" * CANDIDATE_BYTES}], [{"text": "x" * 9000}] * 65):
            with self.assertRaises(ModelBudgetExceeded):
                candidate_pages(candidates)

    def test_adjudication_accounts_for_conflict_and_independent_fact_separately(self):
        text = "咖啡也就那样；另外我喜欢茶"
        old = [{"fact_id": "coffee", "revision": 4, "text": "用户喜欢咖啡", "temporal_type": "preference", "temporal_validity": {}}]
        matches = [{"fact_id": "coffee", "operation": "dispute", "evidence": "咖啡也就那样"}]
        facts = [{"text": "用户喜欢茶", "evidence": "我喜欢茶", "subject": "user", "assertion": "explicit", "temporal_type": "preference"}]
        payload = {"links": [{"fact_id": "coffee", "operation": "dispute", "new_id": None}], "new": [{"new_id": 0, "action": "retain"}]}
        result, deferred = adjudicated_facts(payload, old, matches, facts, text, {})
        self.assertEqual(deferred, [])
        self.assertEqual(result[0]["operation"], "dispute")
        self.assertEqual(result[0]["expected_revision"], 4)
        self.assertEqual(result[1], facts[0])
        invalid = [
            {**payload, "links": []}, {**payload, "new": []},
            {**payload, "new": payload["new"] * 2},
            {**payload, "links": [{"fact_id": "other", "operation": "dispute"}]},
            {**payload, "links": [{"fact_id": "coffee", "operation": "correct", "new_id": 0}], "new": []},
            {**payload, "links": [{"fact_id": "coffee", "operation": "defer", "new_id": 0}]},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ModelBudgetExceeded):
                adjudicated_facts(value, old, matches, facts, text, {})
        deferred = {**payload, "links": [{"fact_id": "coffee", "operation": "defer", "new_id": None}]}
        self.assertEqual(adjudicated_facts(deferred, old, matches, facts, text, {}), (facts, ["coffee"]))
        for value in ({}, {"matches": [{**matches[0], "fact_id": "other"}]}, {"matches": matches * 2},
                      {"matches": [{**matches[0], "evidence": "不是原话"}]}):
            with self.subTest(value=value), self.assertRaises(ModelBudgetExceeded):
                scan_matches(value, old, text)

    def test_day_windows_use_source_time_in_beijing_and_roll_over_the_year(self):
        windows = relative_day_windows("今天休息，明天出差", timestamp("2026-12-31T23:50:00+08:00"))
        self.assertEqual(windows["明天"]["from"], "2027-01-01T00:00:00+08:00")
        self.assertEqual(windows["明天"]["until"], "2027-01-02T00:00:00+08:00")
        self.assertEqual(relative_day_windows("今天发烧", None), {})

    def test_explicit_days_get_reference_windows_without_inventing_completion(self):
        for day, start, end in (("今天", 16, 17), ("明天", 17, 18)):
            with self.subTest(day=day):
                text = f"我{day}发烧了"
                fact = temporary(day)
                before = deepcopy(fact)
                result = bind_extractions({"facts": [fact]}, [], text, relative_day_windows(text, NOW))[0]
                self.assertEqual(result["temporal_validity"]["from"], f"2026-10-{start}T00:00:00+08:00")
                self.assertEqual(result["temporal_validity"]["until"], f"2026-10-{end}T00:00:00+08:00")
                self.assertEqual(result["temporal_type"], "current_state")
                self.assertEqual(fact, before)

    def test_existing_range_ongoing_unknown_and_mismatched_dates_are_preserved(self):
        text = "我今天发烧了"
        original = temporary()
        variants = [
            {**original, "temporal_validity": {**original["temporal_validity"], "until": "2026-10-20T00:00:00+08:00"}},
            {**original, "temporal_validity": {**original["temporal_validity"], "precision": "ongoing"}},
            {**original, "temporal_validity": {**original["temporal_validity"], "expression": "最近"}},
            {**original, "temporal_validity": {**original["temporal_validity"], "from": "2026-10-15T00:00:00+08:00"}},
            {**original, "evidence": "我今天发烧了，明天休息"},
        ]
        for fact in variants:
            with self.subTest(fact=fact):
                source = fact["evidence"]
                self.assertEqual(bind_extractions([fact], [], source, relative_day_windows(source, NOW)), [fact])
        self.assertEqual(bind_extractions([original], [], text, {}), [original])

    def test_only_verifiable_explicit_user_evidence_can_get_a_day_window(self):
        for changes in ({"evidence": "不在原文"}, {"assertion": "inferred"}, {"subject": "friend"}):
            with self.subTest(changes=changes):
                fact = temporary(**changes)
                self.assertEqual(bind_extractions([fact], [], "我今天发烧了", relative_day_windows("今天", NOW)), [fact])

    def test_candidate_version_is_bound_and_existing_time_range_is_not_replaced(self):
        fact = temporary(fact_id="known", expected_revision=99)
        result = bind_extractions([fact], [{"fact_id": "known", "revision": 4}], fact["evidence"], relative_day_windows("今天", NOW))[0]
        self.assertEqual(result["expected_revision"], 4)
        self.assertEqual(result["temporal_validity"], fact["temporal_validity"])

    def test_unknown_candidate_is_rejected_and_user_supplied_target_text_survives(self):
        with self.assertRaises(ValueError):
            bind_extractions([{"fact_id": "not-allowed"}], [], "原文", {})
        fact = {"target_text": "我住苏州", "operation": "correct", "expected_revision": 99}
        self.assertEqual(bind_extractions([fact], [], "我住苏州", {}), [{"target_text": "我住苏州", "operation": "correct"}])

    def test_json_object_and_legacy_array_have_the_same_list_contract(self):
        self.assertEqual(bind_extractions({"facts": []}, [], "", {}), [])
        self.assertEqual(bind_extractions(["unverified legacy text"], [], "", {}), ["unverified legacy text"])
        for payload in ({}, {"facts": None}, {"facts": "invalid"}, [42]):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                bind_extractions(payload, [], "", {})


class MemoryExtractionModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_deferred_relation_keeps_unrelated_memory_and_new_fact_available(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ReliableChatStore(str(Path(directory) / "scan.sqlite3"), DomainCipher(b"e" * 32))
            for identity, text in (("coffee", "用户喜欢咖啡"), ("tea", "用户喜欢茶")):
                store.put_fact("owner", identity, Domain.USER_FACT, {"text": text, "enabled": True, "subject": "user",
                               "weight": 6, "stage": "formal", "truth_status": "accepted"}, expected_revision=0, targets=())
            text = "咖啡也就那样，我还是喜欢茶。我报名了乒乓球赛"
            store.accept([ChatCommand("owner", "r", "c", "d", text)], memory_first=True)
            generator, create = self.generator({})

            async def model(**kwargs):
                task = kwargs["messages"][0]["content"]
                if "task=memory_relation_scan\n" in task:
                    payload = {"matches": [{"fact_id": "coffee", "operation": "dispute", "evidence": "咖啡也就那样"}]}
                elif "task=fact_extraction\n" in task:
                    payload = {"facts": [{"text": "用户报名了乒乓球赛", "evidence": "我报名了乒乓球赛",
                                          "subject": "user", "assertion": "explicit", "temporal_type": "past_event"}]}
                else:
                    payload = {"links": [{"fact_id": "coffee", "operation": "defer", "new_id": None}],
                               "new": [{"new_id": 0, "action": "retain"}]}
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])

            create.side_effect = model
            runtime = ChatRuntime(store, generator, generator.extract, AsyncMock())
            await runtime._extract(store.claim(kinds={"extract"}))
            job = store.claim(kinds={"chat"})
            snapshot = store.begin_turn(job)
            self.assertFalse(snapshot["memory_extraction_incomplete"])
            self.assertIn("coffee", {item["fact_id"] for item in store.select_memories("owner", text)})
            refs = store.prepare_memories(snapshot, text)
            self.assertSetEqual({item["text"] for item in refs}, {"用户喜欢茶", "用户报名了乒乓球赛"})
            self.assertEqual(store.read_fact("owner", "coffee")["data"]["truth_status"], "accepted")
            self.assertEqual([item["fact_id"] for item in store.select_memories("owner", "咖啡")], ["coffee"])

    async def test_scanned_conflict_and_independent_fact_commit_together(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ReliableChatStore(str(Path(directory) / "scan.sqlite3"), DomainCipher(b"e" * 32))
            for index in range(65):
                store.put_fact("owner", f"old-{index:02}", Domain.USER_FACT,
                    {"text": "用户喜欢咖啡" if index == 64 else f"用户喜欢合成物{index}", "enabled": True,
                     "subject": "user", "weight": 6, "stage": "formal", "truth_status": "accepted"}, expected_revision=0, targets=())
            text = "咖啡也就那样；另外我喜欢茶"
            store.accept([ChatCommand("owner", "r", "c", "d", text)], memory_first=True)
            job = store.claim(kinds={"extract"})
            generator, create = self.generator({})
            scanned, calls = [], []
            async def model(**kwargs):
                data = json.loads(kwargs["messages"][-1]["content"])
                task = kwargs["messages"][0]["content"]
                calls.append(task)
                if "task=memory_relation_scan\n" in task:
                    scanned.extend(item["fact_id"] for item in data["allowed_matches"])
                    payload = {"matches": [{"fact_id": "old-64", "operation": "dispute", "evidence": "咖啡也就那样"}]
                               if any(item["fact_id"] == "old-64" for item in data["allowed_matches"]) else []}
                elif "task=fact_extraction\n" in task:
                    self.assertEqual(data["allowed_matches"], [])
                    payload = {"facts": [{"text": "用户喜欢茶", "evidence": "我喜欢茶", "subject": "user", "assertion": "explicit", "temporal_type": "preference"}]}
                else:
                    self.assertIn("task=memory_adjudication\n", task)
                    self.assertEqual(len(scanned), 65)
                    self.assertEqual([item["fact_id"] for item in data["allowed_matches"]], ["old-64"])
                    payload = {"links": [{"fact_id": "old-64", "operation": "dispute", "new_id": None}], "new": [{"new_id": 0, "action": "retain"}]}
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
            create.side_effect = model
            runtime = ChatRuntime(store, generator, generator.extract, AsyncMock())
            page_count = len(candidate_pages(store.extraction_candidates(job, full_scan=True), page_bytes=48 * 1024, page_count=256))
            await runtime._extract(job)
            self.assertEqual(len(set(scanned)), 65)
            self.assertEqual(len(calls), page_count + 2)
            coffee = store.read_fact("owner", "old-64")["data"]
            self.assertEqual(coffee["truth_status"], "disputed")
            self.assertTrue(coffee["enabled"])
            self.assertEqual(coffee["model_permission"], "allowed")
            tea = [item for item in store.select_memories("owner", "茶") if item["text"] == "用户喜欢茶"]
            self.assertEqual(len(tea), 1)
            self.assertEqual(store.read_fact("owner", tea[0]["fact_id"])["data"]["weight"], 6)

    async def test_scan_failure_cancels_other_pages_and_never_adjudicates(self):
        generator, create = self.generator({})
        cancelled = asyncio.Event()
        started = asyncio.Event()
        async def model(**kwargs):
            task = kwargs["messages"][0]["content"]
            if "task=fact_extraction\n" in task:
                started.set()
                try:
                    await asyncio.sleep(30)
                finally:
                    cancelled.set()
            await started.wait()
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"matches":null}'))])
        create.side_effect = model
        async def invoke(factory):
            return await factory()
        with self.assertRaises(ModelBudgetExceeded):
            await generator.extract_scanned("我喜欢茶", [{"fact_id": "coffee"}], NOW, invoke=invoke)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(create.await_count, 3)
        scan = [call.kwargs["messages"] for call in create.await_args_list
                if "task=memory_relation_scan\n" in call.kwargs["messages"][0]["content"]]
        self.assertEqual(scan[0][-1], scan[1][-1])
        self.assertIn("invalid_fields", scan[1][1]["content"])

    def generator(self, payload):
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        create = AsyncMock(return_value=response)
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        return TextGenerator(None, None, None, None, client, None), create

    async def test_invalid_json_repairs_once_without_changing_source_or_candidates(self):
        generator, create = self.generator({"facts": [temporary()]})
        valid = create.return_value
        invalid = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="{broken"))])
        create.side_effect = [invalid, valid]
        facts = await generator.extract_with_context("我今天发烧了", [], NOW)
        self.assertEqual(facts[0]["temporal_validity"]["until"], "2026-10-17T00:00:00+08:00")
        first, second = [call.kwargs["messages"] for call in create.await_args_list]
        self.assertEqual(first[-1], second[-1])
        self.assertIn("invalid_json", second[1]["content"])

    async def test_missing_required_fact_field_is_not_a_successful_empty_result(self):
        generator, create = self.generator({"facts": [{}]})
        with self.assertRaisesRegex(ModelBudgetExceeded, "^invalid_fields$"):
            await generator.extract_with_context("我喜欢茶", [], NOW)
        self.assertEqual(create.await_count, 2)
        self.assertEqual(create.await_args_list[0].kwargs["messages"][-1], create.call_args.kwargs["messages"][-1])

    async def test_unverifiable_evidence_is_not_retried_as_a_format_error(self):
        generator, create = self.generator({"facts": [{**temporary(), "evidence": "用户没说过的内容"}]})
        with self.assertRaisesRegex(ModelBudgetExceeded, "^evidence_span$"):
            await generator.extract_with_context("我今天发烧了", [], NOW)
        self.assertEqual(create.await_count, 1)

    async def test_only_extraction_disables_thinking_and_requests_json(self):
        generator, create = self.generator({"facts": [temporary()]})
        facts = await generator.extract_with_context("我今天发烧了", [], NOW)
        call = create.call_args.kwargs
        self.assertEqual(call["extra_body"], {"thinking": {"type": "disabled"}})
        self.assertEqual(call["response_format"], {"type": "json_object"})
        self.assertEqual(call["temperature"], 0)
        message = json.loads(call["messages"][-1]["content"])
        self.assertEqual(message["day_windows"]["今天"]["until"], "2026-10-17T00:00:00+08:00")
        self.assertEqual(facts[0]["temporal_validity"]["until"], "2026-10-17T00:00:00+08:00")

    async def test_candidates_are_snapshotted_before_the_model_await(self):
        generator, create = self.generator({"facts": [{"text": "用户自述了原文", "fact_id": "known", "expected_revision": 99}]})
        candidates = [{"fact_id": "known", "revision": 1}]
        response = create.return_value
        async def mutate(**kwargs):
            candidates[0]["revision"] = 2
            return response
        create.side_effect = mutate
        self.assertEqual((await generator.extract_with_context("原文", candidates, NOW))[0]["expected_revision"], 1)

    async def test_bound_version_does_not_rebase_to_a_fact_changed_during_the_call(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ReliableChatStore(str(Path(directory)/"test.sqlite3"), DomainCipher(b"e"*32))
            data = {"text": "用户喜欢豆浆", "enabled": True, "subject": "user", "weight": 6, "stage": "formal", "truth_status": "accepted"}
            store.put_fact("owner", "known", Domain.USER_FACT, data, expected_revision=0)
            store.accept([ChatCommand("owner", "r", "c", "d", "之前说错了，我喜欢牛奶")], memory_first=True)
            job = store.claim(kinds={"extract"})
            candidates = store.extraction_candidates(job)
            fact = {"text": "用户喜欢牛奶", "evidence": "我喜欢牛奶", "subject": "user", "assertion": "explicit", "operation": "correct", "fact_id": "known", "expected_revision": 2}
            generator, create = self.generator({"facts": [fact]})
            response = create.return_value
            async def change(**kwargs):
                store.put_fact("owner", "known", Domain.USER_FACT, {**data, "text": "用户喜欢水"}, expected_revision=1)
                return response
            create.side_effect = change
            facts = await generator.extract_with_context("之前说错了，我喜欢牛奶", candidates, NOW)
            self.assertEqual(facts[0]["expected_revision"], 1)
            with self.assertRaises(VersionConflict):
                store.commit_extraction(job, facts)
            self.assertEqual(store.read_fact("owner", "known")["data"]["text"], "用户喜欢水")

    async def test_legacy_extract_entry_point_still_returns_an_array(self):
        generator, _ = self.generator([])
        self.assertEqual(await generator.extract("没有明确事实"), [])
