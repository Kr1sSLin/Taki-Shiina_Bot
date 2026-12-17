"""Reply commit, delivery verification, revocation, failure tracking, and metrics."""
from __future__ import annotations

import math
import sqlite3
from typing import TYPE_CHECKING, Any

from services.contracts import Domain, new_id
from services.chat_store.foundation_store import PermissionDenied, StorageBusy, VersionConflict
from services.security.privacy import scrub_locations
from services.persona.proactive_store import proactive_enabled
from services.chat.public_policy import PROMPT_VERSIONS, PUBLIC_POLICY_VERSION
from services.chat.reply_check import reply_digest

if TYPE_CHECKING:
    from services.contracts import ChatStoreFacade


def _quantile(ordered: list[float], percentile: float) -> float | None:
    if not ordered:
        return None
    return ordered[max(0, math.ceil(len(ordered) * percentile) - 1)]


class ReplyCommitter:
    def __init__(self, store: ChatStoreFacade) -> None:
        self._store = store

    def turn_result(self, owner: str, turn_id: str) -> dict[str, Any]:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            row, body = self._store._turn(conn, turn_id)
            if row["owner"] != key:
                raise PermissionDenied("turn owner mismatch")
            if row["status"] == "completed":
                self._store._check_reply_delivery(conn, row, body)
            job = conn.execute("SELECT * FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
            payload = self._store.cipher.decrypt(Domain.JOB, key, job["id"], job["body"])
            return {
                "status": row["status"],
                "job_status": job["status"],
                "deadline": row["deadline"],
                "result": body["result"],
                "failure_category": payload.get("failure_category", "generation"),
            }

    def _check_proactive_delivery(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any]) -> None:
        if body.get("proactive_silent") or not proactive_enabled() or not self._store._proactive.proactive_state(conn, row["owner"])["enabled"]:
            raise PermissionDenied("proactive reminder was cancelled")
        result = body.get("result") or {}
        review = result.get("proactive_review") or {}
        if (
            review.get("approved") is not True
            or review.get("policy_version") != PUBLIC_POLICY_VERSION
            or review.get("prompt_versions") != PROMPT_VERSIONS
            or review.get("digest") != reply_digest(result)
        ):
            raise PermissionDenied("proactive review is stale")

    def check_reply_delivery(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any]) -> None:
        if body.get("proactive"):
            self._check_proactive_delivery(conn, row, body)
        if body.get("revoked") or row["status"] != "completed":
            raise PermissionDenied("reply was superseded before dispatch")
        if self._store.require_checks:
            self._store._require_complete_check(body.get("result") or {})
        if not body.get("dispatched_at") and body.get("time_state") != self._store._context.time_state():
            raise PermissionDenied("reply date changed before first dispatch")
        epoch = self._store._context.permission_epoch(conn, row["owner"])
        if not body.get("dispatched_at"):
            if epoch != body.get("permission_epoch"):
                raise PermissionDenied("undelivered reply permission changed")
            if not self._store._context.recent_exchanges_valid(conn, row["owner"], body.get("recent_turn_ids", []), epoch):
                raise PermissionDenied("undelivered reply lost a recent source")
            if body.get("recent_gift_turn_ids") and not self._store._context.recent_exchanges_valid(
                conn, row["owner"], body["recent_gift_turn_ids"], epoch
            ):
                raise PermissionDenied("undelivered reply lost a recent gift source")
        if self._store._lore_head(conn, row["owner"]) != body.get("lore_version"):
            raise PermissionDenied("official source version changed before delivery")
        self._store._validate_memories(conn, row["owner"], body.get("delivery_memory_refs", []), strict_revision=False)

    @staticmethod
    def require_complete_check(result: dict[str, Any]) -> None:
        receipt = result.get("check") or {}
        if (
            receipt.get("policy_version") != PUBLIC_POLICY_VERSION
            or receipt.get("prompt_versions") != PROMPT_VERSIONS
            or receipt.get("digest") != reply_digest(result)
            or receipt.get("approved") is not True
        ):
            raise PermissionDenied("reply lacks a current complete check")

    def revoke_reply(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any], reason: str) -> None:
        if body.get("revoked") or body.get("dispatched_at"):
            return
        for entry in conn.execute("SELECT * FROM memory_ledger WHERE owner=? AND turn_id=?", (row["owner"], row["id"])).fetchall():
            identity = f"{row['id']}:{entry['fact_id']}"
            effect = self._store.cipher.decrypt(Domain.EVIDENCE, row["owner"], identity, entry["body"])
            if effect.get("reason") != "usage" or effect.get("compensated"):
                continue
            fact, data = self._store._fact(conn, row["owner"], entry["fact_id"])
            if data.get("revision_id") == effect.get("revision_id"):
                data["weight"] = max(0, data["weight"] - effect.get("delta", 1))
                self._store._write_fact(conn, row["owner"], fact["id"], Domain(fact["domain"]), fact["revision"] + 1, data)
                self._store._change(conn, row["owner"], fact["id"], fact["revision"] + 1, "usage_revoked", ("sync",))
            effect.update(compensated=True, compensated_at=self._store.clock(), reason_detail=reason)
            conn.execute(
                "UPDATE memory_ledger SET body=? WHERE owner=? AND turn_id=? AND fact_id=?",
                (self._store.cipher.encrypt(Domain.EVIDENCE, row["owner"], identity, effect), row["owner"], row["id"], fact["id"]),
            )
        result = body.get("result") or {}
        if result.get("messageId"):
            conn.execute("DELETE FROM chat_messages WHERE id=? AND owner=?", (result["messageId"], row["owner"]))
        if result.get("deliveryId"):
            conn.execute("UPDATE jobs SET status='cancelled',lease_token=NULL,lease_until=NULL WHERE id=(SELECT job_id FROM outbox WHERE id=?)", (result["deliveryId"],))
        body["revoked"] = reason
        body["revoked_at"] = self._store.clock()
        self._store._daily.revoke_daily_references(conn, row, reason)
        self._store._change(conn, row["owner"], row["id"], row["generation"], "reply_revoked", ())

    def _is_undispatched_still_valid(self, conn: sqlite3.Connection, older_row: sqlite3.Row, older: dict[str, Any]) -> bool:
        try:
            self._store._check_reply_delivery(conn, older_row, older)
        except (PermissionDenied, VersionConflict):
            if older.get("proactive"):
                self._store._proactive.silence_proactive_topic(conn, older_row, older)
            else:
                self._store._revoke_reply(conn, older_row, older, "invalid_before_later_dispatch")
                self._store._save_turn(conn, older_row, older, status="cancelled")
            return False
        return True

    def _assert_no_earlier_undispatched(self, conn: sqlite3.Connection, turn: sqlite3.Row) -> None:
        rows = conn.execute(
            "SELECT id FROM chat_turns WHERE owner=? AND status='completed' AND rowid<(SELECT rowid FROM chat_turns WHERE id=?)",
            (turn["owner"], turn["id"]),
        )
        for previous in rows:
            older_row, older = self._store._turn(conn, previous["id"])
            if older.get("dispatched_at") or older.get("revoked"):
                continue
            if self._is_undispatched_still_valid(conn, older_row, older):
                raise StorageBusy("an earlier reply must be dispatched first")

    def mark_dispatched(self, owner: str, result: dict[str, Any]) -> None:
        """Called inside the owner's network fence immediately before transport."""
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            row = conn.execute(
                "SELECT turn_id FROM chat_messages WHERE id=? AND owner=?",
                (result["messageId"], self._store.cipher.index("owner", owner)),
            ).fetchone()
            if row is None:
                raise PermissionDenied("reply is no longer deliverable")
            turn, body = self._store._turn(conn, row["turn_id"])
            self._store._check_reply_delivery(conn, turn, body)
            self._assert_no_earlier_undispatched(conn, turn)
            if (body.get("result") or {}).get("messageId") != result["messageId"]:
                raise PermissionDenied("reply generation changed before dispatch")
            body.setdefault("dispatched_at", self._store.clock())
            body["delivery_attempts"] = body.get("delivery_attempts", 0) + 1
            self._store._save_turn(conn, turn, body)

    def mark_delivered(self, owner: str, result: dict[str, Any]) -> None:
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            source = conn.execute(
                "SELECT turn_id FROM chat_messages WHERE id=? AND owner=?",
                (result["messageId"], self._store.cipher.index("owner", owner)),
            ).fetchone()
            if source is None:
                raise PermissionDenied("delivered reply is unavailable")
            row, body = self._store._turn(conn, source["turn_id"])
            body.setdefault("delivery_completed_at", self._store.clock())
            self._store._save_turn(conn, row, body)

    def record_failure(self, job: dict[str, Any], category: str, *, preserve_first: bool = False) -> dict[str, Any]:
        # 「内容被拒」「审核侧故障」「预算耗尽」必须可区分：日志与客户端提示都依赖它。
        if category not in ("generation", "storage", "vision_timeout", "vision_unavailable", "checker", "rejected", "budget"):
            raise ValueError("unknown failure category")
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            row = self._store._lease(conn, job)
            payload = dict(job["payload"], failure_category=category)
            previous = job["payload"].get("failure_category")
            if preserve_first and previous not in (None, "generation") and previous != category:
                payload["failure_category"] = previous
                payload["final_failure_category"] = category
            conn.execute("UPDATE jobs SET body=? WHERE id=?", (self._store.cipher.encrypt(Domain.JOB, row["owner"], row["id"], payload), row["id"]))
            turn, body = self._store._turn(conn, payload["turn_id"])
            body["last_failure_at"] = self._store.clock()
            self._store._save_turn(conn, turn, body)
        return payload

    def fail_closed(self, job: dict[str, Any]) -> None:
        with self._store._transaction() as conn:
            row = self._store._lease(conn, job)
            turn, body = self._store._turn(conn, job["payload"]["turn_id"])
            body.setdefault("phases", []).append({"phase": "failed", "at": self._store.clock(), "generation": turn["generation"]})
            self._store._save_turn(conn, turn, body, status="failed")
            conn.execute("UPDATE jobs SET status='failed',lease_token=NULL,lease_until=NULL WHERE id=?", (row["id"],))

    def chat_metrics(self, owner: str) -> dict[str, Any]:
        """Content-free, per-owner end-to-end observations; no SLA inference."""
        latencies: list[float] = []
        waits: list[float] = []
        totals: list[str] = []
        failures = timeouts = committed_count = 0
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            for item in conn.execute("SELECT id FROM chat_turns WHERE owner=?", (self._store.cipher.index("owner", owner),)):
                row, body = self._store._turn(conn, item["id"])
                completed = next((phase["at"] for phase in reversed(body.get("phases", [])) if phase["phase"] == "committed"), None)
                if completed is not None and not body.get("revoked"):
                    committed_count += 1
                delivered = body.get("delivery_completed_at")
                if delivered is not None:
                    latencies.append(max(0, delivered - row["created"]))
                job = conn.execute("SELECT status FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
                failed = row["status"] in ("failed", "cancelled") or job["status"] in ("failed", "cancelled") or (completed is None and self._store.clock() >= row["deadline"])
                failures += int(failed)
                timeouts += int((delivered if delivered is not None else self._store.clock()) >= row["deadline"])
                terminal = next((phase["at"] for phase in reversed(body.get("phases", [])) if phase["phase"] == "failed"), None)
                waits.append(max(0, (delivered or terminal or body.get("revoked_at") or (body.get("last_failure_at") if failed else None) or self._store.clock()) - row["created"]))
                totals.append(row["id"])
        ordered = sorted(latencies)
        return {
            "turns": len(totals), "committed": committed_count, "completed": len(latencies),
            "failed": failures, "timeouts": timeouts,
            "p50_seconds": _quantile(ordered, 0.5), "p95_seconds": _quantile(ordered, 0.95),
            "worst_seconds": max(latencies, default=None), "worst_wait_seconds": max(waits, default=None),
            "timeout_rate": timeouts / len(totals) if totals else None,
        }

    def _verify_reply_commit(
        self, conn: sqlite3.Connection, job: dict[str, Any], snapshot: dict[str, Any], result: dict[str, Any]
    ) -> tuple[sqlite3.Row, dict[str, Any], list[dict[str, Any]]]:
        self._store._require_ready(conn)
        lease = self._store._lease(conn, job)
        if job["payload"].get("kind") != "chat" or job["payload"].get("turn_id") != snapshot.get("turn_id"):
            raise PermissionDenied("reply does not belong to its leased turn")
        row, body = self._store._turn(conn, snapshot["turn_id"])
        epoch = self._store._context.permission_epoch(conn, row["owner"])
        if row["owner"] != lease["owner"] or row["generation"] != snapshot["generation"] or row["deadline"] <= self._store.clock() or row["status"] == "completed" or epoch != snapshot["permission_epoch"]:
            raise VersionConflict("turn generation or permission snapshot changed")
        if self._store._lore_head(conn, row["owner"]) != snapshot.get("lore_version"):
            raise VersionConflict("official source version changed before commit")
        if self._store._context.time_state() != snapshot.get("time_state"):
            raise VersionConflict("reply date changed before commit")
        self._store._context.assert_recent_exchanges(conn, row, body, snapshot, epoch)
        if body.get("recent_gift_turn_ids") and not self._store._context.recent_exchanges_valid(
            conn, row["owner"], body["recent_gift_turn_ids"], epoch
        ):
            raise VersionConflict("recent confirmed gift changed before commit")
        sources: list[dict[str, Any]] = []
        for identity in body["sources"]:
            source_row = conn.execute("SELECT * FROM requests WHERE id=? AND owner=?", (identity, row["owner"])).fetchone()
            if source_row is None:
                raise PermissionDenied("turn source unavailable")
            sources.append(self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, row["owner"], identity, source_row["body"]))
        if not isinstance(result.get("reply"), str) or not result["reply"].strip():
            raise ValueError("empty reply cannot be committed")
        if self._store.require_checks or body.get("controlled"):
            self._store._require_complete_check(result)
        return row, body, sources

    def _commit_reply_memories(
        self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any], snapshot: dict[str, Any], result: dict[str, Any]
    ) -> None:
        if body.get("memory_refs", []) != snapshot.get("memory_refs", []):
            raise VersionConflict("reply memories differ from durable context")
        used = result.get("check", {}).get("used_memory_ids")
        memory_refs = body.get("memory_refs", [])
        usage_refs = memory_refs if used is None else [ref for ref in memory_refs if ref["fact_id"] in used]
        self._store._validate_memories(conn, row["owner"], memory_refs)
        self._store._commit_memory_usage(conn, row["owner"], row["id"], usage_refs)
        body["delivery_memory_refs"] = [
            {**ref, "revision": self._store._fact(conn, row["owner"], ref["fact_id"])[0]["revision"]}
            for ref in memory_refs
        ]

    def _write_reply_messages(
        self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any], sources: list[dict[str, Any]], result: dict[str, Any]
    ) -> dict[str, Any]:
        image_count = sum(len((source.get("metadata") or {}).get("images") or []) for source in sources)
        has_text = any(source["text"] != "[图片]" for source in sources)
        content_type = "mixed" if image_count and has_text else "image" if image_count else "text"
        committed = scrub_locations({
            **result, "messageId": new_id(), "timestamp": int(self._store.clock() * 1000),
            "requestIds": [source["request_id"] for source in sources], "contentType": content_type, "imageCount": image_count,
        })
        for index, source in enumerate(sources):
            item: dict[str, Any] = {
                "messageId": source["client_message_id"], "userId": source["owner"], "role": "user",
                "content": source["text"], "timestamp": committed["timestamp"] - len(sources) + index,
            }
            source_image_count = len((source.get("metadata") or {}).get("images") or [])
            if source_image_count:
                item.update({"contentType": "image" if source["text"] == "[图片]" else "mixed", "imageCount": source_image_count, "requestId": source["request_id"]})
            if source.get("intent") == "interaction":
                metadata = source.get("metadata") or {}
                gift = metadata.get("item") or {}
                item.update({"contentType": "interaction", "itemId": gift.get("id"), "itemName": gift.get("name"), "itemIcon": gift.get("icon"), "costPoints": gift.get("cost_points"), "attachment": metadata.get("attachment") or None})
            identity = self._store.cipher.index("source-row", row["owner"], source["client_message_id"])
            conn.execute("INSERT OR IGNORE INTO chat_messages(id,owner,turn_id,body) VALUES (?,?,?,?)", (identity, row["owner"], row["id"], self._store.cipher.encrypt(Domain.SOURCE_MESSAGE, row["owner"], identity, item)))
        bot_item: dict[str, Any] = {
            "messageId": committed["messageId"], "userId": body["owner"], "role": "bot",
            "content": committed["reply"], "timestamp": committed["timestamp"], "contentType": committed["contentType"], "imageCount": image_count,
        }
        if committed.get("interaction"):
            gift = committed["interaction"]
            bot_item.update({"itemId": gift.get("itemId"), "itemName": gift.get("itemName"), "itemIcon": gift.get("itemIcon")})
            if not image_count:
                bot_item["contentType"] = "interaction"
        conn.execute("INSERT INTO chat_messages(id,owner,turn_id,body) VALUES (?,?,?,?)", (committed["messageId"], row["owner"], row["id"], self._store.cipher.encrypt(Domain.SOURCE_MESSAGE, row["owner"], committed["messageId"], bot_item)))
        return committed

    def _finalize_reply_commit(
        self, conn: sqlite3.Connection, job: dict[str, Any], row: sqlite3.Row, body: dict[str, Any], result: dict[str, Any]
    ) -> dict[str, Any]:
        result["eventId"] = self._store._change(conn, row["owner"], row["id"], row["generation"], "reply_completed", ("chat",))
        result["deliveryId"] = conn.execute("SELECT id FROM outbox WHERE event_id=?", (result["eventId"],)).fetchone()[0]
        body["result"] = result
        body.setdefault("phases", []).append({"phase": "committed", "at": self._store.clock(), "generation": row["generation"]})
        self._store._save_turn(conn, row, body, status="completed")
        for identity in body.get("payments", {}):
            dedupe = self._store.cipher.index("job", row["owner"], "interaction_reconcile", identity)
            conn.execute("UPDATE jobs SET available=? WHERE dedupe=? AND status='pending'", (self._store.clock(), dedupe))
        conn.execute("UPDATE jobs SET status='succeeded',lease_token=NULL,lease_until=NULL WHERE id=?", (job["job_id"],))
        return result

    def commit_reply(self, job: dict[str, Any], snapshot: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        with self._store._transaction() as conn:
            row, body, sources = self._verify_reply_commit(conn, job, snapshot, result)
            self._commit_reply_memories(conn, row, body, snapshot, result)
            committed = self._write_reply_messages(conn, row, body, sources, result)
            return self._finalize_reply_commit(conn, job, row, body, committed)

    def delivery(self, job: dict[str, Any]) -> dict[str, Any]:
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            lease = self._store._lease(conn, job)
            if job["payload"].get("kind") != "deliver":
                raise PermissionDenied("job is not a delivery")
            event = conn.execute("SELECT * FROM events WHERE id=?", (job["payload"]["event_id"],)).fetchone()
            if not event or event["owner"] != lease["owner"]:
                raise PermissionDenied("event owner differs from leased delivery")
            value = self._store.cipher.decrypt(Domain.EVENT, event["owner"], event["id"], event["body"])
            if value["action"] in ("reply_completed", "proactive_committed"):
                row, body = self._store._turn(conn, value["entity_id"])
                self._store._check_reply_delivery(conn, row, body)
                return {"owner": body["owner"], "target": "chat", "result": body["result"], "event_id": event["id"]}
            identity = conn.execute("SELECT body FROM chat_owners WHERE owner=?", (event["owner"],)).fetchone()
            owner = self._store.cipher.decrypt(Domain.DERIVED, event["owner"], "owner", identity["body"])["owner"] if identity else None
            return {"owner": owner, "target": "sync", "event": value, "event_id": event["id"]}
