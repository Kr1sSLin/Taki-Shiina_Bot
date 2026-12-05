"""Memory transactions layered on the existing encrypted foundation journal.

Legacy rows remain pending. Extraction matching sees only allowed facts; unknown
identity after a disable is quarantined instead of creating a resurrection ID.
"""
from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import heapq
import os
import re
import sqlite3
from typing import Any

from services.chat.input_budget import MEMORY_BYTES, CANDIDATE_BYTES, CANDIDATE_COUNT, json_bytes

from services.contracts import Domain, new_id
from services.chat_store.foundation_store import FoundationStore, PermissionDenied, VersionConflict
from services.memory.memory_policy import eligible, initial_weight, is_temporal_recall_query, memory_control, normalized, relevance, timestamp
from services.security.privacy import scrub_locations


class ExtractionCandidates(list):
    complete = True


@dataclass(frozen=True)
class _SelectionQuery:
    query: str
    history_query: str
    domain: Any
    exclude_fact_ids: Collection[str]
    recall_temporal: bool
    split_time: bool
    place_question: Any
    plan_question: Any


@dataclass
class _EvidenceContext:
    conn: sqlite3.Connection
    owner: str
    source_id: str
    turn_id: str
    source_text: str
    item: dict[str, Any]
    permission_state: dict[str, Any] | None
    text: str
    evidence: str
    explicit: bool
    temporal: str
    validity: dict[str, Any]
    time_key: tuple[float | None, float | None]
    alias: str


class MemoryStore(FoundationStore):
    _REVISION_HANDLERS: dict[str, str] = {
        "dispute": "_revise_dispute",
        "correct": "_revise_correct",
        "confirm": "_revise_confirm",
        "change": "_revise_change",
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        with self._transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS memory_revisions (fact_id TEXT NOT NULL, revision INTEGER NOT NULL, owner TEXT NOT NULL, domain TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(fact_id,revision))")
            conn.execute("CREATE TABLE IF NOT EXISTS memory_ledger (owner TEXT NOT NULL, turn_id TEXT NOT NULL, fact_id TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(owner,turn_id,fact_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS memory_evidence (owner TEXT NOT NULL, source_id TEXT NOT NULL, fact_id TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(owner,source_id,fact_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS memory_aliases (owner TEXT NOT NULL, identity TEXT NOT NULL, fact_id TEXT NOT NULL, PRIMARY KEY(owner,identity,fact_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS memory_pending (owner TEXT NOT NULL, source_id TEXT NOT NULL, identity TEXT NOT NULL, body BLOB NOT NULL, PRIMARY KEY(owner,source_id,identity))")
            conn.execute("CREATE TABLE IF NOT EXISTS memory_permission_requests (owner TEXT NOT NULL, operation_id TEXT NOT NULL, fact_id TEXT NOT NULL, enabled INTEGER NOT NULL, expected_revision INTEGER NOT NULL, result_revision INTEGER NOT NULL, PRIMARY KEY(owner,operation_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS memory_correction_requests (owner TEXT NOT NULL, operation_id TEXT NOT NULL, fact_id TEXT NOT NULL, expected_revision INTEGER NOT NULL, result_revision INTEGER NOT NULL, body BLOB NOT NULL, PRIMARY KEY(owner,operation_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS lore_versions (owner TEXT NOT NULL,id TEXT NOT NULL,body BLOB NOT NULL, PRIMARY KEY(owner,id))")
            conn.execute("CREATE TABLE IF NOT EXISTS lore_heads (owner TEXT PRIMARY KEY,id TEXT NOT NULL)")

    def _ensure_no_blocked_domain_fact(self, conn: sqlite3.Connection, owner: str, domain: Domain) -> None:
        # Without an adjudicated identity link, a new ID cannot prove it is
        # unrelated to a blocked fact. Preserve source, fail closed here.
        for existing in conn.execute("SELECT id FROM facts WHERE owner=? AND domain=?", (owner, domain.value)):
            _, policy = self._fact(conn, owner, existing["id"])
            if not policy.get("enabled"):
                raise PermissionDenied("new identity requires permission linkage review")

    @staticmethod
    def _validate_fact_fields(data: dict[str, Any]) -> None:
        if type(data["weight"]) is not int or not 0 <= data["weight"] <= 10:
            raise ValueError("weight must be an integer in [0,10]")
        if data["stage"] not in ("candidate", "formal") or data["truth_status"] not in ("pending", "accepted", "disputed", "rejected") or data["revision_status"] not in ("active", "superseded", "retracted"):
            raise ValueError("invalid memory state")
        if data["model_permission"] != ("allowed" if data.get("enabled") else "blocked"):
            raise ValueError("permission fields disagree")
        if data["temporal_type"] not in ("past_event", "current_state", "preference", "plan"):
            raise ValueError("invalid temporal type")
        validity = data["temporal_validity"]
        start, end = timestamp(validity.get("from")), timestamp(validity.get("until"))
        if start is not None and end is not None and end <= start:
            raise ValueError("invalid time range")
        timestamp(data.get("retention_until"))

    def _write_fact(self, conn: sqlite3.Connection, owner: str, fact_id: str, domain: Domain, revision: int, data: dict[str, Any], *, identity_checked: bool = False) -> None:
        data = dict(data)
        old = conn.execute("SELECT * FROM facts WHERE id=? AND owner=?", (fact_id, owner)).fetchone()
        if old:
            _, previous = self._fact(conn, owner, fact_id)
            conn.execute("INSERT OR IGNORE INTO memory_revisions VALUES (?,?,?,?,?)", (fact_id, old["revision"], owner, old["domain"], old["body"]))
            data.setdefault("first_recorded_at", previous.get("first_recorded_at"))
            if previous.get("retention_until") is not None:
                data.setdefault("retention_until", previous["retention_until"])
            # Permission has its own version; content/score changes cannot lift it.
            if previous.get("model_permission") == "blocked" and data.get("enabled") and data.get("permission_version", 0) <= previous.get("permission_version", 1):
                raise PermissionDenied("content writes cannot restore permission")
            if any(previous.get(field) != data.get(field) for field in ("text", "subject", "temporal_type", "temporal_validity")):
                data["revision_id"] = new_id()
        elif domain in (Domain.USER_FACT, Domain.OFFICIAL_LORE) and data.get("enabled") and not identity_checked:
            self._ensure_no_blocked_domain_fact(conn, owner, domain)
        data.setdefault("revision_id", new_id())
        data.setdefault("first_recorded_at", self.clock())
        data.setdefault("weight", 0)
        data.setdefault("stage", "candidate")
        data.setdefault("truth_status", "pending")
        data.setdefault("revision_status", "active")
        data.setdefault("model_permission", "allowed" if data.get("enabled") else "blocked")
        data.setdefault("permission_version", 1)
        data.setdefault("temporal_type", "preference")
        data.setdefault("temporal_validity", {"from": None, "until": None, "expression": "", "timezone": None, "precision": "unknown"})
        self._validate_fact_fields(data)
        data["score"] = data["weight"] / 10
        data = scrub_locations(data)
        super()._write_fact(conn, owner, fact_id, domain, revision, data)
        conn.execute("INSERT INTO memory_revisions VALUES (?,?,?,?,?)", (fact_id, revision, owner, domain.value, self.cipher.encrypt(domain, owner, f"{fact_id}:{revision}", data)))
        aliases = {normalized(data.get("text", "")), *data.get("identity_aliases", [])}
        for alias in aliases - {""}:
            token = self.cipher.index("memory-identity", owner, normalized(alias))
            conn.execute("INSERT OR IGNORE INTO memory_aliases VALUES (?,?,?)", (owner, token, fact_id))

    @staticmethod
    def _check_permission_idempotency(conn: sqlite3.Connection, key: str, operation_id: str | None, fact_id: str, enabled: bool, expected_revision: int) -> int | None:
        if operation_id is None:
            return None
        previous = conn.execute("SELECT * FROM memory_permission_requests WHERE owner=? AND operation_id=?", (key, operation_id)).fetchone()
        if previous is None:
            return None
        if (previous["fact_id"], previous["enabled"], previous["expected_revision"]) != (fact_id, int(enabled), expected_revision):
            raise VersionConflict("permission operation ID reused with different content")
        return previous["result_revision"]

    def _disable_legacy_siblings(self, conn: sqlite3.Connection, key: str, fact_id: str, text: str, targets: Sequence[str]) -> None:
        token = self.cipher.index("memory-identity", key, normalized(text))
        for sibling in conn.execute("SELECT fact_id FROM memory_aliases WHERE owner=? AND identity=? AND fact_id<>?", (key, token, fact_id)).fetchall():
            other, value = self._fact(conn, key, sibling["fact_id"])
            if value.get("legacy_use_approved") is True and value.get("enabled") and value.get("text") == text:
                value.update(enabled=False, model_permission="blocked", permission_version=value.get("permission_version", 1) + 1)
                self._write_fact(conn, key, other["id"], Domain(other["domain"]), other["revision"] + 1, value)
                self._change(conn, key, other["id"], other["revision"] + 1, "disabled", targets)

    def set_permission(self, owner: str, fact_id: str, *, enabled: bool, expected_revision: int, operation_id: str | None = None, targets: Sequence[str] = ("sync",)) -> int:
        if type(enabled) is not bool:
            raise ValueError("permission must be boolean")
        if operation_id is not None and (not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 128):
            raise ValueError("invalid permission operation ID")
        key = self.cipher.index("owner", owner)
        with self._transaction() as conn:
            self._require_ready(conn)
            replayed = self._check_permission_idempotency(conn, key, operation_id, fact_id, enabled, expected_revision)
            if replayed is not None:
                return replayed
            row, data = self._fact(conn, key, fact_id)
            if row["revision"] != expected_revision:
                raise VersionConflict("fact revision changed")
            revision = expected_revision
            if data["enabled"] != enabled:
                revision += 1
                data.update(enabled=enabled, model_permission="allowed" if enabled else "blocked", permission_version=data.get("permission_version", 1) + 1)
                self._write_fact(conn, key, fact_id, Domain(row["domain"]), revision, data)
                self._change(conn, key, fact_id, revision, "restored" if enabled else "disabled", targets)
                if not enabled and data.get("legacy_use_approved") is True:
                    self._disable_legacy_siblings(conn, key, fact_id, data["text"], targets)
            if operation_id is not None:
                conn.execute("INSERT INTO memory_permission_requests VALUES (?,?,?,?,?,?)",
                             (key, operation_id, fact_id, int(enabled), expected_revision, revision))
            return revision

    def correct_fact(self, owner: str, fact_id: str, *, content: str, expected_revision: int, operation_id: str, targets: Sequence[str] = ("sync",)) -> int:
        """Apply an explicit management correction without changing the permission head.

        The authenticated user selects one fact. The operation ID makes a lost
        HTTP response safe to retry; the encrypted request record also detects
        accidental reuse of that ID for a different correction.
        """
        if not isinstance(content, str) or not content.strip() or len(content.strip()) > 2000:
            raise ValueError("correction content must contain 1 to 2000 characters")
        if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 128:
            raise ValueError("invalid correction operation ID")
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("invalid correction revision")
        content = content.strip()
        key = self.cipher.index("owner", owner)
        with self._transaction() as conn:
            self._require_ready(conn)
            previous_request = conn.execute(
                "SELECT * FROM memory_correction_requests WHERE owner=? AND operation_id=?",
                (key, operation_id),
            ).fetchone()
            if previous_request is not None:
                request = self.cipher.decrypt(Domain.EVIDENCE, key, f"correction:{operation_id}", previous_request["body"])
                if (previous_request["fact_id"], previous_request["expected_revision"], request["content"]) != (fact_id, expected_revision, content):
                    raise VersionConflict("correction operation ID reused with different content")
                return previous_request["result_revision"]
            row, previous = self._fact(conn, key, fact_id)
            if row["domain"] != Domain.USER_FACT:
                raise PermissionDenied("only user facts can be corrected")
            if row["revision"] != expected_revision:
                raise VersionConflict("fact revision changed")
            if content == previous["text"]:
                raise ValueError("correction does not change content")
            revision = expected_revision + 1
            source_id = f"management:{operation_id}"
            data = dict(previous)
            data.update(text=content, revision_id=new_id(), weight=6, stage="formal",
                        truth_status="accepted", revision_status="active", source=source_id)
            self._write_fact(conn, key, fact_id, Domain.USER_FACT, revision, data)
            evidence = {"source_id": source_id, "turn_id": source_id, "fragment": content,
                        "operation": "correct", "revision_id": data["revision_id"]}
            conn.execute("INSERT INTO memory_evidence VALUES (?,?,?,?)",
                         (key, source_id, fact_id, self.cipher.encrypt(Domain.EVIDENCE, key, f"{source_id}:{fact_id}", evidence)))
            self._change(conn, key, fact_id, revision, "updated", targets)
            request = self.cipher.encrypt(Domain.EVIDENCE, key, f"correction:{operation_id}", {"content": content})
            conn.execute("INSERT INTO memory_correction_requests VALUES (?,?,?,?,?,?)",
                         (key, operation_id, fact_id, expected_revision, revision, request))
            return revision

    def handle_memory_control(self, job: dict[str, Any]) -> dict[str, str] | None:
        """Narrow natural commands; ambiguous references ask, never batch restore.

        Matching uses keyed aliases, not blocked prose in a model prompt. Other
        phrasings remain ordinary input and are covered by the explicit API.
        """
        with self._transaction() as conn:
            self._require_ready(conn)
            lease = self._lease(conn, job)
            if job["payload"].get("kind") != "chat":
                raise PermissionDenied("memory controls require a user chat turn")
            turn, body = self._turn(conn, job["payload"]["turn_id"])
            if turn["owner"] != lease["owner"]:
                raise PermissionDenied("memory control owner mismatch")
            if body.get("memory_control_result"):
                return body["memory_control_result"]
            sources = []
            for source_id in body["sources"]:
                row = conn.execute("SELECT * FROM requests WHERE id=? AND owner=?", (source_id, lease["owner"])).fetchone()
                sources.append(self.cipher.decrypt(Domain.SOURCE_MESSAGE, lease["owner"], source_id, row["body"])["text"])
            # Multiple source commands might contradict one another; ask.
            if len(sources) != 1:
                if any(memory_control(text) for text in sources):
                    body["memory_control_result"] = {"reply": "这几条消息里，你想停用或恢复哪件事？请单独说清楚。"}
                    self._save_turn(conn, turn, body)
                    return body["memory_control_result"]
                return None
            match = memory_control(sources[0])
            if not match:
                return None
            action, target = match
            restoring = action in ("恢复使用", "重新允许使用")
            token = self.cipher.index("memory-identity", lease["owner"], normalized(target.strip("‘’“”\"")))
            ids = {r["fact_id"] for r in conn.execute("SELECT fact_id FROM memory_aliases WHERE owner=? AND identity=?", (lease["owner"], token))}
            if target in ("这个", "这件事", "这条记忆"):
                previous = conn.execute("SELECT id FROM chat_turns WHERE owner=? AND status='completed' AND id<>? ORDER BY created DESC,rowid DESC LIMIT 1", (lease["owner"], turn["id"])).fetchone()
                if previous:
                    _, prior = self._turn(conn, previous["id"])
                    ids = {ref["fact_id"] for ref in prior.get("memory_refs", [])}
                    if prior.get("memory_control_fact_id"):
                        ids.add(prior["memory_control_fact_id"])
                    ids.update(prior.get("blocked_identity_refs", []))
                    for source_id in prior.get("sources", []):
                        ids.update(r["fact_id"] for r in conn.execute("SELECT fact_id FROM memory_evidence WHERE owner=? AND source_id=?", (lease["owner"], source_id)))
            if len(ids) != 1:
                reply = "你想恢复哪条记忆？请说出具体内容，或在记忆管理中选择。" if restoring else "你指的是哪件事？请说出具体内容，或在记忆管理中选择。"
            else:
                fact_id = ids.pop()
                body["memory_control_fact_id"] = fact_id
                fact, data = self._fact(conn, lease["owner"], fact_id)
                enabled = restoring
                if data["enabled"] != enabled:
                    data.update(enabled=enabled, model_permission="allowed" if enabled else "blocked", permission_version=data.get("permission_version", 1) + 1)
                    self._write_fact(conn, lease["owner"], fact_id, Domain(fact["domain"]), fact["revision"] + 1, data)
                    self._change(conn, lease["owner"], fact_id, fact["revision"] + 1, "restored" if enabled else "disabled", ("sync",))
                reply = "好，以后可以再提这件事了。" if restoring else "好，以后不再使用或提起这件事。"
                if action in ("删除", "删掉", "彻底删除"):
                    reply = "已停止使用这条记忆。目前还不支持彻底删除原聊天和备份，不能承诺已经删除。"
            body["memory_control_result"] = {"reply": reply}
            self._save_turn(conn, turn, body)
            return body["memory_control_result"]

    def _lore_head(self, conn: sqlite3.Connection, owner: str) -> str | None:
        row = conn.execute("SELECT id FROM lore_heads WHERE owner=?", (owner,)).fetchone()
        return row["id"] if row else None

    def _model_eligible(self, conn: sqlite3.Connection, owner: str, row: sqlite3.Row, data: dict[str, Any]) -> bool:
        return self._model_eligible_snapshot(row, data, self._lore_head(conn, owner))

    def _model_eligible_snapshot(self, row: sqlite3.Row, data: dict[str, Any], lore_version: str | None) -> bool:
        return eligible(data, self.clock(), domain=row["domain"], lore_version=lore_version)

    def read_fact(self, owner: str, fact_id: str, *, for_model: bool = False) -> dict[str, Any]:
        value = super().read_fact(owner, fact_id, for_model=False)
        if for_model:
            key = self.cipher.index("owner", owner)
            with self._transaction(write=False) as conn:
                self._require_ready(conn)
                row, data = self._fact(conn, key, fact_id)
                if not self._model_eligible(conn, key, row, data):
                    raise PermissionDenied("memory does not meet model eligibility")
                value = {"fact_id": fact_id, "revision": row["revision"], "domain": row["domain"], "data": data}
        return value

    def _verified_memory_source(self, conn: sqlite3.Connection, owner: str, fact_id: str, data: dict[str, Any]) -> float | None:
        identity = data.get("source")
        row = conn.execute(
            "SELECT e.body AS evidence,r.body AS source,r.turn_id,t.body AS turn "
            "FROM memory_evidence e JOIN requests r ON r.owner=e.owner AND r.id=e.source_id "
            "JOIN chat_turns t ON t.owner=r.owner AND t.id=r.turn_id "
            "WHERE e.owner=? AND e.source_id=? AND e.fact_id=?",
            (owner, identity, fact_id),
        ).fetchone()
        if row is None:
            return None
        proof = self.cipher.decrypt(Domain.EVIDENCE, owner, f"{identity}:{fact_id}", row["evidence"])
        if (proof.get("revision_id") != data["revision_id"] or proof.get("turn_id") != row["turn_id"]
                or not (proof.get("explicit") is True or proof.get("operation") == "correct")):
            return None
        turn = self.cipher.decrypt(Domain.DERIVED, owner, row["turn_id"], row["turn"])
        if turn.get("proactive") or turn.get("revoked") or identity not in turn.get("sources", []):
            return None
        source = self.cipher.decrypt(Domain.SOURCE_MESSAGE, owner, identity, row["source"])
        original = (source.get("metadata") or {}).get("attachment", "") if source.get("intent") == "interaction" else source["text"]
        fragment = proof.get("fragment")
        if not fragment or fragment not in original:
            return None
        return source["received_at"]

    @staticmethod
    def _score_memory_candidate(row: sqlite3.Row, data: dict[str, Any], spec: _SelectionQuery) -> tuple[int, int]:
        text = data.get("text", "")
        rank = relevance(spec.query, text)
        if row["domain"] == Domain.USER_FACT and data.get("temporal_type") in ("current_state", "plan"):
            if spec.place_question and data["temporal_type"] == "current_state" and re.match(r"用户(?:当时|今天|昨天|刚才|目前|现在)?(?:在|到了|回到)[^做想忙]", text):
                rank = max(rank, 1)
            if spec.plan_question and data["temporal_type"] == "plan" and (spec.split_time or re.search(r"(?:买|订|购|取).{0,4}票", text)):
                rank = max(rank, 1)
        secondary = relevance(spec.history_query, text) if row["domain"] == Domain.USER_FACT else 0
        return rank, secondary

    def _resolve_memory_historical_tag(self, key: str, row: sqlite3.Row, data: dict[str, Any], lore_version: str | None, recall_temporal: bool) -> dict[str, str] | None:
        if self._model_eligible_snapshot(row, data, lore_version):
            return {}
        if not (recall_temporal and eligible(data, self.clock(), domain=row["domain"], historical=True)):
            return None
        with self._transaction(write=False) as proof_conn:
            received = self._verified_memory_source(proof_conn, key, row["id"], data)
        if received is None:
            return None
        return {"recall_mode": "historical", "stated_at": datetime.fromtimestamp(received, timezone.utc).isoformat()}

    def _evaluate_memory_candidate(self, key: str, row: sqlite3.Row, lore_version: str | None, spec: _SelectionQuery) -> tuple[int, int, dict[str, Any]] | None:
        if row["id"] in spec.exclude_fact_ids or (spec.domain is not None and row["domain"] != spec.domain):
            return None
        data = self.cipher.decrypt(Domain(row["domain"]), key, f"{row['id']}:{row['revision']}", row["body"])
        rank, secondary = self._score_memory_candidate(row, data, spec)
        if not rank and not secondary:
            return None
        historical = self._resolve_memory_historical_tag(key, row, data, lore_version, spec.recall_temporal)
        if historical is None:
            return None
        ref = {"fact_id": row["id"], "revision": row["revision"], "revision_id": data["revision_id"], "permission_version": data["permission_version"], "domain": row["domain"], "subject": data.get("subject"), "text": data["text"], "temporal_type": data["temporal_type"], "temporal_validity": data["temporal_validity"], "rank": rank, **({"history_rank": secondary} if secondary else {}), "weight": data["weight"], "source": data.get("source"), "lore_version": data.get("lore_version"), "event_id": data.get("event_id"), "event_state": data.get("event_state"), **historical}
        return rank, secondary, ref

    @staticmethod
    def _trim_memory_candidates_by_bytes(selected: Sequence[dict[str, Any]], byte_limit: int | None) -> list[dict[str, Any]]:
        result, size = [], 2
        for ref in selected:
            cost = json_bytes(ref) + 2
            if byte_limit is None or size + cost <= byte_limit:
                result.append(ref)
                size += cost
        return result

    def select_memories(self, owner: str, query: str, *, limit: int = 12, domain: Any = None, byte_limit: int | None = MEMORY_BYTES, history_query: str = "", recall_temporal: bool = False, exclude_fact_ids: Collection[str] = ()) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("invalid context memory limit")
        key = self.cipher.index("owner", owner)
        with self._transaction(write=False) as conn:
            self._require_ready(conn)
            rows = conn.execute("SELECT * FROM facts WHERE owner=?", (key,)).fetchall()
            lore_version = self._lore_head(conn, key)
        split_time = recall_temporal and is_temporal_recall_query(query) and "把现在" in query
        spec = _SelectionQuery(
            query=query, history_query=history_query, domain=domain, exclude_fact_ids=exclude_fact_ids,
            recall_temporal=recall_temporal, split_time=split_time,
            place_question=recall_temporal and (split_time or re.search(r"在哪(?:儿|里)?|什么地方", query)),
            plan_question=recall_temporal and (split_time or ("票" in query and re.search(r"拿到|买|订|计划", query))),
        )
        evaluated = (cand for row in rows if (cand := self._evaluate_memory_candidate(key, row, lore_version, spec)) is not None)
        selected = [ref for _, _, ref in heapq.nsmallest(limit, evaluated, key=lambda item: (-item[0], -item[1], -item[2]["weight"], item[2]["fact_id"]))]
        result = self._trim_memory_candidates_by_bytes(selected, byte_limit)
        with self._transaction(write=False) as conn:
            self._require_ready(conn)
            if any(ref["domain"] == Domain.OFFICIAL_LORE for ref in result) and self._lore_head(conn, key) != lore_version:
                raise VersionConflict("official source version changed during selection")
            self._validate_memories(conn, key, result)
        return result

    def search(self, owner: str, domain: Any, query: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return [self.read_fact(owner, ref["fact_id"], for_model=True) for ref in self.select_memories(owner, query, limit=limit, domain=domain, byte_limit=None)]

    def fact_detail(self, owner: str, fact_id: str) -> dict[str, Any]:
        key = self.cipher.index("owner", owner)
        with self._transaction(write=False) as conn:
            self._require_ready(conn)
            row, data = self._fact(conn, key, fact_id)
            evidence = [self.cipher.decrypt(Domain.EVIDENCE, key, f"{item['source_id']}:{fact_id}", item["body"]) for item in conn.execute("SELECT * FROM memory_evidence WHERE owner=? AND fact_id=?", (key, fact_id))]
            return {"factId": fact_id, "userId": owner, "revision": row["revision"], "revisionId": data.get("revision_id"), "domain": row["domain"],
                    "subject": data.get("subject"), "content": data.get("text", ""), "enabled": data.get("enabled", False),
                    "score": data.get("weight", 0) / 10, "stage": data.get("stage", "candidate"), "truthStatus": data.get("truth_status", "pending"),
                    "revisionStatus": data.get("revision_status", "active"), "modelPermission": data.get("model_permission", "blocked"),
                    "permissionVersion": data.get("permission_version", 1), "firstRecordedAt": data.get("first_recorded_at"),
                    "temporalType": data.get("temporal_type"), "temporalValidity": data.get("temporal_validity"), "retentionUntil": data.get("retention_until"),
                    "sources": [{"sourceMessageId": item["source_id"], "logicalTurnId": item["turn_id"], "fragment": item.get("fragment", ""),
                                 "operation": item.get("operation", "evidence"), "revisionId": item.get("revision_id")} for item in evidence]}

    def _validate_memories(self, conn: sqlite3.Connection, owner: str, refs: Sequence[dict[str, Any]], *, strict_revision: bool = True) -> None:
        for ref in refs:
            row, data = self._fact(conn, owner, ref["fact_id"])
            if (strict_revision and row["revision"] != ref["revision"]) or data.get("revision_id") != ref["revision_id"] or data.get("permission_version") != ref["permission_version"]:
                raise VersionConflict("selected memory changed")
            if ref.get("recall_mode") == "historical":
                valid = (eligible(data, self.clock(), domain=row["domain"], historical=True)
                         and self._verified_memory_source(conn, owner, row["id"], data) is not None)
            else:
                valid = self._model_eligible(conn, owner, row, data)
            if not valid:
                raise VersionConflict("selected memory is no longer eligible")

    def _reinforce(self, conn: sqlite3.Connection, owner: str, turn_id: str, fact_id: str, reason: str, data: dict[str, Any], revision: int) -> bool:
        effect = {"reason": reason, "revision": revision, "revision_id": data["revision_id"], "at": self.clock()}
        if reason == "usage":
            effect["delta"] = min(10, data["weight"] + 1) - data["weight"]
            previous = conn.execute("SELECT body FROM memory_ledger WHERE owner=? AND turn_id=? AND fact_id=?", (owner, turn_id, fact_id)).fetchone()
            if previous:
                value = self.cipher.decrypt(Domain.EVIDENCE, owner, f"{turn_id}:{fact_id}", previous["body"])
                if value.get("compensated") and value.get("reason") == "usage":
                    conn.execute("UPDATE memory_ledger SET body=? WHERE owner=? AND turn_id=? AND fact_id=?", (self.cipher.encrypt(Domain.EVIDENCE, owner, f"{turn_id}:{fact_id}", effect), owner, turn_id, fact_id))
                    return True
        return conn.execute("INSERT OR IGNORE INTO memory_ledger VALUES (?,?,?,?)", (owner, turn_id, fact_id, self.cipher.encrypt(Domain.EVIDENCE, owner, f"{turn_id}:{fact_id}", effect))).rowcount == 1

    def _commit_memory_usage(self, conn: sqlite3.Connection, owner: str, turn_id: str, refs: Sequence[dict[str, Any]]) -> None:
        self._validate_memories(conn, owner, refs)
        if os.getenv("MEMORY_REINFORCEMENT_ENABLED", "0") != "1":
            return
        for ref in refs:
            row, data = self._fact(conn, owner, ref["fact_id"])
            if row["domain"] != Domain.USER_FACT or not self._reinforce(conn, owner, turn_id, row["id"], "usage", data, row["revision"]):
                continue
            data["weight"] = min(10, data["weight"] + 1)
            self._write_fact(conn, owner, row["id"], Domain.USER_FACT, row["revision"] + 1, data)
            self._change(conn, owner, row["id"], row["revision"] + 1, "reinforced", ("sync",))

    def extraction_candidates(self, job: dict[str, Any], *, full_scan: bool = False, lexical_only: bool = False, limit: int = CANDIDATE_COUNT) -> ExtractionCandidates:
        source = self.source_for_job(job)
        query = (source.get("metadata") or {}).get("attachment", "") if source.get("intent") == "interaction" else source["text"]
        with self._transaction(write=False) as conn:
            self._require_ready(conn)
            lease = self._lease(conn, job)
            owner = lease["owner"]
            rows = conn.execute("SELECT * FROM facts WHERE owner=? AND domain=? ORDER BY id", (owner, Domain.USER_FACT.value)).fetchall()
            revision_head = self._extraction_revision_head(conn, owner)
        count, expires, all_enabled = 0, None, True

        def candidates() -> Iterator[dict[str, Any]]:
            nonlocal count, expires, all_enabled
            for row in rows:
                data = self.cipher.decrypt(Domain.USER_FACT, owner, f"{row['id']}:{row['revision']}", row["body"])
                all_enabled = all_enabled and bool(data.get("enabled"))
                retention = timestamp(data.get("retention_until"))
                if (data.get("enabled") and data.get("model_permission") == "allowed" and data.get("revision_status") == "active"
                        and (retention is None or self.clock() < retention)):
                    count += 1
                    if retention is not None and (expires is None or retention < expires):
                        expires = retention
                    yield {"fact_id": row["id"], "revision": row["revision"], "text": data["text"], "subject": data.get("subject"),
                           "truth_status": data.get("truth_status", "pending"), "temporal_type": data["temporal_type"], "temporal_validity": data["temporal_validity"]}

        bound_limit = max(1, min(int(limit), CANDIDATE_COUNT))
        if full_scan:
            selected = list(candidates())
        elif lexical_only:
            scored = [(score, ref) for ref in candidates() if (score := relevance(query, ref["text"])) > 0]
            selected = [ref for _, ref in heapq.nsmallest(bound_limit, scored, key=lambda item: (-item[0], item[1]["fact_id"]))]
        else:
            selected = heapq.nsmallest(bound_limit, candidates(), key=lambda ref: (-relevance(query, ref["text"]), ref["fact_id"]))
        result, size = ExtractionCandidates(), 2
        for ref in selected:
            cost = json_bytes(ref) + 2
            if full_scan or size + cost <= CANDIDATE_BYTES:
                result.append(ref)
                size += cost
        result.complete = True if lexical_only else (count == len(result))
        result.revision_head, result.owner, result.expires_at = revision_head, owner, expires
        result.all_enabled = all_enabled
        return result

    @staticmethod
    def _extraction_revision_head(conn: sqlite3.Connection, owner: str) -> int:
        return conn.execute("SELECT COALESCE(MAX(rowid),0) FROM memory_revisions WHERE owner=? AND domain=?",
                            (owner, Domain.USER_FACT.value)).fetchone()[0]

    def _resolve_revision_target(self, conn: sqlite3.Connection, owner: str, turn_id: str, source_text: str, item: dict[str, Any]) -> str | None:
        target = item.get("fact_id")
        if target:
            return target
        alias = item.get("target_text")
        if not isinstance(alias, str) or not alias or normalized(alias) not in normalized(source_text):
            self._request_memory_clarification(conn, turn_id)
            return None
        matches = conn.execute("SELECT fact_id FROM memory_aliases WHERE owner=? AND identity=?", (owner, self.cipher.index("memory-identity", owner, normalized(alias)))).fetchall()
        if len(matches) != 1:
            self._request_memory_clarification(conn, turn_id)
            return None
        return matches[0]["fact_id"]

    def _revise_dispute(self, conn: sqlite3.Connection, source_id: str, turn_id: str, previous: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
        # Even a model-suspected conflict can restrict use, never certify it.
        data = dict(previous)
        data["truth_status"] = "disputed"
        turn, body = self._turn(conn, turn_id)
        body["memory_clarification"] = True
        self._save_turn(conn, turn, body)
        return data

    def _revise_correct(self, conn: sqlite3.Connection, source_id: str, turn_id: str, previous: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
        if item.get("assertion") != "explicit" or not isinstance(item.get("text"), str) or not item["text"].strip():
            return None
        # A uniquely targeted, explicit user correction is new direct evidence.
        # Do not carry forward an old high score or leave a corrected candidate
        # unusable after the user has settled its identity and content.
        data = dict(previous)
        data.update(text=item["text"].strip(), revision_id=new_id(), weight=6, stage="formal", truth_status="accepted", revision_status="active", source=source_id)
        data["temporal_type"] = item.get("temporal_type", previous["temporal_type"])
        data["temporal_validity"] = item.get("temporal_validity", previous["temporal_validity"])
        return data

    def _revise_confirm(self, conn: sqlite3.Connection, source_id: str, turn_id: str, previous: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
        if item.get("assertion") != "explicit" or previous.get("truth_status") != "disputed":
            return None
        data = dict(previous)
        data["truth_status"] = "accepted"
        return data

    def _revise_change(self, conn: sqlite3.Connection, source_id: str, turn_id: str, previous: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
        # A real change ends the old state, without rewriting past evidence.
        if item.get("assertion") != "explicit" or previous.get("temporal_type") not in ("current_state", "preference"):
            return None
        validity = dict(previous["temporal_validity"])
        effective = timestamp((item.get("temporal_validity") or {}).get("from")) or self.clock()
        if validity.get("from") is not None and effective <= timestamp(validity["from"]):
            return None
        validity["until"] = effective
        data = dict(previous)
        data["temporal_validity"] = validity
        return data

    def _apply_revision(self, conn: sqlite3.Connection, owner: str, source_id: str, turn_id: str, source_text: str, item: dict[str, Any], permission_state: dict[str, Any] | None = None) -> str | None:
        operation = item.get("operation")
        fragment = item.get("evidence", "")
        if not isinstance(fragment, str) or not fragment or fragment not in source_text or item.get("subject") != "user":
            return None
        target = self._resolve_revision_target(conn, owner, turn_id, source_text, item)
        if not target:
            return None
        row, previous = self._fact(conn, owner, target)
        if row["domain"] != Domain.USER_FACT:
            raise PermissionDenied("user corrections cannot rewrite another domain")
        if item.get("fact_id") and item.get("expected_revision") != row["revision"]:
            raise VersionConflict("correction target changed")
        if conn.execute("SELECT 1 FROM memory_evidence WHERE owner=? AND source_id=? AND fact_id=?", (owner, source_id, target)).fetchone():
            return target
        handler_name = self._REVISION_HANDLERS.get(operation) if isinstance(operation, str) else None
        if handler_name is None:
            return None
        data = getattr(self, handler_name)(conn, source_id, turn_id, previous, item)
        if data is None:
            return None
        evidence = {"source_id": source_id, "turn_id": turn_id, "fragment": fragment, "operation": operation, "revision_id": data["revision_id"]}
        conn.execute("INSERT INTO memory_evidence VALUES (?,?,?,?)", (owner, source_id, target, self.cipher.encrypt(Domain.EVIDENCE, owner, f"{source_id}:{target}", evidence)))
        self._reinforce(conn, owner, turn_id, target, operation, data, row["revision"] + 1)
        self._write_fact(conn, owner, target, Domain.USER_FACT, row["revision"] + 1, data)
        self._change(conn, owner, target, row["revision"] + 1, "updated", ("sync",))
        if operation == "change":
            new_item = {k: v for k, v in item.items() if k not in ("operation", "fact_id", "expected_revision", "target_text")}
            return self._apply_evidence(conn, owner, source_id, turn_id, source_text, new_item, permission_state)
        return target

    def _request_memory_clarification(self, conn: sqlite3.Connection, turn_id: str) -> None:
        turn, body = self._turn(conn, turn_id)
        body.update(memory_clarification=True, memory_identity_unresolved=True)
        self._save_turn(conn, turn, body)

    @staticmethod
    def _build_evidence_context(conn: sqlite3.Connection, owner: str, source_id: str, turn_id: str, source_text: str, item: dict[str, Any], permission_state: dict[str, Any] | None) -> _EvidenceContext:
        text = scrub_locations(item["text"].strip())
        evidence = item.get("evidence", "")
        explicit = item.get("assertion") == "explicit" and item.get("subject") == "user" and isinstance(evidence, str) and bool(evidence.strip()) and evidence in source_text
        temporal = item.get("temporal_type", "preference")
        validity = item.get("temporal_validity") or {"from": None, "until": None, "expression": "", "timezone": None, "precision": "unknown"}
        # Identity contains event dates; two trips to one place remain distinct.
        time_key = (timestamp(validity.get("from")), timestamp(validity.get("until")))
        alias = normalized(normalized(text) + "|" + str(item.get("subject", "unknown")) + "|" + temporal + "|" + str(time_key))
        return _EvidenceContext(conn=conn, owner=owner, source_id=source_id, turn_id=turn_id, source_text=source_text, item=item, permission_state=permission_state, text=text, evidence=evidence, explicit=explicit, temporal=temporal, validity=validity, time_key=time_key, alias=alias)

    def _resolve_explicit_evidence_target(self, ctx: _EvidenceContext, target: str) -> tuple[str, sqlite3.Row, dict[str, Any]] | None:
        row, previous = self._fact(ctx.conn, ctx.owner, target)
        if row["domain"] != Domain.USER_FACT:
            raise PermissionDenied("evidence cannot cross domains")
        if ctx.item.get("expected_revision") != row["revision"]:
            raise VersionConflict("extraction match changed")
        if previous.get("subject") != ctx.item.get("subject"):
            return None
        previous_time = previous.get("temporal_validity") or {}
        if previous.get("temporal_type") != ctx.temporal or (timestamp(previous_time.get("from")), timestamp(previous_time.get("until"))) != ctx.time_key:
            return None  # Time ambiguity must not merge events or state changes.
        return target, row, previous

    def _quarantine_if_blocked_exists(self, ctx: _EvidenceContext) -> bool:
        state = ctx.permission_state if ctx.permission_state is not None else {}
        if "all_enabled" not in state:
            state["all_enabled"] = all(self._fact(ctx.conn, ctx.owner, existing["id"])[1].get("enabled") for existing in ctx.conn.execute("SELECT id FROM facts WHERE owner=? AND domain=?", (ctx.owner, Domain.USER_FACT.value)))
        if state["all_enabled"]:
            return False
        token = self.cipher.index("pending-memory", ctx.owner, ctx.alias)
        pending = {"source_id": ctx.source_id, "reason": "permission_identity_unresolved"}
        ctx.conn.execute("INSERT OR IGNORE INTO memory_pending VALUES (?,?,?,?)", (ctx.owner, ctx.source_id, token, self.cipher.encrypt(Domain.EVIDENCE, ctx.owner, f"{ctx.source_id}:{token}", pending)))
        return True

    def _lookup_evidence_target(self, ctx: _EvidenceContext) -> tuple[str, sqlite3.Row | None, dict[str, Any] | None] | None:
        matches = ctx.conn.execute("SELECT fact_id FROM memory_aliases WHERE owner=? AND identity=?", (ctx.owner, self.cipher.index("memory-identity", ctx.owner, ctx.alias))).fetchall()
        target = ctx.item.get("fact_id")
        if target:
            return self._resolve_explicit_evidence_target(ctx, target)
        if len(matches) == 1:
            matched_id = matches[0]["fact_id"]
            row, previous = self._fact(ctx.conn, ctx.owner, matched_id)
            return matched_id, row, previous
        if len(matches) > 1 or self._quarantine_if_blocked_exists(ctx):
            return None
        return new_id(), None, None

    def _is_evidence_target_blocked(self, ctx: _EvidenceContext, target: str, previous: dict[str, Any] | None) -> bool:
        if not previous:
            return False
        if not previous["enabled"]:
            turn, body = self._turn(ctx.conn, ctx.turn_id)
            body["blocked_identity_refs"] = sorted(set(body.get("blocked_identity_refs", [])) | {target})
            self._save_turn(ctx.conn, turn, body)
            return True
        return previous.get("revision_status") != "active" or previous.get("truth_status") in ("disputed", "rejected")

    @staticmethod
    def _assemble_evidence_fact(ctx: _EvidenceContext, previous: dict[str, Any] | None) -> dict[str, Any]:
        if previous is None:
            weight = initial_weight() if ctx.explicit else 0
            data: dict[str, Any] = {"text": ctx.text, "enabled": True, "weight": weight, "stage": "formal" if weight >= 6 else "candidate", "truth_status": "accepted" if ctx.explicit else "pending", "subject": "user" if ctx.explicit else ctx.item.get("subject", "unknown"), "source": ctx.source_id, "temporal_type": ctx.temporal, "temporal_validity": ctx.validity, "identity_aliases": [ctx.alias, normalized(ctx.evidence)] if ctx.explicit else [ctx.alias], "revision_id": new_id()}
        else:
            data = dict(previous)
        if ctx.explicit:
            data["identity_aliases"] = sorted(set(data.get("identity_aliases", [])) | {ctx.alias, normalized(ctx.evidence), normalized(ctx.text)})
        return data

    def _persist_evidence_fact(self, ctx: _EvidenceContext, target: str, row: sqlite3.Row | None, previous: dict[str, Any] | None, data: dict[str, Any]) -> str:
        evidence_body = {"source_id": ctx.source_id, "turn_id": ctx.turn_id, "fragment": ctx.evidence, "explicit": ctx.explicit, "revision_id": data["revision_id"]}
        if not ctx.conn.execute("INSERT OR IGNORE INTO memory_evidence VALUES (?,?,?,?)", (ctx.owner, ctx.source_id, target, self.cipher.encrypt(Domain.EVIDENCE, ctx.owner, f"{ctx.source_id}:{target}", evidence_body))).rowcount:
            return target
        revision = row["revision"] if row else 0
        # Formal evidence is recorded but never scores without committed usage.
        fresh = False
        if previous is None or previous.get("stage") != "formal":
            fresh = self._reinforce(ctx.conn, ctx.owner, ctx.turn_id, target, "evidence" if previous else "initial", data, revision + 1)
        reinforcement_enabled = os.getenv("MEMORY_REINFORCEMENT_ENABLED", "0") == "1"
        if previous and previous.get("stage") != "formal" and ctx.explicit and fresh and reinforcement_enabled:
            data["weight"] = min(10, data["weight"] + 1)
            data["truth_status"] = "accepted"
            data["stage"] = "formal" if data["weight"] >= 6 else "candidate"
        # A fresh explicit statement may confirm a pending identity. This is new
        # evidence, never an automatic score backfill of legacy rows.
        if previous and ctx.explicit and previous.get("truth_status") == "pending" and fresh and reinforcement_enabled:
            data.update(weight=max(data["weight"], initial_weight()), stage="formal", truth_status="accepted", source=ctx.source_id)
        self._write_fact(ctx.conn, ctx.owner, target, Domain.USER_FACT, revision + 1, data, identity_checked=previous is None)
        self._change(ctx.conn, ctx.owner, target, revision + 1, "created" if not previous else "evidence", ("sync",))
        return target

    def _apply_evidence(self, conn: sqlite3.Connection, owner: str, source_id: str, turn_id: str, source_text: str, item: Any, permission_state: dict[str, Any] | None = None) -> str | None:
        # String-only legacy extraction has no verifiable evidence span: pending.
        if isinstance(item, str):
            item = {"text": item, "evidence": "", "assertion": "inferred"}
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            return None
        if item.get("operation") in ("correct", "dispute", "confirm", "change"):
            return self._apply_revision(conn, owner, source_id, turn_id, source_text, item, permission_state)
        if item.get("operation", "evidence") != "evidence":
            return None
        ctx = self._build_evidence_context(conn, owner, source_id, turn_id, source_text, item, permission_state)
        resolved = self._lookup_evidence_target(ctx)
        if resolved is None:
            return None
        target, row, previous = resolved
        if self._is_evidence_target_blocked(ctx, target, previous):
            return None
        if not ctx.explicit and previous:
            return target  # Repeated inference has no new evidence or score.
        data = self._assemble_evidence_fact(ctx, previous)
        return self._persist_evidence_fact(ctx, target, row, previous, data)

    def revision_history(self, owner: str, fact_id: str) -> list[dict[str, Any]]:
        key = self.cipher.index("owner", owner)
        with self._transaction(write=False) as conn:
            self._require_ready(conn)
            _, current = self._fact(conn, key, fact_id)
            history = []
            for row in conn.execute("SELECT * FROM memory_revisions WHERE owner=? AND fact_id=? ORDER BY revision", (key, fact_id)):
                data = self.cipher.decrypt(Domain(row["domain"]), key, f"{fact_id}:{row['revision']}", row["body"])
                history.append({"revision": row["revision"], "revisionStatus": "superseded" if data.get("revision_id") != current.get("revision_id") else data.get("revision_status", "active"), "data": data})
            return history

    def stage_lore(self, owner: str, version_id: str, entries: Sequence[dict[str, Any]]) -> None:
        """Local editorial API. Never accepts a user chat as verification."""
        if not isinstance(version_id, str) or not version_id or not entries or len(entries) > 1000:
            raise ValueError("bounded version and entries required")
        ids = set()
        for entry in entries:
            if not all(isinstance(entry.get(field), str) and entry[field].strip() for field in ("entry_id", "text", "subject")):
                raise ValueError("lore identity, content and actual actor required")
            if entry["entry_id"] in ids:
                raise ValueError("duplicate lore entry")
            ids.add(entry["entry_id"])
            source = entry.get("source", {})
            if not all(source.get(field) for field in ("work", "locator", "language", "url", "acquired_at", "acquisition")) or not str(source["url"]).startswith("https://"):
                raise ValueError("traceable official source required")
            timestamp(source["acquired_at"])
        key = self.cipher.index("owner", owner)
        with self._transaction() as conn:
            self._require_ready(conn)
            if conn.execute("SELECT 1 FROM lore_versions WHERE owner=? AND id=?", (key, version_id)).fetchone():
                raise VersionConflict("lore version already exists")
            body = {"status": "staged", "entries": entries, "review": None, "replay": None}
            conn.execute("INSERT INTO lore_versions VALUES (?,?,?)", (key, version_id, self.cipher.encrypt(Domain.OFFICIAL_LORE, key, version_id, body)))

    def _lore_version(self, conn: sqlite3.Connection, key: str, version_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT body FROM lore_versions WHERE owner=? AND id=?", (key, version_id)).fetchone()
        if row is None:
            raise PermissionDenied("lore version unavailable")
        return self.cipher.decrypt(Domain.OFFICIAL_LORE, key, version_id, row["body"])

    def review_lore(self, owner: str, version_id: str, decisions: dict[str, str], *, reviewer: Any, verification_record: Any, replay: Sequence[dict[str, Any]]) -> None:
        if not reviewer or not verification_record or not replay or any(case.get("passed") is not True for case in replay):
            raise ValueError("verification record and passing replay required")
        key = self.cipher.index("owner", owner)
        with self._transaction() as conn:
            self._require_ready(conn)
            value = self._lore_version(conn, key, version_id)
            if value["status"] != "staged":
                raise VersionConflict("only staged lore can be reviewed")
            if set(decisions) != {e["entry_id"] for e in value["entries"]} or any(state not in ("verified", "pending", "conflict") for state in decisions.values()):
                raise ValueError("each lore entry needs a verification decision")
            value.update(status="reviewed", review={"reviewer": reviewer, "record": verification_record, "decisions": decisions, "at": self.clock()}, replay=replay)
            conn.execute("UPDATE lore_versions SET body=? WHERE owner=? AND id=?", (self.cipher.encrypt(Domain.OFFICIAL_LORE, key, version_id, value), key, version_id))

    def publish_lore(self, owner: str, version_id: str, *, expected_head: str | None = None) -> dict[str, Any]:
        key = self.cipher.index("owner", owner)
        with self._transaction() as conn:
            self._require_ready(conn)
            if self._lore_head(conn, key) != expected_head:
                raise VersionConflict("active lore version changed")
            value = self._lore_version(conn, key, version_id)
            if value["status"] != "reviewed":
                raise PermissionDenied("lore must be verified and replayed before publication")
            selected = [entry for entry in value["entries"] if value["review"]["decisions"][entry["entry_id"]] == "verified"]
            if not selected:
                raise ValueError("no verified lore entries")
            for entry in selected:
                fact_id = self.cipher.index("lore-fact", key, entry["entry_id"])
                existing = conn.execute("SELECT * FROM facts WHERE id=? AND owner=?", (fact_id, key)).fetchone()
                previous = self._fact(conn, key, fact_id)[1] if existing else {}
                data = {"text": entry["text"], "subject": entry["subject"], "enabled": previous.get("enabled", True), "model_permission": previous.get("model_permission", "allowed"), "permission_version": previous.get("permission_version", 1), "weight": 10, "stage": "formal", "truth_status": "accepted", "revision_status": "active", "temporal_type": "past_event", "source_verified": True, "source": entry["source"], "lore_version": version_id, "verification": value["review"]}
                revision = existing["revision"] + 1 if existing else 1
                self._write_fact(conn, key, fact_id, Domain.OFFICIAL_LORE, revision, data)
                self._change(conn, key, fact_id, revision, "updated" if existing else "created", ("sync",))
            conn.execute("INSERT OR REPLACE INTO lore_heads VALUES (?,?)", (key, version_id))
            value.update(status="published", published_at=self.clock())
            conn.execute("UPDATE lore_versions SET body=? WHERE owner=? AND id=?", (self.cipher.encrypt(Domain.OFFICIAL_LORE, key, version_id, value), key, version_id))
            # Publication also invalidates running generations if all IDs are new.
            first = self.cipher.index("lore-fact", key, selected[0]["entry_id"])
            first_row, _ = self._fact(conn, key, first)
            self._change(conn, key, first, first_row["revision"], "updated", ("sync",))
            return {"version": version_id, "published": len(selected), "isolated": len(value["entries"]) - len(selected)}
