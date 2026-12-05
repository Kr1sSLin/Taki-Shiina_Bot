"""PRD-03 adversarial offline replays using real SQL and actual checker input."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from support.runtime_fixture import checker_response
from services.chat.chat_runtime import ChatRuntime, ChatFailed, get_chat_runtime
from services.contracts import ChatCommand, Domain
from services.chat.controlled_response import ControlledJSONResponse
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.security.owner_fence import async_owner_fence, start_guarded_call
from services.chat.public_policy import PUBLIC_POLICY, PUBLIC_POLICY_VERSION, PUBLIC_POLICY_HASH
from services.reliable_chat_store import TURN_DRAFT_BUDGET, ReliableChatStore
from services.chat.reply_check import CHECKS, CheckerFault, DraftBudgetExceeded, ReplyRejected, hard_violations, recent_recall, stated_current_and_plan_answer, stated_plan_answer, stated_summary_answer
from services.chat.text_generation import TextGenerator
from services.chat.input_budget import MODEL_INPUT_BYTES, MODEL_OUTPUT_TOKENS, MODEL_OUTPUT_BYTES, CANDIDATE_BYTES, ModelBudgetExceeded, json_bytes
from services.chat.public_policy import public_messages, checked_completion


class ControlledChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict("os.environ", {
            "LLM_REPLY_CHECK_ENABLED": "1",
            "MEMORY_FULL_SCAN_ENABLED": "1",
            "MEMORY_FIRST_ENABLED": "1",
        })
        self.env.start()
        self.temp = tempfile.TemporaryDirectory(prefix="tks-controlled-")
        self.store = ReliableChatStore(str(Path(self.temp.name) / "chat.db"), DomainCipher(b"c" * 32))
        self.calls, self.drafts, self.verdicts, self.frames = [], ["哪场？"], [], []
        self.runtime = None
        self.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.model)))
        guard = SimpleNamespace(owner_context_allowed=lambda _: True)
        prompt = SimpleNamespace(permission_guard=guard, get_system_prompt=AsyncMock(return_value="椎名立希，文字聊天"))
        weather = SimpleNamespace(get_weather_str=AsyncMock(return_value=""))
        state = SimpleNamespace(user_chat_history={"owner": [{"role": "assistant", "content": "unqualified-old-summary"}]})
        self.generator = TextGenerator(state, None, prompt, weather, self.client, lambda text: (text, None, None))

    async def asyncTearDown(self):
        if self.runtime:
            await self.runtime.stop()
        self.temp.cleanup()
        self.env.stop()

    async def model(self, **kwargs):
        self.calls.append(kwargs)
        check = checker_response(kwargs, use_memories=False)
        if check:
            if self.verdicts:
                value = self.verdicts.pop(0)
                if isinstance(value, Exception):
                    raise value
                check.choices[0].message.content = json.dumps(value)
            return check
        if "task=fact_extraction\n" in kwargs["messages"][0]["content"]:
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="[]"))])
        value = self.drafts.pop(0)
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=value))], usage=None)

    def command(self, identity="first", text="之前那场演出是周六还是周日？"):
        return ChatCommand("owner", identity, identity, "device", text)

    def begin(self, command=None):
        self.store.accept([command or self.command()])
        job = self.store.claim(kinds={"chat"})
        return job, self.store.begin_turn(job)

    def verdict(self, *, approved=True, used=None, claims=None, grounding="not_applicable", answer_ids=()):
        return {"approved": approved, "checks": dict.fromkeys(CHECKS, approved), "violations": [] if approved else ["evidence"],
                "used_memory_ids": used or [], "claims": claims or [],
                "answer_grounding": {"status": grounding, "source_ids": list(answer_ids)}}

    def fact(self, identity="coffee", *, weight=6, enabled=True):
        self.store.put_fact("owner", identity, Domain.USER_FACT,
                            {"text": "用户喜欢咖啡", "enabled": enabled, "subject": "user", "weight": weight,
                             "stage": "formal" if weight >= 6 else "candidate", "truth_status": "accepted"}, expected_revision=0, targets=())

    async def generate(self):
        job, snapshot = self.begin()
        result = await self.generator(snapshot, self.store)
        return job, snapshot, result

    async def runtime_start(self):
        async def deliver(value):
            self.frames.append(value)
        self.runtime = ChatRuntime(self.store, self.generator, AsyncMock(return_value=[]), deliver, poll_interval=0.002)
        for worker in self.runtime.workers:
            worker.retry_delay = 0
        return self.runtime

    async def test_all_actual_calls_include_exact_public_constraints_and_version(self):
        self.drafts = ["第一版。", "哪场？"]
        self.verdicts = [self.verdict(approved=False), self.verdict()]
        await self.generate()
        await self.generator.extract("我喜欢咖啡")
        self.assertEqual(len(self.calls), 5)
        for call in self.calls:
            policy = call["messages"][0]["content"]
            self.assertIn(PUBLIC_POLICY_VERSION, policy)
            self.assertIn(PUBLIC_POLICY_HASH, policy)
            self.assertIn(PUBLIC_POLICY, policy)
            self.assertLessEqual(json_bytes(call), MODEL_INPUT_BYTES)
            self.assertEqual(call["max_tokens"], MODEL_OUTPUT_TOKENS)
            if "task=reply_check\n" in policy:
                self.assertEqual(call["extra_body"], {"thinking": {"type": "disabled"}})
        self.assertIn("task=chat_rewrite", self.calls[2]["messages"][0]["content"])

    async def test_model_usage_records_safe_stage_and_job_without_prompt(self):
        from services.chat_store.durable_worker import current_job
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="synthetic reply"), finish_reason="stop")],
                                   usage=SimpleNamespace(prompt_tokens=120, completion_tokens=30, prompt_cache_hit_tokens=80))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=response))))
        job = current_job.set(("a" * 32, 2))
        try:
            with patch("services.chat.public_policy.logging.getLogger") as logger:
                await checked_completion(client, model="deepseek-v4-flash", messages=public_messages([{"role": "user", "content": "synthetic-private"}], "fact_extraction"))
        finally:
            current_job.reset(job)
        args = logger.return_value.info.call_args.args
        self.assertEqual(args[1:], ("fact_extraction", "deepseek-v4-flash", 120, 30, 80, "a" * 32, 2))
        self.assertNotIn("synthetic-private", str(args))

    async def test_legacy_stream_is_bounded_before_any_chunk_is_exposed(self):
        class Stream:
            closed = False
            def __init__(inner, texts): inner.texts = texts
            def __aiter__(inner): return inner.chunks()
            async def chunks(inner):
                for text in inner.texts:
                    yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text), finish_reason="stop")])
            async def close(inner): inner.closed = True
        for texts, oversized in ((["第一段", "第二段"], False), (["中" * MODEL_OUTPUT_BYTES], True)):
            stream = Stream(texts)
            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(return_value=stream))))
            if oversized:
                with self.assertRaises(ModelBudgetExceeded):
                    await checked_completion(client, model="synthetic", messages=public_messages([], "legacy"), stream=True)
            else:
                result = await checked_completion(client, model="synthetic", messages=public_messages([], "legacy"), stream=True)
                self.assertEqual([chunk.choices[0].delta.content async for chunk in result], texts)
            self.assertTrue(stream.closed)

    async def test_maximum_emoji_source_reaches_generation_and_complete_check_intact(self):
        text = "😀" * 8000
        job, snapshot = self.begin(self.command("max-emoji", text))
        result = await self.generator(snapshot, self.store)
        self.assertTrue(result["check"]["approved"])
        self.assertEqual(snapshot["sources"][0]["text"], text)
        for call in self.calls:
            self.assertLessEqual(json_bytes(call), MODEL_INPUT_BYTES)
            self.assertIn(PUBLIC_POLICY, call["messages"][0]["content"])
        checked = json.loads(self.calls[-1]["messages"][-1]["content"])
        self.assertEqual(checked["context"]["current_input"][0]["text"], text)

    async def test_each_task_rejects_oversize_before_call_without_removing_policy(self):
        for task in ("chat", "fact_extraction", "reply_check", "chat_rewrite"):
            with self.subTest(task=task), self.assertRaises(ModelBudgetExceeded):
                await checked_completion(self.client, model="synthetic", messages=public_messages([
                    {"role": "user", "content": "中" * MODEL_INPUT_BYTES}], task))
        self.assertEqual(self.calls, [])

    async def test_oversized_draft_and_checker_fail_closed_without_history(self):
        for stage in ("draft", "checker"):
            with self.subTest(stage=stage):
                self.drafts = ["中" * MODEL_OUTPUT_BYTES] if stage == "draft" else ["嗯。"]
                self.verdicts = [self.verdict(claims=[{"text": "中" * MODEL_OUTPUT_BYTES}])] if stage == "checker" else []
                runtime = await self.runtime_start()
                with self.assertRaises(ChatFailed):
                    await runtime.submit([self.command(stage)], timeout=3)
                operation = self.store.request("owner", stage)["operation"]
                self.assertEqual(operation["recoveryAction"], "resend_new_request")
                self.assertTrue(operation["sources"][0]["content"])
                self.assertEqual(self.store.history("owner"), [])
                await runtime.stop()

    async def test_incomplete_candidates_preserve_source_and_cannot_certify_new_fact(self):
        for number in range(65):
            self.fact(str(number))
        self.store.accept([self.command("large-candidates", "之前咖啡记错了，现在我喜欢茶")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        candidates = self.store.extraction_candidates(job)
        self.assertFalse(candidates.complete)
        self.assertLessEqual(len(candidates), 64)
        self.assertLessEqual(json_bytes(candidates), CANDIDATE_BYTES)
        self.generator.extract_scanned = None
        runtime = ChatRuntime(self.store, self.generator, self.generator.extract, AsyncMock())
        await runtime._extract(job)
        chat = self.store.claim(kinds={"chat"})
        snapshot = self.store.begin_turn(chat)
        self.assertTrue(snapshot["memory_extraction_incomplete"])
        self.assertEqual(self.store.prepare_memories(snapshot, "咖啡"), [])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.request("owner", "large-candidates")["source"]["text"], "之前咖啡记错了，现在我喜欢茶")

    async def test_added_memory_invalidates_candidate_snapshot_before_call(self):
        self.store.accept([self.command("before-call", "我不喜欢咖啡")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        candidates = self.store.extraction_candidates(job)
        self.assertTrue(candidates.complete)
        self.assertEqual(candidates, [])
        self.fact("concurrent")
        with self.assertRaises(VersionConflict):
            self.store.assert_extraction_snapshot(job, candidates)

    async def test_candidate_decryption_does_not_hold_database_read_transaction(self):
        self.fact("snapshot-fact")
        self.store.accept([self.command("snapshot-read")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        other = ReliableChatStore(self.store.path, DomainCipher(b"c" * 32), busy_timeout=0.2)
        started, release = threading.Event(), threading.Event()
        decrypt = self.store.cipher.decrypt
        def slow(domain, *args):
            if domain == Domain.USER_FACT:
                started.set()
                if not release.wait(3):
                    raise TimeoutError("synthetic decryption was not released")
            return decrypt(domain, *args)
        with patch.object(self.store.cipher, "decrypt", side_effect=slow):
            task = asyncio.create_task(asyncio.to_thread(self.store.extraction_candidates, job, full_scan=True))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                await asyncio.wait_for(asyncio.to_thread(other.put_fact, "other", "other-fact", Domain.USER_FACT,
                                                          {"text": "synthetic fact", "enabled": True}, expected_revision=0, targets=()), 1)
            finally:
                release.set()
            candidates = await task
        self.assertTrue(candidates.complete)
        self.store.assert_extraction_snapshot(job, candidates)

    async def test_memory_selection_rechecks_permission_after_unlocked_decryption(self):
        self.fact("selection-fact")
        other = ReliableChatStore(self.store.path, DomainCipher(b"c" * 32), busy_timeout=0.2)
        started, release = threading.Event(), threading.Event()
        decrypt = self.store.cipher.decrypt
        def slow(domain, *args):
            if domain == Domain.USER_FACT:
                started.set()
                if not release.wait(3):
                    raise TimeoutError("synthetic decryption was not released")
            return decrypt(domain, *args)
        with patch.object(self.store.cipher, "decrypt", side_effect=slow):
            task = asyncio.create_task(asyncio.to_thread(self.store.select_memories, "owner", "咖啡"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                await asyncio.wait_for(asyncio.to_thread(other.set_permission, "owner", "selection-fact", enabled=False, expected_revision=1, targets=()), 1)
            finally:
                release.set()
            with self.assertRaises(VersionConflict):
                await task

    async def test_added_memory_during_extraction_cannot_commit_conflicting_fact(self):
        self.store.accept([self.command("during-call", "我不喜欢咖啡")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        calls = 0
        async def extract(_text, _candidates, _now):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            await asyncio.to_thread(self.fact, "concurrent")
            return [{"text": "用户不喜欢咖啡", "evidence": "我不喜欢咖啡", "subject": "user",
                     "assertion": "explicit", "temporal_type": "preference"}]
        self.generator.extract_with_context = extract
        self.generator.extract_scanned = None
        runtime = ChatRuntime(self.store, self.generator, self.generator.extract, AsyncMock())
        with patch.dict("os.environ", {"MEMORY_COLLECTION_ENABLED": "1"}):
            with self.assertLogs("services.chat.chat_runtime", level="WARNING") as logs:
                await runtime._extract(job)
            self.assertIn("reason=commit_conflict", logs.output[0])
            self.assertEqual([ref["fact_id"] for ref in self.store.select_memories("owner", "咖啡")], ["concurrent"])
        self.assertEqual(calls, 1)
        self.assertIsNone(self.store.claim(kinds={"extract"}))
        snapshot = self.store.begin_turn(self.store.claim(kinds={"chat"}))
        self.assertTrue(snapshot["memory_extraction_incomplete"])
        self.assertEqual(self.store.prepare_memories(snapshot, "咖啡"), [])
        self.assertEqual(self.store.read_fact("owner", "concurrent")["data"]["truth_status"], "accepted")
        self.assertEqual(self.store.request("owner", "during-call")["source"]["text"], "我不喜欢咖啡")

    async def test_other_owner_does_not_invalidate_candidate_snapshot(self):
        self.store.accept([self.command("other-owner")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        candidates = self.store.extraction_candidates(job)
        self.store.put_fact("other", "other-fact", Domain.USER_FACT,
                            {"text": "用户喜欢咖啡", "enabled": True, "subject": "user"}, expected_revision=0)
        self.store.assert_extraction_snapshot(job, candidates)
        self.assertEqual(self.store.commit_extraction(job, [], candidates=candidates), [])

    async def test_candidate_expiry_invalidates_snapshot(self):
        self.store.clock = lambda: 100
        self.store.put_fact("owner", "expiring", Domain.USER_FACT,
                            {"text": "用户喜欢咖啡", "enabled": True, "subject": "user", "retention_until": 101},
                            expected_revision=0)
        self.store.accept([self.command("expiring")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        candidates = self.store.extraction_candidates(job)
        self.assertEqual(len(candidates), 1)
        self.store.clock = lambda: 102
        with self.assertRaises(VersionConflict):
            self.store.assert_extraction_snapshot(job, candidates)

    async def test_real_sdk_rate_limit_retries_are_bounded_and_length_finish_fails(self):
        import httpx
        from openai import AsyncOpenAI
        requests = []
        def respond(request):
            requests.append(json.loads(request.content))
            if len(requests) < 3:
                return httpx.Response(429, json={"error": {"message": "synthetic rate limit"}})
            return httpx.Response(200, json={"id": "synthetic", "object": "chat.completion", "created": 0,
                "model": "synthetic", "choices": [{"index": 0, "message": {"role": "assistant", "content": "未完整回复"}, "finish_reason": "length"}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            async with AsyncOpenAI(api_key="synthetic", http_client=transport) as client:
                with self.assertRaises(ModelBudgetExceeded):
                    await checked_completion(client, model="synthetic", messages=public_messages([], "chat"))
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(call["max_tokens"] == MODEL_OUTPUT_TOKENS and json_bytes(call) <= MODEL_INPUT_BYTES for call in requests))

    async def test_extraction_retry_revalidates_permission_before_resending(self):
        import httpx
        from openai import AsyncOpenAI
        self.fact()
        self.store.accept([self.command("retry-permission", "我喜欢茶")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        requests = []
        candidates = self.store.extraction_candidates(job, full_scan=True)
        async def validate():
            await asyncio.to_thread(self.store.assert_extraction_snapshot, job, candidates)
        async def invoke(factory):
            return await start_guarded_call(self.store, "owner", validate, factory)
        async def respond(request):
            requests.append(request)
            await asyncio.sleep(0.01)
            await asyncio.to_thread(self.store.set_permission, "owner", "coffee", enabled=False, expected_revision=1)
            return httpx.Response(429, json={"error": {"message": "synthetic rate limit"}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
            async with AsyncOpenAI(api_key="synthetic", http_client=transport) as client:
                with self.assertRaises(PermissionDenied):
                    await checked_completion(client, model="synthetic", messages=public_messages([], "memory_relation_scan"), invoke=invoke)
        self.assertEqual(len(requests), 1)

    async def test_queued_scan_pages_do_not_send_after_permission_revocation(self):
        for index in range(128):
            self.store.put_fact("owner", f"page-{index:03}", Domain.USER_FACT,
                                {"text": "用户喜欢" + "合成填充" * 120, "enabled": True, "subject": "user",
                                 "weight": 6, "stage": "formal", "truth_status": "accepted"}, expected_revision=0, targets=())
        self.store.accept([self.command("queued-permission", "我喜欢茶")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        started, revoked = asyncio.Event(), asyncio.Event()
        calls = []
        async def model(**kwargs):
            calls.append(kwargs)
            first = len(calls) == 1
            if len(calls) == 4:
                started.set()
            await started.wait()
            if first:
                await asyncio.sleep(0.01)
                await asyncio.to_thread(self.store.set_permission, "owner", "page-000", enabled=False, expected_revision=1)
                revoked.set()
            await revoked.wait()
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"matches":[]}'))])
        self.generator.client.chat.completions.create = model
        runtime = ChatRuntime(self.store, self.generator, self.generator.extract, AsyncMock())
        with self.assertLogs("services.chat.chat_runtime", level="WARNING") as logs:
            await asyncio.wait_for(runtime._extract(job), timeout=10)
        self.assertIn("reason=permission_denied", logs.output[0])
        self.assertEqual(len(calls), 4)
        snapshot = self.store.begin_turn(self.store.claim(kinds={"chat"}))
        self.assertTrue(snapshot["memory_extraction_incomplete"])
        self.assertFalse(self.store.read_fact("owner", "page-000")["data"]["enabled"])

    async def test_incomplete_global_adjudication_does_not_partially_commit(self):
        self.fact()
        self.store.accept([self.command("incomplete-global", "咖啡也就那样；另外我喜欢茶")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        async def model(**kwargs):
            task = kwargs["messages"][0]["content"]
            if "task=memory_relation_scan\n" in task:
                payload = {"matches": [{"fact_id": "coffee", "operation": "dispute", "evidence": "咖啡也就那样"}]}
            elif "task=fact_extraction\n" in task:
                payload = {"facts": [{"text": "用户喜欢茶", "evidence": "我喜欢茶", "subject": "user", "assertion": "explicit", "temporal_type": "preference"}]}
            else:
                payload = {"links": [], "new": [{"new_id": 0, "action": "retain"}]}
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        self.generator.client.chat.completions.create = model
        with self.assertLogs("services.chat.chat_runtime", level="WARNING") as logs:
            await ChatRuntime(self.store, self.generator, self.generator.extract, AsyncMock())._extract(job)
        self.assertIn("reason=relation_coverage", logs.output[0])
        self.assertEqual(self.store.read_fact("owner", "coffee")["data"]["truth_status"], "accepted")
        self.assertEqual(self.store.select_memories("owner", "茶"), [])
        snapshot = self.store.begin_turn(self.store.claim(kinds={"chat"}))
        self.assertTrue(snapshot["memory_extraction_incomplete"])
        self.assertEqual(self.store.prepare_memories(snapshot, "咖啡"), [])

    async def test_later_bubble_failure_and_checker_exception_deliver_zero_draft_characters(self):
        self.drafts = ["嗯。\n你答应今天送我挂件。"]
        self.verdicts = [RuntimeError("checker unavailable")]
        runtime = await self.runtime_start()
        # A checker outage may consume only the bounded draft/retry budget.
        self.drafts += ["另一份未审核草稿。"]
        with self.assertRaises(ChatFailed):
            await runtime.submit([self.command()], timeout=3)
        self.assertEqual(self.frames, [])
        self.assertEqual(self.store.history("owner"), [])
        self.assertLessEqual(sum("task=chat\n" in c["messages"][0]["content"] for c in self.calls), 2)

    async def test_every_rewrite_is_checked_and_rejections_are_terminal(self):
        self.drafts = ["坏草稿一", "坏草稿二"]
        self.verdicts = [self.verdict(approved=False), self.verdict(approved=False)]
        runtime = await self.runtime_start()
        with self.assertRaises(ChatFailed):
            await runtime.submit([self.command()], timeout=3)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.frames, [])
        operation = (await runtime.request("owner", "first"))["operation"]
        self.assertTrue(operation["retryable"])
        self.assertEqual(operation["recoveryAction"], "resend_new_request")

    async def test_configurable_rewrites_can_recover_within_the_quality_gate(self):
        # 产品裁决允许 3–5 次生成：多次重写仍逐份过同一套审核，通过即交付。
        with patch.dict("os.environ", {"TURN_MAX_REWRITES": "3", "TURN_DRAFT_BUDGET": "5"}):
            self.drafts = ["坏草稿一", "坏草稿二", "坏草稿三", "合格回复。"]
            self.verdicts = [self.verdict(approved=False)] * 3 + [self.verdict()]
            _, _, result = await self.generate()
        self.assertEqual(result["reply"], "合格回复。")
        self.assertEqual(len(self.calls), 8)  # 4 份草稿 + 4 次审核
        self.assertEqual([call["messages"][0]["content"].split("task=", 1)[1].split("\n", 1)[0]
                          for call in self.calls],
                         ["chat", "reply_check", "chat_rewrite", "reply_check",
                          "chat_rewrite", "reply_check", "chat_rewrite", "reply_check"])

    async def test_rewrite_budget_exhaustion_stays_terminal_without_delivery(self):
        with patch.dict("os.environ", {"TURN_MAX_REWRITES": "2", "TURN_DRAFT_BUDGET": "5"}):
            self.drafts = ["坏草稿一", "坏草稿二", "坏草稿三"]
            self.verdicts = [self.verdict(approved=False)] * 3
            with self.assertRaisesRegex(ReplyRejected, "complete reply rejected"):
                await self.generate()
        self.assertEqual(len(self.calls), 6)  # 3 份草稿 + 3 次审核
        self.assertEqual(self.frames, [])

    async def test_merged_reply_rewrite_keeps_draft_and_verified_answer_sources(self):
        commands = [self.command(f"merged-{i}", text) for i, text in enumerate(
            ("应该没点吧 hh", "我也没问", "还是早八", "这谁起得来"))]
        self.store.accept(commands, merge_pending=True)
        job = self.store.claim(kinds={"chat"})
        snapshot = self.store.begin_turn(job)
        self.drafts = ["你每天都起不来。", "早八啊，难怪你这么吐槽。"]
        rejected = self.verdict(approved=False, grounding="missed_answer", answer_ids=["source:merged-2"])
        rejected["unsupported_spans"] = ["每天都起不来"]
        self.verdicts = [rejected, self.verdict(claims=[{"text": "早八", "source_ids": ["source:merged-2"]}])]
        checked = await self.generator(snapshot, self.store)
        rewrite = self.calls[2]["messages"]
        self.assertIn({"role": "assistant", "content": "你每天都起不来。"}, rewrite)
        self.assertIn('"source_ids": ["source:merged-2"]', str(rewrite))
        self.assertEqual(len(self.calls), 4)
        result = self.store.commit_reply(job, snapshot, checked)
        self.assertEqual(result["requestIds"], [c.request_id for c in commands])
        self.assertEqual(len(self.store.history("owner")), 5)

    def test_rewrite_grounding_filters_unknown_and_non_user_sources(self):
        from services.chat.reply_check import rejected_verdict

        verdict = {"answer_grounding": {"status": "missed_answer", "source_ids": ["source:allowed", "invented"]}}
        self.assertNotIn("answer_grounding", rejected_verdict(["missed_answer"], verdict, "草稿", {"source:allowed"}))

    async def test_presupposed_question_rejection_rewrites_without_rechecking(self):
        self.drafts = ["是背不下来，还是老师讲得太飘？", "人文地理学啊。"]
        rejected = self.verdict(approved=False)
        rejected["unsupported_spans"] = ["还是老师讲得太飘", "审核器编出来的话", "还是老师讲得太飘"]
        self.verdicts = [rejected, self.verdict()]
        _, _, result = await self.generate()
        self.assertEqual(result["reply"], "人文地理学啊。")
        self.assertEqual([call["messages"][0]["content"].split("task=", 1)[1].split("\n", 1)[0] for call in self.calls],
                         ["chat", "reply_check", "chat_rewrite", "reply_check"])
        self.assertIn("不能据此推断原因", str(self.calls[0]["messages"]))
        self.assertIn("问句如果去掉问号", self.calls[1]["messages"][1]["content"])
        self.assertIn("猜测或否定语气", self.calls[1]["messages"][1]["content"])
        self.assertIn("不要用带预设的问句代替断言", self.calls[2]["messages"][-2]["content"])
        self.assertEqual(json.loads(self.calls[2]["messages"][-1]["content"]),
                         {"unsupported_spans": ["还是老师讲得太飘"]})

    async def test_virtual_gift_does_not_evidence_its_appearance(self):
        self.drafts = ["颜色倒是挺像熊猫。", "咖啡收下了。"]
        self.verdicts = [self.verdict(approved=False), self.verdict()]
        command = ChatCommand("owner", "gift", "gift", "device", "咖啡", intent="interaction",
                              metadata={"item": {"id": "coffee"}, "retry_rules": {"max_retries": 0}})
        self.store.accept([command])
        self.store.confirm_interaction("owner", "gift")
        job = self.store.claim(kinds={"chat"})
        snapshot = self.store.begin_turn(job)
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "咖啡收下了。")
        self.assertIn('"kind": "virtual_gift"', str(self.calls[0]["messages"]))
        self.assertIn("不推断颜色、味道", str(self.calls[0]["messages"]))
        self.assertIn("不证明看见它的颜色", self.calls[1]["messages"][1]["content"])
        self.assertIn("预设了饮用和熬夜", self.calls[1]["messages"][1]["content"])
        self.assertIn("未经证实的颜色", self.calls[2]["messages"][-1]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_motive_disguised_as_teasing_is_rewritten_before_model_review(self):
        self.drafts = ["图书馆啊\n别跟我说是去蹭空调的", "图书馆啊。你在那儿做什么？"]
        self.verdicts = [self.verdict()]
        job, snapshot = self.begin(self.command("next", "今天来图书馆了。"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "图书馆啊。你在那儿做什么？")
        self.assertEqual(len(self.calls), 3)
        self.assertIn("task=chat_rewrite", self.calls[1]["messages"][0]["content"])
        self.assertIn("失败项：evidence", self.calls[1]["messages"][-1]["content"])
        self.assertIn("task=reply_check", self.calls[2]["messages"][0]["content"])
        self.assertEqual(hard_violations("你在那儿做什么？"), [])
        self.assertEqual(hard_violations("别跟我说话。"), [])
        self.assertEqual(hard_violations("在那边干嘛？\n别是去那儿补觉的"), ["evidence"])
        self.assertEqual(hard_violations("接下来去干嘛\n别跟我说直接回家躺着"), ["evidence"])
        self.assertEqual(hard_violations("你说过「别告诉我是我写的」。"), [])
        self.store.commit_reply(job, snapshot, result)

    async def test_fact_summary_rejects_dodging_or_citing_only_the_request(self):
        question = "一句话说你现在知道什么。"
        for mode in ("dodged", "only_current", "cited_answer"):
            with self.subTest(mode=mode):
                self.store = ReliableChatStore(str(Path(self.temp.name) / f"summary-{mode}.db"), self.store.cipher)
                self.calls.clear()
                job, prior = self.begin(self.command("prior", "我报名了乒乓球赛。"))
                receipt = self.store.commit_reply(job, prior, {"reply": "行。"})
                self.store.mark_dispatched("owner", receipt)
                self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
                good = "你说过你报名了乒乓球赛。"
                approved = self.verdict(grounding="answered", answer_ids=["prev:prior"], claims=[
                    {"text": good, "source_ids": ["prev:prior"]}])
                if mode == "cited_answer":
                    self.drafts, self.verdicts = [good], [approved]
                else:
                    bad = "知道你在跟我打哑谜。"
                    verdict = self.verdict() if mode == "dodged" else self.verdict(
                        grounding="answered", answer_ids=["source:summary"], claims=[
                            {"text": bad, "source_ids": ["source:summary"]}])
                    self.drafts, self.verdicts = [bad, good], [verdict, approved]
                job, snapshot = self.begin(self.command("summary", question))
                result = await self.generator(snapshot, self.store)
                self.assertEqual(result["reply"], good)
                self.assertIn("明确的事实回顾请求", self.calls[1]["messages"][1]["content"])
                self.assertEqual(len(self.calls), 2 if mode == "cited_answer" else 4)
                if mode != "cited_answer":
                    self.assertIn("至少一条有来源", self.calls[2]["messages"][-1]["content"])
                self.store.commit_reply(job, snapshot, result)

    async def test_fact_summary_can_quote_the_user_without_reinterpreting_negation(self):
        job, prior = self.begin(self.command("prior", "别替我猜结果。"))
        receipt = self.store.commit_reply(job, prior, {"reply": "行。"})
        self.store.mark_dispatched("owner", receipt)
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        self.drafts = []
        self.verdicts = [self.verdict(grounding="answered", answer_ids=["prev:prior"], claims=[
            {"text": "你让我别猜结果", "source_ids": ["prev:prior"]}])]
        job, snapshot = self.begin(self.command("summary", "一句话说你现在知道什么。"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "你让我别猜结果。")
        self.assertIn("准确复述用户之前提出的约束", self.calls[0]["messages"][1]["content"])
        self.assertIsNone(stated_summary_answer([{"text": "别替我猜结果。"}, {"text": "现在可以猜。"}]))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("task=reply_check", self.calls[0]["messages"][0]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_fact_summary_without_prior_evidence_can_say_unknown(self):
        self.drafts = ["这件事我还不知道。"]
        self.verdicts = [self.verdict()]
        job, snapshot = self.begin(self.command("summary", "一句话说你现在知道什么。"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "这件事我还不知道。")
        self.assertEqual(len(self.calls), 2)
        self.store.commit_reply(job, snapshot, result)

    async def test_contextual_rejection_rewrites_once_with_the_same_user_evidence(self):
        cases = (
            ("missed_answer", "我已经报名乒乓球赛了。", "之前说的比赛是哪一场？",
             "哪场？\n我哪知道。\n乒乓球那个？", "你报名的是乒乓球赛。什么时候打？", "你报名的是乒乓球赛", "不反问已知信息"),
            ("resolved", "我已经报名乒乓球赛了。", "那场比赛你还记得吗？",
             "你刚说的乒乓球赛，还是别的", "乒乓球赛", "乒乓球赛", "不反问已知信息"),
            ("unsupported_state", "我明天打算去买票。", "你说的是计划，还是已经买到了？",
             "所以你还没买？", "你说过打算买。后来买没买，我不知道。", "你说过打算买", "不说已做或没做"),
            ("both", "我已经报名乒乓球赛了。", "之前说的比赛是哪一场？",
             "哪场？你报名乒乓球赛了，还没打吧？", "你报名的是乒乓球赛。", "你报名的是乒乓球赛", "不反问已知信息"),
        )
        for reason, prior, question, draft, fixed, claim, hint in cases:
            with self.subTest(reason=reason):
                self.store = ReliableChatStore(str(Path(self.temp.name) / f"{reason}.db"), self.store.cipher)
                self.calls.clear()
                job, previous = self.begin(self.command("prior", prior))
                result = self.store.commit_reply(job, previous, {"reply": "知道了。"})
                self.store.mark_dispatched("owner", result)
                self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
                self.drafts = [draft, fixed]
                if reason == "missed_answer":
                    first_verdict = self.verdict(grounding="answered", answer_ids=["prev:prior"], claims=[
                        {"text": "乒乓球那个", "source_ids": ["prev:prior"]}])
                else:
                    first_verdict = self.verdict(approved=False)
                    first_verdict["violations"] = ["evidence", "time"]
                    first_verdict["checks"] = {key: key not in first_verdict["violations"] for key in CHECKS}
                    if reason == "both":
                        first_verdict["answer_grounding"] = {"status": "missed_answer", "source_ids": ["prev:prior"]}
                final_verdict = self.verdict(grounding="answered", answer_ids=["prev:prior"], claims=[
                    {"text": claim, "source_ids": ["prev:prior"]}])
                if reason == "resolved":
                    final_verdict = self.verdict(grounding="unknown")
                self.verdicts = [final_verdict] if reason == "resolved" else [first_verdict, final_verdict]
                job, snapshot = self.begin(self.command("next", question))
                checked = await self.generator(snapshot, self.store)
                self.assertEqual(checked["reply"], fixed)
                tasks = [c["messages"][0]["content"].split("task=", 1)[1].split("\n", 1)[0] for c in self.calls]
                if reason == "resolved":
                    self.assertEqual(tasks, ["reply_check"])
                    data = json.loads(self.calls[-1]["messages"][-1]["content"])
                    self.assertEqual(data["context"]["recent_recall"], {"topic": "乒乓球赛", "source_id": "prev:prior"})
                    self.assertEqual(data["result"]["reply"], fixed)
                    self.assertIn("仅回复原活动名就是完整回答", self.calls[0]["messages"][1]["content"])
                    self.assertNotIn("逐项检查：", self.calls[0]["messages"][1]["content"])
                    self.store.commit_reply(job, snapshot, checked)
                    continue
                self.assertEqual(tasks, ["chat", "reply_check", "chat_rewrite", "reply_check"])
                first, last = (json.loads(self.calls[index]["messages"][-1]["content"]) for index in (1, 3))
                self.assertEqual(first["context"], last["context"])
                self.assertEqual(first["result"]["reply"], draft)
                self.assertIn("answer_grounding", self.calls[1]["messages"][1]["content"])
                self.assertIn(hint, self.calls[2]["messages"][-1]["content"])
                if reason == "both":
                    self.assertIn("不说已做或没做", self.calls[2]["messages"][-1]["content"])
                self.store.commit_reply(job, snapshot, checked)

    async def test_negative_attribution_and_inferred_activity_are_rewritten(self):
        cases = (
            ("negation", "我没说比赛已经结束。", "现在又说比赛没结束？", "你没说过比赛结束没结束。"),
            ("evidence", "我刚从图书馆出来了。", "书看完了？", "出来了啊。接下来去哪？"),
        )
        for reason, question, draft, fixed in cases:
            with self.subTest(reason=reason):
                self.store = ReliableChatStore(str(Path(self.temp.name) / f"{reason}.db"), self.store.cipher)
                self.calls.clear()
                self.drafts = [draft, fixed]
                verdict = self.verdict(approved=False)
                verdict["violations"] = [reason]
                verdict["checks"] = {key: key != reason for key in CHECKS}
                self.verdicts = [verdict, self.verdict()]
                job, snapshot = self.begin(self.command("next", question))
                result = await self.generator(snapshot, self.store)
                self.assertEqual(result["reply"], fixed)
                self.assertIn("否定修饰的是说话还是事件", self.calls[1]["messages"][1]["content"])
                self.assertIn("离开地点只证明离开", self.calls[1]["messages"][1]["content"])
                if reason == "negation":
                    self.assertIn("区分没说发生和说了没发生", self.calls[2]["messages"][-1]["content"])
                self.store.commit_reply(job, snapshot, result)

    async def test_simple_location_acknowledges_without_inventing_onsite_conditions(self):
        self.drafts = []
        self.verdicts = [self.verdict(claims=[{"text": "图书馆", "source_ids": ["source:location"]}])]
        job, snapshot = self.begin(self.command("location", "我今天在图书馆。"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "图书馆啊\n在那儿做什么？")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("task=reply_check", self.calls[0]["messages"][0]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_current_and_plan_recap_answers_both_and_checks_both_sources(self):
        self.store.accept([self.command("plan", "我明天打算去买票。"),
                           self.command("location", "我刚从图书馆出来了。")])
        job = self.store.claim(kinds={"chat"})
        prior = self.store.begin_turn(job)
        self.store.mark_dispatched("owner", self.store.commit_reply(job, prior, {"reply": "知道了。"}))
        for _ in range(2):
            self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        expected = "你之前说从图书馆出来了，现在在哪我不知道。\n你当时打算买票，后来有没有做我不知道。"
        self.drafts = []
        self.verdicts = [self.verdict(claims=[
            {"text": "你之前说从图书馆出来了", "source_ids": ["prev:location"]},
            {"text": "你当时打算买票", "source_ids": ["prev:plan"]}])]
        question = "最后把现在和计划分开说。"
        job, snapshot = self.begin(self.command("recap", question))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], expected)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("两部分都要答", self.calls[0]["messages"][1]["content"])
        self.store.commit_reply(job, snapshot, result)
        sources = [{"text": "我明天打算去买票。"}, {"text": "我刚从图书馆出来了。"}]
        self.assertEqual(stated_current_and_plan_answer(question, sources + [
            {"text": "我说过自己已经拿到票吗？"}, {"text": "刚才我在哪？"}]), expected)
        self.assertIsNone(stated_current_and_plan_answer(question, sources[:1]))
        self.assertIsNone(stated_current_and_plan_answer(question, sources + [{"text": "我现在在宿舍。"}]))
        self.assertIsNone(stated_current_and_plan_answer(question, sources + [{"text": "我已经买到了。"}]))

    async def test_speech_correction_is_audited_as_speech_not_event(self):
        self.drafts = []
        self.verdicts = [self.verdict(claims=[{"text": "你没说自己赢了", "source_ids": ["source:correction"]}])]
        job, snapshot = self.begin(self.command("correction", "我没说自己赢了。"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "你没说自己赢了。")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("task=reply_check", self.calls[0]["messages"][0]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_current_location_can_be_unknown_while_prior_location_is_cited(self):
        job, prior = self.begin(self.command("prior", "我今天在图书馆。"))
        self.store.mark_dispatched("owner", self.store.commit_reply(job, prior, {"reply": "知道了。"}))
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        good = "你之前说在图书馆。现在在哪我不知道。"
        self.drafts = ["你现在在图书馆。", good]
        first = self.verdict(approved=False)
        first["violations"] = ["missed_answer"]
        first["checks"] = dict.fromkeys(CHECKS, True)
        self.verdicts = [first, self.verdict(grounding="unknown", claims=[
            {"text": "你之前说在图书馆", "source_ids": ["prev:prior"]}])]
        job, snapshot = self.begin(self.command("next", "现在知道我在哪吗？"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], good)
        self.assertIn("不得要求回答当前地点", self.calls[1]["messages"][1]["content"])
        self.assertIn("只有过去的自述，明确说现在不知道", self.calls[2]["messages"][-1]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_self_drawn_image_rewrite_acknowledges_the_current_source(self):
        self.drafts = ["所以是你画的，画得还挺认真。", "原来是你自己画的。"]
        self.verdicts = [self.verdict(approved=False), self.verdict(claims=[
            {"text": "你自己画的", "source_ids": ["source:drawn"]}])]
        job, snapshot = self.begin(self.command("drawn", "图是我刚画的纯色色块。"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "原来是你自己画的。")
        self.assertIn("不沿用旧 bot 的识图评论", str(self.calls[0]["messages"]))
        self.assertIn("这颜色看着挺沉", self.calls[1]["messages"][1]["content"])
        self.assertIn("先用一句回应当前用户明确说的内容", self.calls[2]["messages"][-1]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_bot_visual_opinion_cannot_be_attributed_to_the_user(self):
        job, previous = self.begin(self.command("prior", "看一下这张图。"))
        result = self.store.commit_reply(job, previous, {"reply": "那张红的挺扎眼。"})
        self.store.mark_dispatched("owner", result)
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        self.drafts = ["深红那张你说扎眼。", "行，聊色块。想说颜色还是画法？"]
        verdict = self.verdict(approved=False)
        verdict["violations"] = ["subject", "evidence"]
        verdict["checks"] = {key: key not in verdict["violations"] for key in CHECKS}
        self.verdicts = [verdict, self.verdict()]
        job, snapshot = self.begin(self.command("next", "聊回色块吧。"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "行，聊色块。想说颜色还是画法？")
        self.assertIn("无依据的用户引述", self.calls[1]["messages"][1]["content"])
        self.assertIn("不能把自己的旧回复说成用户自述", self.calls[2]["messages"][-1]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_explicit_plan_answer_is_checked_without_guessing_completion(self):
        job, previous = self.begin(self.command("prior", "我明天打算去买票。"))
        result = self.store.commit_reply(job, previous, {"reply": "知道了。"})
        self.store.mark_dispatched("owner", result)
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        self.drafts = []
        self.verdicts = [self.verdict(grounding="answered", answer_ids=["prev:prior"], claims=[
            {"text": "你之前说打算买票", "source_ids": ["prev:prior"]}])]
        job, snapshot = self.begin(self.command("next", "买票是计划还是已经买好了？"))
        checked = await self.generator(snapshot, self.store)
        self.assertEqual(checked["reply"], "你之前说打算买票\n那句话没说后来买没买。")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("task=reply_check", self.calls[0]["messages"][0]["content"])
        self.store.commit_reply(job, snapshot, checked)
        sources = [{"text": "我明天打算去买票。"}, {"text": "票买到了。"}]
        self.assertIsNone(stated_plan_answer("买票是计划还是已经买好了？", sources))
        self.assertIsNone(stated_plan_answer("买票是计划还是已经买好了？", sources[1:]))

    async def test_verified_recall_still_checks_the_rest_of_the_draft(self):
        job, previous = self.begin(self.command("prior", "我已经报名乒乓球赛了。"))
        result = self.store.commit_reply(job, previous, {"reply": "知道了。"})
        self.store.mark_dispatched("owner", result)
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        self.drafts = ["乒乓球赛\n具体哪场？"]
        self.verdicts = [self.verdict(approved=False)]
        _, snapshot = self.begin(self.command("next", "那场比赛你还记得吗？"))
        with self.assertRaisesRegex(ReplyRejected, "complete reply rejected"):
            await self.generator(snapshot, self.store)
        self.assertEqual(len(self.calls), 2)
        checked = json.loads(self.calls[0]["messages"][-1]["content"])
        self.assertEqual(checked["context"]["recent_recall"], {"topic": "乒乓球赛", "source_id": "prev:prior"})
        self.assertEqual(checked["result"]["reply"], "乒乓球赛")
        self.assertIn("不反问已知信息", self.calls[1]["messages"][-1]["content"])

    def test_recall_resolves_only_one_explicit_object(self):
        question = "那场比赛你还记得吗？"
        first = {"source_id": "prev:a", "text": "我已经报名乒乓球赛了。"}
        self.assertEqual(recent_recall(question, [first]), {"source_id": "prev:a", "topic": "乒乓球赛"})
        self.assertEqual(recent_recall("你还记得我报的那场讲座吗？", [
            {"source_id": "prev:c", "text": "我报名了古琴讲座。"}]),
            {"source_id": "prev:c", "topic": "古琴讲座"})
        for other in ("我报名了篮球赛。", "我没有报名篮球赛。", "我已经取消那场比赛了。", "我报了足球赛和羽毛球赛。"):
            with self.subTest(other=other):
                self.assertIsNone(recent_recall(question, [first, {"source_id": "prev:b", "text": other}]))
        self.assertIsNone(recent_recall(question, []))
        self.assertIsNone(recent_recall("我已经打完那场比赛了吗？", [first]))

    async def test_contextual_answer_without_real_source_cannot_pass(self):
        job, previous = self.begin(self.command("prior", "我报名了乒乓球赛。"))
        result = self.store.commit_reply(job, previous, {"reply": "知道了。"})
        self.store.mark_dispatched("owner", result)
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        self.drafts = ["乒乓球赛。"]
        self.verdicts = [self.verdict(grounding="answered", answer_ids=["prev:invented"])] * 2
        _, snapshot = self.begin(self.command("next", "哪项比赛？"))
        with self.assertRaisesRegex(CheckerFault, "claim_without_source"):
            await self.generator(snapshot, self.store)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[1]["messages"][-1], self.calls[2]["messages"][-1])
        self.assertFalse(any(item["content"] == "乒乓球赛。" for item in self.store.history("owner")))

    async def test_memory_usage_is_derived_from_checked_claims(self):
        self.store.put_fact("owner", "ping-pong", Domain.USER_FACT,
                            {"text": "用户已经报名乒乓球赛", "enabled": True, "subject": "user",
                             "weight": 6, "stage": "formal", "truth_status": "accepted"}, expected_revision=0, targets=())
        self.drafts = ["你已经报名乒乓球赛了。"]
        self.verdicts = [self.verdict(claims=[
            {"text": "你已经报名乒乓球赛了", "source_ids": ["ping-pong", "source:ping"]}])]
        self.verdicts[0].pop("used_memory_ids")
        job, snapshot = self.begin(self.command("ping", "我已经报名乒乓球赛了，你还记得吗？"))
        result = await self.generator(snapshot, self.store)
        self.assertEqual(result["reply"], "你已经报名乒乓球赛了。")
        self.assertEqual(result["check"]["used_memory_ids"], ["ping-pong"])
        self.assertEqual(len(self.calls), 2)
        self.store.commit_reply(job, snapshot, result)

    async def test_historical_location_and_plan_are_rendered_from_approved_sources(self):
        from services.chat.reply_check import stated_historical_answer

        location = {"temporal_type": "current_state", "text": "用户今天在宿舍", "recall_mode": "historical", "stated_at": "2026-11-13T15:50:00+00:00"}
        plan = {"temporal_type": "plan", "text": "用户计划明天去买票", "recall_mode": "historical",
                "temporal_validity": {"precision": "day", "from": "2026-11-14T00:00:00+08:00"}}
        memories = [location, plan]
        self.assertEqual(stated_historical_answer("我当时在哪？", [], memories), "你11月13日说当时在宿舍。")
        self.assertEqual(stated_historical_answer("最后把现在和计划分开说。", [], memories),
                         "你11月13日说当时在宿舍，现在在哪我不知道。\n你当时计划11月14日去买票，后来有没有做我不知道。")
        self.assertIsNone(stated_historical_answer("我当时在哪？", [{"text": "我刚到了教室"}], memories))
        self.assertIsNone(stated_historical_answer("我当时在哪？", [], [*memories, {**location, "text": "用户昨天在教室"}]))
        self.assertIsNone(stated_historical_answer("我当时在哪？", [], [dict(location, recall_mode="current")]))

    async def test_topic_resume_does_not_count_retrieved_memory_as_usage(self):
        self.store.put_fact("owner", "color", Domain.USER_FACT,
                            {"text": "用户画了纯色色块", "enabled": True, "subject": "user", "weight": 6,
                             "stage": "formal", "truth_status": "accepted"}, expected_revision=0, targets=())
        self.drafts = ["想聊颜色还是构图？"]
        self.verdicts = [self.verdict(used=["color"])]
        job, snapshot = self.begin(self.command("resume", "聊回色块吧。"))
        result = await self.generator(snapshot, self.store)
        self.assertIn("回到话题，不是回顾", str(self.calls[0]["messages"]))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(result["check"]["used_memory_ids"], [])
        self.store.commit_reply(job, snapshot, result)
        self.assertEqual(self.store.read_fact("owner", "color")["data"]["weight"], 6)

    async def test_previous_user_message_can_support_a_checked_claim(self):
        job, previous = self.begin(self.command("prior", "我昨晚三点睡的"))
        result = self.store.commit_reply(job, previous, {"reply": "几点睡的？\n说说看。"})
        self.store.mark_dispatched("owner", result)
        self.store.commit_extraction(self.store.claim(kinds={"extract"}), [])
        self.drafts = ["昨晚三点睡的啊。"]
        self.verdicts = [self.verdict(claims=[{"text": "昨晚三点睡的", "source_ids": ["prev:prior"]}])]
        self.store.accept([self.command("next", "好困")])
        self.store.incomplete_extraction(self.store.claim(kinds={"extract"}))
        job = self.store.claim(kinds={"chat"})
        current = self.store.begin_turn(job)
        self.assertTrue(current["memory_extraction_incomplete"])
        checked = await self.generator(current, self.store)
        self.assertIn("可用当前原话及已提供的近期用户原话接话", str(self.calls[0]["messages"]))
        context = json.loads(self.calls[1]["messages"][-1]["content"])["context"]
        exchange, = context["recent_exchanges"]
        original, = exchange["user"]
        self.assertEqual((original["source_id"], original["text"]), ("prev:prior", "我昨晚三点睡的"))
        self.assertTrue(original["received_at"].endswith("+00:00"))
        self.assertTrue(exchange["bot_replied_at"].endswith("+00:00"))
        self.assertEqual(exchange["bot_reply"], "几点睡的？\n说说看。")
        self.assertIn("bot_reply 是你自己说过的话", str(self.calls[0]["messages"]))
        self.store.commit_reply(job, current, checked)

    async def test_previous_and_current_user_messages_jointly_support_answer(self):
        job, previous = self.begin(self.command("prior", "超绝不经意错过一节课"))
        result = self.store.commit_reply(job, previous, {"reply": "哪节课？"})
        self.store.mark_dispatched("owner", result)
        self.drafts = ["错过了人文地理学课。"]
        self.verdicts = [self.verdict(claims=[{"text": "错过了人文地理学课", "source_ids": ["prev:prior", "source:next"]}])]
        job, current = self.begin(self.command("next", "人文地理学"))
        checked = await self.generator(current, self.store)
        self.assertIn("两条用户原话共同支持", self.calls[1]["messages"][1]["content"])
        self.store.commit_reply(job, current, checked)

    async def test_different_answer_is_not_forced_to_match_previous_question(self):
        job, previous = self.begin(self.command("prior", "超绝不经意错过一节课"))
        result = self.store.commit_reply(job, previous, {"reply": "点名了吗？"})
        self.store.mark_dispatched("owner", result)
        self.drafts = ["人文地理学啊。"]
        job, current = self.begin(self.command("next", "人文地理学"))
        checked = await self.generator(current, self.store)
        self.assertIn("当前输入没有回答上一句时", str(self.calls[0]["messages"]))
        self.store.commit_reply(job, current, checked)

    async def test_previous_exchange_keeps_existing_long_input_usable(self):
        self.store.accept([self.command("prior-a", "甲" * 6000), self.command("prior-b", "乙" * 6000)])
        job = self.store.claim(kinds={"chat"})
        previous = self.store.begin_turn(job)
        result = self.store.commit_reply(job, previous, {"reply": "哪节？"})
        self.store.mark_dispatched("owner", result)
        self.store.accept([self.command("next-a", "丙" * 6000), self.command("next-b", "丁" * 6000)])
        job = self.store.claim(kinds={"chat"})
        current = self.store.begin_turn(job)
        self.assertNotIn("recent_exchanges", current)
        result = await self.generator(current, self.store)
        self.assertEqual(result["reply"], "哪场？")

    async def test_bot_reply_and_absent_previous_exchange_are_not_sources(self):
        for has_previous in (False, True):
            with self.subTest(has_previous=has_previous):
                if has_previous:
                    job, previous = self.begin(self.command("prior", "你好"))
                    result = self.store.commit_reply(job, previous, {"reply": "你昨天去过音乐会。"})
                    self.store.mark_dispatched("owner", result)
                self.calls.clear()
                self.drafts = ["你昨天去过音乐会。"]
                source = "bot_reply" if has_previous else "prev:missing"
                invalid = self.verdict(claims=[{"text": "你昨天去过音乐会", "source_ids": [source]}])
                self.verdicts = [invalid, invalid]
                job, current = self.begin(self.command("next-" + str(has_previous), "嗯"))
                with self.assertRaises(CheckerFault) as caught:
                    await self.generator(current, self.store)
                self.assertEqual(caught.exception.args[0], "claim_without_source")
                self.assertEqual(len(self.calls), 3)
                self.store.cancel("owner", current["turn_id"])

    async def test_revoked_previous_memory_restarts_without_previous_exchange(self):
        self.fact()
        job, previous = self.begin(self.command("prior", "咖啡"))
        self.store.prepare_memories(previous, "咖啡")
        result = self.store.commit_reply(job, previous, {"reply": "你喜欢咖啡。"})
        self.store.mark_dispatched("owner", result)
        runtime = await self.runtime_start()
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.model

        async def paused(**kwargs):
            if "task=chat\n" in kwargs["messages"][0]["content"] and not entered.is_set():
                entered.set()
                await release.wait()
            return await original(**kwargs)

        self.client.chat.completions.create = paused
        self.drafts = ["你喜欢咖啡。", "说吧。"]
        receipts = await runtime.accept([self.command("next", "刚才说什么")])
        await asyncio.wait_for(entered.wait(), 2)
        revision = self.store.read_fact("owner", "coffee")["revision"]
        await asyncio.to_thread(self.store.set_permission, "owner", "coffee", enabled=False, expected_revision=revision, targets=())
        release.set()
        result = await runtime.wait("owner", receipts[0]["turn_id"], timeout=5)
        chat_calls = [call for call in self.calls if "task=chat\n" in call["messages"][0]["content"]]
        self.assertEqual(result["reply"], "说吧。")
        self.assertEqual(len(chat_calls), 2)
        self.assertIn("recent_exchanges", str(chat_calls[0]["messages"]))
        self.assertNotIn("recent_exchanges", str(chat_calls[1]["messages"]))

    async def test_revoked_previous_memory_during_rewrite_can_finish_after_restart(self):
        self.fact()
        job, previous = self.begin(self.command("prior", "咖啡"))
        self.store.prepare_memories(previous, "咖啡")
        result = self.store.commit_reply(job, previous, {"reply": "你喜欢咖啡。"})
        self.store.mark_dispatched("owner", result)
        runtime = await self.runtime_start()
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.model

        async def paused(**kwargs):
            if "task=chat_rewrite\n" in kwargs["messages"][0]["content"]:
                entered.set()
                await release.wait()
            return await original(**kwargs)

        self.client.chat.completions.create = paused
        self.drafts = ["未通过审核的草稿。", "不应提交的重写。", "说吧。"]
        self.verdicts = [self.verdict(approved=False), self.verdict()]
        receipts = await runtime.accept([self.command("next", "刚才说什么")])
        await asyncio.wait_for(entered.wait(), 2)
        revision = self.store.read_fact("owner", "coffee")["revision"]
        await asyncio.to_thread(self.store.set_permission, "owner", "coffee", enabled=False, expected_revision=revision, targets=())
        release.set()
        result = await runtime.wait("owner", receipts[0]["turn_id"], timeout=5)
        self.assertEqual(result["reply"], "说吧。")
        chats = [call for call in self.calls if "task=chat\n" in call["messages"][0]["content"]]
        self.assertEqual(len(chats), 2)
        self.assertNotIn("recent_exchanges", str(chats[-1]["messages"]))

    async def test_terminal_rejection_storage_lock_does_not_restart_model(self):
        self.drafts = ["坏草稿一", "坏草稿二"]
        self.verdicts = [self.verdict(approved=False), self.verdict(approved=False)]
        runtime = await self.runtime_start()
        fail_closed, attempts = self.store.fail_closed, []
        def flaky(job):
            attempts.append(1)
            if len(attempts) == 1:
                raise StorageBusy("synthetic lock")
            return fail_closed(job)
        with patch.object(self.store, "fail_closed", side_effect=flaky):
            with self.assertRaises(ChatFailed):
                await runtime.submit([self.command("reject-busy")], timeout=5)
        self.assertEqual((len(attempts), len(self.calls)), (2, 4))
        self.assertEqual(self.frames, [])

    async def test_checker_cannot_approve_with_missing_dimension_or_unknown_evidence(self):
        for mutation in ("dimension", "unknown_source", "empty_source", "missing_claims", "invented_quote"):
            with self.subTest(mutation=mutation):
                verdict = self.verdict()
                if mutation == "dimension":
                    verdict["checks"].pop("negation")
                elif mutation == "unknown_source":
                    verdict["claims"] = [{"text": "哪场？", "source_ids": ["not-permitted"]}]
                elif mutation == "empty_source":
                    verdict["claims"] = [{"text": "哪场？", "source_ids": []}]
                elif mutation == "missing_claims":
                    verdict.pop("claims")
                else:
                    verdict["claims"] = [{"text": "not in reply", "source_ids": ["first"]}]
                checks = 2
                self.verdicts = [verdict] * checks
                self.calls.clear()
                self.drafts = ["哪场？"]
                job, snapshot = self.begin(self.command(mutation))
                with self.assertRaises(ReplyRejected):
                    await self.generator(snapshot, self.store)
                self.assertEqual(len(self.calls), 1 + checks)
                self.assertEqual(self.store.history("owner"), [])
                self.store.cancel("owner", snapshot["turn_id"])

    async def test_one_malformed_verdict_is_rechecked_without_rewriting(self):
        self.verdicts = [{}, self.verdict()]
        job, snapshot, result = await self.generate()
        self.assertEqual(len(self.calls), 3)
        self.assertIn("task=reply_check\n", self.calls[1]["messages"][0]["content"])
        self.assertEqual(self.calls[1]["messages"][-1], self.calls[2]["messages"][-1])
        self.assertIn("invalid_verdict", self.calls[2]["messages"][1]["content"])
        self.store.commit_reply(job, snapshot, result)

    async def test_post_check_mutation_cannot_commit(self):
        job, snapshot, result = await self.generate()
        result["reply"] += "\n未经检查的另一句"
        with self.assertRaises(PermissionDenied):
            self.store.commit_reply(job, snapshot, result)
        self.assertEqual(self.store.history("owner"), [])

    async def test_reminder_text_is_checked_and_cannot_change_after_approval(self):
        self.generator.parse_timer = lambda text: (text, "14:00", "正在检查你的记忆")
        self.drafts = ["好。", "知道了。"]
        job, snapshot = self.begin()
        with self.assertRaises(ReplyRejected):
            await self.generator(snapshot, self.store)
        self.assertEqual(self.store.history("owner"), [])
        self.assertEqual(len(self.calls), 2)  # Both attempts rejected by hard rules.

    async def test_disable_during_context_assembly_prevents_model_outbound(self):
        self.fact()
        original = self.generator.weather_service.get_weather_str
        async def disable(**kwargs):
            await asyncio.to_thread(self.store.set_permission, "owner", "coffee", enabled=False, expected_revision=1)
            return await original(**kwargs)
        self.generator.weather_service.get_weather_str = disable
        job, snapshot = self.begin(self.command(text="咖啡"))
        with self.assertRaises(VersionConflict):
            await self.generator(snapshot, self.store)
        self.assertEqual(self.calls, [])

    async def test_disable_during_checker_prevents_commit_and_subsequent_outbound(self):
        self.fact()
        original = self.model
        async def disable(**kwargs):
            if "task=reply_check\n" in kwargs["messages"][0]["content"]:
                await asyncio.to_thread(self.store.set_permission, "owner", "coffee", enabled=False, expected_revision=1)
            return await original(**kwargs)
        self.client.chat.completions.create = disable
        job, snapshot = self.begin(self.command(text="咖啡"))
        with self.assertRaises(VersionConflict):
            await self.generator(snapshot, self.store)
        self.assertEqual(self.store.history("owner"), [])
        self.assertEqual(len(self.calls), 2)

    async def test_qualified_memory_has_provenance_and_unused_memory_is_not_reinforced(self):
        self.fact()
        self.fact("low", weight=3)
        self.drafts = ["怎么了？"]
        job, snapshot = self.begin(self.command(text="咖啡怎么了"))
        result = await self.generator(snapshot, self.store)
        assembled = self.calls[0]["messages"][1]["content"]
        self.assertIn("formal_memories", assembled)
        self.assertIn('"fact_id": "coffee"', assembled)
        self.assertNotIn('"fact_id": "low"', assembled)
        self.assertNotIn("unqualified-old-summary", assembled)
        self.store.commit_reply(job, snapshot, result)
        self.assertEqual(self.store.read_fact("owner", "coffee")["data"]["weight"], 6)

    async def test_negation_subject_time_and_major_event_verdicts_are_fail_closed(self):
        for dimension in CHECKS:
            with self.subTest(dimension=dimension):
                self.calls.clear()
                self.drafts = ["未经依据确认的断言", "还是未经依据确认"]
                verdict = self.verdict()
                verdict["checks"][dimension] = False
                self.verdicts = [verdict, verdict]
                job, snapshot = self.begin(self.command(dimension))
                with self.assertRaises(ReplyRejected):
                    await self.generator(snapshot, self.store)
                self.assertEqual(len(self.calls), 4)
                self.assertIn("task=chat_rewrite\n", self.calls[2]["messages"][0]["content"])
                self.store.cancel("owner", snapshot["turn_id"])

    async def test_new_input_invalidates_old_draft_and_combines_sources_once(self):
        runtime = await self.runtime_start()
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.model
        async def paused(**kwargs):
            if "task=chat\n" in kwargs["messages"][0]["content"] and not entered.is_set():
                entered.set()
                await release.wait()
            return await original(**kwargs)
        self.client.chat.completions.create = paused
        self.drafts = ["那就在家。", "那就去吧。"]
        receipts = await runtime.accept([self.command(text="不去了")])
        await asyncio.wait_for(entered.wait(), 2)
        newer = await runtime.accept([self.command("second", "还是去吧")])
        self.assertEqual(receipts[0]["turn_id"], newer[0]["turn_id"])
        release.set()
        result = await runtime.wait("owner", receipts[0]["turn_id"], timeout=3)
        self.assertEqual(result["reply"], "那就去吧。")
        self.assertEqual(result["requestIds"], ["first", "second"])
        self.assertEqual(len([m for m in self.store.history("owner") if m["role"] == "user"]), 2)
        self.assertNotIn("那就在家", str(self.frames))

    async def test_continuous_input_does_not_reset_deadline_and_drafts_stay_bounded(self):
        job, first = self.begin()
        self.store.reserve_draft(first)
        self.store.accept([self.command("second", "补充")], merge_pending=True)
        self.assertTrue(self.store.restart_changed_turn(job, first))
        job = self.store.claim(kinds={"chat"})
        second = self.store.begin_turn(job)
        self.store.reserve_draft(second)
        self.store.accept([self.command("third", "再改口")], merge_pending=True)
        self.assertTrue(self.store.restart_changed_turn(job, second))
        job = self.store.claim(kinds={"chat"})
        third = self.store.begin_turn(job)
        # 连续输入/合并重跑都不顺延 120s 总预算。
        self.assertEqual(first["deadline"], third["deadline"])
        self.assertEqual(len(third["sources"]), 3)
        # 合并重跑不返还已用草稿，但整轮上限是产品裁决的 TURN_DRAFT_BUDGET
        # （默认 5 次生成）：补充输入仍能多拿几次生成机会，超过硬上限即终止。
        used = 2
        while used < TURN_DRAFT_BUDGET:
            self.store.reserve_draft(third)
            used += 1
        with self.assertRaises(DraftBudgetExceeded):
            self.store.reserve_draft(third)

    async def test_committed_unsent_reply_is_revoked_and_usage_compensated_once(self):
        self.fact()
        job, snapshot = self.begin(self.command(text="咖啡"))
        self.store.prepare_memories(snapshot, "咖啡")
        first = self.store.commit_reply(job, snapshot, {"reply": "你喜欢咖啡。"})
        self.assertEqual(self.store.read_fact("owner", "coffee")["data"]["weight"], 7)
        self.store.accept([self.command("second", "不说咖啡了")])
        self.assertEqual(self.store.read_fact("owner", "coffee")["data"]["weight"], 6)
        self.store.accept([self.command("second", "不说咖啡了")])
        self.assertEqual(self.store.read_fact("owner", "coffee")["data"]["weight"], 6)
        with self.assertRaises(PermissionDenied):
            self.store.mark_dispatched("owner", first)
        self.assertNotIn(first["reply"], str(self.store.history("owner")))

    async def test_disable_after_commit_revokes_pending_usage_and_blocks_http_bytes(self):
        self.fact()
        job, snapshot = self.begin(self.command(text="咖啡"))
        self.store.prepare_memories(snapshot, "咖啡")
        result = self.store.commit_reply(job, snapshot, {"reply": "我记得你喜欢咖啡。"})
        response = ControlledJSONResponse({"code": 0, "data": result}, store=self.store, owner="owner", results=[result])
        self.store.set_permission("owner", "coffee", enabled=False, expected_revision=2)
        frames = []
        await response({"type": "http"}, AsyncMock(), AsyncMock(side_effect=lambda event: frames.append(event)))
        self.assertNotIn(result["reply"].encode(), b"".join(frame.get("body", b"") for frame in frames))
        self.assertEqual(frames[0]["status"], 503)
        self.assertEqual(self.store.read_fact("owner", "coffee")["data"]["weight"], 6)

    async def test_dispatched_reply_still_checks_used_memory_permission(self):
        self.fact()
        job, snapshot = self.begin(self.command(text="咖啡"))
        self.store.prepare_memories(snapshot, "咖啡")
        result = self.store.commit_reply(job, snapshot, {"reply": "我记得你喜欢咖啡。"})
        self.store.mark_dispatched("owner", result)
        self.store.set_permission("owner", "coffee", enabled=False, expected_revision=2)
        with self.assertRaises(VersionConflict):
            self.store.turn_result("owner", snapshot["turn_id"])

    async def test_network_send_and_permission_change_have_process_safe_order(self):
        self.fact()
        job, snapshot = self.begin()
        result = self.store.commit_reply(job, snapshot, {"reply": "哪场？"})
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(event):
            if event["type"] == "http.response.start":
                entered.set()
                await release.wait()
        response = ControlledJSONResponse({"code": 0, "data": result}, store=self.store, owner="owner", results=[result])
        sending = asyncio.create_task(response({"type": "http"}, AsyncMock(), send))
        await asyncio.wait_for(entered.wait(), 2)
        # A second repository instance obeys the same file fence.
        other = ReliableChatStore(self.store.path, self.store.cipher)
        changing = asyncio.create_task(asyncio.to_thread(other.set_permission, "owner", "coffee", enabled=False, expected_revision=1))
        await asyncio.sleep(0.03)
        self.assertFalse(changing.done())
        release.set()
        await sending
        await changing
        self.assertFalse(other.read_fact("owner", "coffee")["data"]["enabled"])

    async def test_storage_failure_and_reconnect_never_regenerate_committed_result(self):
        job, snapshot, result = await self.generate()
        with patch.object(self.store, "_change", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.store.commit_reply(job, snapshot, result)
        self.assertEqual(self.store.history("owner"), [])
        committed = self.store.commit_reply(job, snapshot, result)
        reopened = ReliableChatStore(self.store.path, self.store.cipher)
        replay = reopened.turn_result("owner", snapshot["turn_id"])["result"]
        self.assertEqual(replay["messageId"], committed["messageId"])
        self.assertEqual(len(self.calls), 2)

    async def test_guarded_retry_releases_owner_fence_and_rechecks_permission(self):
        self.fact("guarded")
        attempts, sent = [], []
        async def validate():
            attempts.append(1)
            if len(attempts) == 1:
                raise StorageBusy("synthetic contention")
            if not self.store.read_fact("owner", "guarded")["data"]["enabled"]:
                raise PermissionDenied("synthetic permission changed")
        async def provider():
            sent.append(1)
        task = asyncio.create_task(start_guarded_call(self.store, "owner", validate, provider, retry_seconds=1))
        while not attempts:
            await asyncio.sleep(0)
        await asyncio.to_thread(self.store.set_permission, "owner", "guarded", enabled=False, expected_revision=1, targets=())
        with self.assertRaises(PermissionDenied):
            await task
        self.assertEqual((len(attempts), sent), (2, []))

    async def test_guarded_retry_does_not_repeat_started_model_call(self):
        attempts = []
        async def validate():
            pass
        async def provider():
            attempts.append(1)
            raise StorageBusy("synthetic model-side exception")
        with self.assertRaises(StorageBusy):
            await start_guarded_call(self.store, "owner", validate, provider, retry_seconds=1)
        self.assertEqual(len(attempts), 1)

    async def test_transient_storage_locks_after_generation_do_not_repeat_model_calls(self):
        self.store.accept([self.command("busy-after-model")])
        job = self.store.claim(kinds={"chat"})
        runtime = ChatRuntime(self.store, self.generator, AsyncMock(return_value=[]), AsyncMock())
        commit, phase = self.store.commit_reply, self.store.record_phase
        failures = {"commit": 0, "checking": 0}
        def flaky_phase(snapshot, name):
            if name == "checking" and not failures["checking"]:
                failures["checking"] += 1
                raise StorageBusy("synthetic lock")
            return phase(snapshot, name)
        def flaky_commit(*args):
            if not failures["commit"]:
                failures["commit"] += 1
                raise StorageBusy("synthetic lock")
            return commit(*args)
        with patch.object(self.store, "record_phase", side_effect=flaky_phase), patch.object(self.store, "commit_reply", side_effect=flaky_commit):
            await runtime._chat(job)
        self.assertEqual(failures, {"commit": 1, "checking": 1})
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.store.request("owner", "busy-after-model")["operation"]["status"], "completed")

    async def test_transient_extraction_commit_lock_does_not_repeat_model_call(self):
        self.store.accept([self.command("busy-extraction", "我喜欢咖啡")], memory_first=True)
        job = self.store.claim(kinds={"extract"})
        extractor = AsyncMock(return_value=[{"text": "用户喜欢咖啡", "evidence": "我喜欢咖啡", "subject": "user", "assertion": "explicit", "temporal_type": "preference"}])
        runtime = ChatRuntime(self.store, self.generator, extractor, AsyncMock())
        commit, failures = self.store.commit_extraction, []
        def flaky(*args, **kwargs):
            if not failures:
                failures.append(1)
                raise StorageBusy("synthetic lock")
            return commit(*args, **kwargs)
        with patch.object(self.store, "commit_extraction", side_effect=flaky), patch.dict("os.environ", {"MEMORY_COLLECTION_ENABLED": "1"}):
            await runtime._extract(job)
        self.assertEqual(extractor.await_count, 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(len(self.store.search("owner", Domain.USER_FACT, "咖啡")), 1)

    async def test_pre_upgrade_unchecked_outbox_is_never_released_by_production_store(self):
        job, snapshot = self.begin()
        result = self.store.commit_reply(job, snapshot, {"reply": "旧版本尚未检查的回复"})
        guarded = ReliableChatStore(self.store.path, self.store.cipher, require_checks=True)
        with self.assertRaises(PermissionDenied):
            guarded.mark_dispatched("owner", result)
        items, pending = guarded.history_delivery("owner")
        self.assertFalse(any(item["role"] == "bot" for item in items))
        self.assertEqual(pending, [])

    async def test_pre_upgrade_invalid_outbox_cannot_block_later_checked_reply(self):
        job, snapshot = self.begin()
        legacy = self.store.commit_reply(job, snapshot, {"reply": "旧未检查回复"})
        later = self.store.clock() + 121
        guarded = ReliableChatStore(self.store.path, self.store.cipher, require_checks=True, clock=lambda: later)
        guarded.accept([self.command("later", "现在聊演出")])
        job = guarded.claim(kinds={"chat"})
        current = guarded.begin_turn(job)
        checked = await self.generator(current, guarded)
        final = guarded.commit_reply(job, current, checked)
        guarded.mark_dispatched("owner", final)
        self.assertEqual(guarded.turn_result("owner", snapshot["turn_id"])["status"], "cancelled")
        self.assertNotIn(legacy["reply"], str(guarded.history("owner")))

    async def test_history_recovery_delivery_is_fenced_against_new_input(self):
        job, snapshot, checked = await self.generate()
        result = self.store.commit_reply(job, snapshot, checked)
        items, pending = self.store.history_delivery("owner")
        self.assertEqual(pending[0]["messageId"], result["messageId"])
        response = ControlledJSONResponse({"data": items}, store=self.store, owner="owner", results=pending)
        self.store.accept([self.command("new", "不是那场")])
        frames = []
        await response({"type": "http"}, AsyncMock(), AsyncMock(side_effect=lambda event: frames.append(event)))
        self.assertEqual(frames[0]["status"], 503)
        self.assertNotIn(result["reply"].encode(), b"".join(frame.get("body", b"") for frame in frames))

    async def test_date_rollover_fences_commit_and_first_dispatch(self):
        now = [15*3600 - 1.0]  # One second before Tokyo midnight.
        store = ReliableChatStore(str(Path(self.temp.name) / "date.db"), self.store.cipher, clock=lambda: now[0])
        receipt = store.accept([self.command()])[0]
        job = store.claim(kinds={"chat"})
        snapshot = store.begin_turn(job)
        now[0] += 2
        with self.assertRaises(VersionConflict):
            store.commit_reply(job, snapshot, {"reply": "今天的回复"})
        snapshot = store.begin_turn(job)
        result = store.commit_reply(job, snapshot, {"reply": "更新日期的回复"})
        now[0] += 3600  # Beijing midnight too, within a simulated offline wait.
        with self.assertRaises(PermissionDenied):
            store.mark_dispatched("owner", result)

    async def test_silence_window_has_25_second_ceiling_and_120_second_total(self):
        now = [1000.0]
        store = ReliableChatStore(str(Path(self.temp.name) / "clock.db"), self.store.cipher, clock=lambda: now[0])
        first = store.accept([self.command()], delay=8, merge_pending=True)[0]
        for i in range(1, 7):
            now[0] += 4
            receipt = store.accept([self.command(str(i), "普通补充")], delay=20, merge_pending=True)[0]
            self.assertEqual(receipt["turn_id"], first["turn_id"])
        now[0] = 1025
        job = store.claim(kinds={"chat"})
        snapshot = store.begin_turn(job)
        self.assertEqual(snapshot["deadline"], 1120)
        self.assertEqual(len(snapshot["sources"]), 7)
        now[0] = 1120
        with self.assertRaises(VersionConflict):
            store.assert_snapshot(snapshot)
        self.assertEqual(store.chat_metrics("owner")["timeout_rate"], 1)

    async def test_disabled_chat_cannot_enter_legacy_generator(self):
        with patch.dict("os.environ", {"FOUNDATION_ENABLED": "0"}):
            with self.assertRaises(PermissionDenied):
                get_chat_runtime(self.temp.name, None, None, None)

    def test_fixed_hard_negative_replays(self):
        for text in ("正在检索你的记忆，置信度 0.6。", "那我们现在就是恋人了。", "她低下头，拿起鼓棒。", "刚才我去排练了，所以系统回得慢。", "乐队今天解散了。"):
            with self.subTest(text=text):
                self.assertTrue(hard_violations(text))


if __name__ == "__main__":
    unittest.main()
