"""Shared offline model doubles and ws_api/http_api import isolation helpers."""

from __future__ import annotations

import atexit
import base64
import json
import os
import sys
import tempfile
import types
from types import SimpleNamespace

_runtime_data = tempfile.TemporaryDirectory(
    prefix="tks-unittest-runtime-", ignore_cleanup_errors=True
)
atexit.register(_runtime_data.cleanup)

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
TESTS_DIR = os.path.dirname(CURRENT_DIR)
PACKAGE_ROOT = os.path.dirname(TESTS_DIR)
for _path in (PACKAGE_ROOT, TESTS_DIR, CURRENT_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)


def checker_response(kwargs, *, use_memories: bool = True):
    """Offline structured checker replies for existing provider doubles."""
    from services.chat.reply_check import CHECKS

    messages = kwargs.get("messages", [])
    if not messages or "task=reply_check\n" not in messages[0].get("content", ""):
        return None
    value = json.loads(messages[-1]["content"])
    ids = [ref["fact_id"] for ref in value["context"]["formal_memories"]] if use_memories else []
    verdict = {
        "approved": True,
        "checks": dict.fromkeys(CHECKS, True),
        "violations": [],
        "used_memory_ids": ids,
        "claims": [{"text": value["result"]["reply"], "source_ids": ids}] if ids else [],
    }
    if value["context"].get("recent_exchanges") or value["context"].get("previous_exchange"):
        verdict["answer_grounding"] = {"status": "not_applicable", "source_ids": []}
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(verdict)))],
        usage=None,
    )


def ensure_ws_api_importable() -> None:
    """Inject a minimal google.generativeai stub only when the legacy package is absent."""
    try:
        import google.generativeai  # noqa: F401

        return
    except Exception:
        pass

    google_pkg = sys.modules.get("google")
    if google_pkg is None:
        google_pkg = types.ModuleType("google")
        google_pkg.__path__ = []
        sys.modules["google"] = google_pkg

    genai = types.ModuleType("google.generativeai")

    def _configure(**_kwargs):
        return None

    class _GenerativeModel:  # pragma: no cover - stub
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def generate_content(self, *_args, **_kwargs):
            raise RuntimeError("测试桩：不发起真实 Gemini 调用")

    genai.configure = _configure
    genai.GenerativeModel = _GenerativeModel
    sys.modules["google.generativeai"] = genai
    setattr(google_pkg, "generativeai", genai)


def ensure_ws_api_env() -> None:
    """Ensure synthetic env vars and stubs are ready before importing ws_api/http_api."""
    os.environ["BOT_DATA_DIR"] = _runtime_data.name

    for var in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        os.environ.pop(var, None)
    os.environ.setdefault("DATA_AUTO_MIGRATE", "0")
    os.environ.setdefault("DATA_BACKUP_ON_MIGRATE", "0")
    os.environ.setdefault("DATA_ENC_KEY", base64.urlsafe_b64encode(b"7" * 32).decode("utf-8").rstrip("="))
    os.environ.setdefault("AUTH_JWT_SECRET", "")
    os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")
    os.environ.setdefault("AUTH_USER_ID", "test_user")
    os.environ.setdefault("BOT_HTTP_TOKEN", "test-access-token")
    ensure_ws_api_importable()
