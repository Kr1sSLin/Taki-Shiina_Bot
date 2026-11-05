"""Synthetic checks for scheduled greetings on the durable proactive inbox."""
import asyncio
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from services.contracts import ChatCommand
from services.domain_cipher import DomainCipher
from services.foundation_store import PermissionDenied, VersionConflict
from services.greeting_generation import GreetingGenerator, REVIEW_FIELDS
from services.proactive_policy import greeting_window, greetings_due
from services.public_policy import PUBLIC_POLICY_VERSION, PROMPT_VERSIONS
from services.reliable_chat_store import ReliableChatStore
from services.reply_check import reply_digest


def at(day, hour, minute=0):
    return datetime(2026, 10, day, hour, minute, tzinfo=timezone.utc).timestamp() - 8 * 3600


class GreetingPolicyTests(unittest.TestCase):
    def test_windows_are_random_per_day_and_night_crosses_midnight(self):
        for day in range(1, 29):
            trigger, end = greeting_window("owner", "morning", date(2026, 10, day))
            self.assertTrue(at(day, 9) <= trigger < at(day, 12))
            self.assertEqual(end, at(day, 12))
            trigger, end = greeting_window("owner", "night", date(2026, 10, day))
            self.assertTrue(at(day, 23) <= trigger < at(day + 1, 1))
            self.assertEqual(end, at(day + 1, 1))
        self.assertEqual(greetings_due("owner", at(19, 8, 59)), [])
        self.assertEqual(greetings_due("owner", at(19, 12)), [])
        night, _ = greeting_window("owner", "night", date(2026, 10, 19))
        self.assertEqual(greetings_due("owner", night), [("night", "2026-10-19")])
        self.assertEqual(greetings_due("owner", at(20, 0, 59)), [("night", "2026-10-19")])
        self.assertEqual(greetings_due("owner", at(20, 1)), [])


class GreetingStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tks-greeting-")
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"PROACTIVE_MESSAGES_ENABLED": "1", "GREETING_MESSAGES_ENABLED": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.trigger, _ = greeting_window("owner", "morning", date(2026, 10, 19))
        self.now = self.trigger
        self.path = str(Path(self.temp.name) / "synthetic.sqlite3")
        self.store = ReliableChatStore(self.path, DomainCipher(b"g" * 32), clock=lambda: self.now, require_checks=True)

    def claimed(self):
        self.assertEqual(len(self.store.schedule_greetings("owner")), 1)
        return self.store.claim(kinds=("greeting",))

    @staticmethod
    def reviewed(reply):
        result = {"reply": reply}
        check = {"approved": True, "used_memory_ids": [], "policy_version": PUBLIC_POLICY_VERSION,
                 "prompt_versions": dict(PROMPT_VERSIONS), "digest": reply_digest(result)}
        review = {"approved": True, "checks": {}, "policy_version": PUBLIC_POLICY_VERSION,
                  "prompt_versions": dict(PROMPT_VERSIONS), "digest": reply_digest(result)}
        return {**result, "check": check, "proactive_review": review}

    def commit(self):
        job = self.claimed()
        snapshot = self.store.greeting_snapshot("owner", "morning", "2026-10-19")
        self.assertIsNotNone(snapshot)
        return self.store.commit_greeting(job, snapshot, self.reviewed("……早。\n今天别迟到。"))

    def test_commit_reaches_inbox_without_using_proactive_quota(self):
        result = self.commit()
        self.assertEqual((result["messageKind"], result["greetingScenario"]), ("greeting", "morning"))
        items, pending = self.store.history_delivery("owner")
        self.assertEqual(items[0]["messageKind"], "greeting")
        self.assertEqual([value["messageId"] for value in pending], [result["messageId"]])
        status = self.store.proactive_status("owner")
        self.assertEqual((status["daily_used"], status["weekly_used"], status["unanswered"]), (0, 0, 0))
        self.assertIsNone(self.store.greeting_snapshot("owner", "morning", "2026-10-19"))
        self.store.mark_dispatched("owner", result)

    def test_schedule_is_deduplicated_and_outside_window_is_ignored(self):
        first = self.store.schedule_greetings("owner")
        self.assertEqual(self.store.schedule_greetings("owner"), first)
        self.now = at(19, 12, 30)
        self.assertEqual(self.store.schedule_greetings("owner"), [])
        self.assertIsNone(self.store.greeting_snapshot("owner", "morning", "2026-10-19"))

    def test_recent_user_message_skips_and_fences_candidate(self):
        job = self.claimed()
        snapshot = self.store.greeting_snapshot("owner", "morning", "2026-10-19")
        receipt = self.store.accept([ChatCommand("owner", "request-1", "client-1", "device-1", "早")])[0]
        self.store.cancel("owner", receipt["turn_id"])
        with self.assertRaises(VersionConflict):
            self.store.commit_greeting(job, snapshot, self.reviewed("早。"))
        self.assertIsNone(self.store.greeting_snapshot("owner", "morning", "2026-10-19"))
        self.now = self.trigger + 2 * 3600 - 1
        if self.now < at(19, 12):
            self.assertIsNone(self.store.greeting_snapshot("owner", "morning", "2026-10-19"))

    def test_user_message_before_delivery_silences_greeting(self):
        result = self.commit()
        self.store.accept([ChatCommand("owner", "request-1", "client-1", "device-1", "你好")])
        items, pending = self.store.history_delivery("owner")
        self.assertEqual(items[0]["messageId"], result["messageId"])
        self.assertEqual(pending, [])

    def test_global_and_user_switches_stop_greetings(self):
        result = self.commit()
        with patch.dict(os.environ, {"GREETING_MESSAGES_ENABLED": "0"}):
            self.assertEqual(self.store.schedule_greetings("owner"), [])
            with self.assertRaises(PermissionDenied):
                self.store.mark_dispatched("owner", result)
        with patch.dict(os.environ, {"PROACTIVE_MESSAGES_ENABLED": "0"}):
            self.store.mark_dispatched("owner", result)
        self.store.set_proactive_enabled("owner", False)
        self.now, _ = greeting_window("owner", "night", date(2026, 10, 19))
        self.assertIsNone(self.store.greeting_snapshot("owner", "night", "2026-10-19"))

    def test_generation_skip_draw_and_review(self):
        job = self.claimed()

        class FakeCompletions:
            approve = False

            async def create(self, **kwargs):
                system = kwargs["messages"][0]["content"]
                if "task=greeting_chat" in system:
                    data = {"reply": "……早。\n别赖床。"}
                else:
                    self.assertTrue("task=greeting_check" in system)
                    data = {"approved": self.approve, "checks": dict.fromkeys(REVIEW_FIELDS, self.approve),
                            "violations": [] if self.approve else ["time"]}
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(data, ensure_ascii=False)))])

            def assertTrue(self, value):
                assert value

        async def checker(result, context, validate):
            self.assertEqual(context["formal_memories"], [])
            await validate()
            return {"approved": True, "used_memory_ids": [], "policy_version": PUBLIC_POLICY_VERSION,
                    "prompt_versions": dict(PROMPT_VERSIONS), "digest": reply_digest(result)}

        completions = FakeCompletions()
        client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
        self.assertIsNone(asyncio.run(GreetingGenerator(client, checker, rng=lambda: 0.0)(job, self.store)))
        self.assertIsNone(asyncio.run(GreetingGenerator(client, checker, rng=lambda: 1.0)(job, self.store)))
        self.assertEqual(self.store.history("owner"), [])
        completions.approve = True
        committed = asyncio.run(GreetingGenerator(client, checker, rng=lambda: 1.0)(job, self.store))
        self.assertEqual(committed.result["messageKind"], "greeting")
        self.assertIn("别赖床", committed.result["reply"])


if __name__ == "__main__":
    unittest.main()
