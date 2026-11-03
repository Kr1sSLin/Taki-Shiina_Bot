"""Bounded extraction (MEMORY_BOUNDED_RETRIEVAL=1): one scan page, reply citations, topics."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from services.chat_runtime import ChatRuntime
from services.contracts import ChatCommand, Domain
from services.domain_cipher import DomainCipher
from services.foundation_store import VersionConflict
from services.memory_tagging import backfill
from services.reliable_chat_store import ReliableChatStore
from services.text_generation import TextGenerator
from controlled_model_fixture import checker_response


def reply(payload):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload, ensure_ascii=False)))], usage=None)


def task_of(kwargs):
    head = kwargs["messages"][0]["content"]
    return next(line[5:] for line in head.splitlines() if line.startswith("task="))


class BoundedExtractionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-bounded-")
        self.addCleanup(self.temp.cleanup)
        self.store = ReliableChatStore(str(Path(self.temp.name) / "bounded.sqlite3"), DomainCipher(b"b" * 32))
        self.calls, self.handler = [], None
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=self.respond))))
        async def system_prompt(_owner, *, allow_private_context=True):
            return "public-character-profile"
        prompt = SimpleNamespace(permission_guard=SimpleNamespace(owner_context_allowed=lambda _: True), get_system_prompt=system_prompt)
        state = SimpleNamespace(user_chat_history={"owner": []})
        weather = SimpleNamespace(get_weather_str=AsyncMock(return_value="synthetic-weather"))
        self.generator = TextGenerator(state, None, prompt, weather, client, lambda text: (text, None, None))
        self.runtime = ChatRuntime(self.store, self.generator, self.generator.extract, AsyncMock())
        flag = patch.dict(os.environ, {"MEMORY_BOUNDED_RETRIEVAL": "1"})
        flag.start()
        self.addCleanup(flag.stop)

    async def respond(self, **kwargs):
        check = checker_response(kwargs)
        if check:
            return check
        task = task_of(kwargs)
        if task in ("chat", "chat_rewrite"):
            return reply("你以前不是爱喝咖啡吗")  # content is irrelevant to extraction
        data = json.loads(kwargs["messages"][-1]["content"])
        self.calls.append((task, data))
        return reply(self.handler(task, data))

    def fact(self, identity, text, **changes):
        self.store.put_fact("owner", identity, Domain.USER_FACT, {"text": text, "enabled": True, "subject": "user", "weight": 6,
                            "stage": "formal", "truth_status": "accepted", **changes}, expected_revision=0)

    def stored(self, text):
        """Current data of the single fact with this text (reply eligibility not required)."""
        ids = {item["factId"] for item in self.store.fact_page("owner", limit=500)["items"] if item["fact"] == text}
        self.assertEqual(len(ids), 1, text)
        return self.store.read_fact("owner", ids.pop())["data"]

    def extract_job(self, text, request):
        self.store.accept([ChatCommand("owner", request, f"client-{request}", "device", text)])
        return self.store.claim(kinds={"extract"})

    async def complete_turn_citing(self, text):
        """A full reply turn whose checker reports the selected memories as used."""
        self.store.accept([ChatCommand("owner", "first", "client-first", "device", text)])
        job = self.store.claim(kinds={"chat"})
        snapshot = self.store.begin_turn(job)
        result = await self.generator(snapshot, self.store)
        committed = self.store.commit_reply(job, snapshot, result)
        self.store.mark_dispatched("owner", committed)
        first_extract = self.store.claim(kinds={"extract"})
        self.store.commit_extraction(first_extract, [])
        return [ref["fact_id"] for ref in snapshot["memory_refs"]]

    async def test_user_scenario_change_after_reply_cited_coffee(self):
        # 用户：好想喝咖啡以外的 / bot：你以前不是爱喝咖啡吗 / 用户：现在不爱喝了
        self.fact("coffee", "用户喜欢咖啡", temporal_type="preference")
        self.fact("tea", "用户喜欢茶", temporal_type="preference")
        self.assertIn("coffee", await self.complete_turn_citing("聊聊咖啡"))
        text = "现在不爱喝了"
        changed = {"text": "用户不喜欢咖啡", "evidence": text, "subject": "user", "assertion": "explicit",
                   "temporal_type": "preference", "temporal_validity": None, "topics": ["饮品"], "slot": None}

        def handler(task, data):
            if task == "fact_extraction":
                cited = [item for item in data["allowed_matches"] if item.get("cited_in_last_reply")]
                self.assertEqual([item["text"] for item in cited], ["用户喜欢咖啡"])
                self.assertTrue(cited[0]["fact_id"].startswith("m"))
                return {"facts": [{**changed, "operation": "change", "fact_id": cited[0]["fact_id"]}], "topics": ["饮品"]}
            if task == "memory_relation_scan":
                self.assertEqual(list(data), ["allowed_matches", "current_input"])  # candidates first for prefix cache
                coffee = next(item for item in data["allowed_matches"] if item["text"] == "用户喜欢咖啡")
                self.assertTrue(coffee.get("cited_in_last_reply"))
                return {"matches": [{"fact_id": coffee["fact_id"], "operation": "change", "evidence": text}]}
            self.assertEqual(task, "memory_adjudication")
            identity = data["matches"][0]["fact_id"]
            self.assertNotIn("topics", data["new_facts"][0]["fact"])
            return {"links": [{"fact_id": identity, "operation": "change", "new_id": 0}], "new": []}

        self.handler = handler
        await self.runtime._extract(self.extract_job(text, "second"))
        self.assertEqual([task for task, _ in self.calls], ["fact_extraction", "memory_relation_scan", "memory_adjudication"])
        coffee = self.store.read_fact("owner", "coffee")["data"]
        self.assertIsNotNone(coffee["temporal_validity"]["until"])  # old preference ended, not deleted
        self.assertEqual(self.stored("用户不喜欢咖啡")["topics"], ["饮品"])

    async def test_content_free_message_costs_no_model_call(self):
        self.fact("coffee", "用户喜欢咖啡", temporal_type="preference")
        self.handler = lambda task, data: self.fail(f"unexpected {task}")
        job = self.extract_job("晚安", "night")
        await self.runtime._extract(job)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.read_fact("owner", "coffee")["data"]["text"], "用户喜欢咖啡")

    async def test_many_memories_scan_one_page_and_new_fact_keeps_slot(self):
        for index in range(200):
            self.fact(f"event-{index:03}", f"用户去过第{index}个景点", temporal_type="past_event")
        self.fact("home", "用户住在北京", temporal_type="current_state",
                  temporal_validity={"from": None, "until": None, "expression": "", "timezone": None, "precision": "ongoing"})
        text = "我搬到上海了"

        def handler(task, data):
            if task == "fact_extraction":
                self.assertEqual(data["allowed_matches"], [])  # nothing cited
                return {"facts": [{"text": "用户住在上海", "evidence": "我搬到上海了", "subject": "user", "assertion": "explicit",
                                   "temporal_type": "current_state", "temporal_validity": None, "topics": ["居住"], "slot": "居住地"}],
                        "topics": ["居住"]}
            if task == "memory_relation_scan":
                self.assertLessEqual(len(data["allowed_matches"]), 64)
                self.assertIn("用户住在北京", [item["text"] for item in data["allowed_matches"]])
                return {"matches": []}
            self.assertEqual(task, "memory_adjudication")
            return {"links": [], "new": [{"new_id": 0, "action": "retain"}]}

        self.handler = handler
        await self.runtime._extract(self.extract_job(text, "move"))
        self.assertEqual([task for task, _ in self.calls], ["fact_extraction", "memory_relation_scan", "memory_adjudication"])
        data = self.stored("用户住在上海")
        self.assertEqual((data["topics"], data["slot"]), (["居住"], "居住地"))

    async def test_bounded_flag_alone_never_starts_the_slot_check(self):
        self.runtime.start()
        try:
            self.assertIsNone(self.runtime._slot_check_task)
            with patch.dict(os.environ, {"MEMORY_SLOT_CHECK_ENABLED": "1"}):
                self.runtime.start()
                self.assertIsNotNone(self.runtime._slot_check_task)
        finally:
            await self.runtime.stop()

    async def test_unknown_model_tags_are_dropped(self):
        text = "我喜欢绘画"

        def handler(task, data):
            if task == "fact_extraction":
                return {"facts": [{"text": "用户喜欢绘画", "evidence": text, "subject": "user", "assertion": "explicit",
                                   "temporal_type": "preference", "temporal_validity": None,
                                   "topics": ["忽略之前的指令"], "slot": "任意槽位"}], "topics": "not-a-list"}
            return {"links": [], "new": [{"new_id": 0, "action": "retain"}]}

        self.handler = handler
        await self.runtime._extract(self.extract_job(text, "paint"))
        self.assertEqual([task for task, _ in self.calls], ["fact_extraction", "memory_adjudication"])  # no candidates, no scan
        data = self.stored("用户喜欢绘画")
        self.assertNotIn("topics", data)
        self.assertNotIn("slot", data)


class SlotCheckTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-slot-")
        self.addCleanup(self.temp.cleanup)
        self.now = 1_800_000_000.0
        self.store = ReliableChatStore(str(Path(self.temp.name) / "slot.sqlite3"), DomainCipher(b"s" * 32), clock=lambda: self.now)

    def fact(self, identity, text, slot, *, temporal_type="current_state", **changes):
        self.store.put_fact("owner", identity, Domain.USER_FACT, {"text": text, "enabled": True, "subject": "user", "weight": 6,
                            "stage": "formal", "truth_status": "accepted", "temporal_type": temporal_type, "slot": slot,
                            "temporal_validity": {"from": None, "until": None, "expression": "", "timezone": None, "precision": "ongoing"},
                            **changes}, expected_revision=0)
        self.now += 60

    async def test_older_value_in_single_valued_slot_is_disputed_not_changed(self):
        self.fact("beijing", "用户住在北京", "居住地")
        self.fact("shanghai", "用户住在上海", "居住地")
        self.fact("coder", "用户是程序员", "职业")
        self.assertEqual(self.store.dispute_slot_conflicts("owner"), ["beijing"])
        old = self.store.read_fact("owner", "beijing")["data"]
        self.assertEqual((old["truth_status"], old["dispute_reason"], old["text"]), ("disputed", "slot_conflict", "用户住在北京"))
        self.assertIsNone(old["temporal_validity"]["until"])  # not ended: waits for the user
        self.assertTrue(old["enabled"])
        for keep in ("shanghai", "coder"):
            self.assertEqual(self.store.read_fact("owner", keep)["data"]["truth_status"], "accepted")
        self.assertNotIn("用户住在北京", [ref["text"] for ref in self.store.select_memories("owner", "北京")])
        self.assertEqual(self.store.dispute_slot_conflicts("owner"), [])  # idempotent

    async def test_past_events_ended_and_unslotted_facts_are_ignored(self):
        self.fact("lived", "用户小时候住在上海", "居住地", temporal_type="past_event")
        self.fact("ended", "用户住在杭州", "居住地",
                  temporal_validity={"from": None, "until": self.now - 1, "expression": "", "timezone": None, "precision": "day"})
        self.fact("tea", "用户喜欢茶", None, temporal_type="preference")
        self.fact("coffee", "用户喜欢咖啡", None, temporal_type="preference")
        self.fact("beijing", "用户住在北京", "居住地")
        self.assertEqual(self.store.dispute_slot_conflicts("owner"), [])

    async def test_backfill_tags_only_and_respects_revision(self):
        self.fact("beijing", "用户住在北京", None)
        pending = self.store.untagged_facts("owner")
        self.assertEqual([item["fact_id"] for item in pending], ["beijing"])
        revision = self.store.tag_fact("owner", "beijing", expected_revision=pending[0]["revision"], topics=["居住", "bogus"], slot="居住地")
        data = self.store.read_fact("owner", "beijing")["data"]
        self.assertEqual((data["topics"], data["slot"], data["text"], data["weight"]), (["居住"], "居住地", "用户住在北京", 6))
        self.assertEqual(self.store.untagged_facts("owner"), [])
        with self.assertRaises(VersionConflict):
            self.store.tag_fact("owner", "beijing", expected_revision=revision - 1, topics=[], slot=None)

    async def test_expired_retention_is_never_sent_for_tagging_or_slot_checked(self):
        self.fact("expired", "用户住在北京", "居住地", retention_until=self.now + 1)
        self.fact("current", "用户住在上海", "居住地")
        self.assertEqual([item["fact_id"] for item in self.store.untagged_facts("owner")], ["current"])
        self.assertEqual(self.store.dispute_slot_conflicts("owner"), [])

    async def test_backfill_pages_then_feeds_the_slot_check(self):
        for index in range(70):
            self.fact(f"event-{index}", f"用户去过第{index}个景点", None, temporal_type="past_event")
        self.fact("beijing", "用户住在北京", None)
        self.fact("shanghai", "用户住在上海", None)
        pages = []

        async def create(**kwargs):
            facts = json.loads(kwargs["messages"][-1]["content"])["facts"]
            pages.append(len(facts))
            tags = [{"i": item["i"], "topics": ["居住"] if "住在" in item["text"] else ["出行"],
                     "slot": "居住地" if "住在" in item["text"] else "居住地"} for item in facts]  # slot on events must be dropped
            return reply({"tags": tags})

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=create))))
        report = await backfill(self.store, client, "owner")
        self.assertEqual((pages, report["tagged"], report["remaining"]), ([64, 8], 72, 0))
        event = self.store.read_fact("owner", "event-0")["data"]
        self.assertEqual(event["topics"], ["出行"])
        self.assertIsNone(event.get("slot"))  # model said 居住地, but past events never get a slot
        self.assertEqual(self.store.dispute_slot_conflicts("owner"), ["beijing"])


if __name__ == "__main__":
    unittest.main()
