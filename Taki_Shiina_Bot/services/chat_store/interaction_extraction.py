"""Extraction commit/validation and virtual interaction payment transactions."""
from __future__ import annotations

import logging
import os
import sqlite3
from typing import TYPE_CHECKING, Any, Callable, Iterable, Protocol

from services.contracts import Domain, new_id
from services.chat_store.foundation_store import PermissionDenied, VersionConflict
from services.chat.input_budget import turn_fits

if TYPE_CHECKING:
    from services.contracts import ChatStoreFacade

    class _CandidateSnapshot(Protocol):
        owner: str
        revision_head: object
        expires_at: float | None
        all_enabled: bool

_STORE_LOGGER = "services.reliable_chat_store"


class InteractionExtraction:
    def __init__(self, store: ChatStoreFacade) -> None:
        self._store = store

    def turn_is_memory_first(self, job: dict[str, Any]) -> bool:
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            self._store._lease(conn, job)
            if job["payload"].get("kind") != "extract":
                raise PermissionDenied("job is not an extraction")
            _, body = self._store._turn(conn, job["payload"]["turn_id"])
            return bool(body.get("memory_first"))

    def fail_background_extraction(self, job: dict[str, Any]) -> None:
        with self._store._transaction() as conn:
            row = self._store._lease(conn, job)
            conn.execute("UPDATE jobs SET status='failed',lease_token=NULL,lease_until=NULL WHERE id=?", (row["id"],))

    def incomplete_extraction(self, job: dict[str, Any]) -> None:
        with self._store._transaction() as conn:
            row = self._store._lease(conn, job)
            turn, body = self._store._turn(conn, job["payload"]["turn_id"])
            body.update(memory_identity_unresolved=True, memory_extraction_incomplete=True)
            self._store._save_turn(conn, turn, body)
            conn.execute("UPDATE jobs SET status='failed',lease_token=NULL,lease_until=NULL WHERE id=?", (row["id"],))

    def extraction_context_allowed(self, job: dict[str, Any]) -> bool:
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            row = self._store._lease(conn, job)
            if job["payload"].get("kind") != "extract":
                raise PermissionDenied("job is not an extraction")
            epoch = self._store._context.extraction_epoch(conn, row["owner"])
            return job["payload"].get("permission_epoch") == epoch

    def assert_extraction_snapshot(self, job: dict[str, Any], candidates: _CandidateSnapshot | Iterable[dict[str, Any]]) -> None:
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            row = self._store._lease(conn, job)
            self._assert_extraction_snapshot(conn, row, job, candidates)

    def _assert_extraction_snapshot(
        self, conn: sqlite3.Connection, row: sqlite3.Row, job: dict[str, Any], candidates: _CandidateSnapshot | Iterable[dict[str, Any]]
    ) -> None:
        if job["payload"].get("permission_epoch") != self._store._context.extraction_epoch(conn, row["owner"]):
            raise PermissionDenied("extraction permission changed before outbound call")
        if hasattr(candidates, "revision_head") and (
            candidates.owner != row["owner"]
            or candidates.revision_head != self._store._extraction_revision_head(conn, row["owner"])
            or (candidates.expires_at is not None and self._store.clock() >= candidates.expires_at)
        ):
            raise VersionConflict("extraction candidate collection changed")
        if hasattr(candidates, "revision_head"):
            return
        for ref in candidates:
            current, data = self._store._fact(conn, row["owner"], ref["fact_id"])
            if current["revision"] != ref["revision"] or not data.get("enabled"):
                raise VersionConflict("extraction candidate changed before outbound call")

    def _apply_extraction_facts(
        self, conn: sqlite3.Connection, row: sqlite3.Row, source_row: sqlite3.Row,
        text: str, facts: list[Any], permission_state: dict[str, Any], deferred: Iterable[str],
    ) -> list[str]:
        if os.getenv("MEMORY_COLLECTION_ENABLED", "0") != "1":
            return []
        if deferred:
            turn, body = self._store._turn(conn, source_row["turn_id"])
            body["deferred_memory_ids"] = sorted(set(body.get("deferred_memory_ids", ())).union(deferred))
            self._store._save_turn(conn, turn, body)
        identities: list[str] = []
        self._store._extracting_turn_id = source_row["turn_id"]
        try:
            for item in facts[:20]:
                identity = self._store._apply_evidence(conn, row["owner"], source_row["id"], source_row["turn_id"], text, item, permission_state)
                if identity and identity not in identities:
                    identities.append(identity)
        finally:
            self._store._extracting_turn_id = None
        return identities

    def commit_extraction(
        self, job: dict[str, Any], facts: list[Any], *, candidates: _CandidateSnapshot | Iterable[dict[str, Any]] | None = None, deferred: Iterable[str] = ()
    ) -> list[str]:
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            row = self._store._lease(conn, job)
            if job["payload"].get("kind") != "extract":
                raise PermissionDenied("job is not an extraction")
            epoch = self._store._context.extraction_epoch(conn, row["owner"])
            if job["payload"].get("permission_epoch") != epoch:
                # 权限变化中止提取；当前轮不能将未知受影响的记忆带入回复。
                turn, body = self._store._turn(conn, job["payload"]["turn_id"])
                body.update(memory_identity_unresolved=True, memory_extraction_incomplete=True)
                self._store._save_turn(conn, turn, body)
                conn.execute("UPDATE jobs SET status='cancelled',lease_token=NULL,lease_until=NULL WHERE id=?", (job["job_id"],))
                return []
            if candidates is not None:
                self._assert_extraction_snapshot(conn, row, job, candidates)
            permission_state = {"all_enabled": candidates.all_enabled} if candidates is not None and hasattr(candidates, "all_enabled") else {}
            source_id = job["payload"]["message_id"]
            source_row = conn.execute("SELECT * FROM requests WHERE id=? AND owner=?", (source_id, row["owner"])).fetchone()
            if source_row is None or source_row["turn_id"] != job["payload"]["turn_id"]:
                raise PermissionDenied("extraction source mismatch")
            source = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, row["owner"], source_id, source_row["body"])
            text = (source.get("metadata") or {}).get("attachment", "") if source.get("intent") == "interaction" else source["text"]
            identities = self._apply_extraction_facts(conn, row, source_row, text, facts, permission_state, deferred)
            conn.execute("UPDATE jobs SET status='succeeded',lease_token=NULL,lease_until=NULL WHERE id=?", (job["job_id"],))
            return identities

    def request(self, owner: str, request_id: str) -> dict[str, Any] | None:
        key = self._store.cipher.index("owner", owner)
        request_key = self._store.cipher.index("request", owner, request_id)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            row = conn.execute("SELECT * FROM requests WHERE owner=? AND request_key=?", (key, request_key)).fetchone()
            if row is None:
                return None
            turn, body = self._store._turn(conn, row["turn_id"])
            if turn["owner"] != key:
                raise PermissionDenied("request turn owner mismatch")
            return {
                "turn_id": row["turn_id"],
                "source": self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, row["id"], row["body"]),
                "operation": self.operation(conn, turn, body),
            }

    def operation(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any]) -> dict[str, Any]:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
        # 三个语义必须分开：终态失败 / 被作废 / 只是预算过期但仍在跑。
        terminal = row["status"] in ("cancelled", "failed") or job["status"] in ("cancelled", "failed")
        expired = row["deadline"] <= self._store.clock()
        if row["status"] == "completed":
            status = "completed"
        elif terminal:
            status = "failed"
        elif expired:
            status = "expired"
        else:
            status = "processing"
        sources: list[dict[str, Any]] = []
        for identity in body["sources"]:
            source = conn.execute("SELECT body FROM requests WHERE id=?", (identity,)).fetchone()
            value = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, row["owner"], identity, source["body"])
            metadata = value.get("metadata") or {}
            sources.append({
                "requestId": value["request_id"],
                "clientMessageId": value["client_message_id"],
                "messageId": value["request_id"] if value.get("intent") == "interaction" else value["client_message_id"],
                "role": "user",
                "userId": value["owner"],
                "content": value["text"],
                "timestamp": int(value["received_at"] * 1000),
                "imageCount": len(metadata.get("images") or []),
                "contentType": "interaction" if value.get("intent") == "interaction" else "mixed" if metadata.get("images") else "text",
            })
        failure = body.get("failure") or {}
        payload = self._store.cipher.decrypt(Domain.JOB, row["owner"], job["id"], job["body"])
        pending = status in ("processing", "expired")
        return {
            "status": status,
            "requestIds": [source["requestId"] for source in sources],
            "sources": sources,
            **({"replyMessageId": body["result"]["messageId"]} if status == "completed" else {}),
            "failureCategory": failure.get("failureCategory", payload.get("final_failure_category") or payload.get("failure_category", "generation")) if status == "failed" else None,
            "failureCode": failure.get("errorCode", 40204) if status == "failed" else None,
            "refundStatus": failure.get("refundStatus", "pending" if body.get("payments") else "none") if status == "failed" else "none",
            "retryable": status in ("processing", "failed", "expired"),
            "recoveryAction": "poll_status" if pending else "resend_new_request" if status == "failed" else "none",
        }

    def record_interaction_failure(
        self, owner: str, request_id: str, category: str, refund_status: str, error_code: int = 40204
    ) -> dict[str, Any]:
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            _, _, row, body = self.interaction(conn, owner, request_id)
            if row["status"] == "completed":
                raise VersionConflict("committed interaction cannot fail")
            previous = body.get("failure") or {}
            body["failure"] = {
                "failureCategory": previous.get("failureCategory", category),
                "refundStatus": refund_status,
                "errorCode": previous.get("errorCode", error_code),
            }
            self._store._save_turn(conn, row, body)
            return self.operation(conn, row, body)

    def failed_operations(self, owner: str) -> list[dict[str, Any]]:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            results: list[dict[str, Any]] = []
            for row in conn.execute("SELECT * FROM chat_turns WHERE owner=? AND status<>'completed' ORDER BY created", (key,)):
                _, body = self._store._turn(conn, row["id"])
                if body.get("proactive"):
                    continue
                try:
                    op = self.operation(conn, row, body)
                except KeyError:
                    logging.getLogger(_STORE_LOGGER).warning("history_operation_invalid reason=missing_required_field", exc_info=True)
                    raise
                if op["status"] == "failed" and op["requestIds"]:
                    results.append(op)
            return results

    def interaction(
        self, conn: sqlite3.Connection, owner: str, request_id: str
    ) -> tuple[sqlite3.Row, dict[str, Any], sqlite3.Row, dict[str, Any]]:
        key = self._store.cipher.index("owner", owner)
        source = conn.execute(
            "SELECT * FROM requests WHERE owner=? AND request_key=?",
            (key, self._store.cipher.index("request", owner, request_id)),
        ).fetchone()
        if source is None:
            raise VersionConflict("interaction intent unavailable")
        command = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, source["id"], source["body"])
        if command.get("intent") != "interaction":
            raise PermissionDenied("request is not an interaction")
        row, body = self._store._turn(conn, source["turn_id"])
        if row["owner"] != key:
            raise PermissionDenied("interaction turn owner mismatch")
        # 升级前已接收但未支付的混合轮次，也必须先拆出礼物才能扣款或补偿。
        if row["status"] == "pending" and len(body["sources"]) > 1 and body.get("payments", {}).get(source["id"]) in ("pending", "paid"):
            turn_id = new_id()
            job_id = self._store._enqueue(conn, key, "chat", turn_id, {"kind": "chat", "turn_id": turn_id, "dependencies": []})
            isolated = {
                "owner": owner, "sources": [source["id"]], "payments": {source["id"]: body["payments"].pop(source["id"])},
                "job_id": job_id, "result": None, "merge_pending": False, "memory_first": body.get("memory_first", False),
                "image_count": 0, "image_bytes": 0, "phases": [{"phase": "accepted", "at": row["created"], "generation": 1}],
            }
            conn.execute(
                "INSERT INTO chat_turns VALUES (?,?,'pending',1,?,?,?)",
                (turn_id, key, row["created"], row["deadline"], self._store.cipher.encrypt(Domain.DERIVED, key, turn_id, isolated)),
            )
            body["sources"].remove(source["id"])
            self._store._save_turn(conn, row, body, generation=row["generation"] + 1)
            conn.execute("UPDATE requests SET turn_id=? WHERE id=?", (turn_id, source["id"]))
            self._store._move_interaction_jobs(conn, key, source["id"], turn_id)
            source = conn.execute("SELECT * FROM requests WHERE id=?", (source["id"],)).fetchone()
            row, body = self._store._turn(conn, turn_id)
        return source, command, row, body

    def move_interaction_jobs(self, conn: sqlite3.Connection, owner_key: str, source_id: str, turn_id: str) -> None:
        for kind in ("extract", "interaction_reconcile"):
            dedupe = self._store.cipher.index("job", owner_key, kind, source_id)
            job = conn.execute("SELECT * FROM jobs WHERE dedupe=?", (dedupe,)).fetchone()
            payload = self._store.cipher.decrypt(Domain.JOB, owner_key, job["id"], job["body"])
            payload["turn_id"] = turn_id
            conn.execute("UPDATE jobs SET body=? WHERE id=?", (self._store.cipher.encrypt(Domain.JOB, owner_key, job["id"], payload), job["id"]))

    def confirm_payment(self, conn: sqlite3.Connection, source: sqlite3.Row, row: sqlite3.Row, body: dict[str, Any]) -> None:
        state = body.get("payments", {}).get(source["id"])
        if row["status"] in ("cancelled", "completed") or row["deadline"] <= self._store.clock() or state not in ("pending", "paid", "confirmed"):
            raise VersionConflict("interaction payment is no longer pending")
        body["payments"][source["id"]] = "paid"
        self._store._save_turn(conn, row, body)

    def _find_payment_merge_target(
        self, conn: sqlite3.Connection, row: sqlite3.Row, command: dict[str, Any]
    ) -> tuple[sqlite3.Row, dict[str, Any]] | None:
        if not (command.get("metadata") or {}).get("merge_after_payment"):
            return None
        candidates = conn.execute(
            "SELECT id FROM chat_turns WHERE owner=? AND status='pending' AND id<>? AND deadline>? ORDER BY created DESC,rowid DESC",
            (row["owner"], row["id"], self._store.clock()),
        ).fetchall()
        for candidate in candidates:
            other, value = self._store._turn(conn, candidate["id"])
            job = conn.execute("SELECT status FROM jobs WHERE id=?", (value["job_id"],)).fetchone()
            if not (value.get("merge_pending") and not value.get("payments") and not value.get("dispatched_at") and job and job["status"] == "pending"):
                continue
            if not turn_fits([*self._store._lifecycle.turn_texts(conn, row["owner"], value), command["text"]]):
                return None
            return other, value
        return None

    def confirm_interaction(self, owner: str, request_id: str) -> str:
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            source, command, row, body = self.interaction(conn, owner, request_id)
            if body.get("payments", {}).get(source["id"]) == "confirmed":
                return row["id"]
            self._store._confirm_payment(conn, source, row, body)
            target = self._find_payment_merge_target(conn, row, command)
            if target is not None:
                other, value = target
                value["sources"].append(source["id"])
                value.setdefault("payments", {})[source["id"]] = "confirmed"
                self._store._save_turn(conn, other, value, generation=other["generation"] + 1)
                conn.execute("UPDATE chat_turns SET deadline=MIN(deadline,?) WHERE id=?", (row["deadline"], other["id"]))
                conn.execute("UPDATE requests SET turn_id=? WHERE id=?", (other["id"], source["id"]))
                # 移动原任务而不重新入队，保留提取与补偿的幂等身份。
                self._store._move_interaction_jobs(conn, row["owner"], source["id"], other["id"])
                body["sources"], body["payments"] = [], {}
                self._store._save_turn(conn, row, body, status="cancelled", generation=row["generation"] + 1)
                conn.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (body["job_id"],))
                return other["id"]
            body["payments"][source["id"]] = "confirmed"
            self._store._save_turn(conn, row, body)
            return row["id"]

    def charge_interaction(self, owner: str, request_id: str, charge: Callable[[], Any]) -> Any:
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            self.interaction(conn, owner, request_id)
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            source, _, row, body = self.interaction(conn, owner, request_id)
            if body.get("payments", {}).get(source["id"]) not in ("pending", "paid", "confirmed") or row["status"] in ("cancelled", "completed") or row["deadline"] <= self._store.clock():
                raise VersionConflict("interaction payment has already been reconciled")
            if body["payments"][source["id"]] == "confirmed":
                return charge()
            result = charge()
            self._store._confirm_payment(conn, source, row, body)
            return result

    def begin_interaction_reconciliation(self, job: dict[str, Any]) -> dict[str, Any]:
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            lease = self._store._lease(conn, job)
            if job["payload"].get("kind") != "interaction_reconcile":
                raise PermissionDenied("job is not an interaction reconciliation")
            source = conn.execute("SELECT * FROM requests WHERE id=? AND owner=?", (job["payload"]["message_id"], lease["owner"])).fetchone()
            if not source:
                raise PermissionDenied("interaction source unavailable")
            command = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, lease["owner"], source["id"], source["body"])
            source, command, row, body = self.interaction(conn, command["owner"], command["request_id"])
            state = body.get("payments", {}).get(source["id"])
            if row["status"] == "completed":
                return {**command, "turn_id": row["id"], "completed": True}
            chat = conn.execute("SELECT status FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
            if state == "confirmed" and row["status"] != "cancelled" and row["deadline"] > self._store.clock() and chat and chat["status"] not in ("failed", "cancelled"):
                raise VersionConflict("confirmed interaction is still generating")
            body["payments"][source["id"]] = "reconciling"
            self._store._save_turn(conn, row, body, status="cancelled", generation=row["generation"] + 1)
            conn.execute("UPDATE jobs SET status='cancelled',lease_token=NULL,lease_until=NULL WHERE id=?", (body["job_id"],))
            return {**command, "turn_id": row["id"]}
