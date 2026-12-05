"""Inspect actual TextGenerator model messages, with an offline model double."""
from pathlib import Path
import asyncio
import json
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock

from services.contracts import ChatCommand, Domain
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.foundation_store import VersionConflict
from services.reliable_chat_store import ReliableChatStore
from services.chat.text_generation import TextGenerator
from services.memory.memory_policy import normalized, relevance, timestamp
from services.memory.legacy_migration import import_legacy_pending
from support.runtime_fixture import checker_response


class MemoryGenerationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-memory-generator-")
        self.addCleanup(self.temp.cleanup)
        self.store = ReliableChatStore(str(Path(self.temp.name) / "memory.sqlite3"), DomainCipher(b"g"*32))
        self.store.put_fact("owner", "formal", Domain.USER_FACT, {"text": "用户喜欢咖啡", "enabled": True, "subject": "user", "weight": 6, "stage": "formal", "truth_status": "accepted"}, expected_revision=0)
        self.store.put_fact("owner", "candidate", Domain.USER_FACT, {"text": "unverified-candidate 咖啡", "enabled": True, "subject": "user", "weight": 5, "stage": "candidate", "truth_status": "accepted"}, expected_revision=0)
        self.calls = []
        self.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=self.respond))))
        guard = SimpleNamespace(owner_context_allowed=lambda _: True)
        async def system_prompt(_owner, *, allow_private_context=True):
            self.assertFalse(allow_private_context)
            return "public-character-profile"
        prompt = SimpleNamespace(permission_guard=guard, get_system_prompt=system_prompt)
        state = SimpleNamespace(user_chat_history={"owner": [{"role": "user", "content": "private-history"}, {"role": "assistant", "content": "private-bot-paraphrase"}]})
        weather = SimpleNamespace(get_weather_str=AsyncMock(return_value="synthetic-weather"))
        self.generator = TextGenerator(state, None, prompt, weather, self.client, lambda text: (text, None, None))

    async def respond(self, **kwargs):
        self.calls.append(kwargs["messages"])
        check = checker_response(kwargs)
        if check:
            return check
        user_msg = kwargs["messages"][-1]["content"]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=f"记得，关于{user_msg}。"))], usage=None)

    def begin(self, text="聊聊咖啡和春日影"):
        self.store.accept([ChatCommand("owner", "request", "client", "device", text)])
        job = self.store.claim(kinds={"chat"})
        return job, self.store.begin_turn(job)

    async def test_reply_model_sees_only_current_input_and_qualified_memory(self):
        job, snapshot = self.begin()
        result = await self.generator(snapshot, self.store)
        messages = str(self.calls)
        self.assertIn("用户喜欢咖啡", messages)
        for forbidden in ("unverified-candidate", "private-history", "private-bot-paraphrase", "只要有你在"):
            self.assertNotIn(forbidden, messages)
        self.assertEqual(len(snapshot["memory_refs"]), 1)
        self.store.commit_reply(job, snapshot, result)
        self.assertEqual(self.store.read_fact("owner", "formal")["data"]["weight"], 7)
        self.assertEqual(self.store.read_fact("owner", "candidate")["data"]["weight"], 5)

    async def test_authorized_legacy_memory_reaches_model_as_unverified(self):
        import_legacy_pending({"owner": ["[2026-08-01] 用户喜欢咖啡"]}, self.store, allow_unverified=True)
        _, snapshot = self.begin("聊聊咖啡")
        await self.generator(snapshot, self.store)
        self.assertTrue(any((ref.get("source") or "").startswith("legacy/unverified/") for ref in snapshot["memory_refs"]))
        messages = str(self.calls)
        self.assertIn("[2026-08-01] 用户喜欢咖啡", messages)
        self.assertIn("旧记忆未经逐条核验", messages)

    async def test_recall_layers_enforce_permission_subject_and_time(self):
        now = timestamp("2026-10-16T12:00:00+08:00")
        ended = {"from": now - 86400, "until": now, "precision": "day"}
        cases = [
            ("exact", "咖啡", {}, True),
            ("shared_synonym", "咖啡我爱喝", {}, True),
            ("lexical_miss", "画画", {"text": "用户喜欢绘画"}, True),
            ("reverse_synonym", "绘画", {"text": "用户喜欢画画"}, True),
            ("negated_synonym", "画画", {"text": "用户不喜欢绘画"}, True),
            ("unrelated", "游泳", {"text": "用户喜欢绘画"}, False),
            ("negation", "咖啡", {"text": "用户不喜欢咖啡"}, True),
            ("subject", "画画", {"text": "用户喜欢绘画", "subject": "friend"}, False),
            ("other_owner", "画画", {"text": "用户喜欢绘画"}, False),
            ("disabled", "画画", {"text": "用户喜欢绘画"}, False),
            ("restored", "茶", {}, True),
            ("corrected", "茶", {}, True),
            ("expired_plan", "画画", {"text": "用户昨天计划绘画", "temporal_type": "plan", "temporal_validity": ended}, False),
            ("expired_state", "画画", {"text": "用户昨天想绘画", "temporal_type": "current_state", "temporal_validity": ended}, False),
            ("past_event", "咖啡", {"text": "用户昨天喝过咖啡", "temporal_type": "past_event", "temporal_validity": ended}, True),
            ("retention", "画画", {"text": "用户昨天绘画", "temporal_type": "past_event", "temporal_validity": ended, "retention_until": now}, False),
            ("future_plan", "画画", {"text": "用户明天计划绘画", "temporal_type": "plan", "temporal_validity": {"from": now + 1, "until": now + 86400}}, False),
            ("incomplete", "画画", {"text": "用户喜欢绘画"}, False),
        ]
        for identity, query, changes, selected in cases:
            with self.subTest(case=identity):
                self.store = ReliableChatStore(str(Path(self.temp.name) / f"{identity}.sqlite3"), self.store.cipher, clock=lambda: now)
                owner = "other-owner" if identity == "other_owner" else "owner"
                data = {"text": "用户喜欢咖啡", "enabled": True, "subject": "user", "weight": 6,
                        "stage": "formal", "truth_status": "accepted", **changes}
                self.store.put_fact(owner, "fact", Domain.USER_FACT, data, expected_revision=0)
                if identity in ("disabled", "restored"):
                    self.store.set_permission(owner, "fact", enabled=False, expected_revision=1)
                if identity in ("corrected", "restored"):
                    revision = 2 if identity == "restored" else 1
                    revision = self.store.correct_fact(owner, "fact", content="用户喜欢茶", expected_revision=revision, operation_id="correction")
                    if identity == "restored":
                        with self.assertRaises(VersionConflict):
                            self.store.set_permission(owner, "fact", enabled=True, expected_revision=revision - 1)
                        self.assertEqual(self.store.select_memories(owner, query), [])
                        self.store.set_permission(owner, "fact", enabled=True, expected_revision=revision)
                retrieved = self.store.select_memories("owner", query)
                self.assertEqual([ref["fact_id"] for ref in retrieved], ["fact"] if selected or identity == "incomplete" else [])
                if identity == "lexical_miss":
                    self.assertEqual(self.store.read_fact(owner, "fact", for_model=True)["data"]["text"], "用户喜欢绘画")
                self.calls.clear()
                self.store.accept([ChatCommand("owner", "request", "client", "device", query)])
                if identity == "incomplete":
                    extract = self.store.claim(kinds={"extract"})
                    self.store.incomplete_extraction(extract)
                job = self.store.claim(kinds={"chat"})
                snapshot = self.store.begin_turn(job)
                result = await self.generator(snapshot, self.store)
                expected = ["fact"] if selected else []
                prompt_text = "\n".join(msg["content"] for msg in self.calls[0])
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(result["check"]["used_memory_ids"], expected)
                if identity in ("corrected", "restored"):
                    self.assertNotIn("用户喜欢咖啡", prompt_text)
                    self.assertIn("- [用户记忆] 用户喜欢茶", prompt_text)
                elif selected:
                    self.assertIn(f"- [用户记忆] {data['text']}", prompt_text)
                else:
                    self.assertNotIn("【本轮检索到的相关记忆", prompt_text)
                    self.assertNotIn(data["text"], prompt_text)
                self.store.commit_reply(job, snapshot, result)
                self.assertEqual(self.store.read_fact(owner, "fact")["data"]["weight"], 7 if selected else 6)

    async def test_prefix_cache_stability_across_minutes_and_appended_turns(self):
        from services.application_service import ChatApplicationService
        from services.chat.prompt_service import PromptService

        clock_now = [timestamp("2026-12-03T14:00:05+08:00")]
        store = ReliableChatStore(str(Path(self.temp.name) / "cache.sqlite3"), self.store.cipher, clock=lambda: clock_now[0])
        guard = SimpleNamespace(owner_context_allowed=lambda _: True)
        real_prompt = PromptService(self.client, SimpleNamespace(permission_guard=guard), lambda *_: None, {}, "", None)
        weather = SimpleNamespace(get_weather_str=AsyncMock(return_value="【当前天气】：晴，气温10°C。"))
        generator = TextGenerator(SimpleNamespace(user_chat_history={}), None, real_prompt, weather, self.client, lambda text: (text, None, None))

        # 第一轮：无命中记忆，不应注入任何记忆区块，且 PERSONA 不重复出现两次
        store.accept([ChatCommand("owner", "r1", "c1", "d", "今天好冷")])
        j1 = store.claim(kinds={"chat"})
        s1 = store.begin_turn(j1)
        self.calls.clear()
        res1 = await generator(s1, store)
        m1 = self.calls[0]
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("【本轮检索到的相关记忆", "\n".join(x["content"] for x in m1))
        self.assertNotIn("友达以上，恋人未满", m1[1]["content"])  # 只在 messages[0] 出现一次
        d1 = store.commit_reply(j1, s1, res1)
        store.mark_dispatched("owner", d1)

        # 推进 5 分钟进入第二轮：messages[0] 与 messages[1] 必须字节级 100% 不变
        clock_now[0] += 300
        store.accept([ChatCommand("owner", "r2", "c2", "d", "你在忙什么")])
        j2 = store.claim(kinds={"chat"})
        s2 = store.begin_turn(j2)
        self.calls.clear()
        res2 = await generator(s2, store)
        m2 = self.calls[0]
        self.assertEqual(m1[0], m2[0])
        self.assertEqual(m1[1], m2[1])
        self.assertEqual(m2[2], {"role": "user", "content": "今天好冷"})
        self.assertEqual(m2[3], {"role": "assistant", "content": res1["reply"]})
        d2 = store.commit_reply(j2, s2, res2)
        store.mark_dispatched("owner", d2)

        # 再推进 7 分钟进入第三轮：前两轮的静态头 + 历史消息前缀严格字节级一致
        clock_now[0] += 420
        store.accept([ChatCommand("owner", "r3", "c3", "d", "去练鼓吗")])
        j3 = store.claim(kinds={"chat"})
        s3 = store.begin_turn(j3)
        self.calls.clear()
        await generator(s3, store)
        m3 = self.calls[0]
        self.assertEqual(m2[:4], m3[:4])

    async def test_long_conversation_batches_history_eviction_to_preserve_prefix_cache(self):
        from services.chat.prompt_service import PromptService

        now = [timestamp("2026-12-03T10:00:00+08:00")]
        store = ReliableChatStore(str(Path(self.temp.name) / "long_cache.sqlite3"), self.store.cipher, clock=lambda: now[0])
        guard = SimpleNamespace(owner_context_allowed=lambda _: True)
        real_prompt = PromptService(self.client, SimpleNamespace(permission_guard=guard), lambda *_: None, {}, "", None)
        weather = SimpleNamespace(get_weather_str=AsyncMock(return_value="【当前天气】：晴，气温12°C。"))
        generator = TextGenerator(SimpleNamespace(user_chat_history={}), None, real_prompt, weather, self.client, lambda text: (text, None, None))

        sent_prefixes = []
        for idx in range(25):
            now[0] += 30
            store.accept([ChatCommand("owner", f"req-{idx}", f"cli-{idx}", "d", f"第{idx}轮随便聊聊")])
            job = store.claim(kinds={"chat"})
            snap = store.begin_turn(job)
            self.calls.clear()
            res = await generator(snap, store)
            # 去掉末尾的动态尾system和当前user，保留静态头 + 历史多轮消息前缀
            msgs = self.calls[0]
            prefix = msgs[:-2]
            sent_prefixes.append(prefix)
            committed = store.commit_reply(job, snap, res)
            store.mark_dispatched("owner", committed)

        # 第 2..21 轮（索引 1..20）：每轮仅在末尾追加 2 条历史，前面严格逐字节不变
        for i in range(1, 21):
            self.assertEqual(sent_prefixes[i - 1], sent_prefixes[i][:len(sent_prefixes[i - 1])])
            self.assertEqual(len(sent_prefixes[i]), 2 + 2 * i)

        # 第 22 轮（索引 21）：满 20 轮发生首轮淘汰，一次性裁到 10 轮历史（2 + 20 = 22 条消息）
        self.assertEqual(len(sent_prefixes[21]), 2 + 20)
        # 第 23..25 轮（索引 22..24）：每轮仅在末尾追加，前面前缀与第 22 轮保持 100% 逐字节一致
        for i in range(22, 25):
            self.assertEqual(sent_prefixes[i - 1], sent_prefixes[i][:len(sent_prefixes[i - 1])])
            self.assertEqual(len(sent_prefixes[i]), len(sent_prefixes[i - 1]) + 2)

    def test_synonym_rank_does_not_merge_identity_or_lose_topic(self):
        self.assertNotEqual(normalized("用户喜欢画画"), normalized("用户喜欢绘画"))
        self.assertGreater(relevance("喜欢画画", "用户喜欢绘画"), relevance("喜欢画画", "用户喜欢咖啡"))
        for query in ("游泳", "花花", "绘声绘色"):
            with self.subTest(query=query):
                self.assertEqual(relevance(query, "用户喜欢绘画"), 0)

    async def test_disable_while_model_runs_fences_actual_generated_reply(self):
        async def disable(**kwargs):
            await asyncio.to_thread(self.store.set_permission, "owner", "formal", enabled=False, expected_revision=1)
            return await self.respond(**kwargs)
        self.client.chat.completions.create.side_effect = disable
        job, snapshot = self.begin()
        with self.assertRaises(VersionConflict):
            await self.generator(snapshot, self.store)
        self.assertEqual(self.store.history("owner"), [])
        self.assertEqual(self.store.read_fact("owner", "formal")["data"]["weight"], 6)

    async def test_model_failure_after_selection_has_no_usage_side_effect(self):
        self.client.chat.completions.create.side_effect = TimeoutError("synthetic timeout")
        _, snapshot = self.begin()
        with self.assertRaises(TimeoutError):
            await self.generator(snapshot, self.store)
        self.assertEqual(self.store.read_fact("owner", "formal")["data"]["weight"], 6)
        self.assertEqual(self.store.history("owner"), [])
