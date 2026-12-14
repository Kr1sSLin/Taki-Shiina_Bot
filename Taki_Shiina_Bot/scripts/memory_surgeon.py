"""Taki 记忆手术台离线维护 CLI。

当 Taki 后端未运行时，提供与本机环回管理接口完全一致的加密 SQLite 离线读写通道。
通过 ``<data_dir>/memory_surgeon.lock`` 排他文件锁防并发踩踏，使用环境变量或 ``.env``
中的 ``DATA_ENC_KEY`` 与 ``FOUNDATION_KEY_ID`` 打开 ``foundation.sqlite3``。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

_PACKAGE_DIR = str(Path(__file__).resolve().parents[1])
if _PACKAGE_DIR not in sys.path:
    sys.path.insert(0, _PACKAGE_DIR)

from core.secure_storage import load_encryption_config
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.file_lock import (
    FileLockTimeoutError,
    acquire_file_lock,
    release_file_lock,
)
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.memory import memory_admin_service
from services.memory.memory_store import MemoryStore

CODE_OK = 0
CODE_INVALID_PARAM = 40001
CODE_FORBIDDEN = 40301
CODE_NOT_FOUND = 40401
CODE_CONFLICT = 40901
CODE_NOT_READY = 50301

_VALID_OPS = (
    "list",
    "detail",
    "implant",
    "update",
    "permission",
    "rollback",
    "retract",
    "purge",
    "pending-list",
    "pending-resolve",
)


def _emit(code: int, message: str, data: Any = None) -> None:
    envelope = {"code": code, "message": message, "data": data}
    sys.stdout.write(json.dumps(envelope, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        _emit(CODE_INVALID_PARAM, message, None)
        raise SystemExit(2)


def _parse_dotenv_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        values[key] = val
    return values


def _hydrate_env_from_dotenv(data_dir: Path, explicit_env_file: str | None = None) -> None:
    if (os.getenv("DATA_ENC_KEY") or "").strip():
        return
    candidates: list[Path] = []
    if explicit_env_file:
        candidates.append(Path(explicit_env_file))
    else:
        package_dir = Path(_PACKAGE_DIR)
        candidates.extend(
            [
                data_dir / ".env",
                package_dir / ".env",
                package_dir.parent / ".env",
            ]
        )
    for candidate in candidates:
        parsed = _parse_dotenv_file(candidate)
        if not parsed:
            continue
        for env_key in ("DATA_ENC_KEY", "FOUNDATION_KEY_ID"):
            if not (os.getenv(env_key) or "").strip() and parsed.get(env_key):
                os.environ[env_key] = parsed[env_key]
        if (os.getenv("DATA_ENC_KEY") or "").strip():
            return


def _load_payload(args: argparse.Namespace) -> dict[str, Any]:
    if args.payload_json is not None and args.payload_stdin:
        raise ValueError("cannot specify both --payload-json and --payload-stdin")
    raw = ""
    if args.payload_json is not None:
        raw = args.payload_json
    elif args.payload_stdin:
        raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid payload JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("payload JSON must be an object")
    return parsed


def _require_fact_id(payload: dict[str, Any], cli_fact_id: str | None) -> str:
    fact_id = str(payload.get("factId") or payload.get("fact_id") or cli_fact_id or "").strip()
    if not fact_id:
        raise ValueError("factId is required")
    return fact_id


def _dispatch(store: MemoryStore, owner: str, op: str, payload: dict[str, Any], cli_fact_id: str | None) -> Any:
    if op == "list":
        raw_limit = payload.get("limit", 200)
        if type(raw_limit) is not int:
            raise ValueError("limit must be an integer")
        items = memory_admin_service.list_admin_facts(
            store,
            owner,
            domain=str(payload.get("domain") or ""),
            status_filter=str(payload.get("statusFilter", payload.get("status_filter", "all")) or "all"),
            query=str(payload.get("query") or ""),
            limit=raw_limit,
        )
        return {"items": items}

    if op == "detail":
        fact_id = _require_fact_id(payload, cli_fact_id)
        return memory_admin_service.get_admin_fact_detail(store, owner, fact_id)

    if op == "implant":
        return memory_admin_service.implant_fact(store, owner, payload)

    if op == "update":
        fact_id = _require_fact_id(payload, cli_fact_id)
        return memory_admin_service.update_fact_surgical(store, owner, fact_id, payload)

    if op == "permission":
        fact_id = _require_fact_id(payload, cli_fact_id)
        enabled = payload.get("enabled")
        expected_revision = payload.get("expectedRevision")
        operation_id = payload.get("operationId")
        rev = memory_admin_service.set_fact_permission(
            store,
            owner,
            fact_id,
            enabled=enabled,
            expected_revision=expected_revision,
            operation_id=operation_id,
        )
        return {
            "factId": fact_id,
            "revision": rev,
            "modelPermission": "allowed" if enabled else "blocked",
        }

    if op == "rollback":
        fact_id = _require_fact_id(payload, cli_fact_id)
        return memory_admin_service.rollback_fact(
            store,
            owner,
            fact_id,
            target_revision=payload.get("targetRevision"),
            expected_revision=payload.get("expectedRevision"),
            operation_id=payload.get("operationId"),
        )

    if op == "retract":
        fact_id = _require_fact_id(payload, cli_fact_id)
        return memory_admin_service.retract_fact(
            store,
            owner,
            fact_id,
            expected_revision=payload.get("expectedRevision"),
            operation_id=payload.get("operationId"),
        )

    if op == "purge":
        fact_id = _require_fact_id(payload, cli_fact_id)
        return memory_admin_service.purge_fact_cascade(
            store,
            owner,
            fact_id,
            expected_revision=payload.get("expectedRevision"),
            confirm_suffix=payload.get("confirmSuffix", ""),
        )

    if op == "pending-list":
        return {"items": memory_admin_service.list_pending_quarantine(store, owner)}

    if op == "pending-resolve":
        return memory_admin_service.resolve_pending_quarantine(store, owner, payload)

    raise ValueError(f"unsupported op: {op}")


def _map_exception(exc: Exception) -> tuple[int, str, Any]:
    if isinstance(exc, KeyError):
        return CODE_NOT_FOUND, "目标记忆或待审条目不存在", None
    if isinstance(exc, VersionConflict):
        return (
            CODE_CONFLICT,
            "记忆版本已更新，请刷新后重试",
            {"retryable": False, "recoveryAction": "refresh_then_retry"},
        )
    if isinstance(exc, PermissionDenied):
        return CODE_FORBIDDEN, str(exc) or "当前操作被权限规则拒绝", None
    if isinstance(exc, ValueError):
        return CODE_INVALID_PARAM, str(exc) or "参数校验未通过", None
    if isinstance(exc, (FileLockTimeoutError, StorageBusy)):
        return (
            CODE_NOT_READY,
            "记忆存储繁忙，请使用原请求重试",
            {"retryable": True, "recoveryAction": "retry_same_request"},
        )
    return CODE_NOT_READY, str(exc) or "记忆服务暂不可用", None


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, help="包含 foundation.sqlite3 的数据目录")
    parser.add_argument("--owner", required=True, help="目标记忆归属用户 ID")
    parser.add_argument("--op", required=True, choices=_VALID_OPS, help="外科操作类型")
    parser.add_argument("--payload-json", default=None, help="JSON 格式入参")
    parser.add_argument("--payload-stdin", action="store_true", help="从 stdin 读取 JSON 格式入参")
    parser.add_argument("--fact-id", default=None, help="可选 factId 兜底参数")
    parser.add_argument("--env-file", default=None, help="可选 .env 配置文件路径")
    parser.add_argument("--lock-timeout", type=float, default=5.0, help="排他文件锁等待秒数")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        owner = args.owner.strip()
        if not owner:
            raise ValueError("owner must be non-empty")
        payload = _load_payload(args)
        data_dir = Path(args.data_dir).resolve()
        data_dir.mkdir(parents=True, exist_ok=True)
        _hydrate_env_from_dotenv(data_dir, args.env_file)

        config = load_encryption_config()
        key_id = (os.getenv("FOUNDATION_KEY_ID", "primary-v1") or "primary-v1").strip()
        cipher = DomainCipher(config.key, key_id)

        lock_path = data_dir / "memory_surgeon.lock"
        db_path = data_dir / "foundation.sqlite3"
        with open(lock_path, "a+b") as lock_handle:
            acquire_file_lock(lock_handle.fileno(), exclusive=True, timeout=args.lock_timeout)
            try:
                store = MemoryStore(str(db_path), cipher)
                result = _dispatch(store, owner, args.op, payload, args.fact_id)
            finally:
                release_file_lock(lock_handle.fileno())

        _emit(CODE_OK, "ok", result)
        return 0
    except Exception as exc:
        code, message, data = _map_exception(exc)
        _emit(code, message, data)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
