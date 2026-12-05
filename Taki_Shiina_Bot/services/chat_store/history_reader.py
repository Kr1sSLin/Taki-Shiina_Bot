"""Encrypted history pagination, inline image reading, and fact sync pages."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from typing import TYPE_CHECKING, Any

from core.secure_storage import DataCorruptionError, DataDecryptError
from services.contracts import Domain
from services.chat_store.foundation_store import PermissionDenied, VersionConflict

if TYPE_CHECKING:
    from services.contracts import ChatStoreFacade


class HistoryCursorReset(ValueError):
    pass


class HistoryReader:
    def __init__(self, store: ChatStoreFacade) -> None:
        self._store = store

    def history(self, owner: str, *, limit: int = 300, for_model: bool = False) -> list[dict[str, Any]]:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            _, _allowed = self._store._context.permission_snapshot(conn, key)
            # Raw history has no reliable fact-span provenance. O-03 permits
            # only current turn direct input; historical prose stays display-only.
            if for_model:
                return []
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE owner=? ORDER BY seq DESC LIMIT ?",
                (key, max(1, min(limit, 3000))),
            ).fetchall()
            return [self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, row["id"], row["body"]) for row in reversed(rows)]

    def _inspect_bot_delivery(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> tuple[bool, dict[str, Any] | None]:
        turn, body = self._store._turn(conn, row["turn_id"])
        if body.get("dispatched_at"):
            return True, None
        try:
            self._store._check_reply_delivery(conn, turn, body)
        except (VersionConflict, PermissionDenied):
            return bool(body.get("proactive")), None
        return True, body["result"]

    def history_delivery(
        self, owner: str, *, limit: int = 3000
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Separate prior delivered history from replies awaiting first delivery."""
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE owner=? ORDER BY seq DESC LIMIT ?",
                (key, max(1, min(limit, 3000))),
            ).fetchall()
            items: list[dict[str, Any]] = []
            pending: list[dict[str, Any]] = []
            for row in reversed(rows):
                item = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, row["id"], row["body"])
                if item["role"] == "bot":
                    include, pending_item = self._inspect_bot_delivery(conn, row)
                    if not include:
                        continue
                    if pending_item is not None:
                        pending.append(pending_item)
                items.append(item)
            return items, pending

    def _parse_history_cursor(
        self, cursor: str, key: str, generation: str, version: str, legacy_len: int, head: int
    ) -> dict[str, Any]:
        if cursor == "start":
            return {"v": 1, "generation": generation, "legacy": version, "phase": "legacy", "position": 0, "seq": 0, "end": head}
        try:
            if len(cursor) > 4096:
                raise ValueError("cursor too long")
            raw = base64.b64decode(cursor, altchars=b"-_", validate=True)
            state = self._store.cipher.decrypt(Domain.DERIVED, key, "history-cursor", raw)
            if (
                state["v"] != 1
                or state["generation"] != generation
                or state["legacy"] != version
                or state["phase"] not in ("legacy", "sql")
                or not 0 <= state["position"] <= legacy_len
                or not 0 <= state["seq"] <= state["end"] <= head
            ):
                raise ValueError("cursor no longer matches dataset")
        except (ValueError, TypeError, KeyError, binascii.Error, DataCorruptionError, DataDecryptError) as error:
            raise HistoryCursorReset("cursor_reset_required") from error
        if state["phase"] == "sql" and state["seq"] == state["end"]:
            state["end"] = head
        return state

    def _read_legacy_history_phase(
        self, conn: sqlite3.Connection, key: str, legacy: list[dict[str, Any]], state: dict[str, Any], limit: int
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        # 数组位置仅在完整性校验过的同一 JSON 版本内有效。
        while state["position"] < len(legacy) and len(items) < limit:
            item = legacy[state["position"]]
            state["position"] += 1
            source_id = self._store.cipher.index("source-row", key, item["messageId"])
            if conn.execute("SELECT 1 FROM chat_messages WHERE owner=? AND id IN (?,?)", (key, item["messageId"], source_id)).fetchone():
                continue
            items.append({**item, "historySource": "legacy"})
        if state["position"] == len(legacy):
            state["phase"] = "sql"
        return items

    def _check_sql_bot_row(self, conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, dict[str, Any] | None]:
        turn, body = self._store._turn(conn, row["turn_id"])
        if body.get("revoked") or turn["status"] in ("cancelled", "failed"):
            return "skip", None
        if body.get("dispatched_at"):
            return "ok", None
        try:
            self._store._check_reply_delivery(conn, turn, body)
        except (VersionConflict, PermissionDenied):
            return "blocked", None
        return "ok", body["result"]

    def _read_sql_history_phase(
        self, conn: sqlite3.Connection, key: str, state: dict[str, Any], remaining: int
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        rows = conn.execute(
            "SELECT * FROM chat_messages WHERE owner=? AND seq>? AND seq<=? ORDER BY seq LIMIT ?",
            (key, state["seq"], state["end"], remaining),
        ).fetchall()
        items: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        blocked = False
        for row in rows:
            item = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, row["id"], row["body"])
            if item["role"] == "bot":
                decision, pending_item = self._check_sql_bot_row(conn, row)
                if decision == "skip":
                    state["seq"] = row["seq"]
                    continue
                if decision == "blocked":
                    blocked = True
                    break
                if pending_item is not None:
                    pending.append(pending_item)
            items.append({**item, "historySource": "sql"})
            state["seq"] = row["seq"]
        # 撤销可能删除尾部行；扫描到空区间也要结束本次快照。
        if not blocked and not conn.execute("SELECT 1 FROM chat_messages WHERE owner=? AND seq>? AND seq<=? LIMIT 1", (key, state["seq"], state["end"])).fetchone():
            state["seq"] = state["end"]
        return items, pending, blocked

    def history_page(
        self, owner: str, legacy: list[dict[str, Any]], *, cursor: str = "start", limit: int = 200
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        key = self._store.cipher.index("owner", owner)
        legacy = list({str(item["messageId"]): item for item in legacy if str(item.get("userId", "")) == owner}.values())
        version = self._store.cipher.index("history-json", json.dumps(legacy, sort_keys=True, ensure_ascii=False))
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            generation = self._store._meta(conn)["history_generation"]
            head_row = conn.execute("SELECT seq FROM chat_messages WHERE owner=? ORDER BY seq DESC LIMIT 1", (key,)).fetchone()
            head = head_row[0] if head_row else 0
            state = self._parse_history_cursor(cursor, key, generation, version, len(legacy), head)
            limit = max(1, min(limit, 500))
            items: list[dict[str, Any]] = []
            pending: list[dict[str, Any]] = []
            blocked = False
            if state["phase"] == "legacy":
                items.extend(self._read_legacy_history_phase(conn, key, legacy, state, limit))
            if state["phase"] == "sql" and len(items) < limit:
                sql_items, pending, blocked = self._read_sql_history_phase(conn, key, state, limit - len(items))
                items.extend(sql_items)
            next_cursor = base64.urlsafe_b64encode(
                self._store.cipher.encrypt(Domain.DERIVED, key, "history-cursor", state)
            ).decode()
            has_more = state["phase"] == "legacy" or state["seq"] < state["end"]
            blocked = blocked or (has_more and not items)
            return (
                {
                    "historySyncVersion": 1,
                    "datasetGeneration": generation,
                    "items": items,
                    "nextCursor": next_cursor,
                    "hasMore": has_more,
                    "blocked": blocked,
                    "pollAfterMs": 2000 if blocked else 0,
                },
                pending,
            )

    def read_image(self, owner: str, request_id: str, index: int) -> tuple[str, bytes] | None:
        """Return (MIME, exact raw bytes), or None for an inaccessible image."""
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            if not isinstance(request_id, str) or not request_id or len(request_id) > 200 or not isinstance(index, int) or index < 0:
                return None
            request_key = self._store.cipher.index("request", owner, request_id)
            row = conn.execute("SELECT id,body FROM requests WHERE owner=? AND request_key=?", (key, request_key)).fetchone()
            if row is None:
                return None
            source = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, row["id"], row["body"])
            if source.get("owner") != owner or source.get("request_id") != request_id:
                raise DataCorruptionError("image source identity mismatch")
            images = (source.get("metadata") or {}).get("images") or []
            if index >= len(images):
                return None
            image = images[index]
            if not isinstance(image, dict):
                raise DataCorruptionError("image source metadata invalid")
            mime, encoded, digest = image.get("mimeType"), image.get("dataBase64"), image.get("sha256")
            if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif"} or not isinstance(encoded, str) or not isinstance(digest, str):
                raise DataCorruptionError("image source metadata invalid")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise DataCorruptionError("image source encoding invalid") from exc
            if not raw or base64.b64encode(raw).decode("ascii") != encoded or hashlib.sha256(raw).hexdigest() != digest:
                raise DataCorruptionError("image source digest mismatch")
            return mime, raw

    def _historical_fact_data(
        self, conn: sqlite3.Connection, key: str, value: dict[str, Any], fact_row: sqlite3.Row
    ) -> dict[str, Any] | None:
        historical = conn.execute(
            "SELECT domain,body FROM memory_revisions WHERE fact_id=? AND owner=? AND revision=?",
            (value["entity_id"], key, value["revision"]),
        ).fetchone()
        if historical is not None:
            return self._store.cipher.decrypt(
                Domain(historical["domain"]), key, f"{value['entity_id']}:{value['revision']}", historical["body"]
            )
        if fact_row["revision"] == value["revision"]:
            return self._store._fact(conn, key, value["entity_id"])[1]
        return None

    def fact_page(self, owner: str, *, cursor: int = 0, since: int = 0, limit: int = 200) -> dict[str, Any]:
        if cursor < 0 or since < 0:
            raise ValueError("sync cursors must be non-negative")
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            result: list[dict[str, Any]] = []
            next_cursor = cursor
            bound = max(1, min(limit, 500))
            for event in conn.execute("SELECT * FROM events WHERE owner=? AND seq>? ORDER BY seq", (key, cursor)):
                next_cursor = event["seq"]
                value = self._store.cipher.decrypt(Domain.EVENT, key, event["id"], event["body"])
                timestamp = int(value["created_at"] * 1000)
                if timestamp < since:
                    continue
                fact_row = conn.execute("SELECT revision,domain FROM facts WHERE id=? AND owner=?", (value["entity_id"], key)).fetchone()
                if fact_row is None:
                    continue
                _, current = self._store._fact(conn, key, value["entity_id"])
                fact = self._historical_fact_data(conn, key, value, fact_row)
                if fact is None:
                    continue
                allowed = current.get("enabled", False)
                result.append({
                    "factId": value["entity_id"], "userId": owner, "revision": value["revision"],
                    "revisionId": fact.get("revision_id"), "eventRevision": value["revision"],
                    "eventId": event["id"], "sequence": event["seq"], "action": value["action"],
                    "enabled": allowed, "fact": fact["text"] if allowed else "", "timestamp": timestamp,
                    "score": fact.get("weight", 0) / 10, "stage": fact.get("stage", "candidate"),
                    "truthStatus": fact.get("truth_status", "pending"),
                    "revisionStatus": fact.get("revision_status", "active"),
                    "modelPermission": current.get("model_permission", "blocked"),
                    "permissionVersion": current.get("permission_version", 1),
                    "temporalType": fact.get("temporal_type"),
                    "temporalValidity": fact.get("temporal_validity") if allowed else None,
                    "sourceMessageId": fact.get("source"),
                    "firstRecordedAt": fact.get("first_recorded_at"),
                    "retentionUntil": fact.get("retention_until"),
                })
                if len(result) >= bound:
                    break
            more = conn.execute("SELECT 1 FROM events WHERE owner=? AND seq>? LIMIT 1", (key, next_cursor)).fetchone() is not None
            return {"items": result, "nextCursor": next_cursor, "hasMore": more}

    def fact_items(self, owner: str, *, since: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        return self._store.fact_page(owner, since=since, limit=limit)["items"]
