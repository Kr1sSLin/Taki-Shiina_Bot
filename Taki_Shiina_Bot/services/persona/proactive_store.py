"""Durable proactive topic state and inbox transactions."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
import os
import sqlite3
from typing import TYPE_CHECKING, Any

from services.contracts import ChatCommand, Domain, new_id
from services.persona.daily_policy import TOKYO
from services.chat_store.foundation_store import PermissionDenied, VersionConflict
from services.memory.memory_policy import timestamp
from services.persona.proactive_policy import (
    eligible,
    opportunity_due,
    period_keys,
    state_after_send,
    state_after_user_message,
)
from services.chat.public_policy import PROMPT_VERSIONS, PUBLIC_POLICY_VERSION
from services.chat.reply_check import reply_digest

if TYPE_CHECKING:
    from services.contracts import ChatStoreFacade

_DISABLE_PROACTIVE_PHRASES = {"关闭主动消息", "不要再主动发消息", "停止主动消息"}
_PROACTIVE_KIND_PRIORITY = {"conversation_followup": 0, "authored_daily": 1, "user_plan": 2}
_PROACTIVE_DAILY_FIELDS = (
    "event_revision", "event_type", "object", "status", "outcome",
    "scheduled_at", "occurred_at", "character_date", "timezone",
)


def proactive_enabled() -> bool:
    return os.getenv("PROACTIVE_MESSAGES_ENABLED", "1") == "1"


class ProactiveComponent:
    def __init__(self, store: ChatStoreFacade) -> None:
        self._store = store

    def init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE IF NOT EXISTS proactive_state (owner TEXT PRIMARY KEY, body BLOB NOT NULL)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS proactive_topics "
            "(id TEXT PRIMARY KEY,owner TEXT NOT NULL,candidate_id TEXT NOT NULL UNIQUE,day_key TEXT NOT NULL,week_key TEXT NOT NULL,body BLOB NOT NULL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS proactive_topics_owner_week ON proactive_topics(owner,week_key)")

    def proactive_state(self, conn: sqlite3.Connection, key: str) -> dict[str, Any]:
        row = conn.execute("SELECT body FROM proactive_state WHERE owner=?", (key,)).fetchone()
        if row:
            return self._store.cipher.decrypt(Domain.DERIVED, key, "proactive-state", row["body"])
        return {"enabled": True, "unanswered": 0, "last_sent_at": None, "version": 0}

    def _save_proactive_state(self, conn: sqlite3.Connection, key: str, state: dict[str, Any]) -> None:
        body = self._store.cipher.encrypt(Domain.DERIVED, key, "proactive-state", state)
        conn.execute("INSERT INTO proactive_state VALUES (?,?) ON CONFLICT(owner) DO UPDATE SET body=excluded.body", (key, body))

    def _proactive_counts(self, conn: sqlite3.Connection, key: str, now: float) -> tuple[int, int, str, str]:
        day, week = period_keys(now)
        day_key = self._store.cipher.index("proactive-day", key, day)
        week_key = self._store.cipher.index("proactive-week", key, week)
        daily = conn.execute("SELECT COUNT(*) FROM proactive_topics WHERE owner=? AND day_key=?", (key, day_key)).fetchone()[0]
        weekly = conn.execute("SELECT COUNT(*) FROM proactive_topics WHERE owner=? AND week_key=?", (key, week_key)).fetchone()[0]
        return daily, weekly, day_key, week_key

    def proactive_status(self, owner: str) -> dict[str, Any]:
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            state = self.proactive_state(conn, key)
            daily, weekly, _, _ = self._proactive_counts(conn, key, self._store.clock())
            return {field: state[field] for field in ("enabled", "unanswered", "last_sent_at", "version")} | {
                "daily_used": daily,
                "weekly_used": weekly,
                "globally_enabled": proactive_enabled(),
                "eligible_now": proactive_enabled() and eligible(self._store.clock(), state, daily, weekly),
            }

    def set_proactive_enabled(self, owner: str, enabled: bool) -> dict[str, Any]:
        if type(enabled) is not bool:
            raise ValueError("enabled must be boolean")
        key = self._store.cipher.index("owner", owner)
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            state = self.proactive_state(conn, key)
            if state["enabled"] != enabled:
                state = {**state, "enabled": enabled, "version": state["version"] + 1}
                self._save_proactive_state(conn, key, state)
                if not enabled:
                    self.silence_proactive(conn, key)
                self._store._change(conn, key, "proactive-settings", state["version"], "proactive_settings_changed", ("sync",))
            daily, weekly, _, _ = self._proactive_counts(conn, key, self._store.clock())
            return {field: state[field] for field in ("enabled", "unanswered", "last_sent_at", "version")} | {
                "daily_used": daily,
                "weekly_used": weekly,
            }

    def silence_proactive(self, conn: sqlite3.Connection, key: str) -> None:
        for topic in conn.execute("SELECT id FROM proactive_topics WHERE owner=?", (key,)).fetchall():
            row, body = self._store._turn(conn, topic["id"])
            self.silence_proactive_topic(conn, row, body)

    def silence_proactive_topic(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any]) -> None:
        if body.get("delivery_completed_at") or body.get("proactive_silent"):
            return
        body["proactive_silent"] = True
        self._store._save_turn(conn, row, body)
        delivery_id = (body.get("result") or {}).get("deliveryId")
        if delivery_id:
            conn.execute("UPDATE jobs SET status='cancelled',lease_token=NULL,lease_until=NULL WHERE id=(SELECT job_id FROM outbox WHERE id=?)", (delivery_id,))

    def on_real_user_input(self, conn: sqlite3.Connection, key: str, commands: Sequence[ChatCommand]) -> None:
        if not any(command.intent == "chat" for command in commands):
            return
        state = self.proactive_state(conn, key)
        disable = any(command.text.strip() in _DISABLE_PROACTIVE_PHRASES for command in commands if command.intent == "chat")
        real_reply = any(command.intent == "chat" and command.text.strip() not in _DISABLE_PROACTIVE_PHRASES for command in commands)
        if disable and state["enabled"]:
            state = {**state, "enabled": False, "version": state["version"] + 1}
            self._store._change(conn, key, "proactive-settings", state["version"], "proactive_settings_changed", ("sync",))
        if real_reply and state["unanswered"]:
            state = state_after_user_message(state)
        if disable or real_reply:
            self._save_proactive_state(conn, key, state)
        self.silence_proactive(conn, key)

    def _used_and_referenced_sources(
        self, conn: sqlite3.Connection, key: str
    ) -> tuple[set[tuple[str, int]], set[tuple[str, int]]]:
        used: set[tuple[str, int]] = set()
        for row in conn.execute("SELECT id,body FROM proactive_topics WHERE owner=?", (key,)):
            topic = self._store.cipher.decrypt(Domain.DERIVED, key, row["id"], row["body"])
            used.add((topic["source_id"], topic["source_revision"]))
        referenced: set[tuple[str, int]] = set()
        for row in conn.execute("SELECT event_id,turn_id,body FROM daily_references WHERE owner=?", (key,)):
            value = self._store.cipher.decrypt(Domain.CHARACTER_DAILY, key, row["turn_id"] + ":" + row["event_id"], row["body"])
            turn, turn_body = self._store._turn(conn, row["turn_id"])
            if not value.get("revoked") and turn["status"] == "completed" and turn_body.get("dispatched_at"):
                referenced.add((row["event_id"], value["revision"]))
        return used, referenced

    @staticmethod
    def _classify_proactive_fact(
        row: sqlite3.Row, data: dict[str, Any], now: float, today_tokyo: str, referenced: set[tuple[str, int]]
    ) -> str | None:
        if row["domain"] == Domain.CHARACTER_DAILY.value:
            if data.get("recorded_character_date") != today_tokyo:
                return None
            if any(event_id == row["id"] and revision < row["revision"] for event_id, revision in referenced):
                return "conversation_followup"
            if data.get("status") in {"in_progress", "completed"}:
                return "authored_daily"
            return None
        if data.get("subject") == "user" and data.get("stage") == "formal" and data.get("temporal_type") == "plan":
            until = timestamp((data.get("temporal_validity") or {}).get("until"))
            if until is not None and now <= until:
                return "user_plan"
        return None

    @staticmethod
    def _format_proactive_source(kind: str, row: sqlite3.Row, data: dict[str, Any]) -> dict[str, Any]:
        ref: dict[str, Any] = {
            "fact_id": row["id"], "revision": row["revision"], "revision_id": data["revision_id"],
            "permission_version": data["permission_version"], "domain": row["domain"],
            "subject": data.get("subject"), "text": data["text"], "temporal_type": data["temporal_type"],
            "temporal_validity": data.get("temporal_validity"), "source": data.get("source"),
        }
        if row["domain"] == Domain.CHARACTER_DAILY.value:
            ref["event"] = {field: data.get(field) for field in _PROACTIVE_DAILY_FIELDS}
        return {"kind": kind, "ref": ref}

    def _proactive_source(
        self, conn: sqlite3.Connection, key: str, now: float, excluded_source: str | None = None
    ) -> dict[str, Any] | None:
        used, referenced = self._used_and_referenced_sources(conn, key)
        choices: list[tuple[int, str, str, sqlite3.Row, dict[str, Any]]] = []
        today_tokyo = datetime.fromtimestamp(now, TOKYO).date().isoformat()
        rows = conn.execute(
            "SELECT * FROM facts WHERE owner=? AND domain IN (?,?)",
            (key, Domain.CHARACTER_DAILY.value, Domain.USER_FACT.value),
        )
        for row in rows:
            _, data = self._store._fact(conn, key, row["id"])
            if row["id"] == excluded_source or not self._store._model_eligible(conn, key, row, data) or (row["id"], row["revision"]) in used:
                continue
            kind = self._classify_proactive_fact(row, data, now, today_tokyo, referenced)
            if kind:
                choices.append((_PROACTIVE_KIND_PRIORITY[kind], row["id"], kind, row, data))
        if not choices:
            return None
        _, _, kind, row, data = min(choices, key=lambda item: (item[0], item[1]))
        return self._format_proactive_source(kind, row, data)

    def _proactive_snapshot(self, conn: sqlite3.Connection, owner: str) -> dict[str, Any] | None:
        self._store._require_ready(conn)
        key = self._store.cipher.index("owner", owner)
        now = self._store.clock()
        state = self.proactive_state(conn, key)
        daily, weekly, _, _ = self._proactive_counts(conn, key, now)
        if not proactive_enabled() or not eligible(now, state, daily, weekly):
            return None
        if conn.execute("SELECT 1 FROM chat_turns WHERE owner=? AND status IN ('pending','running')", (key,)).fetchone():
            return None
        latest = conn.execute("SELECT MAX(rowid) FROM requests WHERE owner=?", (key,)).fetchone()[0] or 0
        recent = conn.execute("SELECT body,id FROM requests WHERE owner=? ORDER BY rowid DESC LIMIT 1", (key,)).fetchone()
        if recent:
            source = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, key, recent["id"], recent["body"])
            if now - source.get("received_at", 0) < 30 * 60:
                return None
        reason = self._proactive_source(conn, key, now, state.get("last_source_id") if state["unanswered"] else None)
        if reason is None:
            return None
        epoch = self._store._context.permission_epoch(conn, key)
        return {
            "owner": owner, "at": now, "day_week": period_keys(now), "state_version": state["version"],
            "latest_request": latest, "permission_epoch": epoch,
            "lore_version": self._store._lore_head(conn, key), "reason": reason,
        }

    def proactive_snapshot(self, owner: str) -> dict[str, Any] | None:
        with self._store._transaction(write=False) as conn:
            return self._proactive_snapshot(conn, owner)

    def _assert_proactive_snapshot(self, conn: sqlite3.Connection, snapshot: dict[str, Any]) -> str:
        current = self._proactive_snapshot(conn, snapshot["owner"])
        if current is None or any(
            current[field] != snapshot[field]
            for field in ("day_week", "state_version", "latest_request", "permission_epoch", "lore_version", "reason")
        ):
            raise VersionConflict("proactive candidate is no longer current")
        key = self._store.cipher.index("owner", snapshot["owner"])
        self._store._validate_memories(conn, key, [snapshot["reason"]["ref"]])
        return key

    def assert_proactive_snapshot(self, snapshot: dict[str, Any], job: dict[str, Any] | None = None) -> None:
        with self._store._transaction(write=False) as conn:
            key = self._assert_proactive_snapshot(conn, snapshot)
            if job and self._store._lease(conn, job)["owner"] != key:
                raise PermissionDenied("proactive job owner mismatch")

    def commit_proactive(
        self, job: dict[str, Any], snapshot: dict[str, Any], result: dict[str, Any]
    ) -> dict[str, Any]:
        with self._store._transaction() as conn:
            key = self._assert_proactive_snapshot(conn, snapshot)
            lease = self._store._lease(conn, job)
            candidate_id = job["payload"]["input"]["candidate_id"]
            if lease["owner"] != key or job["payload"].get("kind") != "proactive":
                raise PermissionDenied("proactive job mismatch")
            if not isinstance(result.get("reply"), str) or not result["reply"].strip() or result.get("timerInstruction"):
                raise PermissionDenied("proactive message must be nonempty and contain no reminder")
            self._store._require_complete_check(result)
            review = result.get("proactive_review") or {}
            if review.get("approved") is not True or review.get("digest") != reply_digest(result) or review.get("policy_version") != PUBLIC_POLICY_VERSION or review.get("prompt_versions") != PROMPT_VERSIONS:
                raise PermissionDenied("proactive content lacks its current review")
            now = self._store.clock()
            state = self.proactive_state(conn, key)
            _, _, day_key, week_key = self._proactive_counts(conn, key, now)
            topic_id, message_id = new_id(), new_id()
            result = {
                **result, "messageId": message_id, "topicId": topic_id, "messageKind": "proactive",
                "timestamp": int(now * 1000), "requestIds": [], "contentType": "text", "notificationText": "立希发来一条消息",
            }
            turn_body = {
                "owner": snapshot["owner"], "sources": [], "result": result, "proactive": True,
                "permission_epoch": snapshot["permission_epoch"], "lore_version": snapshot["lore_version"],
                "time_state": self._store._context.time_state(), "delivery_memory_refs": [snapshot["reason"]["ref"]],
            }
            conn.execute(
                "INSERT INTO chat_turns VALUES (?,?, 'completed',1,?,?,?)",
                (topic_id, key, now, now, self._store.cipher.encrypt(Domain.DERIVED, key, topic_id, turn_body)),
            )
            item = {
                "messageId": message_id, "topicId": topic_id, "messageKind": "proactive", "userId": snapshot["owner"],
                "role": "bot", "content": result["reply"], "timestamp": result["timestamp"], "contentType": "text",
            }
            conn.execute(
                "INSERT INTO chat_messages(id,owner,turn_id,body) VALUES (?,?,?,?)",
                (message_id, key, topic_id, self._store.cipher.encrypt(Domain.SOURCE_MESSAGE, key, message_id, item)),
            )
            result["eventId"] = self._store._change(conn, key, topic_id, 1, "proactive_committed", ("chat",))
            result["deliveryId"] = conn.execute("SELECT id FROM outbox WHERE event_id=?", (result["eventId"],)).fetchone()[0]
            turn_body["result"] = result
            conn.execute("UPDATE chat_turns SET body=? WHERE id=?", (self._store.cipher.encrypt(Domain.DERIVED, key, topic_id, turn_body), topic_id))
            topic = {
                "source_id": snapshot["reason"]["ref"]["fact_id"], "source_revision": snapshot["reason"]["ref"]["revision"],
                "kind": snapshot["reason"]["kind"], "sent_at": now, "message_id": message_id,
            }
            conn.execute(
                "INSERT INTO proactive_topics VALUES (?,?,?,?,?,?)",
                (topic_id, key, candidate_id, day_key, week_key, self._store.cipher.encrypt(Domain.DERIVED, key, topic_id, topic)),
            )
            self._save_proactive_state(conn, key, {**state_after_send(state, now), "last_source_id": snapshot["reason"]["ref"]["fact_id"]})
            conn.execute("UPDATE jobs SET status='succeeded',lease_token=NULL,lease_until=NULL WHERE id=?", (job["job_id"],))
            return result

    def schedule_proactive(self, owner: str) -> str | None:
        now = self._store.clock()
        if not proactive_enabled() or not opportunity_due(owner, now):
            return None
        day, _ = period_keys(now)
        return self._store.enqueue(owner, "proactive", day, {"owner": owner, "day": day, "candidate_id": new_id()}, max_attempts=1)


ProactiveMixin = ProactiveComponent
