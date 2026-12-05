"""Regression tests for cross-process-safe timeline transactions."""

from __future__ import annotations

import base64
import os
import sys
import tempfile
import threading
import multiprocessing
import stat
import time
import unittest
from unittest.mock import patch

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PACKAGE_ROOT = os.path.dirname(CURRENT_DIR)
if PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, PACKAGE_ROOT)

from services.chat_store.timeline_store import TimelineStore  # noqa: E402
from services.chat_store.file_lock import FileLockTimeoutError, acquire_file_lock, release_file_lock  # noqa: E402
from core.secure_storage import SecureJsonStore  # noqa: E402

TEST_KEY = base64.urlsafe_b64encode(b"7" * 32).decode().rstrip("=")
OTHER_KEY = base64.urlsafe_b64encode(b"9" * 32).decode().rstrip("=")


def _process_writer(path: str, prefix: str, count: int, key: str) -> None:
    """Spawn-safe worker: a distinct process performs full timeline transactions."""
    os.environ["DATA_ENC_KEY"] = key
    os.environ["DATA_AUTO_MIGRATE"] = "0"
    os.environ["DATA_BACKUP_ON_MIGRATE"] = "0"
    store = TimelineStore(path)
    for index in range(count):
        store.append([{"messageId": f"{prefix}-{index}"}])


class TimelineStoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "timeline.json")
        self.previous = os.environ.get("DATA_ENC_KEY")
        self.addCleanup(self._restore_key)
        os.environ["DATA_ENC_KEY"] = TEST_KEY

    def _restore_key(self):
        if self.previous is None:
            os.environ.pop("DATA_ENC_KEY", None)
        else:
            os.environ["DATA_ENC_KEY"] = self.previous

    def test_two_instances_concurrent_append_does_not_lose_data(self):
        stores = [TimelineStore(self.path), TimelineStore(self.path)]
        barrier = threading.Barrier(2)
        errors = []

        def writer(index):
            try:
                barrier.wait(timeout=5)
                for item in range(100):
                    stores[index].append([{"messageId": f"{index}-{item}"}])
            except Exception as exc:  # pragma: no cover - surfaced by assertion
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(index,)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(any(thread.is_alive() for thread in threads), "concurrent append hung")
        self.assertEqual(errors, [])
        snapshot = stores[0].snapshot()
        self.assertEqual(len(snapshot), 200)
        self.assertEqual(len({item["messageId"] for item in snapshot}), 200)

    def test_two_processes_concurrent_append_does_not_lose_data(self):
        context = multiprocessing.get_context("spawn")
        processes = [
            context.Process(target=_process_writer, args=(self.path, str(index), 40, TEST_KEY))
            for index in range(2)
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=60)
        self.assertFalse(any(process.is_alive() for process in processes), "process append hung")
        self.assertEqual([process.exitcode for process in processes], [0, 0])
        snapshot = TimelineStore(self.path).snapshot()
        self.assertEqual(len(snapshot), 80)
        self.assertEqual(len({item["messageId"] for item in snapshot}), 80)

    def test_append_trims_to_last_3000(self):
        store = TimelineStore(self.path)
        store.append([{"messageId": str(i)} for i in range(3050)])
        snapshot = store.snapshot()
        self.assertEqual(len(snapshot), 3000)
        self.assertEqual(snapshot[0]["messageId"], "50")
        self.assertEqual(snapshot[-1]["messageId"], "3049")

    def test_configured_capacity_preserves_existing_production_history(self):
        with patch.dict(os.environ, {"TIMELINE_MAX_ITEMS": "10000"}):
            store = TimelineStore(self.path)
            store.append([{"messageId": str(i)} for i in range(4226)])
            snapshot = store.snapshot()
            self.assertEqual(len(snapshot), 4226)
            self.assertEqual(snapshot[0]["messageId"], "0")
            self.assertEqual(TimelineStore(self.path, max_items=10).max_items, 10)
        for value in ("0", "-1", "bad"):
            with self.subTest(value=value), patch.dict(os.environ, {"TIMELINE_MAX_ITEMS": value}):
                with self.assertRaises(ValueError):
                    TimelineStore(self.path)
                self.assertEqual(TimelineStore(self.path, max_items=10).max_items, 10)

    def test_thread_lock_wait_is_bounded(self):
        store = TimelineStore(self.path, lock_timeout=0.05)
        entered, release = threading.Event(), threading.Event()

        def holder():
            with store._thread_lock:
                entered.set()
                release.wait(timeout=2)

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(entered.wait(timeout=1))
            started = time.monotonic()
            with self.assertRaises(FileLockTimeoutError):
                store.snapshot()
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            release.set()
            thread.join(timeout=3)

    def test_nonfinite_lock_timeouts_are_rejected(self):
        for timeout in (float("nan"), float("inf"), -1):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                TimelineStore(self.path, lock_timeout=timeout)

    def test_read_failure_does_not_overwrite_existing_file(self):
        SecureJsonStore(self.path, __import__("logging").getLogger(__name__)).save_strict([{"messageId": "old"}])
        with open(self.path, "rb") as handle:
            before = handle.read()
        os.environ["DATA_ENC_KEY"] = OTHER_KEY
        mismatched = TimelineStore(self.path)
        with self.assertRaises(Exception):
            mismatched.append([{"messageId": "new"}])
        with open(self.path, "rb") as handle:
            self.assertEqual(handle.read(), before)
        os.environ["DATA_ENC_KEY"] = TEST_KEY
        self.assertEqual(TimelineStore(self.path).snapshot(), [{"messageId": "old"}])

    def test_lock_timeout_is_bounded_and_lock_file_is_private(self):
        holder = TimelineStore(self.path, lock_timeout=1)
        holder.append([{"messageId": "seed"}])
        lock_fd = os.open(f"{self.path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        acquire_file_lock(lock_fd, exclusive=True)
        try:
            blocked = TimelineStore(self.path, lock_timeout=0.05)
            started = time.monotonic()
            with self.assertRaises(FileLockTimeoutError):
                blocked.append([{"messageId": "never-written"}])
            self.assertLess(time.monotonic() - started, 1.0)
        finally:
            release_file_lock(lock_fd)
            os.close(lock_fd)
        if os.name == "posix":
            mode = stat.S_IMODE(os.stat(f"{self.path}.lock").st_mode)
            self.assertEqual(mode, 0o600)
        self.assertEqual(holder.snapshot(), [{"messageId": "seed"}])


EXISTING_ITEMS = [
    {"messageId": f"old_{i}", "userId": "test_user", "role": "user", "content": f"历史消息 {i}", "timestamp": 1000 + i}
    for i in range(1, 4)
]
NEW_ITEMS = [
    {"messageId": "new_u", "userId": "test_user", "role": "user", "content": "新消息", "timestamp": 9001},
    {"messageId": "new_b", "userId": "test_user", "role": "bot", "content": "收到", "timestamp": 9002},
]


def _set_key(key: str) -> None:
    os.environ["DATA_ENC_KEY"] = key


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


class _TimelineHarness:
    """把某个模块的时间线文件/store 指向临时目录，并在结束后恢复。"""

    def __init__(self, module, file_attr: str, store_attr: str):
        self.module = module
        self.file_attr = file_attr
        self.store_attr = store_attr
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "timeline.json")
        self._prev_key = os.environ.get("DATA_ENC_KEY")

    def __enter__(self):
        self._orig_file = getattr(self.module, self.file_attr)
        self._orig_store = getattr(self.module, self.store_attr)
        setattr(self.module, self.file_attr, self.path)
        setattr(self.module, self.store_attr, SecureJsonStore(self.path, self.module.logger))
        return self

    def __exit__(self, *_exc):
        if self._prev_key is None:
            os.environ.pop("DATA_ENC_KEY", None)
        else:
            os.environ["DATA_ENC_KEY"] = self._prev_key
        setattr(self.module, self.file_attr, self._orig_file)
        setattr(self.module, self.store_attr, self._orig_store)
        self.tmp.cleanup()
        return False

    def seed(self, items, key: str = TEST_KEY) -> None:
        _set_key(key)
        setattr(self.module, self.store_attr, SecureJsonStore(self.path, self.module.logger))
        getattr(self.module, self.store_attr).save(items)

    def store_under(self, key: str):
        _set_key(key)
        store = SecureJsonStore(self.path, self.module.logger)
        setattr(self.module, self.store_attr, store)
        return store

    def load_under(self, key: str):
        _set_key(key)
        return SecureJsonStore(self.path, self.module.logger).load([])


class _AppendSafetyMixin:
    """一组断言：读失败时 append 必须整体放弃，文件一字节不动。"""

    module_name = ""
    append_name = ""
    file_attr = ""
    store_attr = ""

    @property
    def module(self):
        import importlib
        from support.runtime_fixture import ensure_ws_api_env

        ensure_ws_api_env()
        return importlib.import_module(self.module_name)

    def _append(self, items):
        import asyncio

        asyncio.run(getattr(self.module, self.append_name)(items))

    def test_append_aborts_when_decryption_fails(self):
        module = self.module
        with _TimelineHarness(module, self.file_attr, self.store_attr) as h:
            h.seed(EXISTING_ITEMS, TEST_KEY)
            before = _read_bytes(h.path)
            self.assertEqual(len(h.load_under(TEST_KEY)), 3)

            h.store_under(OTHER_KEY)
            with self.assertRaises(Exception):
                self._append(NEW_ITEMS)

            self.assertEqual(_read_bytes(h.path), before)
            restored = h.load_under(TEST_KEY)
            self.assertEqual([x["messageId"] for x in restored], ["old_1", "old_2", "old_3"])

    def test_append_aborts_when_file_is_corrupt(self):
        module = self.module
        with _TimelineHarness(module, self.file_attr, self.store_attr) as h:
            h.seed(EXISTING_ITEMS, TEST_KEY)
            with open(h.path, "w", encoding="utf-8") as f:
                f.write('{"ver": 1, "alg": "AESGCM", "nonce": "!!!", "ciphertext": "truncated')
            before = _read_bytes(h.path)

            h.store_under(TEST_KEY)
            with self.assertRaises(Exception):
                self._append(NEW_ITEMS)

            self.assertEqual(_read_bytes(h.path), before)

    def test_append_still_works_when_file_missing(self):
        module = self.module
        with _TimelineHarness(module, self.file_attr, self.store_attr) as h:
            h.store_under(TEST_KEY)
            self._append(NEW_ITEMS)
            items = h.load_under(TEST_KEY)
            self.assertEqual([x["messageId"] for x in items], ["new_u", "new_b"])

    def test_append_preserves_existing_items(self):
        module = self.module
        with _TimelineHarness(module, self.file_attr, self.store_attr) as h:
            h.seed(EXISTING_ITEMS, TEST_KEY)
            h.store_under(TEST_KEY)
            self._append(NEW_ITEMS)
            items = h.load_under(TEST_KEY)
            self.assertEqual(
                [x["messageId"] for x in items],
                ["old_1", "old_2", "old_3", "new_u", "new_b"],
            )


class WsApiChatTimelineSafetyTestCase(_AppendSafetyMixin, unittest.TestCase):
    module_name = "entrypoints.ws_api"
    append_name = "append_timeline"
    file_attr = "TIMELINE_FILE"
    store_attr = "timeline_store"


class WsApiMemoryTimelineSafetyTestCase(_AppendSafetyMixin, unittest.TestCase):
    module_name = "entrypoints.ws_api"
    append_name = "append_memory_timeline"
    file_attr = "MEMORY_TIMELINE_FILE"
    store_attr = "memory_timeline_store"


class HttpApiChatTimelineSafetyTestCase(_AppendSafetyMixin, unittest.TestCase):
    module_name = "entrypoints.http_api"
    append_name = "append_timeline"
    file_attr = "TIMELINE_FILE"
    store_attr = "timeline_store"


class HttpApiMemoryTimelineSafetyTestCase(_AppendSafetyMixin, unittest.TestCase):
    module_name = "entrypoints.http_api"
    append_name = "append_memory_timeline"
    file_attr = "MEMORY_TIMELINE_FILE"
    store_attr = "memory_timeline_store"


class StoreJsonCorruptionTestCase(unittest.TestCase):
    """Both read spellings reject corruption under FND-02."""

    def test_load_raises_on_json_error(self):
        import logging
        from core.secure_storage import DataCorruptionError

        with patch.dict(os.environ, {"DATA_ENC_KEY": TEST_KEY}):
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "x.json")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("not json at all")
                store = SecureJsonStore(path, logging.getLogger("test"))
                with self.assertRaises(DataCorruptionError):
                    store.load(["DEFAULT"])

    def test_load_strict_raises_on_json_error(self):
        import logging
        from core.secure_storage import DataCorruptionError

        with patch.dict(os.environ, {"DATA_ENC_KEY": TEST_KEY}):
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "x.json")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("not json at all")
                store = SecureJsonStore(path, logging.getLogger("test"))
                with self.assertRaises(DataCorruptionError):
                    store.load_strict(["DEFAULT"])


if __name__ == "__main__":
    unittest.main()
