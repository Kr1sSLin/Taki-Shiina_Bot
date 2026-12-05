"""Chat turn ingestion, leasing, claim gating, and lifecycle transitions."""
from __future__ import annotations

import base64
from dataclasses import asdict
import os
import sqlite3
import sys
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, TypeVar

from services.contracts import ChatCommand, Domain, new_id
from services.chat_store.foundation_store import PermissionDenied, VersionConflict
from services.chat.input_budget import turn_fits, validate_text
from services.security.privacy import scrub_locations
from services.chat.public_policy import PUBLIC_POLICY_VERSION
from services.chat.reply_check import DraftBudgetExceeded
from services.chat.vision_limits import MAX_INLINE_IMAGE_BYTES

if TYPE_CHECKING:
    from services.contracts import ChatStoreFacade

_STORE_LOGGER = "services.reliable_chat_store"
_T = TypeVar("_T")


def _facade_attr(name: str, default: _T) -> _T:
    module = sys.modules.get(_STORE_LOGGER)
    return getattr(module, name, default) if module is not None else default


class TurnLifecycle:
    def __init__(self, store: ChatStoreFacade) -> None:
        self._store = store

    def turn_texts(self, conn: sqlite3.Connection, owner: str, body: dict[str, Any]) -> list[str]:
        return [self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, owner, identity, conn.execute("SELECT body FROM requests WHERE id=? AND owner=?", (identity, owner)).fetchone()["body"])["text"]
                for identity in body["sources"]]

    def _partition_commands(self, conn: sqlite3.Connection, owner: str, commands: list[ChatCommand]) -> tuple[list[dict[str, Any]], list[tuple[ChatCommand, str, str]]]:
        receipts: list[dict[str, Any]] = []
        pending: list[tuple[ChatCommand, str, str]] = []
        for command in commands:
            request_key = self._store.cipher.index("request", command.owner, command.request_id)
            client_key = self._store.cipher.index("client", command.owner, command.client_message_id)
            existing = conn.execute("SELECT * FROM requests WHERE owner=? AND (request_key=? OR client_key=?)", (owner, request_key, client_key)).fetchone()
            if existing:
                previous = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, owner, existing["id"], existing["body"])
                if any(previous[k] != scrub_locations(getattr(command, k)) for k in ("request_id", "client_message_id", "text", "context_revision")):
                    raise VersionConflict("request identity reused with changed input")
                if ((previous.get("metadata") or {}).get("images") or []) != ((command.metadata or {}).get("images") or []):
                    raise VersionConflict("request identity reused with changed images")
                receipts.append({"turn_id": existing["turn_id"], "message_id": existing["id"], "duplicate": True})
                continue
            validate_text((command.metadata or {}).get("attachment", "") if command.intent == "interaction" else command.text)
            pending.append((command, request_key, client_key))
        return receipts, pending

    @staticmethod
    def _validate_image_budget(pending: list[tuple[ChatCommand, str, str]]) -> tuple[int, int, int, int]:
        max_images = max(1, int(os.getenv("VISION_MAX_IMAGE_COUNT", "3")))
        max_bytes = _facade_attr("MAX_INLINE_IMAGE_BYTES", MAX_INLINE_IMAGE_BYTES)
        incoming_images = sum(len((command.metadata or {}).get("images") or []) for command, _, _ in pending)
        if incoming_images > max_images:
            raise ValueError("image count exceeds the logical turn limit")
        incoming_bytes = sum(len(base64.b64decode(img["dataBase64"])) for command, _, _ in pending for img in ((command.metadata or {}).get("images") or []))
        if incoming_bytes > max_bytes:
            raise ValueError("image bytes exceed the logical turn limit")
        return max_images, max_bytes, incoming_images, incoming_bytes

    def _turn_image_usage(self, conn: sqlite3.Connection, owner: str, body: dict[str, Any]) -> tuple[int, int]:
        if body.get("image_count") is not None and body.get("image_bytes") is not None:
            return body["image_count"], body["image_bytes"]
        count, total_bytes = 0, 0
        for source_id in body["sources"]:
            source_row = conn.execute("SELECT body FROM requests WHERE id=? AND owner=?", (source_id, owner)).fetchone()
            images = (self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, owner, source_id, source_row["body"]).get("metadata") or {}).get("images") or []
            count += len(images)
            total_bytes += sum(len(base64.b64decode(img["dataBase64"])) for img in images)
        return count, total_bytes

    def _find_mergeable_turn(self, conn: sqlite3.Connection, owner: str, pending: list[tuple[ChatCommand, str, str]], now: float, *, merge_pending: bool, incoming_interactions: int, limits: tuple[int, int, int, int]) -> tuple[sqlite3.Row | None, dict[str, Any] | None]:
        max_images, max_bytes, incoming_images, incoming_bytes = limits
        candidates = conn.execute("SELECT * FROM chat_turns WHERE owner=? AND status IN ('pending','running','completed') AND deadline>? ORDER BY created DESC,rowid DESC", (owner, now))
        for candidate in candidates:
            row, body = self._store._turn(conn, candidate["id"])
            if incoming_interactions or any(state != "confirmed" for state in body.get("payments", {}).values()):
                continue
            if body.get("dispatched_at") or body.get("revoked"):
                continue
            job = conn.execute("SELECT status, attempts, max_attempts, lease_until FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
            if not job or job["status"] in ("failed", "cancelled"):
                continue
            live_running = job["status"] == "running" and job["attempts"] < job["max_attempts"] and (job["lease_until"] or 0) > now
            in_flight = row["status"] in ("running", "completed") or live_running
            if not (in_flight or (merge_pending and body.get("merge_pending") and job["status"] == "pending")):
                continue
            if not turn_fits([*self.turn_texts(conn, owner, body), *[c.text for c, _, _ in pending]]):
                break
            image_count, image_bytes = self._turn_image_usage(conn, owner, body)
            if image_count + incoming_images > max_images or image_bytes + incoming_bytes > max_bytes:
                break
            body["image_count"], body["image_bytes"] = image_count, image_bytes
            if row["status"] == "completed":
                self._store._revoke_reply(conn, row, body, "new_input")
                body["result"], body["memory_refs"] = None, []
                body.pop("revoked", None)
                conn.execute("UPDATE jobs SET status='pending',available=?,lease_token=NULL,lease_until=NULL WHERE id=?", (now, body["job_id"]))
            return row, body
        return None, None

    def _persist_group(self, conn: sqlite3.Connection, owner: str, owner_id: str, pending: list[tuple[ChatCommand, str, str]], now: float, *, delay: float, merge_pending: bool, memory_first: bool, incoming_interactions: int, receipts: list[dict[str, Any]]) -> None:
        limits = self._validate_image_budget(pending)
        turn_row, turn_body = self._find_mergeable_turn(conn, owner, pending, now, merge_pending=merge_pending, incoming_interactions=incoming_interactions, limits=limits)
        if turn_row is None or turn_body is None:
            turn_id = new_id()
            turn_body = {"owner": owner_id, "sources": [], "merge_pending": merge_pending, "result": None, "image_count": 0, "image_bytes": 0, "phases": [{"phase": "accepted", "at": now, "generation": 1}]}
            turn_body["job_id"] = self._store._enqueue(conn, owner, "chat", turn_id, {"kind": "chat", "turn_id": turn_id, "dependencies": []})
            conn.execute("INSERT INTO chat_turns VALUES (?,?,'pending',1,?,?,?)", (turn_id, owner, now, now + _facade_attr("TURN_GENERATION_BUDGET", 120.0), self._store.cipher.encrypt(Domain.DERIVED, owner, turn_id, turn_body)))
            turn_row, _ = self._store._turn(conn, turn_id)
        turn_id = turn_row["id"]
        turn_body.pop("memory_control_result", None)
        turn_body["memory_first"] = bool(memory_first or turn_body.get("memory_first"))
        seen: set[str] = set()
        for command, request_key, client_key in pending:
            if request_key in seen:
                raise VersionConflict("duplicate request within the same batch")
            seen.add(request_key)
            message_id = new_id()
            conn.execute("INSERT INTO requests VALUES (?,?,?,?,?,?)", (owner, request_key, client_key, message_id, turn_id, self._store.cipher.encrypt(Domain.SOURCE_MESSAGE, owner, message_id, {**asdict(command), "received_at": now})))
            turn_body["sources"].append(message_id)
            images = (command.metadata or {}).get("images") or []
            turn_body["image_count"] += len(images)
            turn_body["image_bytes"] += sum(len(base64.b64decode(img["dataBase64"])) for img in images)
            extraction_epoch = self._store._context.extraction_epoch(conn, owner)
            self._store._enqueue(conn, owner, "extract", message_id, {"kind": "extract", "message_id": message_id, "turn_id": turn_id, "permission_epoch": extraction_epoch, "dependencies": []})
            if command.intent == "interaction":
                turn_body.setdefault("payments", {})[message_id] = "pending"
                recovery = self._store._enqueue(conn, owner, "interaction_reconcile", message_id, {"kind": "interaction_reconcile", "message_id": message_id, "turn_id": turn_id, "dependencies": []})
                conn.execute("UPDATE jobs SET available=? WHERE id=?", (now + 15, recovery))
            receipts.append({"turn_id": turn_id, "message_id": message_id, "duplicate": False})
        appended = len(turn_body["sources"]) > len(pending)
        self._store._save_turn(conn, turn_row, turn_body, status="pending" if turn_row["status"] == "completed" else None, generation=turn_row["generation"] + int(appended))
        conn.execute("UPDATE jobs SET available=? WHERE id=? AND status='pending'", (min(now + delay, turn_row["created"] + 25, turn_row["deadline"] - 1), turn_body["job_id"]))

    def accept(self, commands: list[ChatCommand], *, delay: float = 0, merge_pending: bool = False, memory_first: bool = False) -> list[dict[str, Any]]:
        if not commands or len({c.owner for c in commands}) != 1 or not 0 <= delay <= 20:
            raise ValueError("a bounded batch for one authenticated owner is required")
        owner, now = self._store.cipher.index("owner", commands[0].owner), self._store.clock()
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            conn.execute("INSERT OR IGNORE INTO chat_owners VALUES (?,?)", (owner, self._store.cipher.encrypt(Domain.DERIVED, owner, "owner", {"owner": commands[0].owner})))
            receipts, pending = self._partition_commands(conn, owner, commands)
            if not pending:
                return receipts
            self._store._proactive.on_real_user_input(conn, owner, [command for command, _, _ in pending])
            incoming_interactions = sum(command.intent == "interaction" for command, _, _ in pending)
            if incoming_interactions > 1:
                raise ValueError("only one interaction is allowed per logical turn")
            if incoming_interactions and len(pending) != 1:
                raise ValueError("unpaid interaction must have an isolated intent")
            groups: list[list[tuple[ChatCommand, str, str]]] = [[]]
            for item in pending:
                if groups[-1] and not turn_fits([*[c.text for c, _, _ in groups[-1]], item[0].text]):
                    groups.append([])
                groups[-1].append(item)
            for group in groups:
                self._persist_group(conn, owner, commands[0].owner, group, now, delay=delay, merge_pending=merge_pending, memory_first=memory_first, incoming_interactions=incoming_interactions, receipts=receipts)
            return receipts

    def _refresh_same_turn_fact(self, conn: sqlite3.Connection, owner: str, entity_id: str, event: str, turn: sqlite3.Row, body: dict[str, Any]) -> bool:
        fact_row, fact_data = self._store._fact(conn, owner, entity_id)
        if not self._store._model_eligible(conn, owner, fact_row, fact_data):
            return False
        body["permission_epoch"] = conn.execute("SELECT seq FROM events WHERE id=?", (event,)).fetchone()[0]
        if "delivery_memory_refs" in body:
            body["delivery_memory_refs"] = [
                {**ref, "revision": fact_row["revision"], "revision_id": fact_data["revision_id"], "permission_version": fact_data["permission_version"], "text": fact_data["text"]}
                if ref["fact_id"] == entity_id else ref for ref in body["delivery_memory_refs"]
            ]
        self._store._save_turn(conn, turn, body)
        return True

    def _invalidate_changed_turn(self, conn: sqlite3.Connection, turn: sqlite3.Row, body: dict[str, Any]) -> None:
        try:
            self._store._check_reply_delivery(conn, turn, body)
        except (VersionConflict, PermissionDenied):
            if body.get("proactive"):
                self._store._proactive.silence_proactive_topic(conn, turn, body)
            else:
                self._store._revoke_reply(conn, turn, body, "dependencies_changed")
            self._store._save_turn(conn, turn, body, status="cancelled")

    def on_entity_changed(self, conn: sqlite3.Connection, owner: str, entity_id: str, action: str, event: str) -> None:
        if action not in ("disabled", "restored", "updated"):
            return
        origin_turn = getattr(self._store, "_extracting_turn_id", None)
        for row in conn.execute("SELECT id FROM chat_turns WHERE owner=? AND status='completed'", (owner,)).fetchall():
            turn, body = self._store._turn(conn, row["id"])
            if (body.get("delivery_completed_at") if body.get("proactive") else body.get("dispatched_at")) or body.get("revoked"):
                continue
            if action == "updated" and origin_turn and turn["id"] == origin_turn and not body.get("memory_first"):
                if self._refresh_same_turn_fact(conn, owner, entity_id, event, turn, body):
                    continue
            self._invalidate_changed_turn(conn, turn, body)

    def restart_changed_turn(self, job: dict[str, Any], snapshot: dict[str, Any]) -> bool:
        with self._store._transaction() as conn:
            self._store._lease(conn, job)
            row, body = self._store._turn(conn, snapshot["turn_id"])
            if row["deadline"] <= self._store.clock() or row["status"] == "cancelled":
                return False
            if row["generation"] == snapshot["generation"]:
                if not snapshot.get("recent_exchanges"):
                    return False
                try:
                    self._store._context.assert_recent_exchanges(conn, row, body, snapshot, self._store._context.permission_epoch(conn, row["owner"]))
                except VersionConflict:
                    body["draft_count"] = 0
                else:
                    return False
            self._store._save_turn(conn, row, body, status="pending")
            conn.execute("UPDATE jobs SET status='pending',available=?,lease_token=NULL,lease_until=NULL WHERE id=?", (self._store.clock(), job["job_id"]))
            return True

    def reserve_draft(self, snapshot: dict[str, Any]) -> None:
        self._store.assert_snapshot(snapshot)
        with self._store._transaction() as conn:
            row, body = self._store._turn(conn, snapshot["turn_id"])
            if row["generation"] != snapshot["generation"]:
                raise VersionConflict("draft input changed")
            count = body.get("draft_count", 0)
            if count >= _facade_attr("TURN_DRAFT_BUDGET", 5):
                raise DraftBudgetExceeded("turn draft budget exhausted")
            body.update(draft_count=count + 1, controlled=True, public_policy_version=PUBLIC_POLICY_VERSION)
            self._store._save_turn(conn, row, body)

    def record_phase(self, snapshot: dict[str, Any], phase: str) -> None:
        if phase not in ("context_ready", "generating", "checking", "ready_to_commit"):
            raise ValueError("unknown internal phase")
        with self._store._transaction() as conn:
            row, body = self._store._turn(conn, snapshot["turn_id"])
            if row["generation"] != snapshot["generation"]:
                raise VersionConflict("phase belongs to an obsolete generation")
            body.setdefault("phases", []).append({"phase": phase, "at": self._store.clock(), "generation": row["generation"]})
            body["phases"] = body["phases"][-20:]
            self._store._save_turn(conn, row, body)

    def _extract_blocked_by_chat(self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict[str, Any], turn: sqlite3.Row, body: dict[str, Any], kinds: Collection[str] | None, can_deliver: Callable[..., Any] | None) -> bool:
        if body.get("memory_first") or kinds is None or "chat" not in kinds:
            return False
        chat_job = conn.execute("SELECT status FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
        if turn["status"] in ("pending", "running") and turn["deadline"] > self._store.clock() and chat_job is not None and chat_job["status"] not in ("failed", "cancelled"):
            return True
        if not (turn["status"] == "completed" and not body.get("dispatched_at") and not body.get("revoked") and "deliver" in kinds and (can_deliver is None or can_deliver(conn, row, payload))):
            return False
        delivery_id = (body.get("result") or {}).get("deliveryId")
        if not delivery_id:
            return False
        d_job = conn.execute("SELECT status FROM jobs WHERE id=(SELECT job_id FROM outbox WHERE id=?)", (delivery_id,)).fetchone()
        return bool(d_job and d_job["status"] in ("pending", "retry_wait", "running"))

    def _claim_extract_allowed(self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict[str, Any], *, kinds: Collection[str] | None, can_deliver: Callable[..., Any] | None) -> bool:
        turn, body = self._store._turn(conn, payload["turn_id"])
        if body.get("payments", {}).get(payload["message_id"], "confirmed") != "confirmed" or self._extract_blocked_by_chat(conn, row, payload, turn, body, kinds, can_deliver):
            return False
        source = conn.execute("SELECT rowid FROM requests WHERE id=? AND owner=?", (payload["message_id"], row["owner"])).fetchone()
        for other in conn.execute("SELECT * FROM jobs WHERE owner=? AND status IN ('pending','retry_wait','running') AND id<>?", (row["owner"], row["id"])):
            value = self._store.cipher.decrypt(Domain.JOB, other["owner"], other["id"], other["body"])
            if value.get("kind") != "extract":
                continue
            if other["status"] == "running" and other["lease_until"] > self._store.clock():
                return False
            earlier = conn.execute("SELECT rowid FROM requests WHERE id=? AND owner=?", (value["message_id"], row["owner"])).fetchone()
            if source and earlier and earlier["rowid"] < source["rowid"]:
                _, other_turn = self._store._turn(conn, value["turn_id"])
                if other_turn.get("payments", {}).get(value["message_id"], "confirmed") == "confirmed":
                    return False
        return True

    def _claim_deliver_allowed(self, conn: sqlite3.Connection, payload: dict[str, Any]) -> bool:
        event = conn.execute("SELECT * FROM events WHERE id=?", (payload["event_id"],)).fetchone()
        if not event:
            return True
        value = self._store.cipher.decrypt(Domain.EVENT, event["owner"], event["id"], event["body"])
        if value["action"] != "proactive_committed":
            return True
        turn, body = self._store._turn(conn, value["entity_id"])
        try:
            self._store._check_reply_delivery(conn, turn, body)
        except (PermissionDenied, VersionConflict):
            self._store._proactive.silence_proactive_topic(conn, turn, body)
            return False
        return True

    def _claim_reconcile_allowed(self, conn: sqlite3.Connection, payload: dict[str, Any]) -> bool:
        turn, body = self._store._turn(conn, payload["turn_id"])
        chat = conn.execute("SELECT status FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
        confirmed = body.get("payments", {}).get(payload["message_id"]) == "confirmed"
        return not (confirmed and turn["status"] not in ("completed", "cancelled") and turn["deadline"] > self._store.clock() and chat and chat["status"] not in ("failed", "cancelled"))

    def _claim_chat_allowed(self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict[str, Any]) -> bool:
        turn, body = self._store._turn(conn, payload["turn_id"])
        if turn["deadline"] <= self._store.clock():
            self._store._save_turn(conn, turn, body, status="failed")
            conn.execute("UPDATE jobs SET status='failed',lease_token=NULL,lease_until=NULL WHERE id=?", (row["id"],))
            return False
        for previous in conn.execute("SELECT id FROM chat_turns WHERE owner=? AND status IN ('pending','running') AND rowid<(SELECT rowid FROM chat_turns WHERE id=?) ORDER BY rowid", (row["owner"], turn["id"])):
            older, old_body = self._store._turn(conn, previous["id"])
            if any(state != "confirmed" for state in old_body.get("payments", {}).values()):
                continue
            older_job = conn.execute("SELECT status FROM jobs WHERE id=?", (old_body["job_id"],)).fetchone()
            if older_job and older_job["status"] not in ("failed", "cancelled") and older["deadline"] > self._store.clock() and not old_body.get("dispatched_at") and not old_body.get("revoked"):
                return False
        if body.get("memory_first"):
            for source_id in body["sources"]:
                extraction = conn.execute("SELECT status FROM jobs WHERE dedupe=?", (self._store.cipher.index("job", row["owner"], "extract", source_id),)).fetchone()
                if extraction and extraction["status"] not in ("succeeded", "cancelled", "failed"):
                    return False
        if any(state != "confirmed" for state in body.get("payments", {}).values()):
            return False
        active = conn.execute("SELECT * FROM jobs WHERE owner=? AND status='running' AND lease_until>? AND id<>?", (row["owner"], self._store.clock(), row["id"]))
        return not any(self._store.cipher.decrypt(Domain.JOB, j["owner"], j["id"], j["body"]).get("kind") == "chat" for j in active)

    def claim_allowed(self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict[str, Any], *, kinds: Collection[str] | None = None, can_deliver: Callable[..., Any] | None = None) -> bool:
        kind = payload.get("kind")
        if kind == "extract":
            return self._claim_extract_allowed(conn, row, payload, kinds=kinds, can_deliver=can_deliver)
        if kind == "deliver":
            return self._claim_deliver_allowed(conn, payload)
        if kind == "interaction_reconcile":
            return self._claim_reconcile_allowed(conn, payload)
        return True if kind != "chat" else self._claim_chat_allowed(conn, row, payload)

    def can_claim_delivery(self, conn: sqlite3.Connection, row: sqlite3.Row, available: Callable[[str], Any]) -> bool:
        identity = conn.execute("SELECT body FROM chat_owners WHERE owner=?", (row["owner"],)).fetchone()
        return bool(identity and available(self._store.cipher.decrypt(Domain.DERIVED, row["owner"], "owner", identity["body"])["owner"]))

    def lease(self, conn: sqlite3.Connection, job: dict[str, Any]) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (job["job_id"],)).fetchone()
        if not row or row["status"] != "running" or row["lease_token"] != job["lease_token"] or row["lease_until"] <= self._store.clock():
            raise VersionConflict("worker lease is no longer current")
        if self._store.cipher.decrypt(Domain.JOB, row["owner"], row["id"], row["body"]) != job.get("payload"):
            raise PermissionDenied("job input differs from its durable authenticated payload")
        return row

    def source_for_job(self, job: dict[str, Any]) -> dict[str, Any]:
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            row = self._store._lease(conn, job)
            if job["payload"].get("kind") != "extract":
                raise PermissionDenied("job is not an extraction")
            source = conn.execute("SELECT * FROM requests WHERE id=? AND owner=?", (job["payload"]["message_id"], row["owner"])).fetchone()
            if source is None:
                raise PermissionDenied("source unavailable")
            return self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, row["owner"], source["id"], source["body"])

    def renew(self, job_id: str, lease_token: str, *, lease_seconds: float = 30) -> None:
        if not 0 < lease_seconds <= 300:
            raise ValueError("invalid lease duration")
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row or row["status"] != "running" or row["lease_token"] != lease_token or row["lease_until"] <= self._store.clock():
                raise VersionConflict("worker lease is no longer current")
            payload = self._store.cipher.decrypt(Domain.JOB, row["owner"], row["id"], row["body"])
            if not self._store._eligible(conn, row["owner"], payload.get("dependencies", [])):
                raise PermissionDenied("job dependencies changed")
            if payload.get("kind") == "chat":
                turn, body = self._store._turn(conn, payload["turn_id"])
                epoch = self._store._context.permission_epoch(conn, row["owner"])
                if body.get("permission_epoch", epoch) != epoch or turn["deadline"] <= self._store.clock():
                    raise PermissionDenied("generation context changed")
            conn.execute("UPDATE jobs SET lease_until=? WHERE id=?", (self._store.clock() + lease_seconds, job_id))

    def ready(self, owner: str, turn_ids: Iterable[str]) -> None:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            for turn_id in turn_ids:
                row, body = self._store._turn(conn, turn_id)
                if row["owner"] != key:
                    raise PermissionDenied("turn owner mismatch")
                conn.execute("UPDATE jobs SET available=? WHERE id=? AND status='pending'", (self._store.clock(), body["job_id"]))

    def cancel(self, owner: str, turn_id: str) -> dict[str, Any] | None:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            row, body = self._store._turn(conn, turn_id)
            if row["owner"] != key:
                raise PermissionDenied("turn owner mismatch")
            if row["status"] == "completed":
                return body["result"]
            body["payments"] = {identity: "cancelled" for identity in body.get("payments", {})}
            self._store._save_turn(conn, row, body, status="cancelled", generation=row["generation"] + 1)
            conn.execute("UPDATE jobs SET status='cancelled',lease_token=NULL,lease_until=NULL WHERE id=?", (body["job_id"],))
            for source_id in body["sources"]:
                conn.execute("UPDATE jobs SET status='cancelled' WHERE dedupe=? AND status IN ('pending','retry_wait')", (self._store.cipher.index("job", key, "extract", source_id),))
            return None
