"""Turn permission, snapshot validation, and memory-context helpers."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
import sqlite3
import sys
from typing import TYPE_CHECKING, Any

from services.contracts import Domain
from services.chat_store.foundation_store import PermissionDenied, VersionConflict
from services.chat.input_budget import RECENT_EXCHANGE_BYTES, RECENT_EXCHANGE_TURNS, json_bytes

if TYPE_CHECKING:
    from services.contracts import ChatStoreFacade

_STORE_LOGGER = "services.reliable_chat_store"
_DEFAULT_RECENT_EXCHANGE_MAX_AGE = 24 * 60 * 60


def _recent_exchange_max_age() -> float:
    module = sys.modules.get(_STORE_LOGGER)
    return getattr(module, "RECENT_EXCHANGE_MAX_AGE", _DEFAULT_RECENT_EXCHANGE_MAX_AGE) if module is not None else _DEFAULT_RECENT_EXCHANGE_MAX_AGE


class TurnContext:
    def __init__(self, store: ChatStoreFacade) -> None:
        self._store = store

    def time_state(self) -> list[int]:
        # Both user-facing Beijing dates and character Tokyo dates can change.
        return [int((self._store.clock() + hours * 3600) // 86400) for hours in (8, 9)]

    def permission_epoch(self, conn: sqlite3.Connection, owner: str) -> int:
        self._store._require_ready(conn)
        epoch = 0
        for event in conn.execute("SELECT * FROM events WHERE owner=? ORDER BY seq DESC", (owner,)):
            value = self._store.cipher.decrypt(Domain.EVENT, owner, event["id"], event["body"])
            if value["action"] in ("disabled", "restored", "updated"):
                epoch = event["seq"]
                break
        return epoch

    def permission_snapshot(self, conn: sqlite3.Connection, owner: str) -> tuple[int, bool]:
        epoch = self.permission_epoch(conn, owner)
        rows = conn.execute("SELECT id FROM facts WHERE owner=?", (owner,))
        allowed = True
        for row in rows:
            _, fact = self._store._fact(conn, owner, row["id"])
            if not fact.get("enabled", False):
                allowed = False
                break
        return epoch, allowed

    def extraction_epoch(self, conn: sqlite3.Connection, owner: str) -> int:
        for event in conn.execute("SELECT * FROM events WHERE owner=? ORDER BY seq DESC", (owner,)):
            value = self._store.cipher.decrypt(Domain.EVENT, owner, event["id"], event["body"])
            if value["action"] in ("disabled", "restored"):
                return event["seq"]
        return 0

    def previous_turn(
        self, conn: sqlite3.Connection, owner: str, turn_id: str, epoch: int
    ) -> tuple[dict[str, Any] | None, list[sqlite3.Row], str]:
        row = conn.execute("SELECT * FROM chat_turns WHERE id=? AND owner=?", (turn_id, owner)).fetchone()
        if row is None:
            return None, [], "superseded"
        previous = self._store.cipher.decrypt(Domain.DERIVED, owner, turn_id, row["body"])
        if previous.get("proactive"):
            return None, [], "superseded"
        if row["status"] != "completed" or "revoked" in previous:
            return None, [], "revoked"
        if previous.get("permission_epoch") != epoch:
            return None, [], "epoch_changed"
        if ("delivery_memory_refs" not in previous or previous.get("blocked_identity_refs")
                or previous.get("memory_control_result")):
            return None, [], "memory_invalid"
        try:
            self._store._validate_memories(conn, owner, previous["delivery_memory_refs"], strict_revision=False)
        except (VersionConflict, PermissionDenied):
            return None, [], "memory_invalid"
        sources: list[sqlite3.Row] = []
        for identity in previous.get("sources", []):
            source = conn.execute(
                "SELECT * FROM requests WHERE id=? AND owner=? AND turn_id=?",
                (identity, owner, turn_id),
            ).fetchone()
            if source is None:
                return None, [], "source_missing"
            sources.append(source)
        if not sources:
            return None, [], "source_missing"
        return previous, sources, "ok"

    def assert_recent_exchanges(
        self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any], snapshot: dict[str, Any], epoch: int
    ) -> None:
        turn_ids = body.get("recent_turn_ids", [])
        if turn_ids != [exchange["turn_id"] for exchange in snapshot.get("recent_exchanges", [])]:
            raise VersionConflict("recent exchanges changed")
        if not self.recent_exchanges_valid(conn, row["owner"], turn_ids, epoch):
            raise VersionConflict("recent exchange is no longer eligible")

    def recent_exchanges_valid(
        self, conn: sqlite3.Connection, owner: str, turn_ids: list[str], epoch: int
    ) -> bool:
        return all(self.previous_turn(conn, owner, turn_id, epoch)[2] == "ok" for turn_id in turn_ids)

    def select_recent_exchanges(
        self, conn: sqlite3.Connection, owner: str, epoch: int
    ) -> tuple[list[dict[str, Any]], str]:
        cutoff = self._store.clock() - _recent_exchange_max_age()
        rows = conn.execute(
            "SELECT id FROM chat_turns AS t WHERE owner=? AND status='completed' AND created>=? "
            "AND NOT EXISTS (SELECT 1 FROM proactive_topics AS p WHERE p.id=t.id) "
            "ORDER BY created DESC,rowid DESC LIMIT ?",
            (owner, cutoff, RECENT_EXCHANGE_TURNS),
        ).fetchall()
        recent: list[dict[str, Any]] = []
        reason = "none"
        for row in rows:
            turn_id = row["id"]
            previous, sources, status = self.previous_turn(conn, owner, turn_id, epoch)
            if previous is None:
                if reason in ("none", "ok"):
                    reason = status
                continue
            source_bodies = [
                self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, owner, source["id"], source["body"])
                for source in sources
            ]
            if any(source["received_at"] < cutoff for source in source_bodies):
                if reason in ("none", "ok"):
                    reason = "expired"
                continue
            exchange = {
                "turn_id": turn_id,
                "user": [
                    {
                        "source_id": "prev:" + source["client_message_id"],
                        "text": source["text"],
                        "received_at": datetime.fromtimestamp(source["received_at"], timezone.utc).isoformat(),
                    }
                    for source in source_bodies
                ],
                "bot_reply": previous["result"]["reply"],
                "bot_replied_at": datetime.fromtimestamp(
                    previous["result"]["timestamp"] / 1000, timezone.utc
                ).isoformat(),
            }
            if json_bytes({"recent_exchanges": [*recent, exchange]}) > RECENT_EXCHANGE_BYTES:
                reason = "context_budget"
                continue
            recent.append(exchange)
            if reason == "none":
                reason = "ok"
        recent.reverse()
        return recent, reason

    def select_recent_confirmed_gifts(
        self, conn: sqlite3.Connection, owner: str, epoch: int, *, exclude_turn_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Read-only lookup of completed, non-revoked virtual gift interactions within 24h."""
        cutoff = self._store.clock() - _recent_exchange_max_age()
        rows = conn.execute(
            "SELECT id FROM chat_turns AS t WHERE owner=? AND status='completed' AND created>=? "
            "AND NOT EXISTS (SELECT 1 FROM proactive_topics AS p WHERE p.id=t.id) "
            "ORDER BY created DESC,rowid DESC LIMIT 64",
            (owner, cutoff),
        ).fetchall()
        gifts: list[dict[str, Any]] = []
        seen_request_ids: set[str] = set()
        for row in rows:
            turn_id = row["id"]
            if exclude_turn_id and turn_id == exclude_turn_id:
                continue
            previous, sources, _ = self.previous_turn(conn, owner, turn_id, epoch)
            if previous is None:
                continue
            for source_row in sources:
                source = self._store.cipher.decrypt(Domain.SOURCE_MESSAGE, owner, source_row["id"], source_row["body"])
                if source.get("intent") != "interaction":
                    continue
                received_at = source.get("received_at")
                if not isinstance(received_at, (int, float)) or float(received_at) < cutoff:
                    continue
                req_id = str(source.get("request_id") or "").strip()
                if not req_id or req_id in seen_request_ids:
                    continue
                item = (source.get("metadata") or {}).get("item") or {}
                item_id = str(item.get("id") or "").strip()
                item_name = str(item.get("name") or "").strip()
                if not (item_id and item_name):
                    continue
                seen_request_ids.add(req_id)
                ts = float(received_at)
                gifts.append(
                    {
                        "request_id": req_id,
                        "source_id": "gift_prev:" + str(source.get("client_message_id") or req_id),
                        "turn_id": turn_id,
                        "item_id": item_id,
                        "item_name": item_name,
                        "received_at": ts,
                        "confirmed_at": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                        "expires_at": datetime.fromtimestamp(ts + _recent_exchange_max_age(), timezone.utc).isoformat(),
                    }
                )
        gifts.sort(key=lambda g: (g["received_at"], g["request_id"]))
        return gifts

    def assert_snapshot(self, snapshot: dict[str, Any]) -> None:
        with self._store._transaction(write=False) as conn:
            self._store._require_ready(conn)
            row, body = self._store._turn(conn, snapshot["turn_id"])
            epoch = self.permission_epoch(conn, row["owner"])
            if (
                row["owner"] != self._store.cipher.index("owner", snapshot["owner"])
                or row["generation"] != snapshot["generation"]
                or epoch != snapshot["permission_epoch"]
                or row["deadline"] <= self._store.clock()
                or row["status"] != "running"
            ):
                raise VersionConflict("generation context is no longer current")
            if body.get("memory_refs", []) != snapshot.get("memory_refs", []):
                raise VersionConflict("selected generation memories changed")
            if self._store._lore_head(conn, row["owner"]) != snapshot.get("lore_version"):
                raise VersionConflict("official source version changed")
            if self.time_state() != snapshot.get("time_state"):
                raise VersionConflict("generation date changed")
            self.assert_recent_exchanges(conn, row, body, snapshot, epoch)
            if body.get("recent_gift_turn_ids") and not self.recent_exchanges_valid(
                conn, row["owner"], body["recent_gift_turn_ids"], epoch
            ):
                raise VersionConflict("recent confirmed gift is no longer eligible")
            self._store._validate_memories(conn, row["owner"], body.get("memory_refs", []))

    def _mark_failed_extractions(self, conn: sqlite3.Connection, owner: str, body: dict[str, Any]) -> None:
        if not body.get("memory_first"):
            return
        for source_id in body["sources"]:
            dedupe = self._store.cipher.index("job", owner, "extract", source_id)
            extraction = conn.execute("SELECT status FROM jobs WHERE dedupe=?", (dedupe,)).fetchone()
            if not extraction or extraction["status"] in ("failed", "cancelled"):
                body.update(memory_identity_unresolved=True, memory_extraction_incomplete=True)

    def _resolve_interaction_deadline(
        self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any], sources: list[dict[str, Any]]
    ) -> float:
        deadline = row["deadline"]
        interaction = next((source for source in sources if source.get("intent") == "interaction"), None)
        if interaction is not None:
            if "generation_deadline" not in body:
                # Accepted requests keep their budget across config changes, retries and restarts.
                rules = (interaction.get("metadata") or {}).get("retry_rules") or {}
                body["generation_deadline"] = min(deadline, self._store.clock() + float(rules.get("total_timeout_seconds", 15)))
            deadline = min(deadline, body["generation_deadline"])
            conn.execute("UPDATE chat_turns SET deadline=? WHERE id=?", (deadline, row["id"]))
        return deadline

    def begin_turn(self, job: dict[str, Any]) -> dict[str, Any]:
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            lease = self._store._lease(conn, job)
            if job["payload"].get("kind") != "chat":
                raise PermissionDenied("job is not a chat generation")
            row, body = self._store._turn(conn, job["payload"]["turn_id"])
            if row["owner"] != lease["owner"] or row["status"] == "completed" or row["deadline"] <= self._store.clock():
                raise VersionConflict("turn is no longer current")
            self._mark_failed_extractions(conn, row["owner"], body)
            sources = [
                self._store.cipher.decrypt(
                    Domain.SOURCE_MESSAGE,
                    row["owner"],
                    identity,
                    conn.execute("SELECT * FROM requests WHERE id=? AND owner=?", (identity, row["owner"])).fetchone()["body"],
                )
                for identity in body["sources"]
            ]
            deadline = self._resolve_interaction_deadline(conn, row, body, sources)
            epoch = self.permission_epoch(conn, row["owner"])
            recent, reason = self.select_recent_exchanges(conn, row["owner"], epoch)
            recent_gifts = self.select_recent_confirmed_gifts(conn, row["owner"], epoch, exclude_turn_id=row["id"])
            body.update(
                permission_epoch=epoch,
                lore_version=self._store._lore_head(conn, row["owner"]),
                time_state=self.time_state(),
                recent_turn_ids=[exchange["turn_id"] for exchange in recent],
                memory_refs=[],
            )
            if recent_gifts:
                body["recent_gift_turn_ids"] = sorted({gift["turn_id"] for gift in recent_gifts})
            else:
                body.pop("recent_gift_turn_ids", None)
            body.setdefault("phases", []).append({"phase": "batched", "at": self._store.clock(), "generation": row["generation"]})
            self._store._save_turn(conn, row, body, status="running")
            snapshot: dict[str, Any] = {
                "turn_id": row["id"], "generation": row["generation"], "deadline": deadline, "owner": body["owner"],
                "sources": sources, "permission_epoch": epoch, "lore_version": body["lore_version"],
                "time_state": body["time_state"], "legacy_allowed": False, "memory_refs": [],
                "memory_clarification": body.get("memory_clarification", False),
                "memory_extraction_incomplete": body.get("memory_extraction_incomplete", False),
                "deferred_memory_ids": body.get("deferred_memory_ids", ()),
            }
            if recent:
                snapshot["recent_exchanges"] = recent
            if recent_gifts:
                snapshot["recent_confirmed_gifts"] = recent_gifts
        logging.getLogger(_STORE_LOGGER).info("recent_exchanges count=%s reason=%s", len(recent), reason)
        return snapshot

    def prepare_memories(self, snapshot: dict[str, Any], query: str) -> list[dict[str, Any]]:
        supplemental: list[str] = []
        # 只为明确指代补充原话；当前话题永远先按自身关键词排序。
        if re.search(
            r"(?:那个|那件|那场|那次|那项|这件|这场|这次|这项|上面说的|刚才说的)[^，。！？；\n]{0,12}(?:吗|呢|怎么样|如何|[？?]|$)",
            query,
        ):
            for exchange in reversed(snapshot.get("recent_exchanges", [])[-3:]):
                original = "\n".join(source["text"] for source in exchange["user"])
                if len("\n".join([*supplemental, original]).encode("utf-8")) <= 2 * 1024:
                    supplemental.append(original)
        refs = self._store.select_memories(
            snapshot["owner"],
            query,
            history_query="\n".join(supplemental),
            recall_temporal=True,
            exclude_fact_ids=snapshot.get("deferred_memory_ids", ()),
        )
        with self._store._transaction() as conn:
            self._store._require_ready(conn)
            row, body = self._store._turn(conn, snapshot["turn_id"])
            epoch = self.permission_epoch(conn, row["owner"])
            if (
                row["owner"] != self._store.cipher.index("owner", snapshot["owner"])
                or row["status"] != "running"
                or row["generation"] != snapshot["generation"]
                or epoch != snapshot["permission_epoch"]
                or row["deadline"] <= self._store.clock()
            ):
                raise VersionConflict("generation changed before memory selection")
            if body.get("memory_identity_unresolved"):
                refs = []
            self._store._validate_memories(conn, row["owner"], refs)
            body["memory_refs"] = refs
            self._store._save_turn(conn, row, body)
        snapshot["memory_refs"] = refs
        return refs

    def owner_context_allowed(self, owner: str) -> bool:
        with self._store._transaction(write=False) as conn:
            _, allowed = self.permission_snapshot(conn, self._store.cipher.index("owner", owner))
            return allowed
