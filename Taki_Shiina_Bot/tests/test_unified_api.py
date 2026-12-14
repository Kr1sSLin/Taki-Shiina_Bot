"""统一入口装配与隔离的生命周期回归。"""

from __future__ import annotations

import ast
import asyncio
import base64
from collections import Counter
import hmac
import importlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support.runtime_fixture import ensure_ws_api_env

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PACKAGE_ROOT = os.path.dirname(CURRENT_DIR)
REPO_ROOT = os.path.dirname(PACKAGE_ROOT)
for path in (PACKAGE_ROOT, REPO_ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

ensure_ws_api_env()
os.environ["AUTH_JWT_SECRET"] = "test-jwt-secret"
os.environ["AUTH_USERNAME"] = "test_user"
os.environ["AUTH_PASSWORD"] = "test_password"
os.environ["BOT_WS_TOKEN"] = "test-access-token"
os.environ["ADMIN_API_TOKEN"] = "test-admin-token"
from entrypoints import unified_api  # noqa: E402
from fastapi.routing import APIWebSocketRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class UnifiedApiTestCase(unittest.TestCase):
    def test_invalid_city_is_400_and_cannot_overwrite_existing_value(self):
        from fastapi.testclient import TestClient
        from services.persona.weather_service import WeatherService
        with tempfile.TemporaryDirectory() as directory:
            weather = WeatherService(directory, "", "", "")
            weather.set_city("北京")
            with patch.object(unified_api.http_api, "weather_service", weather), patch.object(unified_api.http_api, "_require_http_auth"):
                client = TestClient(unified_api.app)
                for city in ("39。9042116，4。074", "39.9042,116.4074", "91,181"):
                    with self.subTest(city=city):
                        response = client.put("/api/v1/settings/city", json={"city": city})
                        self.assertEqual(response.status_code, 400)
                        self.assertEqual(response.json()["code"], 40002)
                        self.assertEqual(weather.get_current_city(), "北京")
                response = client.put("/api/v1/settings/city", json={"city": "上海"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(weather.get_current_city(), "上海")

    def test_gamification_lock_timeout_returns_controlled_error(self):
        from support.gamification_fixture import make_rig, TEST_USER
        from services.chat_store.file_lock import FileLockTimeoutError
        from types import SimpleNamespace
        temp, rig = make_rig()
        with temp, patch("api.v1.points.get_gamification", return_value=rig.gamification), patch("api.v1.points.require_auth", return_value=SimpleNamespace(user_id=TEST_USER)), patch.object(rig.gamification.points_store, "snapshot", side_effect=FileLockTimeoutError("private path")):
            response = TestClient(unified_api.app).get("/api/v1/points/balance")
            self.assertEqual(response.status_code, 503)
            body = response.json()
            self.assertEqual(body["code"], 50301)
            self.assertEqual(body["data"]["recoveryAction"], "retry_same_request")
            self.assertNotIn("private path", response.text)

    def test_budget_middleware_and_validation_preserve_safe_legacy_shape(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        runtime = SimpleNamespace(request=AsyncMock(return_value=None), submit=AsyncMock())
        client = TestClient(unified_api.app)
        with patch.object(unified_api.http_api, "_require_http_auth", return_value=SimpleNamespace(user_id="synthetic", device_id="synthetic")), \
             patch.object(unified_api.http_api, "get_reliable_runtime", return_value=runtime):
            body = b'{"requestId":"oversize-body","message":"ok","meta":{"padding":"' + b'x' * 65536 + b'"}}'
            response = client.post("/api/v1/chat", content=iter((body[:100], body[100:])), headers={"Content-Type": "application/json"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["data"]["recoveryAction"], "edit_input")
            runtime.submit.assert_not_called()
            rejected = client.post("/api/v1/chat", json={"message": {"private": "must-not-echo"}})
            self.assertEqual(rejected.status_code, 422)
            self.assertIsInstance(rejected.json()["detail"], list)
            self.assertNotIn("must-not-echo", rejected.text)
            self.assertEqual(rejected.json()["data"]["recoveryAction"], "edit_input")
        auth = client.post("/api/v1/chat", json={"message": "hello"})
        self.assertEqual(auth.status_code, 401)
        self.assertEqual(auth.json()["detail"]["code"], 40101)
        self.assertEqual(auth.json()["detail"]["data"]["recoveryAction"], "refresh_then_retry")

    def test_key_routes_appear_exactly_once(self):
        paths = Counter()
        route_keys = Counter()
        for route in unified_api.app.routes:
            if hasattr(route, "path"):
                paths[route.path] += 1
                route_keys[(route.path, tuple(sorted(getattr(route, "methods", ()) or ())))] += 1
                continue
            context = getattr(route, "include_context", None)
            original = getattr(route, "original_router", None)
            if context is not None and original is not None:
                for nested in original.routes:
                    if hasattr(nested, "path"):
                        full_path = f"{context.prefix}{nested.path}"
                        paths[full_path] += 1
                        methods = tuple(sorted(getattr(nested, "methods", ()) or ()))
                        route_keys[(full_path, methods)] += 1
        expected = (
            "/api/v1/auth/login",
            "/api/v1/chat/history",
            "/api/v1/chat/requests/{request_id}",
            "/api/v1/memory/facts",
            "/api/v1/memory/facts/{fact_id}",
            "/api/v1/memory/facts/{fact_id}/permission",
            "/api/v1/memory/facts/{fact_id}/correction",
            "/api/v1/settings/city",
            "/api/v1/settings/proactive",
            "/api/v1/chat",
            "/ws/chat",
            "/api/v1/interaction/items",
            "/api/v1/points/balance",
            "/api/v1/level/status",
            "/api/v1/admin/gamification-config",
            "/internal/scene/refresh",
            "/healthz",
        )
        for path in expected:
            self.assertGreaterEqual(paths[path], 1, path)
        for key, count in route_keys.items():
            self.assertEqual(count, 1, key)
        ws_routes = [route for route in unified_api.app.routes if isinstance(route, APIWebSocketRoute)]
        self.assertEqual([route.path for route in ws_routes], ["/ws/chat"])

    def test_http_routes_share_ws_runtime_objects(self):
        shared = (
            "state",
            "db",
            "weather_service",
            "history_store",
            "client",
            "prompt_service",
            "timeline_store",
            "memory_timeline_store",
        )
        for name in shared:
            with self.subTest(name=name):
                self.assertIs(getattr(unified_api.http_api, name), getattr(unified_api.ws_api, name))
        for name in ("http_api", "ws_api", "unified_api"):
            self.assertIs(importlib.import_module(name), importlib.import_module(f"Taki_Shiina_Bot.{name}"))
        sessions = unified_api.ws_api.ws_sessions
        for name, attribute in (("ACTIVE_CONNECTIONS", "connections"), ("message_buffer", "buffer"),
                                ("debounce_jobs", "jobs"), ("message_events", "events"),
                                ("last_message_at", "last_message_at"), ("is_processing", "processing"),
                                ("pending_flush", "pending_flush")):
            self.assertIs(getattr(unified_api.ws_api, name), getattr(sessions, attribute))

    def test_unified_assembly_shares_single_container(self):
        from core.container import active_container_ids, get_role_container

        ids = active_container_ids()
        self.assertEqual(len(ids), 1)
        http_container = get_role_container("http")
        ws_container = get_role_container("ws")
        unified_container = get_role_container("unified")
        self.assertIs(http_container, ws_container)
        self.assertIs(http_container, unified_container)
        self.assertEqual(ids, {id(unified_container)})
        self.assertIs(unified_api.http_api.state, unified_api.ws_api.state)
        self.assertIs(unified_api.http_api.timeline_store, unified_api.ws_api.timeline_store)

    def test_supported_entrypoints_in_fresh_processes(self):
        for directory, first in ((REPO_ROOT, "Taki_Shiina_Bot.entrypoints.unified_api"),
                                 (REPO_ROOT, "Taki_Shiina_Bot.entrypoints.ws_api"),
                                 (REPO_ROOT, "Taki_Shiina_Bot.entrypoints.http_api"),
                                 (PACKAGE_ROOT, "entrypoints.unified_api"),
                                 (PACKAGE_ROOT, "entrypoints.ws_api"),
                                 (PACKAGE_ROOT, "entrypoints.http_api")):
            with self.subTest(directory=directory, first=first):
                source = f'''
import importlib, os, runpy, sys
runpy.run_path({str(Path(CURRENT_DIR) / 'conftest.py')!r})
sys.path[:] = [p for p in sys.path if p not in ({REPO_ROOT!r}, {PACKAGE_ROOT!r})]
sys.path.insert(0, os.getcwd())
importlib.import_module({first!r})
u = importlib.import_module("entrypoints.unified_api")
for name in ("http_api", "ws_api", "unified_api"):
    assert importlib.import_module("entrypoints." + name) is importlib.import_module("Taki_Shiina_Bot.entrypoints." + name)
    assert importlib.import_module(name) is importlib.import_module("entrypoints." + name)
assert u.http_api.state is u.ws_api.state
assert importlib.import_module("Taki_Shiina_Bot.entrypoints.main").app
'''
                result = subprocess.run([sys.executable, "-c", source], cwd=directory, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_lifecycle_starts_once_stops_and_restarts(self):
        from unittest.mock import AsyncMock, Mock
        from services.chat.debounce_merge import WebSocketSessions

        async def exercise():
            module = unified_api.ws_api
            runtime = SimpleNamespace(start=Mock(), stop=AsyncMock())
            started, finished = asyncio.Event(), asyncio.Event()
            async def scheduler():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    finished.set()
            sessions = WebSocketSessions(module.logger)
            run = AsyncMock(side_effect=scheduler)
            with patch.object(module, "get_reliable_runtime", return_value=runtime), \
                 patch.object(module.points_jobs, "run_forever", run), \
                 patch.object(module, "ws_sessions", sessions), patch.object(module, "_points_task", None):
                await module.on_startup()
                await started.wait()
                task = module._points_task
                await module.on_startup()
                self.assertIs(task, module._points_task)
                self.assertEqual(run.call_count, 1)
                await module.stop_reliable_runtime()
                self.assertTrue(finished.is_set())
                self.assertTrue(task.done())
                runtime.stop.assert_awaited_once()
                started.clear()
                await module.on_startup()
                await started.wait()
                self.assertIsNot(task, module._points_task)
                await module.stop_reliable_runtime()
                self.assertEqual(run.call_count, 2)
        asyncio.run(exercise())

    def test_interleaved_http_ws_history_saves_do_not_overwrite(self):
        from services.chat_store.history_store import HistoryStore

        history = unified_api.ws_api.state.user_chat_history
        original = dict(history)
        try:
            with tempfile.TemporaryDirectory() as directory:
                store = HistoryStore(os.path.join(directory, "history.json"))
                with patch.object(unified_api.ws_api, "history_store", store), patch.object(unified_api.http_api, "history_store", store):
                    history.clear()
                    history["ws-user"] = [{"role": "user", "content": "ws"}]
                    unified_api.ws_api.history_store.save(history)
                    history["http-user"] = [{"role": "user", "content": "http"}]
                    unified_api.http_api.history_store.save(unified_api.http_api.state.user_chat_history)
                    loaded = unified_api.ws_api.history_store.load()
                    self.assertEqual(set(loaded), {"ws-user", "http-user"})
        finally:
            history.clear()
            history.update(original)

    def test_startup_handlers_registered_once(self):
        handlers = unified_api.app.router.on_startup
        self.assertEqual(handlers.count(unified_api.ws_api.validate_security_config), 1)
        self.assertEqual(handlers.count(unified_api.ws_api.on_startup), 1)
        self.assertEqual(len(handlers), 2)

    def test_health_and_http_trace_contract(self):
        # Instantiating without a context manager does not run lifespan/start schedulers.
        client = TestClient(unified_api.app)
        health = client.get("/healthz", headers={"x-trace-id": "trace-test"})
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.headers["x-trace-id"], "trace-test")
        self.assertEqual(health.json()["mode"], "unified")
        self.assertEqual(health.json()["subservices"]["ws_api"], "up")

        unauthorized = client.get("/api/v1/chat/history")
        self.assertEqual(unauthorized.status_code, 401)
        self.assertIn("x-trace-id", unauthorized.headers)

        # Exercise actual unified routes: missing auth is 401, never an
        # unmounted 404 or a method mismatch hidden by direct-handler tests.
        detail = client.get("/api/v1/memory/facts/synthetic-fact")
        self.assertEqual(detail.status_code, 401)
        permission = client.patch("/api/v1/memory/facts/synthetic-fact/permission",
                                  json={"enabled": False, "expectedRevision": 1})
        self.assertEqual(permission.status_code, 401)
        self.assertEqual(client.get("/api/v1/settings/proactive").status_code, 401)
        self.assertEqual(client.put("/api/v1/settings/proactive", json={"enabled": False}).status_code, 401)

    def test_internal_scene_refresh_rejects_proxy_headers_and_non_loopback(self):
        from unittest.mock import AsyncMock
        from api.ws import chat_ws_router

        valid_headers = {"X-Internal-Token": unified_api.ws_api.BOT_WS_TOKEN}
        client = TestClient(unified_api.app)
        for header, value in (
            ("X-Forwarded-For", "198.51.100.7"),
            ("X-Real-IP", "198.51.100.7"),
            ("Forwarded", "for=198.51.100.7"),
        ):
            with self.subTest(header=header):
                resp = client.post(
                    "/internal/scene/refresh",
                    headers={**valid_headers, header: value},
                )
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.json()["detail"], "内部接口禁止经反向代理转发访问")

        remote_client = TestClient(unified_api.app, client=("198.51.100.8", 43210))
        denied = remote_client.post("/internal/scene/refresh", headers=valid_headers)
        self.assertEqual(denied.status_code, 403)

        loopback_client = TestClient(unified_api.app, client=("127.0.0.2", 43210))
        with patch.object(unified_api.ws_api.prompt_service, "refresh_scene", AsyncMock(return_value="晴朗")), \
             patch.object(chat_ws_router.hmac, "compare_digest", wraps=hmac.compare_digest) as cmp_spy:
            ok_resp = loopback_client.post(
                "/internal/scene/refresh",
                params={"userId": "u1"},
                headers=valid_headers,
            )
            bad_resp = loopback_client.post(
                "/internal/scene/refresh",
                params={"userId": "u1"},
                headers={"X-Internal-Token": "wrong-token"},
            )
        self.assertEqual(ok_resp.status_code, 200, ok_resp.text)
        self.assertEqual(ok_resp.json()["data"]["scene"], "晴朗")
        self.assertEqual(bad_resp.status_code, 401)
        self.assertGreaterEqual(cmp_spy.call_count, 2)


class AlertSenderAsyncTestCase(unittest.TestCase):
    def test_alert_sender_has_no_requests_dependency(self):
        source = (Path(PACKAGE_ROOT) / "core" / "alert_sender.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("requests", imported)
        self.assertIn("httpx", imported)

    def test_send_alert_non_blocking_in_running_loop_and_sync_without_loop(self):
        import httpx
        from core import alert_sender

        class _FakeResponse:
            def __init__(self, status_code: int = 200, payload: dict | None = None):
                self.status_code = status_code
                self._payload = payload if payload is not None else {"code": 0}

            def json(self) -> dict:
                return self._payload

        recorded_calls: list[tuple[float | None, str, dict]] = []
        release_event: asyncio.Event | None = None
        fail_next = False
        next_response = _FakeResponse()

        class _FakeAsyncClient:
            def __init__(self, *args, timeout=None, **kwargs):
                self._timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def post(self, url: str, json: dict | None = None, headers: dict | None = None):
                recorded_calls.append((self._timeout, url, json or {}))
                if release_event is not None:
                    await release_event.wait()
                if fail_next:
                    raise httpx.ConnectError("synthetic network down")
                return next_response

        async def exercise_running_loop() -> None:
            nonlocal release_event, fail_next
            release_event = asyncio.Event()
            ok = alert_sender.send_alert("loop-event", bypass_rate_limit=False)
            self.assertTrue(ok)
            self.assertEqual(len(alert_sender._pending_tasks), 1)
            # Rate limit blocks immediate repeat
            self.assertFalse(alert_sender.send_alert("rate-limited", bypass_rate_limit=False))
            # Release blocked HTTP call and await background task completion
            release_event.set()
            await asyncio.gather(*list(alert_sender._pending_tasks))
            await asyncio.sleep(0)
            self.assertEqual(len(alert_sender._pending_tasks), 0)

            # Background network errors are caught cleanly
            fail_next = True
            self.assertTrue(alert_sender.send_alert("net-fail", bypass_rate_limit=True))
            results = await asyncio.gather(*list(alert_sender._pending_tasks))
            self.assertEqual(results, [False])
            await asyncio.sleep(0)
            self.assertEqual(len(alert_sender._pending_tasks), 0)

            # Direct async API
            fail_next = False
            self.assertTrue(await alert_sender.send_alert_async("direct-async", bypass_rate_limit=True))

        with patch.object(alert_sender, "FEISHU_WEBHOOK_URL", "https://open.feishu.cn/open-apis/bot/v2/hook/test"), \
             patch.object(alert_sender, "_dotenv_loaded", True), \
             patch.object(alert_sender, "_last_send_time", None), \
             patch.object(alert_sender.httpx, "AsyncClient", _FakeAsyncClient):
            asyncio.run(exercise_running_loop())

            # Synchronous call with no running event loop returns actual HTTP result
            release_event = None
            fail_next = False
            next_response = _FakeResponse(status_code=200, payload={"code": 0})
            self.assertTrue(alert_sender.send_alert("sync-ok", bypass_rate_limit=True))

            next_response = _FakeResponse(status_code=500, payload={"code": 1})
            self.assertFalse(alert_sender.send_alert("sync-500", bypass_rate_limit=True))

            fail_next = True
            self.assertFalse(alert_sender.send_alert("sync-err", bypass_rate_limit=True))

        self.assertGreaterEqual(len(recorded_calls), 5)
        self.assertTrue(all(timeout == 10.0 for timeout, _url, _body in recorded_calls))


def _allocate_free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            ports.append(int(sock.getsockname()[1]))
            sockets.append(sock)
    finally:
        for sock in sockets:
            sock.close()
    return ports


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


class ThreeProcessTopologyConcurrencyTestCase(unittest.IsolatedAsyncioTestCase):
    """AC-P1-02: 现网三进程拓扑（ws_api + http_api + main）共享 SQLite 并发验收。"""

    async def _wait_ready(
        self,
        client,
        endpoints: list[tuple[str, str, subprocess.Popen[bytes], Path]],
        *,
        timeout: float = 30.0,
    ) -> None:
        deadline = time.monotonic() + timeout
        ready: set[str] = set()
        while len(ready) < len(endpoints):
            if time.monotonic() >= deadline:
                diagnostics = []
                for name, url, proc, err_path in endpoints:
                    if name not in ready:
                        text = err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
                        diagnostics.append(f"{name}({url}, rc={proc.poll()}): {text[-1000:]}")
                self.fail("Three-process topology failed to become ready:\n" + "\n".join(diagnostics))
            for name, url, proc, err_path in endpoints:
                if name in ready:
                    continue
                if proc.poll() is not None:
                    text = err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
                    self.fail(f"Subprocess {name} exited early (rc={proc.returncode}):\n{text}")
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        ready.add(name)
                except Exception:
                    pass
            if len(ready) < len(endpoints):
                await asyncio.sleep(0.15)

    async def test_three_process_topology_shared_sqlite_concurrency(self):
        import httpx
        import websockets
        from support.fake_openai_server import FakeOpenAIServer

        ws_port, http_port, auth_port = _allocate_free_ports(3)
        refresh_file = Path(PACKAGE_ROOT) / "refresh_tokens.json"
        had_refresh = refresh_file.exists()
        refresh_backup = refresh_file.read_bytes() if had_refresh else None

        with FakeOpenAIServer(chat_reply="收到啦。") as fake_ai, \
             tempfile.TemporaryDirectory(prefix="tks-three-proc-", ignore_cleanup_errors=True) as data_dir:
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in (
                    "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy",
                    "HTTPS_PROXY", "https_proxy", "PYTHONPATH",
                )
            }
            env.update(
                {
                    "NO_PROXY": "127.0.0.1,localhost",
                    "PYTHONUNBUFFERED": "1",
                    "BOT_DATA_DIR": data_dir,
                    "DEEPSEEK_API_KEY": "synthetic-three-proc-key",
                    "DEEPSEEK_BASE_URL": fake_ai.base_url,
                    "GEMINI_API_KEY": "",
                    "QWEATHER_API_KEY": "",
                    "DATA_ENC_KEY": base64.urlsafe_b64encode(b"9" * 32).decode("ascii").rstrip("="),
                    "DATA_AUTO_MIGRATE": "0",
                    "DATA_BACKUP_ON_MIGRATE": "0",
                    "FOUNDATION_ENABLED": "1",
                    "PROACTIVE_MESSAGES_ENABLED": "0",
                    "CHARACTER_DAILY_ENABLED": "0",
                    "MEMORY_COLLECTION_ENABLED": "0",
                    "AUTH_JWT_SECRET": "three-proc-jwt-secret",
                    "AUTH_USERNAME": "topo_user",
                    "AUTH_USER_ID": "topo_user",
                    "AUTH_PASSWORD": "topo_password",
                    "AUTH_PASSWORD_HASH": "",
                    "AUTH_PASSWORD_SALT": "",
                    "AUTH_ACCESS_TTL_MINUTES": "15",
                    "AUTH_MAX_DEVICES": "0",
                    "BOT_DEVICE_TOKENS": "",
                    "BOT_HTTP_TOKEN": "",
                    "BOT_WS_TOKEN": "",
                    "ADMIN_API_TOKEN": "three-proc-admin-token",
                }
            )

            specs = (
                ("ws_api", "entrypoints.ws_api:app", PACKAGE_ROOT, ws_port, f"http://127.0.0.1:{ws_port}/healthz"),
                ("http_api", "entrypoints.http_api:app", PACKAGE_ROOT, http_port, f"http://127.0.0.1:{http_port}/healthz"),
                ("main", "Taki_Shiina_Bot.entrypoints.main:app", REPO_ROOT, auth_port, f"http://127.0.0.1:{auth_port}/api/v1/health"),
            )
            procs: list[tuple[str, subprocess.Popen[bytes], Path]] = []
            stderr_handles = []
            ready_entries: list[tuple[str, str, subprocess.Popen[bytes], Path]] = []

            def _spawn_service(spec: tuple[str, str, str, int, str]) -> tuple[str, str, subprocess.Popen[bytes], Path]:
                name, target, cwd, port, health_url = spec
                err_path = Path(data_dir) / f"{name}.stderr.log"
                handle = open(err_path, "wb")
                stderr_handles.append(handle)
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        target,
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(port),
                        "--log-level",
                        "warning",
                    ],
                    cwd=cwd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=handle,
                )
                procs.append((name, proc, err_path))
                entry = (name, health_url, proc, err_path)
                ready_entries.append(entry)
                return entry

            try:
                timeout = httpx.Timeout(30.0, connect=5.0)
                async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
                    # Cold-start ws_api first so it initializes foundation.sqlite3 cleanly
                    # before http_api opens the shared SQLite file under INV-02 0-byte guard.
                    _spawn_service(specs[0])
                    await self._wait_ready(client, [ready_entries[0]])

                    for spec in specs[1:]:
                        _spawn_service(spec)

                    self.assertEqual(len({proc.pid for _, proc, _ in procs}), 3)
                    await self._wait_ready(client, ready_entries[1:])

                    # 1. Authenticate via taki-auth (main:app) to obtain a real JWT accessToken.
                    login_resp = await client.post(
                        f"http://127.0.0.1:{auth_port}/api/v1/auth/login",
                        json={"username": "topo_user", "password": "topo_password", "deviceId": "topo-device-1"},
                    )
                    self.assertEqual(login_resp.status_code, 200, login_resp.text)
                    login_body = login_resp.json()
                    access_token = login_body["accessToken"]
                    self.assertEqual(access_token.count("."), 2)
                    self.assertEqual(login_body["userId"], "topo_user")
                    auth_headers = {"Authorization": f"Bearer {access_token}"}

                    # 2. Establish a real WebSocket session to ws_api and verify ping -> pong.
                    ws_url = f"ws://127.0.0.1:{ws_port}/ws/chat"
                    http_base = f"http://127.0.0.1:{http_port}"
                    ws_base = f"http://127.0.0.1:{ws_port}"

                    async with websockets.connect(
                        ws_url,
                        additional_headers=auth_headers,
                        proxy=None,
                        open_timeout=10,
                    ) as ws:
                        ping_ts = 1_700_000_123_456
                        await ws.send(json.dumps({"type": "ping", "timestamp": ping_ts}))
                        pong = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
                        self.assertEqual(pong.get("type"), "pong")
                        self.assertEqual(pong.get("pingTimestamp"), ping_ts)

                        # Seed one committed turn so initial datasetGeneration & cursor are established.
                        seed_resp = await client.post(
                            f"{http_base}/api/v1/chat",
                            json={"requestId": "req-seed-0", "message": "初始化三进程会话"},
                            headers=auth_headers,
                        )
                        self.assertEqual(seed_resp.status_code, 200, seed_resp.text)
                        self.assertEqual(seed_resp.json()["code"], 0, seed_resp.text)

                        seed_hist = await client.get(
                            f"{http_base}/api/v1/chat/history",
                            params={"cursor": "start", "limit": 2},
                            headers=auth_headers,
                        )
                        self.assertEqual(seed_hist.status_code, 200, seed_hist.text)
                        seed_hist_body = seed_hist.json()
                        self.assertEqual(seed_hist_body["code"], 0)
                        initial_generation = seed_hist_body["data"]["datasetGeneration"]

                        # 3. Run concurrent WS writes/deliveries + >=50 HTTP requests on shared SQLite.
                        ws_frames: list[dict] = []
                        ws_reader_done = asyncio.Event()

                        async def ws_reader() -> None:
                            try:
                                while not ws_reader_done.is_set():
                                    raw = await asyncio.wait_for(ws.recv(), timeout=0.25)
                                    ws_frames.append(json.loads(raw))
                            except asyncio.TimeoutError:
                                if not ws_reader_done.is_set():
                                    await ws_reader()
                            except (asyncio.CancelledError, websockets.exceptions.ConnectionClosed):
                                return

                        async def ws_background_activity() -> None:
                            for idx in range(4):
                                await ws.send(
                                    json.dumps(
                                        {
                                            "type": "chat.message",
                                            "requestId": f"ws-bg-{idx}",
                                            "payload": {"content": f"WS 并发消息 {idx}"},
                                        }
                                    )
                                )
                                items_resp = await client.get(
                                    f"{ws_base}/api/v1/interaction/items",
                                    headers=auth_headers,
                                )
                                self.assertNotEqual(items_resp.status_code, 500, items_resp.text)
                                self.assertIn(items_resp.status_code, (200, 503), items_resp.text)
                                await asyncio.sleep(0.12)

                        total_http_requests = 0
                        status_500_count = 0
                        unexpected_40910_count = 0
                        observed_generations: set[str] = {initial_generation}
                        cursor_advancements = 0
                        chat_sem = asyncio.Semaphore(2)
                        chat_ids = [f"http-concurrent-{i}" for i in range(12)]

                        async def post_chat_with_convergence(req_id: str, index: int) -> None:
                            nonlocal total_http_requests, status_500_count
                            last_body = None
                            async with chat_sem:
                                for attempt in range(5):
                                    resp = await client.post(
                                        f"{http_base}/api/v1/chat",
                                        json={"requestId": req_id, "message": f"HTTP 并发写入 {index}"},
                                        headers=auth_headers,
                                    )
                                    total_http_requests += 1
                                    if resp.status_code == 500:
                                        status_500_count += 1
                                        self.fail(f"POST /api/v1/chat returned 500 for {req_id}: {resp.text}")
                                    body = resp.json()
                                    last_body = body
                                    if resp.status_code == 200 and body.get("code") == 0:
                                        return
                                    self.assertEqual(resp.status_code, 503, f"Unexpected status for {req_id}: {resp.text}")
                                    self.assertIn(body.get("code"), (50301, 50302), f"Unexpected code for {req_id}: {body}")
                                    await asyncio.sleep(0.1 * (attempt + 1))
                                self.fail(f"POST /api/v1/chat did not converge after retries for {req_id}: last_body={last_body}")

                        async def history_pager_worker(steps: int) -> None:
                            nonlocal total_http_requests, status_500_count, unexpected_40910_count, cursor_advancements
                            cursor = "start"
                            for _ in range(steps):
                                resp = await client.get(
                                    f"{http_base}/api/v1/chat/history",
                                    params={"cursor": cursor, "limit": 1},
                                    headers=auth_headers,
                                )
                                total_http_requests += 1
                                if resp.status_code == 500:
                                    status_500_count += 1
                                    self.fail(f"GET /api/v1/chat/history returned 500: {resp.text}")
                                body = resp.json()
                                if resp.status_code == 409 or body.get("code") == 40910:
                                    unexpected_40910_count += 1
                                    self.fail(f"Unexpected 40910 cursor reset: {body}")
                                if resp.status_code == 200:
                                    self.assertEqual(body.get("code"), 0, body)
                                    page = body["data"]
                                    observed_generations.add(page["datasetGeneration"])
                                    next_cursor = page["nextCursor"]
                                    if page["hasMore"]:
                                        self.assertNotEqual(next_cursor, cursor)
                                        cursor_advancements += 1
                                    cursor = next_cursor
                                else:
                                    self.assertEqual(resp.status_code, 503, resp.text)
                                    self.assertEqual(body.get("code"), 50301, body)
                                await asyncio.sleep(0.03)

                        async def memory_facts_worker(index: int) -> None:
                            nonlocal total_http_requests, status_500_count
                            params = {"cursor": 0, "limit": 50} if index % 2 == 0 else {"limit": 50}
                            resp = await client.get(
                                f"{http_base}/api/v1/memory/facts",
                                params=params,
                                headers=auth_headers,
                            )
                            total_http_requests += 1
                            if resp.status_code == 500:
                                status_500_count += 1
                                self.fail(f"GET /api/v1/memory/facts returned 500: {resp.text}")
                            body = resp.json()
                            if resp.status_code == 200:
                                self.assertEqual(body.get("code"), 0, body)
                            else:
                                self.assertEqual(resp.status_code, 503, resp.text)
                                self.assertEqual(body.get("code"), 50301, body)

                        reader_task = asyncio.create_task(ws_reader())
                        try:
                            http_tasks = [
                                *(post_chat_with_convergence(req_id, i) for i, req_id in enumerate(chat_ids)),
                                *(history_pager_worker(6) for _ in range(4)),
                                *(memory_facts_worker(i) for i in range(20)),
                            ]
                            await asyncio.gather(ws_background_activity(), *http_tasks)
                            # Allow brief window for ws_api DurableWorker to push remaining chat.reply.stream frames.
                            await asyncio.sleep(0.25)
                        finally:
                            ws_reader_done.set()
                            reader_task.cancel()
                            await asyncio.gather(reader_task, return_exceptions=True)

                    # 4. Final full incremental pagination check from cursor=start.
                    collected_ids: list[str] = []
                    cursor = "start"
                    for _ in range(50):
                        page_resp = await client.get(
                            f"{http_base}/api/v1/chat/history",
                            params={"cursor": cursor, "limit": 4},
                            headers=auth_headers,
                        )
                        self.assertEqual(page_resp.status_code, 200, page_resp.text)
                        page_body = page_resp.json()
                        self.assertEqual(page_body["code"], 0, page_body)
                        page = page_body["data"]
                        self.assertEqual(page["datasetGeneration"], initial_generation)
                        collected_ids.extend(item["messageId"] for item in page["items"])
                        if not page["hasMore"]:
                            break
                        self.assertNotEqual(page["nextCursor"], cursor)
                        cursor = page["nextCursor"]
                    else:
                        self.fail("Final incremental history pagination did not terminate")

                    self.assertGreaterEqual(total_http_requests, 50)
                    self.assertEqual(status_500_count, 0)
                    self.assertEqual(unexpected_40910_count, 0)
                    self.assertEqual(observed_generations, {initial_generation})
                    self.assertGreaterEqual(cursor_advancements, 1)
                    for req_id in ("req-seed-0", *chat_ids):
                        self.assertIn(req_id, collected_ids)
                    self.assertGreaterEqual(len(fake_ai.requests), 2)
                    self.assertTrue(
                        any(frame.get("type") == "chat.message.echo" for frame in ws_frames),
                        f"Expected chat.message.echo frames, got {[f.get('type') for f in ws_frames]}",
                    )
                    self.assertTrue(
                        any(frame.get("type") == "chat.reply.stream" for frame in ws_frames),
                        f"Expected chat.reply.stream frames from ws_api DurableWorker, got {[f.get('type') for f in ws_frames]}",
                    )
                    fatal_ws_errors = [
                        frame
                        for frame in ws_frames
                        if frame.get("type") == "bot.error"
                        and frame.get("payload", {}).get("errorCode") != "SERVICE_UNAVAILABLE"
                    ]
                    self.assertEqual(fatal_ws_errors, [])
                    self.assertTrue((Path(data_dir) / "foundation.sqlite3").exists())
                    self.assertTrue((Path(data_dir) / "refresh_tokens.json").exists())
                    self.assertEqual(refresh_file.exists(), had_refresh)
                    if had_refresh and refresh_backup is not None:
                        self.assertEqual(refresh_file.read_bytes(), refresh_backup)
            finally:
                for _name, proc, _err_path in procs:
                    _terminate_process(proc)
                for handle in stderr_handles:
                    handle.close()
                for suffix in ("foundation.sqlite3-shm", "foundation.sqlite3-wal"):
                    sidecar = Path(data_dir) / suffix
                    for _ in range(10):
                        if not sidecar.exists():
                            break
                        try:
                            sidecar.unlink(missing_ok=True)
                            break
                        except PermissionError:
                            time.sleep(0.05)
                if had_refresh and refresh_backup is not None:
                    refresh_file.write_bytes(refresh_backup)
                else:
                    refresh_file.unlink(missing_ok=True)

            # 5. Inspect stderr of all 3 processes for uncaught SQLite lock errors or Tracebacks.
            for name, _proc, err_path in procs:
                stderr_text = err_path.read_text(encoding="utf-8", errors="replace") if err_path.exists() else ""
                self.assertNotIn(
                    "OperationalError: database is locked",
                    stderr_text,
                    f"{name} stderr contained uncaught SQLite lock error:\n{stderr_text}",
                )
                self.assertNotIn(
                    "Traceback",
                    stderr_text,
                    f"{name} stderr contained Traceback:\n{stderr_text}",
                )


if __name__ == "__main__":
    unittest.main()
