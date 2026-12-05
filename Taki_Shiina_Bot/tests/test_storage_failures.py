"""F-A01: failed reads/writes must not become empty state or success."""
import base64
import json
import logging
import os
import threading
import time
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from core.secure_storage import (
    DataCorruptionError, DataDecryptError, DataReadError, DataWriteError,
    EncryptionConfig, SecureJsonStore, load_encryption_config,
)
from services.chat_store.history_store import HistoryStore
from services.memory.memory_service import MemoryService
from services.gamification.progress_store import ProgressStore
from services.chat_store.file_lock import FileLockTimeoutError, acquire_file_lock, release_file_lock


class StorageFailures(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = pathlib.Path(self.temp.name) / "store.json"
        self.store = SecureJsonStore(str(self.path), logging.getLogger(__name__), EncryptionConfig(b"x" * 32, False, False))

    def test_only_missing_file_returns_default(self):
        self.assertEqual(self.store.load({}), {})
        self.assertFalse(self.path.exists())
        self.path.write_text("{broken", encoding="utf-8")
        for mode in ("load", "load_strict"):
            with self.assertRaises(DataCorruptionError):
                getattr(self.store, mode)({})
        with self.assertRaises(DataCorruptionError):
            self.store.save({"replacement": True})
        self.assertEqual(self.path.read_text(), "{broken")

    def test_wrong_key_never_overwrites(self):
        self.store.save({"original": True})
        original = self.path.read_bytes()
        other = SecureJsonStore(str(self.path), logging.getLogger(__name__), EncryptionConfig(b"y" * 32, False, False))
        for operation in (lambda: other.load({}), lambda: other.save({})):
            with self.assertRaises(DataDecryptError):
                operation()
        self.assertEqual(self.path.read_bytes(), original)

    def test_invalid_envelopes_are_never_treated_as_plaintext(self):
        for payload in ({"ver": 2, "alg": "AESGCM", "nonce": "", "ciphertext": ""}, {"alg": "AESGCM"}, {"nonce": "%%"}, {"ver": 1}):
            self.path.write_text(json.dumps(payload))
            with self.assertRaises(DataCorruptionError):
                self.store.load({})
            with self.assertRaises(DataCorruptionError):
                self.store.save({})

    def test_io_errors_are_distinct_and_not_empty(self):
        with patch("core.secure_storage.open", side_effect=PermissionError("synthetic private path")):
            with self.assertRaises(DataReadError) as raised:
                self.store.load({})
        self.assertNotIn("private", str(raised.exception))

    def test_failed_replace_and_fsync_preserve_original_and_remove_temp(self):
        self.store.save({"original": True})
        original = self.path.read_bytes()
        for target in ("core.secure_storage.os.replace", "core.secure_storage.os.fsync"):
            with patch(target, side_effect=OSError("synthetic disk failure")):
                with self.assertRaises(DataWriteError):
                    self.store.save({"replacement": True})
            self.assertEqual(self.path.read_bytes(), original)
            self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_invalid_root_is_rejected(self):
        self.store.save([])
        with self.assertRaises(DataCorruptionError):
            self.store.load({})

    def test_history_and_memory_propagate_failure_and_keep_memory_state(self):
        key = base64.urlsafe_b64encode(b"x" * 32).decode()
        with patch.dict("os.environ", {"DATA_ENC_KEY": key, "DATA_AUTO_MIGRATE": "0"}):
            history = HistoryStore(str(self.path))
            self.path.write_text("broken")
            with self.assertRaises(DataCorruptionError):
                history.load()
            memory_path = pathlib.Path(self.temp.name) / "user_memories.json"
            memory_path.write_text("broken")
            with self.assertRaises(DataCorruptionError):
                MemoryService(self.temp.name)
            memory_path.unlink()
            memory = MemoryService(self.temp.name)
            with patch.object(memory.store, "save_strict", side_effect=DataWriteError("disk")):
                with self.assertRaises(DataWriteError):
                    memory.update_profile("owner", "synthetic statement")
            self.assertEqual(memory.data, {})

    def test_progress_invalid_version_and_fields_do_not_reset_state(self):
        key = base64.urlsafe_b64encode(b"x" * 32).decode()
        with patch.dict("os.environ", {"DATA_ENC_KEY": key, "DATA_AUTO_MIGRATE": "0"}):
            progress = ProgressStore(str(self.path), logging.getLogger(__name__))
            for payload in ({"version": 999}, {"meta": []}):
                self.path.write_text(json.dumps(payload))
                original = self.path.read_bytes()
                with self.assertRaises(DataCorruptionError):
                    with progress.transaction():
                        pass
                self.assertEqual(self.path.read_bytes(), original)

    def test_progress_lock_timeout_is_bounded_and_does_not_write(self):
        key = base64.urlsafe_b64encode(b"x" * 32).decode()
        with patch.dict("os.environ", {"DATA_ENC_KEY": key, "DATA_AUTO_MIGRATE": "0"}):
            progress = ProgressStore(str(self.path), logging.getLogger(__name__), lock_timeout=0.05)
            fd = os.open(progress._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                acquire_file_lock(fd, exclusive=True, timeout=1)
                for operation in (progress.snapshot, lambda: self._transaction(progress)):
                    start = time.monotonic()
                    with self.assertRaises(FileLockTimeoutError):
                        operation()
                    self.assertLess(time.monotonic() - start, 0.5)
                self.assertFalse(self.path.exists())
            finally:
                release_file_lock(fd)
                os.close(fd)
            held, release = threading.Event(), threading.Event()
            def hold():
                with progress._thread_lock:
                    held.set()
                    release.wait(2)
            holder = threading.Thread(target=hold)
            holder.start()
            try:
                self.assertTrue(held.wait(1))
                with self.assertRaises(FileLockTimeoutError):
                    progress.snapshot()
            finally:
                release.set()
                holder.join(2)
            with progress.transaction() as data:
                self.assertIsInstance(data, dict)

    @staticmethod
    def _transaction(progress):
        with progress.transaction():
            pass

    def test_hex_key_configuration(self):
        with patch.dict("os.environ", {"DATA_ENC_KEY": (b"x" * 32).hex()}):
            self.assertEqual(load_encryption_config().key, b"x" * 32)


class TestHistoryStore(unittest.TestCase):
    def setUp(self):
        test_key = base64.urlsafe_b64encode(b"0" * 32).decode("utf-8").rstrip("=")
        self._old_key = os.environ.get("DATA_ENC_KEY")
        self._old_auto = os.environ.get("DATA_AUTO_MIGRATE")
        self._old_backup = os.environ.get("DATA_BACKUP_ON_MIGRATE")
        os.environ["DATA_ENC_KEY"] = test_key
        os.environ["DATA_AUTO_MIGRATE"] = "0"
        os.environ["DATA_BACKUP_ON_MIGRATE"] = "0"

    def tearDown(self):
        for name, old in (
            ("DATA_ENC_KEY", self._old_key),
            ("DATA_AUTO_MIGRATE", self._old_auto),
            ("DATA_BACKUP_ON_MIGRATE", self._old_backup),
        ):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old

    def test_load_returns_empty_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            history_file = os.path.join(tmp_dir, "chat_history.json")
            store = HistoryStore(history_file)
            self.assertEqual(store.load(), {})

    def test_save_and_load_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            history_file = os.path.join(tmp_dir, "chat_history.json")
            store = HistoryStore(history_file)
            payload = {
                "123": [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "hello"},
                ]
            }
            store.save(payload)
            loaded = store.load()
            self.assertEqual(loaded, payload)


class LegacyMigrationTests(unittest.TestCase):
    """Isolated PRD-06 R01/R02 migration and recovery rehearsal with synthetic data."""

    def test_authorized_legacy_memories_are_recallable_and_revocable(self):
        import sqlite3
        from contextlib import closing
        from pathlib import Path
        from services.chat_store.domain_cipher import DomainCipher
        from services.memory.legacy_migration import migrate_file
        from services.memory.memory_policy import eligible
        from services.reliable_chat_store import ReliableChatStore

        with tempfile.TemporaryDirectory(prefix="tks-legacy-approved-") as folder:
            source, target = Path(folder) / "legacy.json", Path(folder) / "new.sqlite3"
            key = b"m" * 32
            SecureJsonStore(
                str(source),
                logging.getLogger(__name__),
                EncryptionConfig(key, auto_migrate=False, backup_on_migrate=False),
            ).save_strict(
                {
                    "owner": ["[2026-08-01] 喜欢咖啡", "[2026-08-01] 喜欢咖啡"],
                    "other": ["[2026-08-01] 喜欢咖啡"],
                }
            )
            first = migrate_file(str(source), str(target), key, allow_unverified=True)
            again = migrate_file(str(source), str(target), key, allow_unverified=True)
            self.assertEqual((first["created"], first["checked"], again["created"]), (3, 3, 0))
            store = ReliableChatStore(str(target), DomainCipher(key))
            with closing(sqlite3.connect(target)) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            refs = store.select_memories("owner", "咖啡")
            self.assertEqual(len(refs), 2)
            self.assertEqual(len(store.select_memories("other", "咖啡")), 1)
            for ref in refs:
                data = store.read_fact("owner", ref["fact_id"], for_model=True)["data"]
                self.assertEqual((data["weight"], data["stage"], data["truth_status"]), (6, "formal", "pending"))
                self.assertTrue(data["legacy_use_approved"])
                self.assertIsNone(data["first_recorded_at"])
                self.assertTrue(ref["source"].startswith("legacy/unverified/"))
                self.assertFalse(eligible({**data, "legacy_use_approved": False}, store.clock()))
            selected = refs[0]["fact_id"]
            store.set_permission("owner", selected, enabled=False, expected_revision=1)
            self.assertEqual(store.select_memories("owner", "咖啡"), [])
            self.assertTrue(all(not store.fact_detail("owner", ref["fact_id"])["enabled"] for ref in refs))
            self.assertEqual(len(store.select_memories("other", "咖啡")), 1)
            with self.assertRaises(ValueError):
                migrate_file(str(source), str(target), key, allow_unverified=True)
            store.set_permission("owner", selected, enabled=True, expected_revision=2)
            self.assertEqual([ref["fact_id"] for ref in store.select_memories("owner", "咖啡")], [selected])

    def test_repeatable_pending_import_and_permission_fenced_restore(self):
        from pathlib import Path
        from services.chat_store.domain_cipher import DomainCipher
        from services.chat_store.foundation_store import PermissionDenied
        from services.memory.legacy_migration import migrate_file
        from services.reliable_chat_store import ReliableChatStore

        with tempfile.TemporaryDirectory(prefix="tks-legacy-rehearsal-") as folder:
            source = Path(folder) / "legacy.json"
            target = Path(folder) / "new.sqlite3"
            key = b"m" * 32
            source_store = SecureJsonStore(
                str(source),
                logging.getLogger(__name__),
                EncryptionConfig(key, auto_migrate=False, backup_on_migrate=False),
            )
            source_store.save_strict({"owner": ["[2026-08-01] 喜欢咖啡", "[2026-08-01] 喜欢咖啡"]})

            first = migrate_file(str(source), str(target), key)
            again = migrate_file(str(source), str(target), key)
            self.assertEqual((first["created"], first["checked"]), (2, 2))
            self.assertEqual((again["created"], again["checked"]), (0, 2))
            self.assertEqual(first["audit_sha256"], again["audit_sha256"])
            store = ReliableChatStore(str(target), DomainCipher(key))
            page = store.fact_page("owner")
            ids = {item["factId"] for item in page["items"]}
            self.assertEqual(len(ids), 2)
            self.assertTrue(
                all(
                    item["enabled"] is False and item["score"] == 0 and item["stage"] == "candidate"
                    for item in page["items"]
                )
            )
            self.assertTrue(
                all(store.fact_detail("owner", fact_id)["content"] == "[2026-08-01] 喜欢咖啡" for fact_id in ids)
            )

            backup = Path(folder) / "backup.sqlite3"
            authority_head = store.change_head()
            store.backup(str(backup))
            restored = ReliableChatStore(str(backup), DomainCipher(key))
            with self.assertRaises(PermissionDenied):
                restored.fact_detail("owner", next(iter(ids)))
            with self.assertRaises(PermissionDenied):
                restored.verify_restored_permissions(authority_head + 1)
            restored.verify_restored_permissions(authority_head)
            self.assertEqual(restored.change_head(), authority_head)
            self.assertTrue(all(restored.fact_detail("owner", fact_id)["enabled"] is False for fact_id in ids))


if __name__ == "__main__":
    unittest.main()
