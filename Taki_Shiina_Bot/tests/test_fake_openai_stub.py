"""Tests for DEEPSEEK_BASE_URL wiring and offline FakeOpenAIServer stubbing."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.request import ProxyHandler, Request, build_opener

from openai import AsyncOpenAI

TESTS_DIR = Path(__file__).resolve().parent
PACKAGE_DIR = TESTS_DIR.parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
if str(PACKAGE_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR))

from support.fake_openai_server import FakeOpenAIServer
from services.contracts import ChatCommand, Domain
from services.chat_store.domain_cipher import DomainCipher
from services.chat.prompt_service import PromptService
from services.reliable_chat_store import ReliableChatStore
from services.chat.text_generation import TextGenerator


_PROXY_KEYS = {"ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"}


def _clean_proxy_env(base_env: dict[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in base_env.items()
        if key.upper() not in _PROXY_KEYS
    }


def _subprocess_env(data_dir: str, deepseek_base_url: str | None) -> dict[str, str]:
    env = _clean_proxy_env(os.environ.copy())
    for key in list(env.keys()):
        if key.upper() == "DEEPSEEK_BASE_URL":
            env.pop(key, None)

    env.update(
        {
            "PYTHONPATH": os.pathsep.join([str(PACKAGE_DIR), str(TESTS_DIR)]),
            "BOT_DATA_DIR": data_dir,
            "DATA_ENC_KEY": base64.urlsafe_b64encode(b"7" * 32).decode("ascii").rstrip("="),
            "AUTH_JWT_SECRET": "test-jwt-secret",
            "AUTH_USERNAME": "test_user",
            "AUTH_PASSWORD": "test_password",
            "DEEPSEEK_API_KEY": "test-key",
            "GEMINI_API_KEY": "",
            "DATA_AUTO_MIGRATE": "0",
            "DATA_BACKUP_ON_MIGRATE": "0",
            "PYTHONUTF8": "1",
        }
    )
    if deepseek_base_url is not None:
        env["DEEPSEEK_BASE_URL"] = deepseek_base_url
    return env


def _probe_module_client_base_url(module_name: str, deepseek_base_url: str | None) -> str:
    code = (
        "import importlib, json\n"
        "from support.runtime_fixture import ensure_ws_api_importable\n"
        "ensure_ws_api_importable()\n"
        f"mod = importlib.import_module({module_name!r})\n"
        "print(json.dumps({'base_url': str(mod.client.base_url).rstrip('/')}))\n"
    )
    with tempfile.TemporaryDirectory() as tmp_dir:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_dir,
            env=_subprocess_env(tmp_dir, deepseek_base_url),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"Subprocess import of {module_name} failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise AssertionError(f"No output from subprocess importing {module_name}; stderr={proc.stderr!r}")
    return json.loads(lines[-1])["base_url"]


class DeepseekBaseUrlSubprocessTests(unittest.TestCase):
    def test_default_base_url_when_unset_or_blank(self):
        for module_name in ("entrypoints.ws_api", "entrypoints.http_api"):
            for value in (None, "   "):
                with self.subTest(module=module_name, deepseek_base_url=value):
                    resolved = _probe_module_client_base_url(module_name, value)
                    self.assertEqual(resolved, "https://api.deepseek.com")

    def test_custom_base_url_points_to_local_fake_server(self):
        with FakeOpenAIServer() as server:
            expected = server.base_url.rstrip("/")
            for module_name in ("entrypoints.ws_api", "entrypoints.http_api"):
                with self.subTest(module=module_name):
                    resolved = _probe_module_client_base_url(module_name, server.base_url)
                    self.assertEqual(resolved, expected)


class FakeOpenAIServerContractTests(unittest.TestCase):
    def _post_chat(self, url: str, payload: dict) -> dict:
        req = Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = build_opener(ProxyHandler({}))
        with opener.open(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_routes_and_task_dispatch_contract(self):
        with FakeOpenAIServer(chat_reply="自定义离线回复") as server:
            # Verify both /v1/chat/completions and /chat/completions
            res_chat = self._post_chat(
                f"{server.base_url}/chat/completions",
                {"model": "deepseek-chat", "messages": [{"role": "system", "content": "task=chat\n"}]},
            )
            self.assertEqual(res_chat["model"], "deepseek-chat")
            self.assertEqual(res_chat["choices"][0]["message"]["content"], "自定义离线回复")

            res_extract = self._post_chat(
                f"http://127.0.0.1:{server.port}/chat/completions",
                {"messages": [{"role": "system", "content": "task=fact_extraction\n"}]},
            )
            self.assertEqual(res_extract["model"], "deepseek-v4-pro")
            self.assertEqual(json.loads(res_extract["choices"][0]["message"]["content"]), {"facts": []})

            res_scan = self._post_chat(
                f"{server.base_url}/chat/completions",
                {"messages": [{"role": "system", "content": "task=memory_relation_scan\n"}]},
            )
            self.assertEqual(json.loads(res_scan["choices"][0]["message"]["content"]), {"matches": []})

            res_adj = self._post_chat(
                f"{server.base_url}/chat/completions",
                {"messages": [{"role": "system", "content": "task=memory_adjudication\n"}]},
            )
            self.assertEqual(
                json.loads(res_adj["choices"][0]["message"]["content"]),
                {"links": [], "new": []},
            )

            check_input = {
                "context": {
                    "formal_memories": [{"fact_id": "m-1", "text": "用户喜欢排练"}],
                    "recent_exchanges": [{"user": "早", "assistant": "早"}],
                },
                "result": {"reply": "排练顺利"},
            }
            res_check = self._post_chat(
                f"{server.base_url}/chat/completions",
                {
                    "messages": [
                        {"role": "system", "content": "task=reply_check\n"},
                        {"role": "user", "content": json.dumps(check_input, ensure_ascii=False)},
                    ]
                },
            )
            verdict = json.loads(res_check["choices"][0]["message"]["content"])
            self.assertTrue(verdict["approved"])
            self.assertEqual(verdict["violations"], [])
            self.assertEqual(verdict["used_memory_ids"], ["m-1"])
            self.assertEqual(verdict["claims"], [{"text": "排练顺利", "source_ids": ["m-1"]}])
            self.assertEqual(
                verdict["answer_grounding"],
                {"status": "not_applicable", "source_ids": []},
            )
            self.assertEqual(
                verdict["checks"],
                dict.fromkeys(
                    ("evidence", "subject", "negation", "time", "relationship", "major_events", "style"),
                    True,
                ),
            )
            self.assertEqual(len(server.requests), 5)


class OfflineTextGeneratorStubTests(unittest.IsolatedAsyncioTestCase):
    async def _run_offline_turn(
        self,
        *,
        reply_check_enabled: str,
        chat_reply: str,
        with_formal_memory: bool = False,
    ) -> tuple[dict, list[dict]]:
        with FakeOpenAIServer(chat_reply=chat_reply) as server:
            clean_env = _clean_proxy_env(os.environ.copy())
            clean_env.update(
                {
                    "DEEPSEEK_BASE_URL": server.base_url,
                    "GEMINI_API_KEY": "",
                    "LLM_REPLY_CHECK_ENABLED": reply_check_enabled,
                }
            )
            with patch.dict(os.environ, clean_env, clear=True):
                client = AsyncOpenAI(api_key="test-key", base_url=server.base_url)
                try:
                    prompt = PromptService(
                        client,
                        SimpleNamespace(permission_guard=SimpleNamespace(owner_context_allowed=lambda _: True)),
                        lambda *_: None,
                        {},
                        "",
                        None,
                    )
                    weather = SimpleNamespace(get_weather_str=AsyncMock(return_value=""))
                    generator = TextGenerator(
                        SimpleNamespace(user_chat_history={}),
                        None,
                        prompt,
                        weather,
                        client,
                        lambda raw: (raw, None, None),
                    )
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        db_path = str(Path(tmp_dir) / "stub_chat.sqlite3")
                        store = ReliableChatStore(db_path, DomainCipher(b"7" * 32))
                        if with_formal_memory:
                            store.put_fact(
                                "owner-stub",
                                "rehearsal-1",
                                Domain.USER_FACT,
                                {
                                    "text": "用户每周二在排练室排练",
                                    "enabled": True,
                                    "subject": "user",
                                    "weight": 6,
                                    "stage": "formal",
                                    "truth_status": "accepted",
                                },
                                expected_revision=0,
                                targets=(),
                            )
                        store.accept(
                            [ChatCommand("owner-stub", "req-1", "msg-1", "dev-1", "今天排练怎么样")]
                        )
                        job = store.claim(kinds={"chat"})
                        self.assertIsNotNone(job)
                        snapshot = store.begin_turn(job)
                        result = await generator(snapshot, store)
                        return result, server.requests
                finally:
                    await client.close()

    async def test_offline_chat_lightweight_mode(self):
        expected = "排练挺顺的，节奏都稳住了。"
        result, requests = await self._run_offline_turn(
            reply_check_enabled="0",
            chat_reply=expected,
        )
        self.assertIn(expected.rstrip("。"), result["reply"])
        self.assertGreaterEqual(len(requests), 1)
        tasks = [req["messages"][0]["content"] for req in requests]
        self.assertTrue(any("task=chat\n" in task for task in tasks))
        self.assertFalse(any("task=reply_check\n" in task for task in tasks))

    async def test_offline_chat_controlled_reply_check_mode(self):
        expected = "排练刚结束，大家配合得不错。"
        for with_memory in (False, True):
            with self.subTest(with_formal_memory=with_memory):
                result, requests = await self._run_offline_turn(
                    reply_check_enabled="1",
                    chat_reply=expected,
                    with_formal_memory=with_memory,
                )
                self.assertIn(expected.rstrip("。"), result["reply"])
                self.assertGreaterEqual(len(requests), 2)
                tasks = [req["messages"][0]["content"] for req in requests]
                self.assertTrue(any("task=chat\n" in task for task in tasks))
                self.assertTrue(any("task=reply_check\n" in task for task in tasks))
