"""Zero-dependency cross-platform protocol contract gate (FR-R4-03 / FR-R4-04 / AC-P4-03).

Validates consistency between the frozen golden truth
(`design/foundation-protocol-samples.json` `crossPlatformConstants` and
`design/foundation-contracts.md` section 10) and Python/Android/Linux/Windows sources:
1) Heartbeat interval `25_000ms` & backend ping/pong `pingTimestamp` echo;
2) Client streaming watchdog timeout `150_000ms`;
3) Image budget (`3` images / `20 MiB` single / `14,000,000 B` inline / `24 MiB` desktop / JPEG+PNG);
4) History cursor reset code `40910` (`cursor_reset_required`);
5) History day separator `"──── 新的一天 ────"`;
6) Semantic notification IDs `1002`..`1008` (7-key exact match across Android/Linux/Windows);
7) Recovery action enums (server 5-action full set & 3-client 4-action mapping set);
8) OQ-3 platform-divergent reconnect/refresh send contract:
   - Android: `OutboundMessageQueue` stages sends and flushes with the same `requestId`;
   - Linux: `chat-service.ts` rejects disconnected sends with `NOT_CONNECTED`;
   - Windows: `ChatService*.cs` rejects via `!_wss.IsConnected` and `NoticeNotConnected = "chat.notConnected"`;
9) HTTP long timeouts `130_000ms` for `/interaction/send` and `/chat` across docs/Android/Linux/Windows.
"""

from __future__ import annotations

import argparse, ast, json, re, sys
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_JSON_REL = "design/foundation-protocol-samples.json"
GOLDEN_DOC_REL = "design/foundation-contracts.md"

_ANDROID_WS = "TKS_Bot_Android/core/network/src/main/java/com/krisslin/androidaiassistant/core/network/ws/OkHttpBotWebSocketClient.kt"
_ANDROID_TIMEOUT = "TKS_Bot_Android/core/network/src/main/java/com/krisslin/androidaiassistant/core/network/InteractionTimeoutInterceptor.kt"
_ANDROID_CHAT = "TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat"
_ANDROID_NOTIF = "TKS_Bot_Android/core/push/src/main/java/com/krisslin/androidaiassistant/core/push/AppNotifier.kt"
_LINUX_LEVELS = "TKS_Bot_Linux/src/shared/levels.ts"
_WIN_CONSTS = "TKS_Bot_Windows/TKSDesktop/Contracts/ProtocolConstants.cs"

_INT_TOKEN_RE = re.compile(r"^[0-9][0-9_]*[lLuU]{0,2}$")
_MIME_STR_RE = re.compile(r"""['"](image/[a-z0-9.+-]+)['"]""")
_QUOTED_STR_RE = re.compile(r"""['"]([^'"]+)['"]""")


def _read_text(root: Path, rel: str, errors: list[str]) -> str | None:
    path = root / rel
    if not path.is_file():
        errors.append(f"missing file: {rel}")
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        errors.append(f"cannot read {rel}: {exc}")
        return None


def _parse_py(root: Path, rel: str, errors: list[str]) -> ast.Module | None:
    text = _read_text(root, rel, errors)
    if text is None:
        return None
    try:
        return ast.parse(text, filename=rel)
    except SyntaxError as exc:
        errors.append(f"python syntax error in {rel}: {exc}")
        return None


def _eval_int_expr(expr: str) -> int | None:
    cleaned = re.sub(r"//.*$", "", expr).strip()
    if not cleaned:
        return None
    product = 1
    for part in cleaned.split("*"):
        token = part.strip()
        if not _INT_TOKEN_RE.match(token) or not (digits := token.rstrip("lLuU").replace("_", "")):
            return None
        product *= int(digits)
    return product


def _eval_ast_int(node: ast.AST | None) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        left, right = _eval_ast_int(node.left), _eval_ast_int(node.right)
        return (left * right) if (left is not None and right is not None) else None
    return None


def _py_top_const(tree: ast.Module | None, name: str) -> ast.AST | None:
    for node in tree.body if tree else ():
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return node.value
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            return node.value
    return None


def _py_getenv_defaults(tree: ast.Module | None) -> dict[str, str]:
    defaults: dict[str, str] = {}
    for node in ast.walk(tree) if tree else ():
        if not isinstance(node, ast.Call) or len(node.args) < 2:
            continue
        is_getenv = (isinstance(node.func, ast.Attribute) and node.func.attr == "getenv") or (isinstance(node.func, ast.Name) and node.func.id == "getenv")
        key, default = node.args[0], node.args[1]
        if is_getenv and isinstance(key, ast.Constant) and isinstance(key.value, str) and isinstance(default, ast.Constant) and isinstance(default.value, str):
            defaults[key.value] = default.value
    return defaults


def _py_expr_strings(node: ast.AST | None) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        return _py_expr_strings(node.body) | _py_expr_strings(node.orelse)
    return set()


def _py_func_return_strings(tree: ast.Module | None, func_name: str) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            for child in ast.walk(node):
                if isinstance(child, ast.Return):
                    found |= _py_expr_strings(child.value)
    return found


def _extract_ts_protocol(text: str | None) -> str | None:
    match = re.search(r"export\s+const\s+PROTOCOL\s*=\s*\{(.*?)\}\s*as\s+const", text, re.S) if text else None
    return match.group(1) if match else None


def _regex_int(text: str | None, pattern: str) -> int | None:
    match = re.search(pattern, text, re.S) if text else None
    return _eval_int_expr(match.group(1)) if match else None


def _ts_proto_int(proto: str | None, key: str) -> int | None:
    return _regex_int(proto, rf"\b{re.escape(key)}\s*:\s*([^,\n]+)")


def _cs_const_int(text: str | None, name: str) -> int | None:
    return _regex_int(text, rf"\bconst\s+(?:int|long)\s+{re.escape(name)}\s*=\s*([^;]+);")


def _expect_eq(errors: list[str], label: str, actual: Any, expected: Any) -> None:
    if actual != expected:
        errors.append(f"{label}: expected {expected!r}, got {actual!r}")


def _expect_map(errors: list[str], prefix: str, actuals: dict[str, Any], expecteds: dict[str, Any]) -> dict[str, Any]:
    for key, expected in expecteds.items():
        _expect_eq(errors, f"{prefix}.{key}", actuals.get(key), expected)
    return actuals


def _result(check_id: str, expected: Any, platforms: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    return {"id": check_id, "ok": not errors, "expected": expected, "platforms": platforms, "errors": errors}


def _check_heartbeat(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    expected, errors = int(spec["heartbeatIntervalMs"]), []
    cm_text = _read_text(root, "Taki_Shiina_Bot/api/ws/connection_manager.py", errors)
    ws_text = _read_text(root, "Taki_Shiina_Bot/api/ws/chat_ws_router.py", errors)
    kt_text = _read_text(root, _ANDROID_WS, errors)
    proto = _extract_ts_protocol(_read_text(root, _LINUX_LEVELS, errors))
    cs_text = _read_text(root, _WIN_CONSTS, errors)
    kt_ping_s = _regex_int(kt_text, r"\.pingInterval\(\s*([0-9_]+)\s*,\s*TimeUnit\.SECONDS\s*\)")
    platforms = {
        "python": _expect_map(errors, "python", {"pongPingTimestampEcho": bool(cm_text and re.search(r'pong\["pingTimestamp"\]\s*=', cm_text) and re.search(r'"type"\s*:\s*"pong"', cm_text)), "pingDispatch": bool(ws_text and re.search(r'if\s+msg_type\s*==\s*"ping"\s*:.*?send_pong\(', ws_text, re.S))}, {"pongPingTimestampEcho": True, "pingDispatch": True}),
        "android": _expect_map(errors, "android", {"startHeartbeatDelayMs": _regex_int(kt_text, r"fun\s+startHeartbeat\b.*?delay\(\s*([0-9_]+[Ll]?)\s*\)"), "okHttpPingIntervalMs": (kt_ping_s * 1000) if kt_ping_s is not None else None}, {"startHeartbeatDelayMs": expected, "okHttpPingIntervalMs": expected}),
        "linux": _expect_map(errors, "linux", {"HEARTBEAT_INTERVAL_MS": _ts_proto_int(proto, "HEARTBEAT_INTERVAL_MS")}, {"HEARTBEAT_INTERVAL_MS": expected}),
        "windows": _expect_map(errors, "windows", {"HeartbeatIntervalMs": _cs_const_int(cs_text, "HeartbeatIntervalMs")}, {"HeartbeatIntervalMs": expected}),
    }
    return _result("heartbeat_interval_ms", expected, platforms, errors)


def _check_streaming_timeout(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    expected, errors = int(spec["streamingTimeoutMs"]), []
    kt_text = _read_text(root, f"{_ANDROID_CHAT}/ChatSessionCoordinator.kt", errors)
    proto = _extract_ts_protocol(_read_text(root, _LINUX_LEVELS, errors))
    cs_text = _read_text(root, _WIN_CONSTS, errors)
    platforms = {
        "android": _expect_map(errors, "android", {"STREAMING_TIMEOUT_MS": _regex_int(kt_text, r"\bconst\s+val\s+STREAMING_TIMEOUT_MS\s*=\s*([^\n]+)")}, {"STREAMING_TIMEOUT_MS": expected}),
        "linux": _expect_map(errors, "linux", {"STREAMING_TIMEOUT_MS": _ts_proto_int(proto, "STREAMING_TIMEOUT_MS")}, {"STREAMING_TIMEOUT_MS": expected}),
        "windows": _expect_map(errors, "windows", {"StreamingTimeoutMs": _cs_const_int(cs_text, "StreamingTimeoutMs")}, {"StreamingTimeoutMs": expected}),
    }
    return _result("streaming_timeout_ms", expected, platforms, errors)


def _py_env_image_budget(root: Path, rel: str, prefix: str, expecteds: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    env = _py_getenv_defaults(_parse_py(root, rel, errors))
    mb = _eval_int_expr(env["VISION_MAX_IMAGE_MB"]) if "VISION_MAX_IMAGE_MB" in env else None
    actuals = {
        "maxCount": _eval_int_expr(env["VISION_MAX_IMAGE_COUNT"]) if "VISION_MAX_IMAGE_COUNT" in env else None,
        "maxSingleImageBytes": (mb * 1024 * 1024) if mb is not None else None,
        "allowedMimeTypes": sorted({p.strip() for p in env["VISION_ALLOWED_MIME"].split(",") if p.strip()}) if "VISION_ALLOWED_MIME" in env else None,
    }
    return _expect_map(errors, prefix, actuals, expecteds)


def _check_image_budget(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    budget, errors = spec["imageBudget"], []
    exp_count, exp_single = int(budget["maxCount"]), int(budget["maxSingleImageBytes"])
    exp_inline, exp_desktop = int(budget["maxInlineTotalBytes"]), int(budget["desktopMaxTotalAttachmentBytes"])
    exp_mimes = sorted(budget["allowedMimeTypes"])
    py_exp = {"maxCount": exp_count, "maxSingleImageBytes": exp_single, "allowedMimeTypes": exp_mimes}
    vl_inline = _eval_ast_int(_py_top_const(_parse_py(root, "Taki_Shiina_Bot/services/chat/vision_limits.py", errors), "MAX_INLINE_IMAGE_BYTES"))
    tg_text = _read_text(root, "Taki_Shiina_Bot/services/chat/text_generation.py", errors)
    tg_uses_inline = bool(tg_text and re.search(r"\bMAX_INLINE_IMAGE_BYTES\b", tg_text))
    py_data = {
        "config": _py_env_image_budget(root, "Taki_Shiina_Bot/core/config.py", "python.config", py_exp, errors),
        "visionLimits": _expect_map(errors, "python.vision_limits", {"MAX_INLINE_IMAGE_BYTES": vl_inline}, {"MAX_INLINE_IMAGE_BYTES": exp_inline}),
        "textGeneration": {**_py_env_image_budget(root, "Taki_Shiina_Bot/services/chat/text_generation.py", "python.text_generation", py_exp, errors), "usesMaxInlineImageBytes": tg_uses_inline},
    }
    _expect_eq(errors, "python.text_generation.usesMaxInlineImageBytes", tg_uses_inline, True)

    kt_text = _read_text(root, f"{_ANDROID_CHAT}/ChatImageAttachmentManager.kt", errors)
    kt_dl = re.search(r"if\s*\(\s*mime\s*!=([^)]+)\)", kt_text or "")
    kt_up = re.search(r"if\s*\(\s*mimeType\s*!=([^)]+)\)", kt_text or "")
    android_data = _expect_map(errors, "android", {
        "MAX_IMAGE_BYTES": _regex_int(kt_text, r"\bconst\s+val\s+MAX_IMAGE_BYTES\s*=\s*([^\n]+)"),
        "MAX_OUTGOING_IMAGE_BYTES": _regex_int(kt_text, r"\bconst\s+val\s+MAX_OUTGOING_IMAGE_BYTES\s*=\s*([^\n]+)"),
        "historyImageCountMax": _regex_int(kt_text, r"imageCount\s*!in\s*1\.\.(\d+)"),
        "selectedImagesTakeMax": _regex_int(kt_text, r"selectedImages\.take\(\s*(\d+)\s*\)"),
        "downloadAllowedMimeTypes": sorted(set(_MIME_STR_RE.findall(kt_dl.group(1)))) if kt_dl else None,
        "uploadAllowedMimeTypes": sorted(set(_MIME_STR_RE.findall(kt_up.group(1)))) if kt_up else None,
    }, {"MAX_IMAGE_BYTES": exp_single, "MAX_OUTGOING_IMAGE_BYTES": exp_inline, "historyImageCountMax": exp_count, "selectedImagesTakeMax": exp_count, "downloadAllowedMimeTypes": exp_mimes, "uploadAllowedMimeTypes": exp_mimes})

    proto = _extract_ts_protocol(_read_text(root, _LINUX_LEVELS, errors))
    ts_mime_m = re.search(r"\bALLOWED_IMAGE_MIME\s*:\s*\[([^\]]+)\]", proto or "")
    linux_data = _expect_map(errors, "linux", {
        "MAX_IMAGE_COUNT": _ts_proto_int(proto, "MAX_IMAGE_COUNT"), "MAX_IMAGE_BYTES": _ts_proto_int(proto, "MAX_IMAGE_BYTES"),
        "MAX_INLINE_IMAGE_BYTES": _ts_proto_int(proto, "MAX_INLINE_IMAGE_BYTES"),
        "ALLOWED_IMAGE_MIME": sorted(set(_QUOTED_STR_RE.findall(ts_mime_m.group(1)))) if ts_mime_m else None,
    }, {"MAX_IMAGE_COUNT": exp_count, "MAX_IMAGE_BYTES": exp_single, "MAX_INLINE_IMAGE_BYTES": exp_inline, "ALLOWED_IMAGE_MIME": exp_mimes})

    cs_text = _read_text(root, _WIN_CONSTS, errors)
    cs_mime_m = re.search(r"\bAllowedImageMime\s*=\s*(?:\[([^\]]+)\]|new(?:\s+string\[\])?\s*\{([^}]+)\})", cs_text or "")
    cs_mime_body = (cs_mime_m.group(1) or cs_mime_m.group(2)) if cs_mime_m else None
    win_data = _expect_map(errors, "windows", {
        "MaxImageCount": _cs_const_int(cs_text, "MaxImageCount"), "MaxImageBytes": _cs_const_int(cs_text, "MaxImageBytes"),
        "MaxInlineImageBytes": _cs_const_int(cs_text, "MaxInlineImageBytes"), "MaxTotalAttachmentBytes": _cs_const_int(cs_text, "MaxTotalAttachmentBytes"),
        "AllowedImageMime": sorted(set(_QUOTED_STR_RE.findall(cs_mime_body))) if cs_mime_body is not None else None,
    }, {"MaxImageCount": exp_count, "MaxImageBytes": exp_single, "MaxInlineImageBytes": exp_inline, "MaxTotalAttachmentBytes": exp_desktop, "AllowedImageMime": exp_mimes})
    return _result("image_budget", budget, {"python": py_data, "android": android_data, "linux": linux_data, "windows": win_data}, errors)


def _check_cursor_reset_code(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    expected, errors = int(spec["cursorResetCode"]), []
    py_text = _read_text(root, "Taki_Shiina_Bot/api/v1/history_media.py", errors)
    kt_text = _read_text(root, f"{_ANDROID_CHAT}/ChatTimelineSynchronizer.kt", errors)
    ts_text = _read_text(root, "TKS_Bot_Linux/src/main/core/chat/chat-service.ts", errors)
    mock_text = _read_text(root, "TKS_Bot_Linux/mock-server/server.mjs", errors)
    cs_const_val = _cs_const_int(_read_text(root, _WIN_CONSTS, errors), "CursorResetErrorCode")
    cs_sync = _read_text(root, "TKS_Bot_Windows/TKSDesktop/Core/Services/Sync/SyncService.cs", errors)
    cs_sync_val = _regex_int(cs_sync, r'call\.ErrorCode\s*==\s*"(\d+)"\s*&&\s*resets\+\+\s*==\s*0')
    if cs_sync_val is None and cs_sync and re.search(r"call\.ErrorCode\s*==\s*ProtocolConstants\.CursorResetErrorCode\.ToString\(\)", cs_sync):
        cs_sync_val = cs_const_val
    platforms = {
        "python": _expect_map(errors, "python", {"history_media": _regex_int(py_text, r'except\s+HistoryCursorReset\s*:.*?response_body\(\s*(\d+)\s*,.*?"cursor_reset_required"')}, {"history_media": expected}),
        "android": _expect_map(errors, "android", {"ChatTimelineSynchronizer": _regex_int(kt_text, r"code\s*==\s*(\d+)\s*&&\s*resets\+\+\s*==\s*0")}, {"ChatTimelineSynchronizer": expected}),
        "linux": _expect_map(errors, "linux", {"chatService": _regex_int(ts_text, r"error\.code\s*===\s*(\d+)\s*&&\s*resets\+\+\s*===\s*0"), "mockServer": _regex_int(mock_text, r"""['"]cursor_reset_required['"]\s*\}\s*,\s*undefined\s*,\s*(\d+)""")}, {"chatService": expected, "mockServer": expected}),
        "windows": _expect_map(errors, "windows", {"ProtocolConstants": cs_const_val, "SyncService": cs_sync_val}, {"ProtocolConstants": expected, "SyncService": expected}),
    }
    return _result("cursor_reset_code", expected, platforms, errors)


def _check_history_separator(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    expected, errors = str(spec["historySeparator"]), []
    py_node = _py_top_const(_parse_py(root, "Taki_Shiina_Bot/services/application_service.py", errors), "HISTORY_SEPARATOR")
    py_val = py_node.value if isinstance(py_node, ast.Constant) and isinstance(py_node.value, str) else None
    proto = _extract_ts_protocol(_read_text(root, _LINUX_LEVELS, errors))
    ts_m = re.search(r"""\bHISTORY_SEPARATOR\s*:\s*(['"])(.*?)\1""", proto or "")
    cs_m = re.search(r'\bconst\s+string\s+HistorySeparator\s*=\s*"([^"]*)";', _read_text(root, _WIN_CONSTS, errors) or "")
    platforms = {
        "python": _expect_map(errors, "python", {"HISTORY_SEPARATOR": py_val}, {"HISTORY_SEPARATOR": expected}),
        "linux": _expect_map(errors, "linux", {"HISTORY_SEPARATOR": ts_m.group(2) if ts_m else None}, {"HISTORY_SEPARATOR": expected}),
        "windows": _expect_map(errors, "windows", {"HistorySeparator": cs_m.group(1) if cs_m else None}, {"HistorySeparator": expected}),
    }
    return _result("history_separator", expected, platforms, errors)


def _check_notification_ids(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    expected, errors = {k: int(v) for k, v in spec["notificationIds"].items()}, []
    kt_map = {k.lower(): int(v) for k, v in re.findall(r"\bconst\s+val\s+NOTIFICATION_ID_([A-Z]+)\s*=\s*(\d+)", _read_text(root, _ANDROID_NOTIF, errors) or "")}
    _expect_eq(errors, "android.AppNotifier.notificationIds", kt_map, expected)

    ts_text = _read_text(root, "TKS_Bot_Linux/src/main/core/push/notification-service.ts", errors)
    ts_map: dict[str, int] = {}
    if ts_block := re.search(r"\bNOTIFICATION_IDS\b[^=]*=\s*\{([^}]+)\}", ts_text or "", re.S):
        for key, val in re.findall(r"(\w+)\s*:\s*(\d+)", ts_block.group(1)):
            ts_map[key.lower()] = int(val)
    for key, val in re.findall(r"\bexport\s+const\s+NOTIFICATION_ID_([A-Z]+)\s*=\s*(\d+)", ts_text or ""):
        ts_map[key.lower()] = int(val)
    _expect_eq(errors, "linux.notificationService.notificationIds", ts_map, expected)

    cs_map: dict[str, int] = {}
    if cs_enum := re.search(r"\benum\s+SemanticNotificationId\s*\{([^}]+)\}", _read_text(root, "TKS_Bot_Windows/TKSDesktop/Platform/Notification/SemanticNotificationId.cs", errors) or "", re.S):
        for key, val in re.findall(r"(\w+)\s*=\s*(\d+)", re.sub(r"//[^\n]*|/\*.*?\*/", "", cs_enum.group(1), flags=re.S)):
            cs_map[key.lower()] = int(val)
    _expect_eq(errors, "windows.SemanticNotificationId", cs_map, expected)
    return _result("notification_ids", expected, {"android": kt_map, "linux": ts_map, "windows": cs_map}, errors)


def _check_mapping_pairs(errors: list[str], label: str, pairs: list[tuple[str, str]], exp_client: list[str]) -> dict[str, str]:
    mapping = dict(pairs)
    _expect_eq(errors, f"{label}.actions", sorted(mapping.keys()), exp_client)
    for action, code in mapping.items():
        _expect_eq(errors, f"{label}[{action}]", code, action.upper())
    return mapping


def _py_input_budget_actions(tree: ast.Module | None) -> set[str]:
    actions: set[str] = set()
    for node in ast.walk(tree) if tree else ():
        if isinstance(node, ast.FunctionDef) and node.name == "error_data":
            for child in ast.walk(node):
                if isinstance(child, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "action" for t in child.targets):
                    actions |= _py_expr_strings(child.value)
        elif isinstance(node, ast.FunctionDef) and node.name == "edit_input":
            for child in ast.walk(node):
                if isinstance(child, ast.Dict):
                    for k, v in zip(child.keys, child.values):
                        if isinstance(k, ast.Constant) and k.value == "recoveryAction":
                            actions |= _py_expr_strings(v)
    return actions


def _check_recovery_actions(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    exp_server, exp_client, errors = sorted(spec["recoveryActions"]), sorted(spec["clientMappedRecoveryActions"]), []
    ib_actions = _py_input_budget_actions(_parse_py(root, "Taki_Shiina_Bot/services/chat/input_budget.py", errors))
    ih_actions = _py_func_return_strings(_parse_py(root, "Taki_Shiina_Bot/services/gamification/interaction_handler.py", errors), "_recovery_action_for")
    cm_actions = _py_func_return_strings(_parse_py(root, "Taki_Shiina_Bot/api/ws/connection_manager.py", errors), "_recovery_action_for")
    py_union = sorted(ib_actions | ih_actions | cm_actions)
    _expect_eq(errors, "python.recoveryActions.union", py_union, exp_server)
    _expect_eq(errors, "python.wsConnectionManager.recoveryActions", sorted(cm_actions), exp_client)

    kt_block = re.search(r"fun\s+chatRecoveryCode\b[^{]*\{([^}]+)\}", _read_text(root, f"{_ANDROID_CHAT}/ChatModels.kt", errors) or "", re.S)
    kt_map = _check_mapping_pairs(errors, "android.ChatModels.chatRecoveryCode", re.findall(r'"([^"]+)"\s*->\s*"([^"]+)"', kt_block.group(1)) if kt_block else [], exp_client)
    policy_consts = {n.lower(): v for n, v in re.findall(r'const\s+val\s+ACTION_([A-Z_]+)\s*=\s*"([^"]+)"', _read_text(root, f"{_ANDROID_CHAT}/ChatErrorPolicy.kt", errors) or "")}
    _expect_eq(errors, "android.ChatErrorPolicy.actions", sorted(policy_consts.values()), exp_client)
    for name, val in policy_consts.items():
        _expect_eq(errors, f"android.ChatErrorPolicy.ACTION_{name.upper()}", val, name)

    ts_block = re.search(r"export\s+function\s+chatRecoveryCode\b[^{]*\{([^}]+)\}", _read_text(root, "TKS_Bot_Linux/src/shared/errors.ts", errors) or "", re.S)
    ts_pairs: list[tuple[str, str]] = []
    if ts_block:
        ts_pairs = [(m.group(2), m.group(4)) for m in re.finditer(r"""action\s*===\s*(['"])([^'"]+)\1\s*\?\s*(['"])([^'"]+)\3""", ts_block.group(1))]
        if not ts_pairs:
            ts_pairs = [(m.group(2), m.group(4)) for m in re.finditer(r"""case\s+(['"])([^'"]+)\1\s*:\s*return\s+(['"])([^'"]+)\3""", ts_block.group(1))]
    ts_map = _check_mapping_pairs(errors, "linux.errors.chatRecoveryCode", ts_pairs, exp_client)

    cs_block = re.search(r"\bChatRecoveryCode\b[^{]*\{([^}]+)\}", _read_text(root, _WIN_CONSTS, errors) or "", re.S)
    cs_map = _check_mapping_pairs(errors, "windows.ProtocolConstants.ChatRecoveryCode", re.findall(r'"([^"]+)"\s*=>\s*"([^"]+)"', cs_block.group(1)) if cs_block else [], exp_client)
    platforms = {
        "python": {"inputBudget": sorted(ib_actions), "interactionHandler": sorted(ih_actions), "wsConnectionManager": sorted(cm_actions), "union": py_union},
        "android": {"chatRecoveryCode": kt_map, "chatErrorPolicy": policy_consts},
        "linux": {"chatRecoveryCode": ts_map},
        "windows": {"ChatRecoveryCode": cs_map},
    }
    return _result("recovery_actions", {"server": exp_server, "clientMapped": exp_client}, platforms, errors)


def _check_reconnect_send_policy(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    """Verify OQ-3 platform-divergent reconnect/refresh send contracts across 3 clients + docs."""
    policy, errors = spec["reconnectSendPolicy"], []
    _expect_map(errors, "golden.reconnectSendPolicy", policy, {"android": "queue_outbound_same_request_id", "linux": "reject_not_connected", "windows": "reject_not_connected"})
    if "OQ-3" not in str(policy.get("rationale", "")):
        errors.append("golden.reconnectSendPolicy.rationale must reference OQ-3")

    doc_text = _read_text(root, GOLDEN_DOC_REL, errors)
    doc_missing = [tok for tok in ("OQ-3", "OutboundMessageQueue", "NOT_CONNECTED", "NoticeNotConnected") if not doc_text or tok not in doc_text]
    if doc_missing:
        errors.append(f"docs.foundation-contracts.md missing OQ-3 anchors: {doc_missing}")

    kt_queue, kt_coord = _read_text(root, f"{_ANDROID_CHAT}/OutboundMessageQueue.kt", errors), _read_text(root, f"{_ANDROID_CHAT}/ChatSessionCoordinator.kt", errors)
    android_ok = bool(
        kt_queue and kt_coord and re.search(r"\bclass\s+OutboundMessageQueue\b", kt_queue)
        and re.search(r"\bfun\s+enqueue\s*\(\s*requestId\s*:\s*String", kt_queue) and re.search(r"\bsuspend\s+fun\s+flush\s*\(", kt_queue)
        and re.search(r"\boutboundQueue\.enqueue\s*\(", kt_coord) and re.search(r"\boutboundQueue\.flush\s*\(", kt_coord)
    )
    _expect_eq(errors, "android.OQ3.outboundQueueVerified", android_ok, True)

    ts_chat = _read_text(root, "TKS_Bot_Linux/src/main/core/chat/chat-service.ts", errors)
    linux_ok = bool(ts_chat and re.search(r"""\bsend\s*\([^)]*\)\s*(?::\s*void)?\s*\{[^{}]*if\s*\(\s*!this\.deps\.conn\.isConnected\(\)\s*\)\s*throw\s+new\s+Error\(\s*['"]NOT_CONNECTED['"]\s*\)""", ts_chat, re.S))
    _expect_eq(errors, "linux.OQ3.rejectNotConnectedVerified", linux_ok, True)

    chat_dir = root / "TKS_Bot_Windows/TKSDesktop/Core/Services/Chat"
    win_rels = sorted(p.relative_to(root).as_posix() for p in chat_dir.glob("ChatService*.cs")) if chat_dir.is_dir() else []
    win_texts = [t for rel in win_rels if (t := _read_text(root, rel, errors)) is not None]
    has_const = any(re.search(r'\bconst\s+string\s+NoticeNotConnected\s*=\s*"chat\.notConnected"', t) for t in win_texts)
    has_guard = any(re.search(r"if\s*\(\s*!_wss\.IsConnected\s*\)\s*\{[^{}]*NoticeNotConnected", t, re.S) for t in win_texts)
    if not win_rels:
        errors.append("windows.OQ3: no ChatService*.cs files found")
    _expect_eq(errors, "windows.OQ3.hasNoticeNotConnectedConst", has_const, True)
    _expect_eq(errors, "windows.OQ3.hasIsConnectedGuard", has_guard, True)
    platforms = {"docs": {"file": GOLDEN_DOC_REL, "missingTokens": doc_missing}, "android": {"policy": policy.get("android"), "outboundQueueVerified": android_ok}, "linux": {"policy": policy.get("linux"), "rejectNotConnectedVerified": linux_ok}, "windows": {"policy": policy.get("windows"), "matchedFiles": win_rels, "hasNoticeNotConnectedConst": has_const, "hasIsConnectedGuard": has_guard}}
    return _result("reconnect_send_policy", policy, platforms, errors)


def _check_http_long_timeouts(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    expected_ms, errors = 130_000, []
    golden = _expect_map(errors, "golden", {"interactionTimeoutMs": int(spec["interactionTimeoutMs"]), "httpChatTimeoutMs": int(spec["httpChatTimeoutMs"])}, {"interactionTimeoutMs": expected_ms, "httpChatTimeoutMs": expected_ms})
    doc_text = _read_text(root, GOLDEN_DOC_REL, errors)
    doc_ok = bool(doc_text and "130_000 ms" in doc_text)
    _expect_eq(errors, "docs.foundation-contracts.md.has130000ms", doc_ok, True)
    kt_text = _read_text(root, _ANDROID_TIMEOUT, errors)
    kt_if = re.search(r"if\s*\((.*?)\)\s*\{[^}]*\.withReadTimeout\(\s*([0-9_]+)\s*,\s*TimeUnit\.SECONDS\s*\)", kt_text or "", re.S)
    kt_cond, kt_s = (kt_if.group(1), _eval_int_expr(kt_if.group(2))) if kt_if else ("", None)
    android_data = _expect_map(errors, "android", {
        "readTimeoutMs": (kt_s * 1000) if kt_s is not None else None,
        "matchesPost": bool(re.search(r'request\.method\s*==\s*"POST"', kt_cond)),
        "matchesInteractionSend": bool(re.search(r'endsWith\(\s*"/interaction/send"\s*\)', kt_cond)),
        "matchesChat": bool(re.search(r'endsWith\(\s*"/chat"\s*\)', kt_cond)),
    }, {"readTimeoutMs": expected_ms, "matchesPost": True, "matchesInteractionSend": True, "matchesChat": True})
    proto = _extract_ts_protocol(_read_text(root, _LINUX_LEVELS, errors))
    ts_gami = _read_text(root, "TKS_Bot_Linux/src/main/core/gamification/gamification-service.ts", errors)
    ts_chat = _read_text(root, "TKS_Bot_Linux/src/main/core/chat/chat-service.ts", errors)
    gami_body = m.group(0) if (m := re.search(r"\basync\s+interactionSend\b.*?\n  \}", ts_gami or "", re.S)) else ""
    chat_body = m.group(0) if (m := re.search(r"\basync\s+sendViaRest\b.*?\n  \}", ts_chat or "", re.S)) else ""
    linux_data = _expect_map(errors, "linux", {
        "INTERACTION_TIMEOUT_MS": _ts_proto_int(proto, "INTERACTION_TIMEOUT_MS"),
        "gamificationInteractionSend": bool(re.search(r"""['"]interaction/send['"]\s*,\s*\{(?:[^{}]|\{[^{}]*\})*\btimeoutMs\s*:\s*PROTOCOL\.INTERACTION_TIMEOUT_MS\b""", gami_body, re.S)),
        "chatSendViaRest": bool(re.search(r"""rest\.request\s*(?:<[^>]*>)?\s*\(\s*['"]chat['"]\s*,\s*\{(?:[^{}]|\{[^{}]*\})*\btimeoutMs\s*:\s*PROTOCOL\.INTERACTION_TIMEOUT_MS\b""", chat_body, re.S)),
    }, {"INTERACTION_TIMEOUT_MS": expected_ms, "gamificationInteractionSend": True, "chatSendViaRest": True})
    cs_consts = _read_text(root, _WIN_CONSTS, errors)
    cs_gami = _read_text(root, "TKS_Bot_Windows/TKSDesktop/Core/Services/GamificationService.cs", errors)
    cs_adapter = _read_text(root, "TKS_Bot_Windows/TKSDesktop/Core/Network/TransportPortAdapters.cs", errors)
    win_data = _expect_map(errors, "windows", {
        "InteractionTimeoutMs": _cs_const_int(cs_consts, "InteractionTimeoutMs"),
        "gamificationSendInteraction": bool(cs_gami and re.search(r"\b_port\.SendInteractionAsync\s*\([^;]*\bProtocolConstants\.InteractionTimeoutMs\b", cs_gami, re.S)),
        "transportSendChat": bool(cs_adapter and re.search(r'\bSendChatAsync\b[^{]*\{[^}]*_rest\.PostAsync\s*(?:<[^>]*>)?\s*\(\s*"/chat"\s*,[^;]*\bProtocolConstants\.InteractionTimeoutMs\b', cs_adapter, re.S)),
    }, {"InteractionTimeoutMs": expected_ms, "gamificationSendInteraction": True, "transportSendChat": True})
    return _result("http_long_timeouts_ms", {"interactionTimeoutMs": expected_ms, "httpChatTimeoutMs": expected_ms},
                   {"golden": golden, "docs": {"file": GOLDEN_DOC_REL, "has130000ms": doc_ok}, "android": android_data, "linux": linux_data, "windows": win_data}, errors)


def _golden_failure(root: Path, expected: Any, errors: list[str]) -> dict[str, Any]:
    return {"ok": False, "root": str(root), "golden_source": GOLDEN_JSON_REL, "summary": {"total": 1, "passed": 0, "failed": 1}, "checks": [_result("golden_source", expected, {}, errors)]}


def check_contracts(root: Path = DEFAULT_ROOT) -> dict[str, Any]:
    root, golden_errors, spec = root.resolve(), [], None
    if (raw := _read_text(root, GOLDEN_JSON_REL, golden_errors)) is not None:
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict) and isinstance(loaded.get("crossPlatformConstants"), dict):
                spec = loaded["crossPlatformConstants"]
            else:
                golden_errors.append(f"{GOLDEN_JSON_REL} missing object field 'crossPlatformConstants'")
        except json.JSONDecodeError as exc:
            golden_errors.append(f"invalid JSON in {GOLDEN_JSON_REL}: {exc}")
    if spec is None:
        return _golden_failure(root, "valid crossPlatformConstants", golden_errors)

    required = ("heartbeatIntervalMs", "streamingTimeoutMs", "interactionTimeoutMs", "httpChatTimeoutMs", "imageBudget", "cursorResetCode", "historySeparator", "notificationIds", "recoveryActions", "clientMappedRecoveryActions", "reconnectSendPolicy")
    if missing := [k for k in required if k not in spec]:
        return _golden_failure(root, list(required), [f"missing golden keys: {missing}"])

    checks = [
        _check_heartbeat(root, spec), _check_streaming_timeout(root, spec), _check_image_budget(root, spec),
        _check_cursor_reset_code(root, spec), _check_history_separator(root, spec), _check_notification_ids(root, spec),
        _check_recovery_actions(root, spec), _check_reconnect_send_policy(root, spec), _check_http_long_timeouts(root, spec),
    ]
    passed = sum(1 for item in checks if item["ok"])
    return {"ok": passed == len(checks), "root": str(root), "golden_source": GOLDEN_JSON_REL, "summary": {"total": len(checks), "passed": passed, "failed": len(checks) - passed}, "checks": checks}


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if callable(reconfigure := getattr(stream, "reconfigure", None)):
            reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Validate cross-platform protocol contracts across Python/Android/Linux/Windows.")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Repository root containing design/ and subprojects.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON report.")
    args = parser.parse_args(argv)
    report = check_contracts(args.root)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary = report["summary"]
        print(f"Cross-platform contract check: {'PASS' if report['ok'] else 'FAIL'} ({summary['passed']}/{summary['total']} passed)")
        for item in report["checks"]:
            print(f"  [{'OK' if item['ok'] else 'FAIL'}] {item['id']}")
            for err in item["errors"]:
                print(f"       - {err}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
