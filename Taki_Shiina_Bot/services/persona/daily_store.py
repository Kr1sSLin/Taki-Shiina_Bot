"""Encrypted daily events, atomic reviewed commits and separate reference audit.

Composed into the reliable store so event changes share the existing permission,
lease, revision and dispatch fences. No model call occurs in a SQL transaction.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
import sqlite3
from typing import TYPE_CHECKING, Any, Iterable

from services.contracts import Domain, new_id
from services.persona.daily_policy import (
    DailyRejected,
    RULE_VERSIONS,
    local_time,
    time_context,
    validate_approval,
    validate_candidate,
)
from services.chat_store.foundation_store import PermissionDenied, VersionConflict
from services.chat.input_budget import MEMORY_BYTES, json_bytes
from services.memory.memory_policy import relevance, timestamp
from services.security.privacy import scrub_locations

if TYPE_CHECKING:
    from services.contracts import ChatStoreFacade

_DAILY_EVENT_FIELDS = (
    "event_revision", "event_type", "participants", "object", "status", "outcome",
    "scheduled_at", "occurred_at", "scheduled_at_utc", "scheduled_at_local",
    "occurred_at_utc", "occurred_at_local", "character_date", "timezone",
    "previous_refs", "chat_refs", "rule_versions",
)


def daily_enabled() -> bool:
    return os.getenv("CHARACTER_DAILY_ENABLED", "0") == "1"


def daily_limit() -> int:
    value = int(os.getenv("CHARACTER_DAILY_MAX_PER_DAY", "2"))
    if not 0 <= value <= 8:
        raise ValueError("daily trial limit must be between 0 and 8")
    return value


class DailyEventComponent:
    def __init__(self, store: ChatStoreFacade) -> None:
        self._store = store

    def init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS daily_commits "
            "(owner TEXT NOT NULL, day_key TEXT NOT NULL, slot_key TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(owner,day_key,slot_key))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS daily_references "
            "(owner TEXT NOT NULL, turn_id TEXT NOT NULL, event_id TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(owner,turn_id,event_id))"
        )

    def guard_generic_write(
        self, conn: sqlite3.Connection, owner: str, fact_id: str, data: dict[str, Any]
    ) -> None:
        # Only the reviewed commit below may change daily content. The
        # generic memory API can still disable/restore an existing event.
        row = conn.execute("SELECT id FROM facts WHERE owner=? AND id=?", (owner, fact_id)).fetchone()
        if not row:
            raise DailyRejected("daily content requires candidate review and commit")
        _, old = self._store._fact(conn, owner, fact_id)
        permission_fields = {"enabled", "model_permission", "permission_version"}
        if {k: v for k, v in old.items() if k not in permission_fields} != {k: v for k, v in data.items() if k not in permission_fields}:
            raise DailyRejected("generic fact writes cannot rewrite daily content")

    @staticmethod
    def model_eligible_snapshot(data: dict[str, Any]) -> bool:
        return (
            data.get("origin") == "authored_daily"
            and data.get("evidence_type") == "authored_daily"
            and data.get("subject") == "character"
            and data.get("enabled") is True
            and data.get("model_permission") == "allowed"
            and data.get("truth_status") == "accepted"
            and data.get("revision_status") == "active"
            and data.get("review", {}).get("approved") is True
            and data.get("event_state") in {"planned", "in_progress", "completed", "cancelled"}
        )

    def _daily_heads(self, conn: sqlite3.Connection, key: str) -> list[list[Any]]:
        return [
            [row["id"], row["revision"]]
            for row in conn.execute("SELECT id,revision FROM facts WHERE owner=? AND domain=? ORDER BY id", (key, Domain.CHARACTER_DAILY.value))
        ]

    def _daily_sources(self, conn: sqlite3.Connection, key: str, source_ids: Iterable[str]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for identity in source_ids:
            row = conn.execute("SELECT * FROM requests WHERE owner=? AND id=?", (key, identity)).fetchone()
            if row is None:
                raise PermissionDenied("real daily source is unavailable for this owner")
            source = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, identity, row["body"])
            result.append({"source_id": identity, "text": source["text"], "intent": source.get("intent", "chat"), "origin": "authenticated_user"})
        return result

    def daily_snapshot(self, owner: str, *, source_ids: Iterable[str] = ()) -> dict[str, Any]:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            epoch, legacy_allowed = self._store._context.permission_snapshot(conn, key)
            if source_ids and not legacy_allowed:
                raise PermissionDenied("unmapped historical chat cannot bypass blocked memory")
            events: list[dict[str, Any]] = []
            lore: list[dict[str, Any]] = []
            rows = conn.execute(
                "SELECT * FROM facts WHERE owner=? AND domain IN (?,?) ORDER BY id",
                (key, Domain.CHARACTER_DAILY.value, Domain.OFFICIAL_LORE.value),
            )
            for row in rows:
                _, data = self._store._fact(conn, key, row["id"])
                if not self._store._model_eligible(conn, key, row, data):
                    continue
                if row["domain"] == Domain.OFFICIAL_LORE:
                    lore.append({"fact_id": row["id"], "revision": row["revision"], "text": data["text"], "lore_version": data["lore_version"]})
                else:
                    events.append({
                        "event_id": row["id"],
                        "revision": row["revision"],
                        **{field: data[field] for field in ("event_type", "participants", "object", "status", "summary", "scheduled_at", "occurred_at", "outcome", "character_date")},
                    })
            now = self._store.clock()
            return {
                "owner": owner, "now": now, "time": time_context(now), "events": events,
                "heads": self._daily_heads(conn, key), "permission_epoch": epoch,
                "lore_version": self._store._lore_head(conn, key), "official_lore": lore,
                "real_sources": self._daily_sources(conn, key, source_ids), "rule_versions": dict(RULE_VERSIONS),
            }

    def _assert_daily_snapshot(self, conn: sqlite3.Connection, snapshot: dict[str, Any]) -> str:
        self._store._require_ready(conn)
        key = self._store.cipher.index("owner", snapshot["owner"])
        epoch = self._store._context.permission_epoch(conn, key)
        if (
            snapshot["rule_versions"] != RULE_VERSIONS
            or snapshot["heads"] != self._daily_heads(conn, key)
            or snapshot["permission_epoch"] != epoch
            or snapshot["lore_version"] != self._store._lore_head(conn, key)
            or snapshot["time"]["character_date"] != time_context(self._store.clock())["character_date"]
        ):
            raise VersionConflict("daily source, rule, date or event revision changed")
        if snapshot["real_sources"] != self._daily_sources(conn, key, [s["source_id"] for s in snapshot["real_sources"]]):
            raise VersionConflict("daily real source changed")
        return key

    def assert_daily_snapshot(self, snapshot: dict[str, Any], job: dict[str, Any] | None = None) -> None:
        with self._store._transaction(write=False) as conn:
            key = self._assert_daily_snapshot(conn, snapshot)
            if job and self._store._lease(conn, job)["owner"] != key:
                raise PermissionDenied("daily job owner mismatch")
            if not daily_enabled():
                raise DailyRejected("new authored daily events are disabled")

    def _verify_daily_slot(
        self, conn: sqlite3.Connection, key: str, snapshot: dict[str, Any], slot: str, job: dict[str, Any] | None
    ) -> tuple[str, str]:
        if not daily_enabled():
            raise DailyRejected("new authored daily events are disabled")
        if job:
            lease = self._store._lease(conn, job)
            payload = job["payload"].get("input", {})
            if lease["owner"] != key or job["payload"].get("kind") != "daily" or payload.get("slot") != slot or payload.get("character_date") != snapshot["time"]["character_date"]:
                raise PermissionDenied("daily commit does not match its durable job")
        day_key = self._store.cipher.index("daily-day", key, snapshot["time"]["character_date"])
        slot_key = self._store.cipher.index("daily-slot", key, slot)
        if conn.execute("SELECT 1 FROM daily_commits WHERE owner=? AND day_key=? AND slot_key=?", (key, day_key, slot_key)).fetchone():
            raise VersionConflict("daily opportunity already committed")
        count = conn.execute("SELECT count(*) FROM daily_commits WHERE owner=? AND day_key=?", (key, day_key)).fetchone()[0]
        if count >= daily_limit():
            raise DailyRejected("daily trial maximum reached")
        return day_key, slot_key

    def _resolve_daily_previous(
        self, conn: sqlite3.Connection, key: str, candidate: dict[str, Any]
    ) -> dict[str, Any] | None:
        identity, expected = candidate["event_id"], candidate["expected_revision"]
        old = conn.execute("SELECT * FROM facts WHERE id=?", (identity,)).fetchone()
        if old and (old["owner"] != key or old["domain"] != Domain.CHARACTER_DAILY.value):
            raise PermissionDenied("daily identity belongs to another owner or domain")
        if (old["revision"] if old else 0) != expected:
            raise VersionConflict("daily event revision changed")
        if not old:
            return None
        _, previous = self._store._fact(conn, key, identity)
        if not self._store._model_eligible(conn, key, old, previous):
            raise PermissionDenied("daily continuation cannot restore a blocked event")
        return previous

    def _build_daily_fact_data(
        self, candidate: dict[str, Any], snapshot: dict[str, Any], approval: dict[str, Any],
        revision: int, previous: dict[str, Any] | None,
    ) -> dict[str, Any]:
        occurrence = candidate["occurred_at"]
        event_time = occurrence or candidate["scheduled_at"]
        times: dict[str, Any] = {}
        for field in ("scheduled_at", "occurred_at"):
            at = timestamp(candidate[field])
            times[field + "_utc"] = datetime.fromtimestamp(at, timezone.utc).isoformat() if at is not None else None
            times[field + "_local"] = local_time(at).isoformat() if at is not None else None
        return {
            **candidate, "event_id": candidate["event_id"], "event_revision": revision, **times,
            "revision_id": new_id(),
            "permission_version": previous["permission_version"] if previous is not None else 1,
            "event_state": candidate["status"], "text": candidate["summary"],
            "character_date": local_time(timestamp(event_time)).date().isoformat(),
            "recorded_character_date": snapshot["time"]["character_date"],
            "timezone": "Asia/Tokyo", "recorded_at_utc": time_context(self._store.clock())["utc"],
            "origin": "authored_daily", "evidence_type": "authored_daily", "source": "authored_daily",
            "subject": "character", "enabled": True, "model_permission": "allowed",
            "truth_status": "accepted", "revision_status": "active", "stage": "formal", "weight": 0,
            "temporal_type": "plan" if candidate["status"] == "planned" else "past_event",
            "temporal_validity": {"from": occurrence, "until": None, "timezone": "Asia/Tokyo", "precision": "event"},
            "rule_versions": dict(RULE_VERSIONS), "review": approval,
        }

    def commit_daily(
        self, owner: str, candidate: dict[str, Any], snapshot: dict[str, Any], approval: dict[str, Any],
        *, slot: str, job: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if owner != snapshot["owner"] or not isinstance(slot, str) or not slot or len(slot) > 100:
            raise DailyRejected("daily commit identity mismatch")
        validate_candidate(candidate, snapshot)
        validate_approval(candidate, snapshot, approval)
        if candidate != scrub_locations(candidate):
            raise DailyRejected("daily candidate must be sanitized before review")
        with self._store._transaction() as conn:
            key = self._assert_daily_snapshot(conn, snapshot)
            day_key, slot_key = self._verify_daily_slot(conn, key, snapshot, slot, job)
            previous = self._resolve_daily_previous(conn, key, candidate)
            identity = candidate["event_id"]
            revision = candidate["expected_revision"] + 1
            data = self._build_daily_fact_data(candidate, snapshot, approval, revision, previous)
            self._store._write_fact(conn, key, identity, Domain.CHARACTER_DAILY, revision, data, bypass_daily_guard=True)
            self._store._change(conn, key, identity, revision, "daily_committed", ("sync",))
            body = {"event_id": identity, "revision": revision, "at": self._store.clock()}
            conn.execute(
                "INSERT INTO daily_commits VALUES (?,?,?,?)",
                (key, day_key, slot_key, self._store.cipher.encrypt(Domain.CHARACTER_DAILY, key, day_key + ":" + slot_key, body)),
            )
            if job:
                conn.execute("UPDATE jobs SET status='succeeded',lease_token=NULL,lease_until=NULL WHERE id=?", (job["job_id"],))
            return {"event_id": identity, "revision": revision}

    def _latest_active_daily_ref(self, conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        for ref in conn.execute("SELECT * FROM daily_references WHERE owner=? ORDER BY rowid DESC", (key,)):
            value = self._store.cipher.decrypt(Domain.CHARACTER_DAILY, key, ref["turn_id"] + ":" + ref["event_id"], ref["body"])
            if not value.get("revoked"):
                return ref
        return None

    @staticmethod
    def _build_daily_memory_ref(row: sqlite3.Row, data: dict[str, Any], rank: int) -> dict[str, Any]:
        return {
            "fact_id": row["id"], "revision": row["revision"], "revision_id": data["revision_id"],
            "permission_version": data["permission_version"], "domain": Domain.CHARACTER_DAILY.value,
            "subject": "character", "text": data["text"], "temporal_type": data["temporal_type"],
            "temporal_validity": data["temporal_validity"], "rank": rank, "weight": 0,
            "source": "authored_daily", "lore_version": None, "event_id": row["id"],
            "event_state": data["status"],
            "event": {k: data[k] for k in _DAILY_EVENT_FIELDS},
        }

    def merge_daily_memories(
        self, owner: str, query: str, refs: list[dict[str, Any]], *, limit: int = 12,
        domain: Domain | str | None = None, byte_limit: int | None = MEMORY_BYTES,
    ) -> list[dict[str, Any]]:
        if domain is not None and domain != Domain.CHARACTER_DAILY:
            return refs
        # Include the authoritative state and time even when the base lexical
        # selector already matched this event. Never send only its summary.
        merged = [r for r in refs if r["domain"] != Domain.CHARACTER_DAILY]
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            today = time_context(self._store.clock())["character_date"]
            last = self._latest_active_daily_ref(conn, key)
            followup = any(word in query for word in ("那段", "后来", "然后呢", "下午那", "昨天那", "挂包上"))
            current = any(word in query for word in ("在干嘛", "在忙什么", "做什么", "今天怎么样"))
            for row in conn.execute("SELECT * FROM facts WHERE owner=? AND domain=?", (key, Domain.CHARACTER_DAILY.value)):
                _, data = self._store._fact(conn, key, row["id"])
                if not self._store._model_eligible(conn, key, row, data):
                    continue
                rank = relevance(query, data["text"] + data["object"])
                if current and (data["character_date"] == today or data["status"] in {"planned", "in_progress"}):
                    rank = max(rank, 2)
                if followup and last and row["id"] == last["event_id"]:
                    rank = max(rank, 4)
                if rank:
                    merged.append(self._build_daily_memory_ref(row, data, rank))
        selected: list[dict[str, Any]] = []
        size = 2
        for ref in sorted(merged, key=lambda r: (-r["rank"], -r.get("history_rank", 0), -r["weight"], r["fact_id"]))[:limit]:
            cost = json_bytes(ref) + 2
            if byte_limit is None or size + cost <= byte_limit:
                selected.append(ref)
                size += cost
        return selected

    def record_daily_references(
        self, conn: sqlite3.Connection, owner: str, turn_id: str, refs: Iterable[dict[str, Any]]
    ) -> None:
        for ref in refs:
            if ref["domain"] == Domain.CHARACTER_DAILY:
                body = {"revision": ref["revision"], "at": self._store.clock(), "phase": "reply_committed"}
                conn.execute(
                    "INSERT OR IGNORE INTO daily_references VALUES (?,?,?,?)",
                    (owner, turn_id, ref["fact_id"], self._store.cipher.encrypt(Domain.CHARACTER_DAILY, owner, turn_id + ":" + ref["fact_id"], body)),
                )

    def daily_references(self, owner: str, event_id: str) -> list[dict[str, Any]]:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            return [
                {"turn_id": row["turn_id"], **self._store.cipher.decrypt(Domain.CHARACTER_DAILY, key, row["turn_id"] + ":" + event_id, row["body"])}
                for row in conn.execute("SELECT * FROM daily_references WHERE owner=? AND event_id=? ORDER BY rowid", (key, event_id))
            ]

    def schedule_daily(self, owner: str) -> str | None:
        limit = daily_limit()
        now = local_time(self._store.clock())
        if not daily_enabled() or not limit or not 7 <= now.hour < 23:
            return None
        slot = str(min(limit - 1, (now.hour - 7) * limit // 16))
        day = now.date().isoformat()
        return self._store.enqueue(owner, "daily", day + ":" + slot, {"owner": owner, "character_date": day, "slot": slot}, max_attempts=1)

    def revoke_daily_references(self, conn: sqlite3.Connection, row: sqlite3.Row, reason: str) -> None:
        for ref in conn.execute("SELECT * FROM daily_references WHERE owner=? AND turn_id=?", (row["owner"], row["id"])).fetchall():
            identity = row["id"] + ":" + ref["event_id"]
            value = self._store.cipher.decrypt(Domain.CHARACTER_DAILY, row["owner"], identity, ref["body"])
            value.update(revoked=True, reason=reason)
            conn.execute(
                "UPDATE daily_references SET body=? WHERE owner=? AND turn_id=? AND event_id=?",
                (self._store.cipher.encrypt(Domain.CHARACTER_DAILY, row["owner"], identity, value), row["owner"], row["id"], ref["event_id"]),
            )

    def daily_known_owners(self) -> list[str]:
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            return [
                self._store.cipher.decrypt(Domain.DERIVED, row["owner"], "owner", row["body"])["owner"]
                for row in conn.execute("SELECT * FROM chat_owners")
            ]


DailyEventMixin = DailyEventComponent
