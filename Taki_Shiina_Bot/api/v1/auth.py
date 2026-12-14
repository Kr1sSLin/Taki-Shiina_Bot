from __future__ import annotations

from dataclasses import dataclass
import hmac
import ipaddress
import os
import threading
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

try:
    from ...core.auth_utils import DeviceEntry, create_access_token, parse_device_tokens, verify_password
    from ...services.security.auth_store import (
        DEFAULT_LOGIN_COOLDOWN_SECONDS,
        DEFAULT_LOGIN_MAX_FAILURES,
        DEFAULT_MAX_DEVICES,
        AuthRateLimitError,
        DeviceLimitError,
        InvalidTokenError,
        LOGIN_RATE_LIMITER,
        RefreshTokenStore,
    )
except ImportError:
    from core.auth_utils import DeviceEntry, create_access_token, parse_device_tokens, verify_password
    from services.security.auth_store import (
        DEFAULT_LOGIN_COOLDOWN_SECONDS,
        DEFAULT_LOGIN_MAX_FAILURES,
        DEFAULT_MAX_DEVICES,
        AuthRateLimitError,
        DeviceLimitError,
        InvalidTokenError,
        LOGIN_RATE_LIMITER,
        RefreshTokenStore,
    )

router = APIRouter()

_base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_store_lock = threading.Lock()
_store_cache: dict[tuple[str, int], RefreshTokenStore] = {}
_TRUSTED_LOOPBACK_PEERS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


@dataclass(frozen=True)
class _RuntimeAuthConfig:
    username: str
    default_user_id: str
    password_hash: str
    password_salt: str
    password_plain: str
    jwt_secret: str
    access_ttl_minutes: int
    refresh_ttl_days: int
    max_devices: int
    login_max_failures: int
    login_cooldown_seconds: int
    device_allowlist: dict[str, DeviceEntry]
    store: RefreshTokenStore


def _is_trusted_loopback_peer(host: str) -> bool:
    normalized = (host or "").strip().lower()
    if not normalized:
        return False
    if normalized in _TRUSTED_LOOPBACK_PEERS:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _resolve_login_client_key(request: Request) -> str:
    peer_host = ((request.client.host if request.client is not None else "") or "").strip()
    if _is_trusted_loopback_peer(peer_host):
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip:
            return f"proxy:{real_ip}"
        forwarded_for = (request.headers.get("x-forwarded-for") or "").strip()
        if forwarded_for:
            first_hop = forwarded_for.split(",", 1)[0].strip()
            if first_hop:
                return f"proxy:{first_hop}"
        return f"loopback:{peer_host or 'local'}"
    return f"direct:{peer_host or 'unknown'}"


def _parse_int_env(name: str, default: int, *, min_value: int, errors: list[str] | None = None) -> int:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        if errors is not None:
            errors.append(name)
        return default
    if val < min_value:
        if errors is not None:
            errors.append(name)
        return default
    return val


def _get_refresh_store(path: str, max_devices: int) -> RefreshTokenStore:
    key = (os.path.abspath(path), max_devices)
    with _store_lock:
        store = _store_cache.get(key)
        if store is None:
            store = RefreshTokenStore(path=key[0], max_devices=max_devices)
            _store_cache[key] = store
        return store


def _load_runtime_auth() -> _RuntimeAuthConfig:
    errors: list[str] = []
    username = (os.getenv("AUTH_USERNAME", "") or "").strip()
    auth_user_id = (os.getenv("AUTH_USER_ID", "") or "").strip()
    password_hash = (os.getenv("AUTH_PASSWORD_HASH", "") or "").strip()
    password_salt = (os.getenv("AUTH_PASSWORD_SALT", "") or "").strip()
    password_plain = (os.getenv("AUTH_PASSWORD", "") or "").strip()
    jwt_secret = (os.getenv("AUTH_JWT_SECRET", "") or "").strip()

    access_ttl_minutes = _parse_int_env("AUTH_ACCESS_TTL_MINUTES", 15, min_value=1, errors=errors)
    refresh_ttl_days = _parse_int_env("AUTH_REFRESH_TTL_DAYS", 30, min_value=1, errors=errors)
    max_devices = _parse_int_env("AUTH_MAX_DEVICES", DEFAULT_MAX_DEVICES, min_value=0, errors=errors)
    login_max_failures = _parse_int_env("AUTH_LOGIN_MAX_FAILURES", DEFAULT_LOGIN_MAX_FAILURES, min_value=1)
    login_cooldown_seconds = _parse_int_env("AUTH_LOGIN_COOLDOWN_SECONDS", DEFAULT_LOGIN_COOLDOWN_SECONDS, min_value=1)

    app_user_id = (os.getenv("APP_USER_ID", "default-user") or "").strip() or "default-user"
    default_user_id = auth_user_id or username or app_user_id

    bot_device_tokens = (os.getenv("BOT_DEVICE_TOKENS", "") or "").strip()
    device_allowlist: dict[str, DeviceEntry] = {}
    try:
        _, device_allowlist = parse_device_tokens(bot_device_tokens, default_user_id, max_devices=max_devices)
        if bot_device_tokens and not device_allowlist:
            raise ValueError("BOT_DEVICE_TOKENS 为空")
    except ValueError as exc:
        errors.append(f"BOT_DEVICE_TOKENS({exc})")

    if not jwt_secret:
        errors.append("AUTH_JWT_SECRET")
    if not username:
        errors.append("AUTH_USERNAME")
    if not ((password_hash and password_salt) or password_plain):
        errors.append("AUTH_PASSWORD_HASH/AUTH_PASSWORD_SALT 或 AUTH_PASSWORD")
    if errors:
        raise HTTPException(status_code=500, detail={"code": 50001, "message": f"Auth config invalid: {', '.join(errors)}"})

    raw_data_dir = (os.getenv("BOT_DATA_DIR", "") or "").strip()
    data_dir = os.path.abspath(raw_data_dir) if raw_data_dir else _base_dir
    token_path = os.path.join(data_dir, "refresh_tokens.json")

    return _RuntimeAuthConfig(
        username=username,
        default_user_id=default_user_id,
        password_hash=password_hash,
        password_salt=password_salt,
        password_plain=password_plain,
        jwt_secret=jwt_secret,
        access_ttl_minutes=access_ttl_minutes,
        refresh_ttl_days=refresh_ttl_days,
        max_devices=max_devices,
        login_max_failures=login_max_failures,
        login_cooldown_seconds=login_cooldown_seconds,
        device_allowlist=device_allowlist,
        store=_get_refresh_store(token_path, max_devices),
    )


def _verify_credentials_constant_time(cfg: _RuntimeAuthConfig, username: str, password: str) -> bool:
    username_ok = hmac.compare_digest(username.encode("utf-8"), cfg.username.encode("utf-8"))
    if cfg.password_hash and cfg.password_salt:
        password_ok = verify_password(password, cfg.password_salt, cfg.password_hash)
    else:
        password_ok = hmac.compare_digest(password.encode("utf-8"), cfg.password_plain.encode("utf-8"))
    return bool(username_ok and password_ok)


class LoginReq(BaseModel):
    username: str
    password: str
    deviceId: str | None = None


class RefreshReq(BaseModel):
    refreshToken: str


@router.post("/auth/login")
def login(body: LoginReq, request: Request):
    username = (body.username or "").strip()
    password = body.password or ""
    if not username or not password:
        raise HTTPException(status_code=400, detail={"code": 40001, "message": "username/password required"})

    cfg = _load_runtime_auth()
    client_key = _resolve_login_client_key(request)
    try:
        LOGIN_RATE_LIMITER.check_allowed(client_key)
    except AuthRateLimitError as exc:
        raise HTTPException(
            status_code=429,
            detail={"code": 42901, "message": "too many failed login attempts, please retry later"},
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc

    if not _verify_credentials_constant_time(cfg, username, password):
        LOGIN_RATE_LIMITER.record_failure(
            client_key,
            max_failures=cfg.login_max_failures,
            cooldown_seconds=cfg.login_cooldown_seconds,
        )
        raise HTTPException(status_code=401, detail={"code": 40101, "message": "invalid credentials"})

    LOGIN_RATE_LIMITER.record_success(client_key)

    device_id = (body.deviceId or "").strip() or f"device_{uuid.uuid4().hex}"
    if cfg.device_allowlist and device_id not in cfg.device_allowlist:
        raise HTTPException(status_code=403, detail={"code": 40301, "message": "device not allowed"})

    try:
        refresh_token = cfg.store.issue(
            user_id=cfg.default_user_id,
            device_id=device_id,
            ttl_seconds=cfg.refresh_ttl_days * 24 * 3600,
        )
    except DeviceLimitError as exc:
        raise HTTPException(status_code=403, detail={"code": 40302, "message": "device limit reached"}) from exc

    access_token = create_access_token(
        user_id=cfg.default_user_id,
        device_id=device_id,
        secret=cfg.jwt_secret,
        expires_in_seconds=cfg.access_ttl_minutes * 60,
    )

    return {
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "tokenType": "Bearer",
        "expiresIn": cfg.access_ttl_minutes * 60,
        "userId": cfg.default_user_id,
        "deviceId": device_id,
    }


@router.post("/auth/refresh")
def refresh(body: RefreshReq):
    refresh_token = (body.refreshToken or "").strip()
    if not refresh_token:
        raise HTTPException(status_code=400, detail={"code": 40002, "message": "refreshToken required"})

    cfg = _load_runtime_auth()
    try:
        user_id, device_id, new_refresh = cfg.store.rotate(
            refresh_token=refresh_token,
            ttl_seconds=cfg.refresh_ttl_days * 24 * 3600,
        )
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail={"code": 40102, "message": "refresh token invalid"}) from exc

    if cfg.device_allowlist and device_id not in cfg.device_allowlist:
        raise HTTPException(status_code=403, detail={"code": 40301, "message": "device not allowed"})

    access_token = create_access_token(
        user_id=user_id,
        device_id=device_id,
        secret=cfg.jwt_secret,
        expires_in_seconds=cfg.access_ttl_minutes * 60,
    )

    return {
        "accessToken": access_token,
        "refreshToken": new_refresh,
        "tokenType": "Bearer",
        "expiresIn": cfg.access_ttl_minutes * 60,
        "userId": user_id,
        "deviceId": device_id,
    }
