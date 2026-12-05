"""Durable text-chat application transactions facade over the foundation repository."""
from __future__ import annotations

import math
import os
import sqlite3
from typing import Any, Callable, Iterable

from services.chat_store.history_reader import HistoryCursorReset, HistoryReader
from services.chat_store.interaction_extraction import InteractionExtraction
from services.chat_store.reply_committer import ReplyCommitter
from services.chat_store.turn_context import TurnContext
from services.chat_store.turn_lifecycle import TurnLifecycle
from services.contracts import ChatCommand, Domain, new_id
from services.persona.daily_store import DailyEventComponent
from services.chat_store.foundation_store import VersionConflict
from services.chat.input_budget import MEMORY_BYTES
from services.memory.memory_store import MemoryStore
from services.security.owner_fence import serialized_owner
from services.persona.proactive_store import ProactiveComponent, proactive_enabled
from services.chat.vision_limits import MAX_INLINE_IMAGE_BYTES

RECENT_EXCHANGE_MAX_AGE = 24 * 60 * 60


def _bounded_seconds(name: str, default: float) -> float:
    """正数秒级配置；非法/未设置时回落默认值（部署环境常带脏值）。"""
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) and value > 0 else float(default)


TURN_GENERATION_BUDGET = min(max(_bounded_seconds("TURN_GENERATION_BUDGET_SECONDS", 120.0), 30.0), 600.0)
TURN_DRAFT_BUDGET = int(min(max(_bounded_seconds("TURN_DRAFT_BUDGET", 5), 2), 8))


class ReliableChatStore(MemoryStore):
    def __init__(self, *args: Any, require_checks: bool = False, **kwargs: Any) -> None:
        self.require_checks = require_checks
        self._extracting_turn_id: str | None = None
        super().__init__(*args, **kwargs)
        self._daily = DailyEventComponent(self)
        self._proactive = ProactiveComponent(self)
        self._context = TurnContext(self)
        self._lifecycle = TurnLifecycle(self)
        self._replies = ReplyCommitter(self)
        self._history = HistoryReader(self)
        self._interactions = InteractionExtraction(self)
        with self._transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS chat_turns (id TEXT PRIMARY KEY,owner TEXT NOT NULL,status TEXT NOT NULL,generation INTEGER NOT NULL,created REAL NOT NULL,deadline REAL NOT NULL,body BLOB NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS chat_turns_owner ON chat_turns(owner,status,created)")
            conn.execute("CREATE TABLE IF NOT EXISTS chat_messages (seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,owner TEXT NOT NULL,turn_id TEXT NOT NULL,body BLOB NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS chat_messages_owner ON chat_messages(owner,seq)")
            conn.execute("CREATE TABLE IF NOT EXISTS chat_owners (owner TEXT PRIMARY KEY,body BLOB NOT NULL)")
            self._daily.init_schema(conn)
            self._proactive.init_schema(conn)
            meta = self._meta(conn)
            if "history_generation" not in meta:
                meta["history_generation"] = new_id()
                self._set_meta(conn, meta)

    def _turn(self, conn: sqlite3.Connection, turn_id: str) -> tuple[sqlite3.Row, dict[str, Any]]:
        row = conn.execute("SELECT * FROM chat_turns WHERE id=?", (turn_id,)).fetchone()
        if row is None:
            raise VersionConflict("chat turn unavailable")
        return row, self.cipher.decrypt(Domain.DERIVED, row["owner"], turn_id, row["body"])

    def _save_turn(self, conn: sqlite3.Connection, row: sqlite3.Row, value: dict[str, Any], *, status: str | None = None, generation: int | None = None) -> None:
        conn.execute("UPDATE chat_turns SET status=?,generation=?,body=? WHERE id=?", (status or row["status"], generation or row["generation"], self.cipher.encrypt(Domain.DERIVED, row["owner"], row["id"], value), row["id"]))

    def _lease(self, conn: sqlite3.Connection, job: dict[str, Any]) -> sqlite3.Row:
        return self._lifecycle.lease(conn, job)

    def _claim_allowed(self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict[str, Any], *, kinds: Any = None, can_deliver: Any = None) -> bool:
        return self._lifecycle.claim_allowed(conn, row, payload, kinds=kinds, can_deliver=can_deliver)

    def _change(self, conn: sqlite3.Connection, owner: str, entity_id: str, revision: int, action: str, targets: tuple[str, ...]) -> str:
        event = super()._change(conn, owner, entity_id, revision, action, targets)
        self._lifecycle.on_entity_changed(conn, owner, entity_id, action, event)
        return event

    def _write_fact(self, conn: sqlite3.Connection, owner: str, fact_id: str, domain: Domain, revision: int, data: dict[str, Any], *, identity_checked: bool = False, bypass_daily_guard: bool = False) -> None:
        if domain == Domain.CHARACTER_DAILY and not bypass_daily_guard:
            self._daily.guard_generic_write(conn, owner, fact_id, data)
        super()._write_fact(conn, owner, fact_id, domain, revision, data, identity_checked=identity_checked)

    def _model_eligible_snapshot(self, row: sqlite3.Row, data: dict[str, Any], lore_version: str | None) -> bool:
        if row["domain"] == Domain.CHARACTER_DAILY:
            return self._daily.model_eligible_snapshot(data)
        return super()._model_eligible_snapshot(row, data, lore_version)

    def _commit_memory_usage(self, conn: sqlite3.Connection, owner: str, turn_id: str, refs: list[dict[str, Any]]) -> None:
        super()._commit_memory_usage(conn, owner, turn_id, refs)
        self._daily.record_daily_references(conn, owner, turn_id, refs)

    def _check_reply_delivery(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any]) -> None:
        self._replies.check_reply_delivery(conn, row, body)

    @staticmethod
    def _require_complete_check(result: dict[str, Any]) -> None:
        ReplyCommitter.require_complete_check(result)

    def _revoke_reply(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any], reason: str) -> None:
        self._replies.revoke_reply(conn, row, body, reason)

    def _move_interaction_jobs(self, conn: sqlite3.Connection, owner_key: str, source_id: str, turn_id: str) -> None:
        self._interactions.move_interaction_jobs(conn, owner_key, source_id, turn_id)

    def _confirm_payment(self, conn: sqlite3.Connection, source: sqlite3.Row, row: sqlite3.Row, body: dict[str, Any]) -> None:
        self._interactions.confirm_payment(conn, source, row, body)

    @serialized_owner()
    def set_permission(self, owner: str, *args: Any, **kwargs: Any) -> int:
        return super().set_permission(owner, *args, **kwargs)

    @serialized_owner()
    def put_fact(self, owner: str, *args: Any, **kwargs: Any) -> int:
        return super().put_fact(owner, *args, **kwargs)

    @serialized_owner()
    def publish_lore(self, owner: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return super().publish_lore(owner, *args, **kwargs)

    @serialized_owner("job")
    def handle_memory_control(self, job: dict[str, Any]) -> dict[str, Any] | None:
        return super().handle_memory_control(job)

    def select_memories(self, owner: str, query: str, *, limit: int = 12, domain: Any = None, byte_limit: int | None = MEMORY_BYTES, history_query: str = "", recall_temporal: bool = False, exclude_fact_ids: Iterable[str] = ()) -> list[dict[str, Any]]:
        refs = super().select_memories(owner, query, limit=limit, domain=domain, byte_limit=byte_limit, history_query=history_query, recall_temporal=recall_temporal, exclude_fact_ids=exclude_fact_ids)
        return self._daily.merge_daily_memories(owner, query, refs, limit=limit, domain=domain, byte_limit=byte_limit)

    @serialized_owner("commands")
    def accept(self, commands: list[ChatCommand], *, delay: float = 0, merge_pending: bool = False, memory_first: bool = False) -> list[dict[str, Any]]:
        return self._lifecycle.accept(commands, delay=delay, merge_pending=merge_pending, memory_first=memory_first)

    def begin_turn(self, job: dict[str, Any]) -> dict[str, Any]:
        return self._context.begin_turn(job)

    def renew(self, job_id: str, lease_token: str, *, lease_seconds: float = 30) -> None:
        self._lifecycle.renew(job_id, lease_token, lease_seconds=lease_seconds)

    def restart_changed_turn(self, job: dict[str, Any], snapshot: dict[str, Any]) -> bool:
        return self._lifecycle.restart_changed_turn(job, snapshot)

    def reserve_draft(self, snapshot: dict[str, Any]) -> None:
        self._lifecycle.reserve_draft(snapshot)

    def record_phase(self, snapshot: dict[str, Any], phase: str) -> None:
        self._lifecycle.record_phase(snapshot, phase)

    def can_claim_delivery(self, conn: sqlite3.Connection, row: sqlite3.Row, available: Callable[[str], Any]) -> bool:
        return self._lifecycle.can_claim_delivery(conn, row, available)

    def source_for_job(self, job: dict[str, Any]) -> dict[str, Any]:
        return self._lifecycle.source_for_job(job)

    def ready(self, owner: str, turn_ids: Iterable[str]) -> None:
        self._lifecycle.ready(owner, turn_ids)

    def cancel(self, owner: str, turn_id: str) -> dict[str, Any] | None:
        return self._lifecycle.cancel(owner, turn_id)

    def assert_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._context.assert_snapshot(snapshot)

    def prepare_memories(self, snapshot: dict[str, Any], query: str) -> list[dict[str, Any]]:
        return self._context.prepare_memories(snapshot, query)

    def owner_context_allowed(self, owner: str) -> bool:
        return self._context.owner_context_allowed(owner)

    @serialized_owner("job")
    def commit_reply(self, job: dict[str, Any], snapshot: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return self._replies.commit_reply(job, snapshot, result)

    def turn_result(self, owner: str, turn_id: str) -> dict[str, Any]:
        return self._replies.turn_result(owner, turn_id)

    def mark_dispatched(self, owner: str, result: dict[str, Any]) -> None:
        self._replies.mark_dispatched(owner, result)

    def mark_delivered(self, owner: str, result: dict[str, Any]) -> None:
        self._replies.mark_delivered(owner, result)

    def record_failure(self, job: dict[str, Any], category: str, *, preserve_first: bool = False) -> dict[str, Any]:
        return self._replies.record_failure(job, category, preserve_first=preserve_first)

    def fail_closed(self, job: dict[str, Any]) -> None:
        self._replies.fail_closed(job)

    def delivery(self, job: dict[str, Any]) -> dict[str, Any]:
        return self._replies.delivery(job)

    def chat_metrics(self, owner: str) -> dict[str, Any]:
        return self._replies.chat_metrics(owner)

    def history(self, owner: str, *, limit: int = 300, for_model: bool = False) -> list[dict[str, Any]]:
        return self._history.history(owner, limit=limit, for_model=for_model)

    def history_delivery(self, owner: str, *, limit: int = 3000) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return self._history.history_delivery(owner, limit=limit)

    def history_page(self, owner: str, legacy: list[dict[str, Any]], *, cursor: str = "start", limit: int = 200) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return self._history.history_page(owner, legacy, cursor=cursor, limit=limit)

    def read_image(self, owner: str, request_id: str, index: int) -> tuple[str, bytes] | None:
        return self._history.read_image(owner, request_id, index)

    def fact_page(self, owner: str, *, cursor: int = 0, since: int = 0, limit: int = 200) -> dict[str, Any]:
        return self._history.fact_page(owner, cursor=cursor, since=since, limit=limit)

    def fact_items(self, owner: str, *, since: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        return self._history.fact_items(owner, since=since, limit=limit)

    def turn_is_memory_first(self, job: dict[str, Any]) -> bool:
        return self._interactions.turn_is_memory_first(job)

    @serialized_owner("job")
    def fail_background_extraction(self, job: dict[str, Any]) -> None:
        self._interactions.fail_background_extraction(job)

    @serialized_owner("job")
    def incomplete_extraction(self, job: dict[str, Any]) -> None:
        self._interactions.incomplete_extraction(job)

    def extraction_context_allowed(self, job: dict[str, Any]) -> bool:
        return self._interactions.extraction_context_allowed(job)

    def assert_extraction_snapshot(self, job: dict[str, Any], candidates: Any) -> None:
        self._interactions.assert_extraction_snapshot(job, candidates)

    @serialized_owner("job")
    def commit_extraction(self, job: dict[str, Any], facts: list[Any], *, candidates: Any = None, deferred: Iterable[str] = ()) -> list[str]:
        return self._interactions.commit_extraction(job, facts, candidates=candidates, deferred=deferred)

    def request(self, owner: str, request_id: str) -> dict[str, Any] | None:
        return self._interactions.request(owner, request_id)

    def record_interaction_failure(self, owner: str, request_id: str, category: str, refund_status: str, error_code: int = 40204) -> dict[str, Any]:
        return self._interactions.record_interaction_failure(owner, request_id, category, refund_status, error_code=error_code)

    def failed_operations(self, owner: str) -> list[dict[str, Any]]:
        return self._interactions.failed_operations(owner)

    def confirm_interaction(self, owner: str, request_id: str) -> str:
        return self._interactions.confirm_interaction(owner, request_id)

    def charge_interaction(self, owner: str, request_id: str, charge: Callable[[], Any]) -> Any:
        return self._interactions.charge_interaction(owner, request_id, charge)

    def begin_interaction_reconciliation(self, job: dict[str, Any]) -> dict[str, Any]:
        return self._interactions.begin_interaction_reconciliation(job)

    def daily_snapshot(self, owner: str, *, source_ids: Iterable[str] = ()) -> dict[str, Any]:
        return self._daily.daily_snapshot(owner, source_ids=source_ids)

    def assert_daily_snapshot(self, snapshot: dict[str, Any], job: dict[str, Any] | None = None) -> None:
        self._daily.assert_daily_snapshot(snapshot, job=job)

    @serialized_owner()
    def commit_daily(self, owner: str, candidate: dict[str, Any], snapshot: dict[str, Any], approval: dict[str, Any], *, slot: str, job: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._daily.commit_daily(owner, candidate, snapshot, approval, slot=slot, job=job)

    def daily_references(self, owner: str, event_id: str) -> list[dict[str, Any]]:
        return self._daily.daily_references(owner, event_id)

    def schedule_daily(self, owner: str) -> str | None:
        return self._daily.schedule_daily(owner)

    def daily_known_owners(self) -> list[str]:
        return self._daily.daily_known_owners()

    def proactive_status(self, owner: str) -> dict[str, Any]:
        return self._proactive.proactive_status(owner)

    @serialized_owner()
    def set_proactive_enabled(self, owner: str, enabled: bool) -> dict[str, Any]:
        return self._proactive.set_proactive_enabled(owner, enabled)

    def proactive_snapshot(self, owner: str) -> dict[str, Any] | None:
        return self._proactive.proactive_snapshot(owner)

    def assert_proactive_snapshot(self, snapshot: dict[str, Any], job: dict[str, Any] | None = None) -> None:
        self._proactive.assert_proactive_snapshot(snapshot, job=job)

    @serialized_owner("job")
    def commit_proactive(self, job: dict[str, Any], snapshot: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return self._proactive.commit_proactive(job, snapshot, result)

    def schedule_proactive(self, owner: str) -> str | None:
        return self._proactive.schedule_proactive(owner)
