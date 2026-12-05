"""Record and verify deterministic synthetic golden baselines for Phase 0 refactor.

Produces and validates three baseline artifacts under
``tests/fixtures/refactor_baseline/``:
1. ``process_topology_baseline.json``: routes, exception handlers, lifecycle
   handlers, background tasks, and reliable-runtime topology across ``ws_api``,
   ``http_api``, ``Taki_Shiina_Bot.main``, and ``unified_api`` (probed in
   isolated subprocesses).
2. ``prompt_byte_snapshots.json``: exact UTF-8 prompt strings, byte lengths,
   ``input_allowance`` values, and SHA-256 digests sent to
   ``checked_completion`` across 6 canonical chat & reply-check scenarios under
   fixed clock ``1700000000.0``.
3. ``baseline_encrypted_store.b64`` + ``.sha256`` + ``_meta.json``: a one-time
   frozen encrypted ``ReliableChatStore`` fixture generated with synthetic key
   ``b"7" * 32`` and clock ``1700000000.0``.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


SCRIPT_PATH = Path(__file__).resolve()
TESTS_DIR = SCRIPT_PATH.parent.parent
PACKAGE_ROOT = TESTS_DIR.parent
REPO_ROOT = PACKAGE_ROOT.parent
FIXTURE_DIR = TESTS_DIR / "fixtures" / "refactor_baseline"

TOPOLOGY_BASELINE_PATH = FIXTURE_DIR / "process_topology_baseline.json"
PROMPT_SNAPSHOTS_PATH = FIXTURE_DIR / "prompt_byte_snapshots.json"
ENCRYPTED_STORE_B64_PATH = FIXTURE_DIR / "baseline_encrypted_store.b64"
ENCRYPTED_STORE_SHA256_PATH = FIXTURE_DIR / "baseline_encrypted_store.sha256"
ENCRYPTED_STORE_META_PATH = FIXTURE_DIR / "baseline_encrypted_store_meta.json"

FIXED_CLOCK = 1700000000.0
TEST_ENC_KEY = b"7" * 32
TEST_ENC_KEY_B64 = base64.urlsafe_b64encode(TEST_ENC_KEY).decode("ascii").rstrip("=")
BASELINE_OWNER = "baseline-owner"

ASSEMBLIES: tuple[tuple[str, str], ...] = (
    ("ws_api", "entrypoints.ws_api"),
    ("http_api", "entrypoints.http_api"),
    ("main", "Taki_Shiina_Bot.entrypoints.main"),
    ("unified_api", "entrypoints.unified_api"),
)

_PRIVACY_PATTERNS: dict[str, re.Pattern[bytes]] = {
    "private-key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY-----"),
    "provider-key": re.compile(
        rb"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{25,}|"
        rb"github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30,})\b"
    ),
    "jwt": re.compile(rb"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    "telegram-token": re.compile(rb"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
    "webhook-secret": re.compile(rb"https?://[^\s\"']+/(?:hook|webhooks)/[A-Za-z0-9_-]{20,}"),
    "personal-windows-path": re.compile(
        rb"(?i)[a-z]:[\\/]+Users[\\/]+(?!(?:user|username|public|default)(?:[\\/]|\b))[^\\/\s\"'<>]+"
    ),
}


def _ensure_sys_path() -> None:
    for path in (str(REPO_ROOT), str(PACKAGE_ROOT)):
        if path not in sys.path:
            sys.path.insert(0, path)


def _install_google_generativeai_stub() -> None:
    try:
        import google.generativeai  # noqa: F401
    except ModuleNotFoundError:
        try:
            import google  # type: ignore[import-not-found]
        except ModuleNotFoundError:
            google = types.ModuleType("google")
            google.__path__ = []  # type: ignore[attr-defined]
            sys.modules["google"] = google
        stub = types.ModuleType("google.generativeai")
        stub.configure = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        stub.GenerativeModel = type("GenerativeModel", (), {})  # type: ignore[attr-defined]
        sys.modules["google.generativeai"] = stub
        setattr(google, "generativeai", stub)


def _check_privacy_bytes(data: bytes) -> list[str]:
    hits: list[str] = []
    for kind, pattern in _PRIVACY_PATTERNS.items():
        if pattern.search(data):
            hits.append(kind)
    return hits


def format_canonical_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _write_lf_text(path: Path, text: str) -> None:
    if "\r" in text:
        raise ValueError(f"CR byte forbidden in baseline artifact: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _make_deterministic_png() -> tuple[bytes, str, str]:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (2, 2), (30, 90, 200)).save(buf, format="PNG")
    raw = buf.getvalue()
    encoded = base64.b64encode(raw).decode("ascii")
    digest = hashlib.sha256(raw).hexdigest()
    return raw, encoded, digest


# ---------------------------------------------------------------------------
# 1. Process topology baseline (isolated subprocess per assembly)
# ---------------------------------------------------------------------------


def _build_probe_env(data_dir: str) -> dict[str, str]:
    env = dict(os.environ)
    for proxy_var in (
        "ALL_PROXY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "all_proxy",
        "http_proxy",
        "https_proxy",
    ):
        env.pop(proxy_var, None)

    py_paths = [str(PACKAGE_ROOT), str(REPO_ROOT)]
    existing_pp = env.get("PYTHONPATH", "")
    if existing_pp:
        py_paths.append(existing_pp)
    env["PYTHONPATH"] = os.pathsep.join(py_paths)

    env.update(
        {
            "BOT_DATA_DIR": data_dir,
            "DATA_ENC_KEY": TEST_ENC_KEY_B64,
            "AUTH_JWT_SECRET": "test-jwt-secret",
            "AUTH_USERNAME": "test_user",
            "AUTH_USER_ID": "test_user",
            "AUTH_PASSWORD": "test_password",
            "AUTH_PASSWORD_HASH": "",
            "AUTH_PASSWORD_SALT": "",
            "AUTH_MAX_DEVICES": "0",
            "BOT_DEVICE_TOKENS": "",
            "BOT_HTTP_TOKEN": "test-http-token",
            "BOT_WS_TOKEN": "test-ws-token",
            "ADMIN_API_TOKEN": "test-admin-token",
            "DEEPSEEK_API_KEY": "test-key",
            "DEEPSEEK_MODEL": "deepseek-v4-pro",
            "GEMINI_API_KEY": "",
            "GOOGLE_API_KEY": "",
            "QWEATHER_API_KEY": "",
            "QWEATHER_API_HOST": "",
            "MY_LAT": "0",
            "MY_LON": "0",
            "FEISHU_WEBHOOK_URL": "",
            "BIZ_TZ_OFFSET_HOURS": "8",
            "CORS_ORIGINS": "http://localhost:5173,http://127.0.0.1:5173",
            "FOUNDATION_ENABLED": "1",
            "DAILY_EVENTS_ENABLED": "0",
            "PROACTIVE_MESSAGES_ENABLED": "0",
            "DATA_AUTO_MIGRATE": "0",
            "DATA_BACKUP_ON_MIGRATE": "0",
            "PYTHONUTF8": "1",
        }
    )
    return env


def _iter_effective_routes(app_routes) -> list[dict]:
    routes: list[dict] = []
    for route in app_routes:
        if hasattr(route, "effective_route_contexts"):
            for ctx in route.effective_route_contexts():
                orig = getattr(ctx, "original_route", ctx)
                starlette_route = getattr(ctx, "starlette_route", None)
                path = getattr(ctx, "path", None) or getattr(starlette_route, "path", "")
                methods = sorted(getattr(ctx, "methods", ()) or ())
                kind = (
                    "websocket"
                    if type(orig).__name__ in ("APIWebSocketRoute", "WebSocketRoute")
                    else "http"
                )
                routes.append({"path": path, "methods": methods, "kind": kind})
        else:
            path = getattr(route, "path", "")
            methods = sorted(getattr(route, "methods", ()) or ())
            kind = (
                "websocket"
                if type(route).__name__ in ("APIWebSocketRoute", "WebSocketRoute")
                else "http"
            )
            routes.append({"path": path, "methods": methods, "kind": kind})
    routes.sort(key=lambda item: (item["path"], item["kind"], tuple(item["methods"])))
    return routes


def _probe_single_assembly_in_process(module_name: str, output_path: Path) -> None:
    _ensure_sys_path()
    _install_google_generativeai_stub()
    import dotenv

    dotenv.load_dotenv = lambda *_args, **_kwargs: False  # type: ignore[assignment]

    mod = importlib.import_module(module_name)
    app = mod.app

    async def _collect() -> dict:
        routes = _iter_effective_routes(app.routes)

        def _exc_key(key: object) -> str:
            if hasattr(key, "__qualname__"):
                return f"{key.__module__}.{key.__qualname__}"
            return str(key)

        exception_handlers = sorted(_exc_key(k) for k in app.exception_handlers.keys())
        exception_handler_map = dict(
            sorted(
                (_exc_key(k), getattr(v, "__name__", type(v).__name__))
                for k, v in app.exception_handlers.items()
            )
        )
        startup_handlers = [fn.__name__ for fn in app.router.on_startup]
        shutdown_handlers = [fn.__name__ for fn in app.router.on_shutdown]

        async with app.router.lifespan_context(app):
            current = asyncio.current_task()
            background_task_names = sorted(
                t.get_name()
                for t in asyncio.all_tasks()
                if t is not current and not t.done()
            )
            has_points_jobs_task = bool("points-jobs" in background_task_names)
            if module_name == "Taki_Shiina_Bot.entrypoints.main":
                reliable_runtime = None
            else:
                if module_name == "entrypoints.unified_api":
                    rt = mod.ws_api.get_reliable_runtime()
                else:
                    rt = mod.get_reliable_runtime()
                reliable_runtime = {
                    "deliver_worker_enabled": bool(getattr(rt.deliver, "worker_enabled", True)),
                    "worker_count": len(rt.workers),
                    "worker_handler_kinds": [sorted(w.handlers.keys()) for w in rt.workers],
                    "has_interaction_reconciler": bool(rt.interaction_reconciler is not None),
                }

        return {
            "module": module_name,
            "routes": routes,
            "exception_handlers": exception_handlers,
            "exception_handler_map": exception_handler_map,
            "startup_handlers": startup_handlers,
            "shutdown_handlers": shutdown_handlers,
            "runtime_after_startup": {
                "background_task_names": background_task_names,
                "has_points_jobs_task": has_points_jobs_task,
                "reliable_runtime": reliable_runtime,
            },
        }

    result = asyncio.run(_collect())
    _write_lf_text(output_path, format_canonical_json(result))


def _run_assembly_probe_subprocess(assembly_name: str, module_name: str) -> tuple[str, dict]:
    with tempfile.TemporaryDirectory(
        prefix=f"tks-topo-{assembly_name}-", ignore_cleanup_errors=True
    ) as tmpdir:
        data_dir = os.path.join(tmpdir, "data")
        os.makedirs(data_dir, exist_ok=True)
        out_path = Path(tmpdir) / f"{assembly_name}.json"
        env = _build_probe_env(data_dir)
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--_probe-assembly",
                module_name,
                "--_probe-output",
                str(out_path),
            ],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        if proc.returncode != 0 or not out_path.exists():
            raise RuntimeError(
                f"Topology probe failed for {assembly_name} ({module_name}) "
                f"rc={proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return assembly_name, json.loads(out_path.read_text(encoding="utf-8"))


def collect_process_topology() -> dict:
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(_run_assembly_probe_subprocess, name, module_name)
            for name, module_name in ASSEMBLIES
        ]
        results = dict(future.result() for future in futures)

    assemblies = {name: results[name] for name, _ in ASSEMBLIES}
    return {
        "schema_version": 1,
        "clock": FIXED_CLOCK,
        "assemblies": assemblies,
    }


# ---------------------------------------------------------------------------
# 2. Prompt byte snapshots baseline (6 scenarios under fixed clock)
# ---------------------------------------------------------------------------


def _extract_task_from_messages(messages: list[dict]) -> str:
    if not messages or not isinstance(messages[0], dict):
        return "unknown"
    match = re.search(r"^task=([^\r\n]+)$", str(messages[0].get("content", "")), re.MULTILINE)
    return match.group(1) if match else "unknown"


def _make_fake_completion(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=content, reasoning_content=None),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            prompt_cache_hit_tokens=0,
        ),
    )


def _make_stub_client(reply_check_payload: dict | None = None) -> SimpleNamespace:
    default_check = {
        "approved": True,
        "checks": {
            "evidence": True,
            "subject": True,
            "negation": True,
            "time": True,
            "relationship": True,
            "major_events": True,
            "style": True,
        },
        "violations": [],
        "claims": [],
        "answer_grounding": {"status": "not_applicable", "source_ids": []},
    }
    check_json = json.dumps(reply_check_payload or default_check, ensure_ascii=False)

    async def _create(*, messages, **_kwargs):
        system_content = str(messages[0].get("content", "")) if messages else ""
        if "task=reply_check\n" in system_content:
            return _make_fake_completion(check_json)
        return _make_fake_completion("嗯，我知道了。")

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_create))
    )


def _patch_all_checked_completion_refs(stack: ExitStack, orig_cc, spy_cc) -> None:
    import services.chat.public_policy as pp

    stack.enter_context(patch.object(pp, "checked_completion", spy_cc))
    for _mod_name, mod in list(sys.modules.items()):
        if mod is None or mod is pp:
            continue
        try:
            mod_dict = vars(mod)
        except TypeError:
            continue
        for attr_name, attr_val in list(mod_dict.items()):
            if attr_val is orig_cc:
                stack.enter_context(patch.object(mod, attr_name, spy_cc))


def _make_prompt_stub_store(db_path: str, memories: list[dict]) -> SimpleNamespace:
    from services.chat_store.domain_cipher import DomainCipher

    return SimpleNamespace(
        path=db_path,
        cipher=DomainCipher(TEST_ENC_KEY),
        clock=lambda: FIXED_CLOCK,
        prepare_memories=lambda _snapshot, _query: copy.deepcopy(memories),
        assert_snapshot=lambda _snapshot: None,
        record_phase=lambda _snapshot, _phase: None,
        reserve_draft=lambda _snapshot: None,
    )


def _build_snapshot(
    *,
    turn_id: str,
    request_id: str,
    client_message_id: str,
    text: str,
    intent: str = "chat",
    metadata: dict | None = None,
    recent_exchanges: list[dict] | None = None,
) -> dict:
    source = {
        "owner": BASELINE_OWNER,
        "request_id": request_id,
        "client_message_id": client_message_id,
        "device_id": "dev-1",
        "text": text,
        "context_revision": 0,
        "channel": "ws",
        "intent": intent,
        "metadata": metadata,
        "received_at": FIXED_CLOCK,
    }
    snap = {
        "turn_id": turn_id,
        "generation": 1,
        "deadline": FIXED_CLOCK + 120.0,
        "owner": BASELINE_OWNER,
        "sources": [source],
        "permission_epoch": 1,
        "lore_version": None,
        "time_state": [19676, 19676],
        "legacy_allowed": False,
        "memory_refs": [],
        "memory_clarification": False,
        "memory_extraction_incomplete": False,
        "deferred_memory_ids": (),
    }
    if recent_exchanges is not None:
        snap["recent_exchanges"] = copy.deepcopy(recent_exchanges)
    return snap


def _build_scenario_entry(
    *,
    scenario_id: str,
    description: str,
    use_llm_checker: bool,
    captured_call: dict,
) -> dict:
    messages_json = json.dumps(captured_call["messages"], ensure_ascii=False)
    raw_bytes = messages_json.encode("utf-8")
    return {
        "scenario_id": scenario_id,
        "description": description,
        "use_llm_checker": use_llm_checker,
        "task": captured_call["task"],
        "messages_json": messages_json,
        "utf8_bytes": len(raw_bytes),
        "input_allowance": int(captured_call["input_allowance"]),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


async def _record_prompt_snapshots_async() -> dict:
    _ensure_sys_path()
    import services.chat.public_policy as pp
    from services.contracts import Domain
    from services.persona.daily_policy import time_context
    from services.chat.prompt_service import PromptService
    from services.chat.reply_check import GROUNDING_RULES, SUMMARY_CHECK_RULE, ReplyChecker
    from services.chat.text_generation import TextGenerator
    from core.text_utils import extract_timer_instruction

    orig_cc = pp.checked_completion
    captured: list[dict] = []

    async def spy_cc(client, *, messages, invoke=None, input_allowance=0, **kwargs):
        captured.append(
            {
                "task": _extract_task_from_messages(messages),
                "messages": copy.deepcopy(messages),
                "input_allowance": int(input_allowance),
            }
        )
        return await orig_cc(
            client,
            messages=messages,
            invoke=invoke,
            input_allowance=input_allowance,
            **kwargs,
        )

    fixed_biz_now = datetime.fromtimestamp(FIXED_CLOCK, timezone.utc) + timedelta(hours=8)
    base_env = {
        "DEEPSEEK_MODEL": "deepseek-v4-pro",
        "TURN_DRAFT_BUDGET": "5",
        "TURN_MAX_REWRITES": "1",
        "BIZ_TZ_OFFSET_HOURS": "8",
        "VISION_MAX_IMAGE_COUNT": "3",
        "VISION_MAX_IMAGE_MB": "20",
        "VISION_ALLOWED_MIME": "image/jpeg,image/png",
    }

    _, png_b64, png_sha256 = _make_deterministic_png()
    scenarios: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="tks-prompt-snap-", ignore_cleanup_errors=True) as tmpdir:
        db_path = os.path.join(tmpdir, "prompt_stub.sqlite3")
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, base_env))
            stack.enter_context(patch("core.time_utils.get_business_now", return_value=fixed_biz_now))
            _patch_all_checked_completion_refs(stack, orig_cc, spy_cc)

            def _make_generator(client, *, vision_provider=None):
                weather_service = SimpleNamespace(
                    get_weather_str=AsyncMock(return_value="【北京天气】：晴，12°C")
                )
                prompt_service = PromptService(
                    client,
                    SimpleNamespace(
                        permission_guard=SimpleNamespace(owner_context_allowed=lambda _: True)
                    ),
                    lambda *_: None,
                    {},
                    "",
                    None,
                )
                state = SimpleNamespace(user_chat_history={})
                history_store = SimpleNamespace(save=lambda *_: None)
                return TextGenerator(
                    state,
                    history_store,
                    prompt_service,
                    weather_service,
                    client,
                    extract_timer_instruction,
                    vision_provider=vision_provider,
                )

            # Scenario 1: lightweight_single_turn
            captured.clear()
            with patch.dict(os.environ, {"LLM_REPLY_CHECK_ENABLED": "0"}):
                client1 = _make_stub_client()
                gen1 = _make_generator(client1)
                store1 = _make_prompt_stub_store(db_path, [])
                snap1 = _build_snapshot(
                    turn_id="turn-s1",
                    request_id="req-s1",
                    client_message_id="msg-s1",
                    text="今天排练顺吗",
                )
                await gen1(snap1, store1)
            chat_call1 = next(c for c in captured if c["task"] == "chat")
            scenarios.append(
                _build_scenario_entry(
                    scenario_id="lightweight_single_turn",
                    description="轻量模式（LLM_REPLY_CHECK_ENABLED=0）普通单轮文本",
                    use_llm_checker=False,
                    captured_call=chat_call1,
                )
            )

            # Scenario 2: controlled_with_history_memory_daily
            captured.clear()
            with patch.dict(os.environ, {"LLM_REPLY_CHECK_ENABLED": "1"}):
                client2 = _make_stub_client()
                gen2 = _make_generator(client2)
                memories2 = [
                    {
                        "fact_id": "fact-hist-1",
                        "domain": Domain.USER_FACT,
                        "text": "用户计划买耳机",
                        "temporal_type": "plan",
                        "recall_mode": "historical",
                        "stated_at": "2023-11-10T10:00:00+08:00",
                        "temporal_validity": {
                            "from": "2023-11-11T00:00:00+08:00",
                            "until": "2023-11-12T00:00:00+08:00",
                            "precision": "day",
                        },
                    },
                    {
                        "fact_id": "daily-1",
                        "domain": Domain.CHARACTER_DAILY,
                        "text": "立希下午在录音棚排练",
                        "event": {"status": "planned", "character_date": "2023-11-15"},
                        "event_state": "planned",
                    },
                ]
                recent2 = [
                    {
                        "turn_id": "turn-prev-1",
                        "user": [
                            {
                                "source_id": "prev:msg-p1",
                                "text": "我昨天在图书馆看书",
                                "received_at": "2023-11-14T08:00:00+00:00",
                            }
                        ],
                        "bot_reply": "看得进去就行。",
                        "bot_replied_at": "2023-11-14T08:00:05+00:00",
                    }
                ]
                store2 = _make_prompt_stub_store(db_path, memories2)
                snap2 = _build_snapshot(
                    turn_id="turn-s2",
                    request_id="req-s2",
                    client_message_id="msg-s2",
                    text="我今天还是有点困",
                    recent_exchanges=recent2,
                )
                await gen2(snap2, store2)
            chat_call2 = next(c for c in captured if c["task"] == "chat")
            scenarios.append(
                _build_scenario_entry(
                    scenario_id="controlled_with_history_memory_daily",
                    description="受控审核模式含 recent_exchanges + formal_memories(historical) + character_daily",
                    use_llm_checker=True,
                    captured_call=chat_call2,
                )
            )

            # Scenario 3: vision_single_image
            captured.clear()
            with patch.dict(os.environ, {"LLM_REPLY_CHECK_ENABLED": "1"}):
                client3 = _make_stub_client()
                gen3 = _make_generator(
                    client3,
                    vision_provider=AsyncMock(return_value="一张蓝色纯色小方块的测试图片"),
                )
                store3 = _make_prompt_stub_store(db_path, [])
                snap3 = _build_snapshot(
                    turn_id="turn-s3",
                    request_id="req-s3",
                    client_message_id="msg-s3",
                    text="看一下这张图片",
                    metadata={
                        "images": [
                            {
                                "mimeType": "image/png",
                                "dataBase64": png_b64,
                                "sha256": png_sha256,
                            }
                        ]
                    },
                )
                await gen3(snap3, store3)
            chat_call3 = next(c for c in captured if c["task"] == "chat")
            scenarios.append(
                _build_scenario_entry(
                    scenario_id="vision_single_image",
                    description="受控模式下含单张识图描述输入",
                    use_llm_checker=True,
                    captured_call=chat_call3,
                )
            )

            # Scenario 4: virtual_gift_interaction
            captured.clear()
            with patch.dict(os.environ, {"LLM_REPLY_CHECK_ENABLED": "1"}):
                client4 = _make_stub_client()
                gen4 = _make_generator(client4)
                store4 = _make_prompt_stub_store(db_path, [])
                snap4 = _build_snapshot(
                    turn_id="turn-s4",
                    request_id="req-gift-1",
                    client_message_id="msg-gift-1",
                    text="用户赠送了冰美式",
                    intent="interaction",
                    metadata={
                        "item": {
                            "id": "coffee",
                            "name": "冰美式",
                            "icon": "coffee",
                            "cost_points": 4,
                        },
                        "attachment": "排练辛苦了",
                        "prompt_template": "【互动事件】：用户送来虚拟礼物冰美式，附言：排练辛苦了",
                        "retry_rules": {
                            "max_retries": 0,
                            "total_timeout_seconds": 10,
                            "attempt_timeout_seconds": 5,
                        },
                    },
                )
                await gen4(snap4, store4)
            chat_call4 = next(c for c in captured if c["task"] == "chat")
            scenarios.append(
                _build_scenario_entry(
                    scenario_id="virtual_gift_interaction",
                    description="受控模式下含虚拟礼物 interaction 及附言",
                    use_llm_checker=True,
                    captured_call=chat_call4,
                )
            )

            # Shared ReplyChecker context/result for Scenarios 5 & 6
            summary_verdict = {
                "approved": True,
                "checks": {
                    "evidence": True,
                    "subject": True,
                    "negation": True,
                    "time": True,
                    "relationship": True,
                    "major_events": True,
                    "style": True,
                },
                "violations": [],
                "claims": [{"text": "喜欢喝茶", "source_ids": ["fact-tea"]}],
                "answer_grounding": {"status": "answered", "source_ids": ["fact-tea"]},
            }
            char_time = {
                **time_context(FIXED_CLOCK),
                "user_local": datetime.fromtimestamp(
                    FIXED_CLOCK, timezone(timedelta(hours=8))
                ).isoformat(),
            }
            checker_context = {
                "public_policy_version": pp.PUBLIC_POLICY_VERSION,
                "recent_exchanges": [
                    {
                        "user": [
                            {
                                "source_id": "prev:msg-p1",
                                "text": "我昨天在图书馆看书",
                                "received_at": "2023-11-14T08:00:00+00:00",
                            }
                        ],
                        "bot_reply": "看得进去就行。",
                        "bot_replied_at": "2023-11-14T08:00:05+00:00",
                    }
                ],
                "allowed_history": [],
                "formal_memories": [
                    {
                        "fact_id": "fact-tea",
                        "domain": Domain.USER_FACT,
                        "text": "用户喜欢茶",
                    }
                ],
                "official_lore": [],
                "character_daily": [],
                "character_time": char_time,
                "current_input": [
                    {
                        "source_id": "source:msg-sum",
                        "text": "总结一下你现在都知道什么？",
                        "received_at": FIXED_CLOCK,
                        "origin": "authenticated_user",
                    }
                ],
            }
            checker_result = {
                "reply": "你之前说过喜欢喝茶。",
                "model": "deepseek-v4-pro",
                "usage": {"promptTokens": 0, "completionTokens": 0, "totalTokens": 0},
            }

            async def check_snapshot():
                return None

            check_snapshot.invoke = lambda factory: factory()  # type: ignore[attr-defined]

            # Scenario 5: reply_checker_initial_grounding_summary
            captured.clear()
            with patch.dict(os.environ, {"LLM_REPLY_CHECK_ENABLED": "1"}):
                client5 = _make_stub_client(summary_verdict)
                verdict5 = await ReplyChecker(client5)(
                    copy.deepcopy(checker_result),
                    copy.deepcopy(checker_context),
                    check_snapshot,
                )
                assert verdict5["approved"] is True
            check_call5 = next(c for c in captured if c["task"] == "reply_check")
            rules5 = check_call5["messages"][1]["content"]
            assert GROUNDING_RULES in rules5, "Scenario 5 missing GROUNDING_RULES"
            assert SUMMARY_CHECK_RULE in rules5, "Scenario 5 missing SUMMARY_CHECK_RULE"
            scenarios.append(
                _build_scenario_entry(
                    scenario_id="reply_checker_initial_grounding_summary",
                    description="ReplyChecker 首次审核请求（含 GROUNDING_RULES 与 SUMMARY_CHECK_RULE）",
                    use_llm_checker=True,
                    captured_call=check_call5,
                )
            )

            # Scenario 6: reply_checker_repair_claim_without_source
            captured.clear()
            with patch.dict(os.environ, {"LLM_REPLY_CHECK_ENABLED": "1"}):
                client6 = _make_stub_client(summary_verdict)
                verdict6 = await ReplyChecker(client6)(
                    copy.deepcopy(checker_result),
                    copy.deepcopy(checker_context),
                    check_snapshot,
                    repair_reason="claim_without_source",
                )
                assert verdict6["approved"] is True
            check_call6 = next(c for c in captured if c["task"] == "reply_check")
            rules6 = check_call6["messages"][1]["content"]
            assert (
                "上次审核结构无效（claim_without_source）" in rules6
            ), "Scenario 6 missing repair_reason instruction"
            scenarios.append(
                _build_scenario_entry(
                    scenario_id="reply_checker_repair_claim_without_source",
                    description="ReplyChecker 带 repair_reason=claim_without_source 的复审请求",
                    use_llm_checker=True,
                    captured_call=check_call6,
                )
            )

    return {
        "schema_version": 1,
        "clock": FIXED_CLOCK,
        "public_policy_version": pp.PUBLIC_POLICY_VERSION,
        "public_policy_hash": pp.PUBLIC_POLICY_HASH,
        "persona_version": pp.PERSONA_VERSION,
        "persona_hash": pp.PERSONA_HASH,
        "reply_check_version": pp.REPLY_CHECK_VERSION,
        "scenarios": scenarios,
    }


def record_prompt_snapshots() -> dict:
    return asyncio.run(_record_prompt_snapshots_async())


# ---------------------------------------------------------------------------
# 3. Frozen encrypted SQLite store baseline (init once, verify read/page/append)
# ---------------------------------------------------------------------------


def _build_encrypted_store_once() -> tuple[bytes, str, str, dict]:
    _ensure_sys_path()
    from services.contracts import ChatCommand, Domain
    from services.chat_store.domain_cipher import DomainCipher
    from services.chat_store.foundation_store import PermissionDenied
    from services.reliable_chat_store import ReliableChatStore

    raw_png, png_b64, png_sha256 = _make_deterministic_png()
    owner = BASELINE_OWNER

    with tempfile.TemporaryDirectory(prefix="tks-enc-gen-", ignore_cleanup_errors=True) as tmpdir:
        db_path = os.path.join(tmpdir, "baseline_encrypted_store.sqlite3")
        store = ReliableChatStore(db_path, DomainCipher(TEST_ENC_KEY), clock=lambda: FIXED_CLOCK)

        # 1. Insert both USER_FACT entries as enabled=True first (MemoryStore._write_fact rule).
        rev_enabled = store.put_fact(
            owner,
            "fact-baseline-enabled",
            Domain.USER_FACT,
            {
                "text": "用户喜欢喝乌龙茶",
                "enabled": True,
                "subject": "user",
                "weight": 6,
                "stage": "formal",
                "truth_status": "accepted",
                "temporal_type": "preference",
            },
            expected_revision=0,
            targets=(),
        )
        rev_disabled_init = store.put_fact(
            owner,
            "fact-baseline-disabled",
            Domain.USER_FACT,
            {
                "text": "用户以前住旧城区",
                "enabled": True,
                "subject": "user",
                "weight": 6,
                "stage": "formal",
                "truth_status": "accepted",
                "temporal_type": "current_state",
            },
            expected_revision=0,
            targets=(),
        )
        assert rev_enabled == 1 and rev_disabled_init == 1

        # 2. Explicitly disable the second USER_FACT.
        rev_disabled = store.set_permission(
            owner,
            "fact-baseline-disabled",
            enabled=False,
            expected_revision=1,
            targets=(),
        )
        assert rev_disabled == 2
        disabled_row = store.read_fact(owner, "fact-baseline-disabled")
        assert disabled_row["data"]["enabled"] is False
        assert disabled_row["data"]["model_permission"] == "blocked"
        try:
            store.read_fact(owner, "fact-baseline-disabled", for_model=True)
            raise AssertionError("disabled fact should be rejected for_model=True")
        except PermissionDenied:
            pass

        # 3. Turn 1: plain text completed turn.
        store.accept(
            [
                ChatCommand(
                    owner,
                    "req-baseline-1",
                    "msg-baseline-1",
                    "dev-baseline",
                    "今天排练辛苦了",
                    channel="ws",
                )
            ]
        )
        job1 = store.claim(kinds={"chat"})
        assert job1 is not None
        snap1 = store.begin_turn(job1)
        store.prepare_memories(snap1, "今天排练辛苦了")
        res1 = store.commit_reply(
            job1,
            snap1,
            {
                "reply": "还行，节奏稳住了。",
                "model": "deepseek-v4-pro",
                "usage": {"promptTokens": 10, "completionTokens": 6, "totalTokens": 16},
            },
        )
        store.mark_dispatched(owner, res1)
        store.mark_delivered(owner, res1)
        ext1 = store.claim(kinds={"extract"})
        assert ext1 is not None
        store.commit_extraction(ext1, [])

        # 4. Turn 2: completed turn with 1 inline encrypted PNG original image.
        store.accept(
            [
                ChatCommand(
                    owner,
                    "req-baseline-img",
                    "msg-baseline-img",
                    "dev-baseline",
                    "看一下这张测试图",
                    channel="ws",
                    metadata={
                        "images": [
                            {
                                "mimeType": "image/png",
                                "dataBase64": png_b64,
                                "sha256": png_sha256,
                            }
                        ]
                    },
                )
            ]
        )
        job2 = store.claim(kinds={"chat"})
        assert job2 is not None
        snap2 = store.begin_turn(job2)
        store.prepare_memories(snap2, "看一下这张测试图")
        res2 = store.commit_reply(
            job2,
            snap2,
            {
                "reply": "看到了，一块纯蓝色的图。",
                "model": "deepseek-v4-pro",
                "usage": {"promptTokens": 14, "completionTokens": 8, "totalTokens": 22},
            },
        )
        store.mark_dispatched(owner, res2)
        store.mark_delivered(owner, res2)
        ext2 = store.claim(kinds={"extract"})
        assert ext2 is not None
        store.commit_extraction(ext2, [])

        # 5. Turn 3: confirmed interaction (virtual gift) completed turn.
        store.accept(
            [
                ChatCommand(
                    owner,
                    "req-baseline-gift",
                    "msg-baseline-gift",
                    "dev-baseline",
                    "用户赠送了冰美式",
                    channel="ws",
                    intent="interaction",
                    metadata={
                        "item": {
                            "id": "coffee",
                            "name": "冰美式",
                            "icon": "coffee",
                            "cost_points": 4,
                        },
                        "attachment": "排练辛苦了",
                    },
                )
            ]
        )
        store.confirm_interaction(owner, "req-baseline-gift")
        job3 = store.claim(kinds={"chat"})
        assert job3 is not None
        snap3 = store.begin_turn(job3)
        store.prepare_memories(snap3, "用户赠送了冰美式")
        res3 = store.commit_reply(
            job3,
            snap3,
            {
                "reply": "谢了，收下了。",
                "model": "deepseek-v4-pro",
                "usage": {"promptTokens": 12, "completionTokens": 5, "totalTokens": 17},
                "interaction": {
                    "requestId": "req-baseline-gift",
                    "itemId": "coffee",
                    "itemName": "冰美式",
                    "itemIcon": "coffee",
                    "costPoints": 4,
                    "attachment": "排练辛苦了",
                    "originDeviceId": "dev-baseline",
                },
            },
        )
        store.mark_dispatched(owner, res3)
        store.mark_delivered(owner, res3)
        ext3 = store.claim(kinds={"extract"})
        assert ext3 is not None
        store.commit_extraction(ext3, [])

        # 6. Verify pagination cursors.
        page1, pending1 = store.history_page(owner, [], cursor="start", limit=2)
        assert len(page1["items"]) == 2 and page1["hasMore"] is True and pending1 == []
        page2, pending2 = store.history_page(owner, [], cursor=page1["nextCursor"], limit=10)
        assert len(page2["items"]) == 4 and page2["hasMore"] is False and pending2 == []

        # 7. Ensure no sidecar WAL/SHM/journal files exist before reading raw SQLite bytes.
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = db_path + suffix
            if os.path.exists(sidecar):
                raise RuntimeError(f"Unexpected SQLite sidecar file present: {sidecar}")

        raw_sqlite = Path(db_path).read_bytes()

    sqlite_sha256 = hashlib.sha256(raw_sqlite).hexdigest()
    b64_compact = base64.b64encode(raw_sqlite).decode("ascii")
    b64_text = "\n".join(b64_compact[i : i + 76] for i in range(0, len(b64_compact), 76)) + "\n"

    meta = {
        "schema_version": 1,
        "clock": FIXED_CLOCK,
        "key_id": "primary-v1",
        "key_spec": "synthetic_b7x32",
        "owner": owner,
        "sqlite_bytes": len(raw_sqlite),
        "sqlite_sha256": sqlite_sha256,
        "dataset_generation": page1["datasetGeneration"],
        "page1_next_cursor": page1["nextCursor"],
        "page2_next_cursor": page2["nextCursor"],
        "page1_item_count": len(page1["items"]),
        "page2_item_count": len(page2["items"]),
        "total_message_count": len(page1["items"]) + len(page2["items"]),
        "turns": {
            "text_turn": {
                "request_id": "req-baseline-1",
                "client_message_id": "msg-baseline-1",
                "reply_message_id": res1["messageId"],
                "reply": res1["reply"],
            },
            "image_turn": {
                "request_id": "req-baseline-img",
                "client_message_id": "msg-baseline-img",
                "reply_message_id": res2["messageId"],
                "reply": res2["reply"],
                "image_index": 0,
                "image_mime": "image/png",
                "image_sha256": png_sha256,
                "image_bytes": len(raw_png),
            },
            "interaction_turn": {
                "request_id": "req-baseline-gift",
                "client_message_id": "msg-baseline-gift",
                "reply_message_id": res3["messageId"],
                "reply": res3["reply"],
                "item_id": "coffee",
                "cost_points": 4,
            },
        },
        "facts": [
            {
                "fact_id": "fact-baseline-enabled",
                "enabled": True,
                "model_permission": "allowed",
                "revision": rev_enabled,
                "text": "用户喜欢喝乌龙茶",
            },
            {
                "fact_id": "fact-baseline-disabled",
                "enabled": False,
                "model_permission": "blocked",
                "revision": rev_disabled,
                "text": "用户以前住旧城区",
            },
        ],
    }
    return raw_sqlite, sqlite_sha256, b64_text, meta


def init_encrypted_store_fixture(*, force: bool = False) -> None:
    if ENCRYPTED_STORE_B64_PATH.exists() and not force:
        raise FileExistsError(
            f"Frozen encrypted store fixture already exists at {ENCRYPTED_STORE_B64_PATH}; "
            "refusing to overwrite without --force."
        )

    for attempt in range(5):
        raw_sqlite, sqlite_sha256, b64_text, meta = _build_encrypted_store_once()
        meta_text = format_canonical_json(meta)
        sha_text = f"{sqlite_sha256}  baseline_encrypted_store.sqlite3\n"
        hits = (
            _check_privacy_bytes(raw_sqlite)
            + _check_privacy_bytes(b64_text.encode("utf-8"))
            + _check_privacy_bytes(meta_text.encode("utf-8"))
        )
        if not hits:
            _write_lf_text(ENCRYPTED_STORE_B64_PATH, b64_text)
            _write_lf_text(ENCRYPTED_STORE_SHA256_PATH, sha_text)
            _write_lf_text(ENCRYPTED_STORE_META_PATH, meta_text)
            return
        if attempt == 4:
            raise RuntimeError(f"Generated encrypted fixture triggered privacy patterns: {hits}")


def decode_encrypted_store_fixture() -> tuple[bytes, str, dict]:
    b64_raw = ENCRYPTED_STORE_B64_PATH.read_text(encoding="utf-8")
    if "\r" in b64_raw:
        raise ValueError("baseline_encrypted_store.b64 must use LF line endings")
    lines = b64_raw.splitlines()
    if any(len(line) > 76 for line in lines):
        raise ValueError("baseline_encrypted_store.b64 exceeds 76-character line width")
    raw_sqlite = base64.b64decode("".join(lines), validate=True)

    sha_line = ENCRYPTED_STORE_SHA256_PATH.read_text(encoding="utf-8").strip()
    expected_sha = sha_line.split()[0]
    actual_sha = hashlib.sha256(raw_sqlite).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(
            f"Encrypted store SHA-256 mismatch: expected={expected_sha} actual={actual_sha}"
        )

    meta = json.loads(ENCRYPTED_STORE_META_PATH.read_text(encoding="utf-8"))
    if meta.get("sqlite_sha256") != expected_sha or meta.get("sqlite_bytes") != len(raw_sqlite):
        raise ValueError("Encrypted store metadata does not match decoded SQLite bytes")
    return raw_sqlite, actual_sha, meta


def verify_encrypted_store_fixture() -> None:
    _ensure_sys_path()
    from services.contracts import ChatCommand, Domain
    from services.chat_store.domain_cipher import DomainCipher
    from services.chat_store.foundation_store import PermissionDenied
    from services.reliable_chat_store import ReliableChatStore

    raw_sqlite, _sha, meta = decode_encrypted_store_fixture()
    owner = meta["owner"]

    with tempfile.TemporaryDirectory(prefix="tks-enc-verify-", ignore_cleanup_errors=True) as tmpdir:
        db_path = os.path.join(tmpdir, "baseline_encrypted_store.sqlite3")
        Path(db_path).write_bytes(raw_sqlite)
        store = ReliableChatStore(db_path, DomainCipher(TEST_ENC_KEY), clock=time.time)

        # 1. Incremental pagination using frozen cursor without HistoryCursorReset.
        page2, pending2 = store.history_page(
            owner, [], cursor=meta["page1_next_cursor"], limit=10
        )
        if len(page2["items"]) != meta["page2_item_count"] or page2["hasMore"] is not False:
            raise AssertionError("Frozen page1_next_cursor pagination mismatch")
        if pending2:
            raise AssertionError("Unexpected pending deliveries in frozen store")

        # 2. Inline original image decryption and SHA-256 verification.
        img_meta = meta["turns"]["image_turn"]
        img_result = store.read_image(owner, img_meta["request_id"], img_meta["image_index"])
        if img_result is None:
            raise AssertionError("Frozen inline image missing")
        mime, img_bytes = img_result
        if mime != img_meta["image_mime"]:
            raise AssertionError(f"Image MIME mismatch: {mime}")
        if hashlib.sha256(img_bytes).hexdigest() != img_meta["image_sha256"]:
            raise AssertionError("Decrypted inline image SHA-256 mismatch")

        # 3. Two USER_FACT records with distinct permission states.
        f_enabled = store.read_fact(owner, "fact-baseline-enabled", for_model=True)
        if f_enabled["data"]["enabled"] is not True or f_enabled["data"]["model_permission"] != "allowed":
            raise AssertionError("Enabled USER_FACT state mismatch")
        f_disabled = store.read_fact(owner, "fact-baseline-disabled", for_model=False)
        if f_disabled["data"]["enabled"] is not False or f_disabled["data"]["model_permission"] != "blocked":
            raise AssertionError("Disabled USER_FACT state mismatch")
        try:
            store.read_fact(owner, "fact-baseline-disabled", for_model=True)
            raise AssertionError("Disabled USER_FACT unexpectedly allowed for_model=True")
        except PermissionDenied:
            pass

        # 4. Interaction request status is completed.
        gift_req = store.request(owner, meta["turns"]["interaction_turn"]["request_id"])
        if gift_req is None or gift_req["operation"]["status"] != "completed":
            raise AssertionError(f"Interaction request not completed: {gift_req}")

        # 5. Append a new turn and continue incremental pagination from frozen page2_next_cursor.
        store.accept(
            [
                ChatCommand(
                    owner,
                    "req-verify-append-1",
                    "msg-verify-append-1",
                    "dev-baseline",
                    "重构后追加的新对话",
                    channel="ws",
                )
            ]
        )
        job = store.claim(kinds={"chat"})
        if job is None:
            raise AssertionError("Failed to claim appended chat job")
        snap = store.begin_turn(job)
        store.prepare_memories(snap, "重构后追加的新对话")
        res = store.commit_reply(
            job,
            snap,
            {
                "reply": "收到，继续推进。",
                "model": "deepseek-v4-pro",
                "usage": {"promptTokens": 8, "completionTokens": 4, "totalTokens": 12},
            },
        )
        store.mark_dispatched(owner, res)
        store.mark_delivered(owner, res)

        page3, pending3 = store.history_page(
            owner, [], cursor=meta["page2_next_cursor"], limit=10
        )
        if len(page3["items"]) != 2 or page3["hasMore"] is not False or pending3:
            raise AssertionError(f"Incremental append pagination mismatch: {page3}")
        if page3["items"][0]["content"] != "重构后追加的新对话" or page3["items"][1]["content"] != "收到，继续推进。":
            raise AssertionError(f"Incremental append contents mismatch: {page3['items']}")


# ---------------------------------------------------------------------------
# CLI orchestration
# ---------------------------------------------------------------------------


def record_json_baselines() -> None:
    topology_text = format_canonical_json(collect_process_topology())
    prompt_text = format_canonical_json(record_prompt_snapshots())
    for label, text in (("process_topology", topology_text), ("prompt_snapshots", prompt_text)):
        hits = _check_privacy_bytes(text.encode("utf-8"))
        if hits:
            raise RuntimeError(f"Baseline {label} triggered privacy patterns: {hits}")
    _write_lf_text(TOPOLOGY_BASELINE_PATH, topology_text)
    _write_lf_text(PROMPT_SNAPSHOTS_PATH, prompt_text)


def verify_determinism() -> tuple[bool, list[str]]:
    errors: list[str] = []

    if not TOPOLOGY_BASELINE_PATH.exists():
        errors.append(f"Missing {TOPOLOGY_BASELINE_PATH}")
    else:
        recorded = TOPOLOGY_BASELINE_PATH.read_bytes()
        fresh = format_canonical_json(collect_process_topology()).encode("utf-8")
        if b"\r" in recorded:
            errors.append("process_topology_baseline.json contains CR bytes")
        if recorded != fresh:
            errors.append("process_topology_baseline.json differs from freshly re-recorded output")

    if not PROMPT_SNAPSHOTS_PATH.exists():
        errors.append(f"Missing {PROMPT_SNAPSHOTS_PATH}")
    else:
        recorded = PROMPT_SNAPSHOTS_PATH.read_bytes()
        fresh = format_canonical_json(record_prompt_snapshots()).encode("utf-8")
        if b"\r" in recorded:
            errors.append("prompt_byte_snapshots.json contains CR bytes")
        if recorded != fresh:
            errors.append("prompt_byte_snapshots.json differs from freshly re-recorded output")

    for path in (
        ENCRYPTED_STORE_B64_PATH,
        ENCRYPTED_STORE_SHA256_PATH,
        ENCRYPTED_STORE_META_PATH,
    ):
        if not path.exists():
            errors.append(f"Missing {path}")
        elif b"\r" in path.read_bytes():
            errors.append(f"{path.name} contains CR bytes")

    if not any("Missing" in e for e in errors):
        try:
            verify_encrypted_store_fixture()
        except Exception as exc:
            errors.append(f"Encrypted store fixture verification failed: {exc}")

    return (len(errors) == 0), errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--record-json",
        action="store_true",
        help="Record process_topology_baseline.json and prompt_byte_snapshots.json.",
    )
    parser.add_argument(
        "--init-encrypted-store",
        action="store_true",
        help="Generate frozen baseline_encrypted_store.{b64,sha256,_meta.json} once.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow overwriting existing frozen encrypted store fixture.",
    )
    parser.add_argument(
        "--verify-determinism",
        action="store_true",
        help="Re-record JSON baselines in memory and verify byte equality + encrypted store integrity.",
    )
    parser.add_argument("--_probe-assembly", dest="probe_assembly", help=argparse.SUPPRESS)
    parser.add_argument("--_probe-output", dest="probe_output", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.probe_assembly:
        if not args.probe_output:
            parser.error("--_probe-assembly requires --_probe-output")
        _probe_single_assembly_in_process(args.probe_assembly, Path(args.probe_output))
        return 0

    if not (args.record_json or args.init_encrypted_store or args.verify_determinism):
        parser.print_help()
        return 2

    if args.record_json:
        record_json_baselines()
        print("Recorded JSON baselines: process_topology_baseline.json, prompt_byte_snapshots.json")

    if args.init_encrypted_store:
        try:
            init_encrypted_store_fixture(force=args.force)
        except FileExistsError as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 1
        print("Initialized frozen encrypted store fixture.")

    if args.verify_determinism:
        ok, errors = verify_determinism()
        if not ok:
            for err in errors:
                print(f"FAIL: {err}", file=sys.stderr)
            return 1
        print("Determinism and encrypted store fixture verification PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
