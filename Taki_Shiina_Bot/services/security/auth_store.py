from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
import math
import os
import secrets
import stat
import tempfile
import threading
import time

DEFAULT_MAX_DEVICES = 4
DEFAULT_LOGIN_MAX_FAILURES = 5
DEFAULT_LOGIN_COOLDOWN_SECONDS = 60
DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS = 300.0
_MAX_RATE_LIMIT_TRACKED_KEYS = 4096


class DeviceLimitError(RuntimeError):
    pass


class InvalidTokenError(RuntimeError):
    pass


class AuthRateLimitError(RuntimeError):
    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__(f"too many failed login attempts, retry after {self.retry_after_seconds}s")


@dataclass
class _LoginAttemptState:
    failures: int = 0
    first_failure_at: float = 0.0
    last_failure_at: float = 0.0
    locked_until: float = 0.0


class LoginRateLimiter:
    def __init__(
        self,
        *,
        window_seconds: float = DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS,
        max_entries: int = _MAX_RATE_LIMIT_TRACKED_KEYS,
    ):
        self._window_seconds = window_seconds
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: dict[str, _LoginAttemptState] = {}

    @staticmethod
    def _normalize_key(client_key: str) -> str:
        return (client_key or "").strip() or "unknown"

    def _is_expired(self, state: _LoginAttemptState, now: float) -> bool:
        if state.locked_until > now:
            return False
        if state.locked_until > 0:
            return True
        return state.first_failure_at > 0 and (now - state.first_failure_at) >= self._window_seconds

    def _prune_locked(self, now: float) -> None:
        stale = [k for k, st in self._entries.items() if self._is_expired(st, now)]
        for k in stale:
            self._entries.pop(k, None)
        while len(self._entries) >= self._max_entries:
            oldest_key = min(
                self._entries.items(),
                key=lambda item: (item[1].locked_until, item[1].last_failure_at),
            )[0]
            self._entries.pop(oldest_key, None)

    def check_allowed(self, client_key: str) -> None:
        key = self._normalize_key(client_key)
        now = time.monotonic()
        with self._lock:
            state = self._entries.get(key)
            if state is None:
                return
            if state.locked_until > now:
                raise AuthRateLimitError(max(1, math.ceil(state.locked_until - now)))
            if self._is_expired(state, now):
                self._entries.pop(key, None)

    def record_failure(self, client_key: str, *, max_failures: int, cooldown_seconds: int) -> None:
        key = self._normalize_key(client_key)
        now = time.monotonic()
        threshold = max(1, int(max_failures))
        cooldown = max(1, int(cooldown_seconds))
        with self._lock:
            state = self._entries.get(key)
            if state is None or self._is_expired(state, now):
                if key not in self._entries and len(self._entries) >= self._max_entries:
                    self._prune_locked(now)
                state = _LoginAttemptState(failures=0, first_failure_at=now, last_failure_at=now)
                self._entries[key] = state
            state.failures += 1
            state.last_failure_at = now
            if state.failures >= threshold:
                state.locked_until = now + cooldown

    def record_success(self, client_key: str) -> None:
        key = self._normalize_key(client_key)
        with self._lock:
            self._entries.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()


LOGIN_RATE_LIMITER = LoginRateLimiter()


def reset_login_rate_limiter() -> None:
    LOGIN_RATE_LIMITER.reset()


class RefreshTokenStore:
    def __init__(self, path: str, max_devices: int = DEFAULT_MAX_DEVICES):
        self.path = path
        self.max_devices = max_devices
        self._lock = threading.Lock()

    def _load(self) -> dict:
        if not os.path.exists(self.path):
            return {"version": 1, "tokens": []}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {"version": 1, "tokens": []}
            data.setdefault("tokens", [])
            return data
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            return {"version": 1, "tokens": []}

    def _save(self, data: dict) -> None:
        target_path = os.path.realpath(self.path)
        target_dir = os.path.dirname(target_path) or "."
        os.makedirs(target_dir, exist_ok=True)
        mode = 0o600
        with suppress(OSError):
            mode = stat.S_IMODE(os.stat(target_path).st_mode)
        fd, tmp_path = tempfile.mkstemp(prefix=".refresh_tokens.", suffix=".tmp", dir=target_dir)
        replaced = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                fd = -1
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            with suppress(OSError):
                os.chmod(tmp_path, mode)
            os.replace(tmp_path, target_path)
            replaced = True
        finally:
            if fd >= 0:
                with suppress(OSError):
                    os.close(fd)
            if not replaced:
                with suppress(OSError):
                    os.unlink(tmp_path)

    def _hash_token(self, token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _prune_expired(self, data: dict, now_ms: int) -> None:
        data["tokens"] = [
            entry for entry in data.get("tokens", []) if int(entry.get("expiresAt", 0)) > now_ms
        ]

    def issue(self, user_id: str, device_id: str, ttl_seconds: int) -> str:
        now_ms = int(time.time() * 1000)
        with self._lock:
            data = self._load()
            self._prune_expired(data, now_ms)

            active_devices = {
                entry.get("deviceId")
                for entry in data.get("tokens", [])
                if entry.get("userId") == user_id
            }
            if device_id not in active_devices and self.max_devices > 0:
                while len(active_devices) >= self.max_devices:
                    oldest = min(
                        (e for e in data["tokens"] if e.get("userId") == user_id),
                        key=lambda e: int(e.get("issuedAt", 0)),
                        default=None,
                    )
                    if oldest is None:
                        break
                    data["tokens"].remove(oldest)
                    active_devices = {
                        entry.get("deviceId")
                        for entry in data.get("tokens", [])
                        if entry.get("userId") == user_id
                    }

            data["tokens"] = [
                entry
                for entry in data.get("tokens", [])
                if not (entry.get("userId") == user_id and entry.get("deviceId") == device_id)
            ]

            refresh_token = secrets.token_urlsafe(48)
            data["tokens"].append(
                {
                    "tokenHash": self._hash_token(refresh_token),
                    "userId": user_id,
                    "deviceId": device_id,
                    "issuedAt": now_ms,
                    "expiresAt": now_ms + max(1, int(ttl_seconds)) * 1000,
                }
            )
            self._save(data)
            return refresh_token

    def rotate(self, refresh_token: str, ttl_seconds: int) -> tuple[str, str, str]:
        now_ms = int(time.time() * 1000)
        token_hash = self._hash_token(refresh_token)
        with self._lock:
            data = self._load()
            self._prune_expired(data, now_ms)
            entry = next(
                (item for item in data.get("tokens", []) if item.get("tokenHash") == token_hash),
                None,
            )
            if not entry:
                raise InvalidTokenError("refresh token invalid or expired")

            user_id = str(entry.get("userId") or "")
            device_id = str(entry.get("deviceId") or "")
            if not user_id or not device_id:
                raise InvalidTokenError("refresh token invalid")

            data["tokens"] = [
                item for item in data.get("tokens", []) if item.get("tokenHash") != token_hash
            ]

            new_refresh = secrets.token_urlsafe(48)
            data["tokens"].append(
                {
                    "tokenHash": self._hash_token(new_refresh),
                    "userId": user_id,
                    "deviceId": device_id,
                    "issuedAt": now_ms,
                    "expiresAt": now_ms + max(1, int(ttl_seconds)) * 1000,
                }
            )
            self._save(data)
            return user_id, device_id, new_refresh
