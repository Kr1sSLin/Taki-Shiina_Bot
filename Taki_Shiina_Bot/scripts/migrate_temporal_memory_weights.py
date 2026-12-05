"""预览旧时间规则权重；仅在提供已批准的预览文件时写入。"""
import argparse
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import sys
import time

_PACKAGE_DIR = str(Path(__file__).resolve().parents[1])
if _PACKAGE_DIR not in sys.path:
    sys.path.insert(0, _PACKAGE_DIR)

from core.secure_storage import load_encryption_config
from services.chat_store.domain_cipher import DomainCipher
from services.reliable_chat_store import ReliableChatStore
from services.memory.temporal_weight_migration import apply_preview, preview


class MigrationStore(ReliableChatStore):
    # 不运行服务初始化，预览连接使用 SQLite 只读模式。
    def __init__(self, database, key, *, apply):
        self.path = database.resolve(strict=True)
        self.cipher = DomainCipher(key)
        self.clock = time.time
        self.mode = "rw" if apply else "ro"

    @contextmanager
    def _transaction(self, *, write=True):
        with closing(sqlite3.connect(self.path.as_uri() + f"?mode={self.mode}", uri=True)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--apply-preview", type=Path)
    args = parser.parse_args()
    store = MigrationStore(args.database, load_encryption_config().key, apply=args.apply_preview is not None)
    if args.apply_preview:
        report = json.loads(args.apply_preview.read_text(encoding="utf-8-sig"))
        if report["owner"] != args.owner or report["database"] != str(store.path):
            parser.error("预览绑定到同一账户及数据库路径")
        report = apply_preview(store, args.owner, report["facts"])
    else:
        report = {"owner": args.owner, "database": str(store.path), "facts": preview(store, args.owner)}
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
