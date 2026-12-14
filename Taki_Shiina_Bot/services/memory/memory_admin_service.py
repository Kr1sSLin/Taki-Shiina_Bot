"""Taki 记忆手术台核心管理服务。

提供面向本机管理路由与离线抢修 CLI 的加密 SQLite 记忆外科能力：
列表诊断、详情审计、受控植入、保权限外科编辑、显式权限切换、
历史快照回滚、防复活软撤回、7 表级联物理抹除与隔离待审队列裁决。
"""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
from typing import Any

from services.chat_store.foundation_store import VersionConflict
from services.contracts import Domain, new_id
from services.memory import memory_policy
from services.memory.memory_policy import normalized, relevance, timestamp
from services.security.owner_fence import owner_fence

_ALLOWED_DOMAINS = frozenset({Domain.USER_FACT.value, Domain.OFFICIAL_LORE.value})
_ALLOWED_STAGES = frozenset({"candidate", "formal"})
_ALLOWED_TRUTH_STATUSES = frozenset({"pending", "accepted", "disputed", "rejected"})
_ALLOWED_TEMPORAL_TYPES = frozenset({"past_event", "current_state", "preference", "plan"})
_ALLOWED_STATUS_FILTERS = frozenset({"all", "eligible", "candidate", "blocked", "retracted", "lore"})
_ALLOWED_QUARANTINE_ACTIONS = frozenset({"approve", "drop", "block_alias"})


def _serialize_time_bound(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
    raise ValueError("invalid timestamp value")


def _format_temporal_validity(raw: Any) -> dict[str, Any]:
    validity = raw if isinstance(raw, dict) else {}
    raw_from = validity.get("from") if "from" in validity else validity.get("from_time")
    raw_tz = validity.get("timezone")
    tz = str(raw_tz).strip() if isinstance(raw_tz, str) and raw_tz.strip() else None
    return {
        "from": _serialize_time_bound(raw_from),
        "until": _serialize_time_bound(validity.get("until")),
        "expression": str(validity.get("expression") or ""),
        "timezone": tz,
        "precision": str(validity.get("precision") or "unknown"),
    }


def _normalize_temporal_validity(
    raw: Any,
    temporal_type: str,
    *,
    require_bounded: bool = True,
) -> dict[str, Any]:
    if temporal_type not in _ALLOWED_TEMPORAL_TYPES:
        raise ValueError("invalid temporalType")
    if raw is None:
        validity: dict[str, Any] = {}
    elif isinstance(raw, dict):
        validity = raw
    else:
        raise ValueError("temporalValidity must be an object")

    raw_from = validity.get("from") if "from" in validity else validity.get("from_time")
    raw_until = validity.get("until")
    if isinstance(raw_from, str) and not raw_from.strip():
        raw_from = None
    if isinstance(raw_until, str) and not raw_until.strip():
        raw_until = None

    start = timestamp(raw_from)
    end = timestamp(raw_until)
    if start is not None and end is not None and end <= start:
        raise ValueError("temporalValidity.until must be later than from")

    precision = str(validity.get("precision") or "unknown").strip() or "unknown"
    if require_bounded and temporal_type in ("current_state", "plan"):
        ongoing = temporal_type == "current_state" and precision == "ongoing"
        if end is None and not ongoing:
            raise ValueError("current_state and plan require bounded temporalValidity.until (or precision='ongoing' for current_state)")

    raw_tz = validity.get("timezone")
    tz = str(raw_tz).strip() if isinstance(raw_tz, str) and raw_tz.strip() else None
    return {
        "from": _serialize_time_bound(raw_from),
        "until": _serialize_time_bound(raw_until),
        "expression": str(validity.get("expression") or ""),
        "timezone": tz,
        "precision": precision,
    }


def _validate_text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("memory text must be a non-empty string")
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= 2000:
        raise ValueError("memory text must contain 1 to 2000 non-empty characters")
    return cleaned


def _validate_weight(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 10:
        raise ValueError("weight must be an integer in [0, 10]")
    return value


def _validate_revision(value: Any, name: str = "expectedRevision") -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _validate_operation_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("operationId must be a non-empty string")
    cleaned = value.strip()
    if not 1 <= len(cleaned) <= 128:
        raise ValueError("operationId must be between 1 and 128 characters")
    return cleaned


def _normalize_aliases(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("identityAliases must be a list of strings")
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("identityAliases entries must be strings")
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _canonical_identity_alias(data: dict[str, Any]) -> str:
    text = str(data.get("text") or "")
    subject = str(data.get("subject") or "unknown")
    temporal_type = str(data.get("temporal_type") or "preference")
    validity = data.get("temporal_validity") or {}
    time_key = (timestamp(validity.get("from")), timestamp(validity.get("until")))
    return normalized(normalized(text) + "|" + subject + "|" + temporal_type + "|" + str(time_key))


def _index_canonical_alias(
    store: Any,
    conn: sqlite3.Connection,
    owner_key: str,
    fact_id: str,
    data: dict[str, Any],
) -> None:
    canonical = _canonical_identity_alias(data)
    if canonical:
        token = store.cipher.index("memory-identity", owner_key, canonical)
        conn.execute("INSERT OR IGNORE INTO memory_aliases VALUES (?,?,?)", (owner_key, token, fact_id))


def _diagnose_eligibility(
    data: dict[str, Any],
    now: float,
    *,
    domain: str,
    lore_version: str | None,
) -> dict[str, Any]:
    if data.get("revision_status", "active") != "active":
        return {"eligible": False, "code": "RETRACTED", "reason": "记忆已撤回或已被取代"}
    if not (data.get("enabled") is True and data.get("model_permission") == "allowed"):
        return {"eligible": False, "code": "BLOCKED", "reason": "记忆权限已禁用 (blocked)"}
    if data.get("stage") != "formal":
        return {"eligible": False, "code": "CANDIDATE", "reason": "仍处于候选阶段 (candidate)，尚未转正"}
    if data.get("weight", 0) < 6:
        return {"eligible": False, "code": "LOW_WGT", "reason": "权重低于模型准入阈值 (weight < 6)"}

    legacy_approved = (
        domain == Domain.USER_FACT.value
        and data.get("legacy_source") == "user_memories.json"
        and data.get("legacy_use_approved") is True
        and data.get("truth_status") == "pending"
    )
    if not (data.get("truth_status") == "accepted" or legacy_approved):
        return {"eligible": False, "code": "UNACCEPTED", "reason": "真实性尚未采信 (truthStatus != accepted)"}
    if domain == Domain.USER_FACT.value and data.get("subject") != "user":
        return {"eligible": False, "code": "UNACCEPTED", "reason": "记忆主体不是用户本人 (subject != user)"}

    validity = data.get("temporal_validity") or {}
    start = timestamp(validity.get("from"))
    end = timestamp(validity.get("until"))
    retention_until = timestamp(data.get("retention_until"))
    temporal_type = data.get("temporal_type", "preference")

    if temporal_type in ("current_state", "plan"):
        ongoing = temporal_type == "current_state" and validity.get("precision") == "ongoing"
        if end is None and not ongoing:
            return {"eligible": False, "code": "UNBOUNDED", "reason": "瞬时状态或计划缺少有效截止时间 (until)"}
    if start is not None and now < start:
        return {"eligible": False, "code": "NOT_YET", "reason": "尚未到达生效时间 (from)"}
    if (retention_until is not None and now >= retention_until) or (
        temporal_type in ("current_state", "plan", "preference") and end is not None and now >= end
    ):
        return {"eligible": False, "code": "EXPIRED", "reason": "已超过截止时间或保留期限"}
    if domain == Domain.OFFICIAL_LORE.value and (
        not data.get("source_verified") or data.get("lore_version") != lore_version
    ):
        return {"eligible": False, "code": "LORE_UNVERIFIED", "reason": "官方设定未核验或与当前发布版本头不一致"}

    if not memory_policy.eligible(data, now, domain=domain, lore_version=lore_version):
        return {"eligible": False, "code": "UNACCEPTED", "reason": "未满足模型准入策略"}
    return {"eligible": True, "code": "ELIGIBLE", "reason": "满足模型召回准入条件"}


def _build_fact_dto(
    row: sqlite3.Row,
    data: dict[str, Any],
    now: float,
    lore_version: str | None,
    *,
    relevance_score: int = 0,
) -> dict[str, Any]:
    weight = int(data.get("weight", 0))
    enabled = bool(data.get("enabled", False))
    domain = str(row["domain"])
    aliases = [str(alias) for alias in (data.get("identity_aliases") or []) if str(alias)]
    return {
        "factId": str(row["id"]),
        "domain": domain,
        "subject": str(data.get("subject") or ""),
        "revision": int(row["revision"]),
        "revisionId": str(data.get("revision_id") or ""),
        "text": str(data.get("text") or ""),
        "weight": weight,
        "score": float(data.get("score", weight / 10)),
        "stage": str(data.get("stage") or "candidate"),
        "truthStatus": str(data.get("truth_status") or "pending"),
        "revisionStatus": str(data.get("revision_status") or "active"),
        "enabled": enabled,
        "modelPermission": str(data.get("model_permission") or ("allowed" if enabled else "blocked")),
        "permissionVersion": int(data.get("permission_version", 1)),
        "temporalType": str(data.get("temporal_type") or "preference"),
        "temporalValidity": _format_temporal_validity(data.get("temporal_validity")),
        "identityAliases": aliases,
        "firstRecordedAt": float(data.get("first_recorded_at") or 0.0),
        "eligibility": _diagnose_eligibility(data, now, domain=domain, lore_version=lore_version),
        "relevanceScore": int(relevance_score),
    }


def _matches_status_filter(item: dict[str, Any], status_filter: str) -> bool:
    if status_filter == "all":
        return True
    if status_filter == "eligible":
        return bool(item["eligibility"]["eligible"])
    if status_filter == "candidate":
        return item["revisionStatus"] == "active" and item["stage"] == "candidate"
    if status_filter == "blocked":
        return item["revisionStatus"] == "active" and (
            not item["enabled"] or item["modelPermission"] != "allowed"
        )
    if status_filter == "retracted":
        return item["revisionStatus"] != "active"
    if status_filter == "lore":
        return item["domain"] == Domain.OFFICIAL_LORE.value
    raise ValueError(f"unsupported status_filter: {status_filter}")


def _read_pending_item(
    store: Any,
    conn: sqlite3.Connection,
    owner_key: str,
    row: sqlite3.Row,
) -> tuple[dict[str, Any], dict[str, Any]]:
    source_id = str(row["source_id"])
    identity = str(row["identity"])
    pending = store.cipher.decrypt(Domain.EVIDENCE, owner_key, f"{source_id}:{identity}", row["body"])
    text = str(pending.get("text") or "").strip()
    if not text:
        req_row = conn.execute(
            "SELECT body FROM requests WHERE owner=? AND id=?",
            (owner_key, source_id),
        ).fetchone()
        if req_row is not None:
            source = store.cipher.decrypt(Domain.SOURCE_MESSAGE, owner_key, source_id, req_row["body"])
            if source.get("intent") == "interaction":
                text = str((source.get("metadata") or {}).get("attachment") or "").strip()
            else:
                text = str(source.get("text") or "").strip()
    temporal_type = str(pending.get("temporal_type") or pending.get("temporalType") or "preference")
    reason = str(pending.get("reason") or "permission_identity_unresolved")
    item = {
        "sourceId": source_id,
        "identity": identity,
        "text": text,
        "temporalType": temporal_type,
        "reason": reason,
    }
    return pending, item


def list_admin_facts(
    store: Any,
    owner: str,
    *,
    domain: str = "",
    status_filter: str = "all",
    query: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    domain_clean = (domain or "").strip()
    if domain_clean and domain_clean not in _ALLOWED_DOMAINS:
        raise ValueError(f"unsupported domain: {domain_clean}")
    filter_clean = (status_filter or "all").strip() or "all"
    if filter_clean not in _ALLOWED_STATUS_FILTERS:
        raise ValueError(f"unsupported status_filter: {filter_clean}")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer in [1, 1000]")

    key = store.cipher.index("owner", owner)
    now = store.clock()
    with store._transaction(write=False) as conn:
        store._require_ready(conn)
        lore_version = store._lore_head(conn, key)
        if domain_clean:
            rows = conn.execute(
                "SELECT * FROM facts WHERE owner=? AND domain=?",
                (key, domain_clean),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM facts WHERE owner=? AND domain IN (?,?)",
                (key, Domain.USER_FACT.value, Domain.OFFICIAL_LORE.value),
            ).fetchall()

        q = (query or "").strip()
        q_lower = q.casefold()
        items: list[dict[str, Any]] = []
        for row in rows:
            data = store.cipher.decrypt(Domain(row["domain"]), key, f"{row['id']}:{row['revision']}", row["body"])
            rel_score = int(relevance(q, str(data.get("text") or ""))) if q else 0
            dto = _build_fact_dto(row, data, now, lore_version, relevance_score=rel_score)
            if not _matches_status_filter(dto, filter_clean):
                continue
            if q:
                substring_hit = (
                    q_lower in dto["factId"].casefold()
                    or q_lower in dto["text"].casefold()
                    or any(q_lower in alias.casefold() for alias in dto["identityAliases"])
                    or q_lower in dto["temporalType"].casefold()
                )
                if not substring_hit and rel_score <= 0:
                    continue
            items.append(dto)

    if q:
        items.sort(key=lambda item: (-item["relevanceScore"], -item["weight"], item["factId"]))
    else:
        items.sort(key=lambda item: (-item["firstRecordedAt"], item["factId"]))
    return items[:limit]


def get_admin_fact_detail(store: Any, owner: str, fact_id: str) -> dict[str, Any]:
    key = store.cipher.index("owner", owner)
    now = store.clock()
    with store._transaction(write=False) as conn:
        store._require_ready(conn)
        row = conn.execute("SELECT * FROM facts WHERE id=? AND owner=?", (fact_id, key)).fetchone()
        if row is None:
            raise KeyError(fact_id)
        data = store.cipher.decrypt(Domain(row["domain"]), key, f"{fact_id}:{row['revision']}", row["body"])
        lore_version = store._lore_head(conn, key)
        fact_dto = _build_fact_dto(row, data, now, lore_version)

        revisions: list[dict[str, Any]] = []
        rev_rows = conn.execute(
            "SELECT * FROM memory_revisions WHERE owner=? AND fact_id=? ORDER BY revision ASC",
            (key, fact_id),
        ).fetchall()
        for rev_row in rev_rows:
            rev_data = store.cipher.decrypt(
                Domain(rev_row["domain"]),
                key,
                f"{fact_id}:{rev_row['revision']}",
                rev_row["body"],
            )
            rev_status = (
                str(rev_data.get("revision_status") or "active")
                if rev_row["revision"] == row["revision"]
                else "superseded"
            )
            rev_enabled = bool(rev_data.get("enabled", False))
            revisions.append(
                {
                    "revision": int(rev_row["revision"]),
                    "revisionStatus": rev_status,
                    "text": str(rev_data.get("text") or ""),
                    "weight": int(rev_data.get("weight", 0)),
                    "stage": str(rev_data.get("stage") or "candidate"),
                    "truthStatus": str(rev_data.get("truth_status") or "pending"),
                    "modelPermission": str(rev_data.get("model_permission") or ("allowed" if rev_enabled else "blocked")),
                    "permissionVersion": int(rev_data.get("permission_version", 1)),
                    "temporalType": str(rev_data.get("temporal_type") or "preference"),
                    "temporalValidity": _format_temporal_validity(rev_data.get("temporal_validity")),
                }
            )

        evidence: list[dict[str, Any]] = []
        ev_rows = conn.execute(
            "SELECT * FROM memory_evidence WHERE owner=? AND fact_id=? ORDER BY rowid ASC",
            (key, fact_id),
        ).fetchall()
        for ev_row in ev_rows:
            ev_data = store.cipher.decrypt(
                Domain.EVIDENCE,
                key,
                f"{ev_row['source_id']}:{fact_id}",
                ev_row["body"],
            )
            evidence.append(
                {
                    "sourceId": str(ev_data.get("source_id") or ev_row["source_id"]),
                    "turnId": str(ev_data.get("turn_id") or ""),
                    "fragment": str(ev_data.get("fragment") or ""),
                    "operation": str(ev_data.get("operation") or "evidence"),
                    "explicit": bool(ev_data.get("explicit", False)),
                    "revisionId": str(ev_data.get("revision_id") or ""),
                }
            )

        return {
            "fact": fact_dto,
            "revisions": revisions,
            "evidence": evidence,
            "aliases": list(fact_dto["identityAliases"]),
        }


def implant_fact(store: Any, owner: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    domain = str(payload.get("domain") or Domain.USER_FACT.value).strip()
    if domain not in _ALLOWED_DOMAINS:
        raise ValueError(f"unsupported domain: {domain}")
    subject = str(payload.get("subject") or "user").strip()
    if not subject:
        raise ValueError("subject must be non-empty")
    text = _validate_text(payload.get("text"))
    weight = _validate_weight(payload.get("weight", 7))
    stage = str(payload.get("stage") or "formal")
    if stage not in _ALLOWED_STAGES:
        raise ValueError("invalid stage")
    truth_status = str(payload.get("truthStatus") or "accepted")
    if truth_status not in _ALLOWED_TRUTH_STATUSES:
        raise ValueError("invalid truthStatus")
    temporal_type = str(payload.get("temporalType") or "preference")
    validity = _normalize_temporal_validity(payload.get("temporalValidity"), temporal_type, require_bounded=True)
    aliases = _normalize_aliases(payload.get("identityAliases"))
    enabled = payload.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    operation_id = _validate_operation_id(payload.get("operationId"))

    key = store.cipher.index("owner", owner)
    fact_id = new_id()
    source_id = f"management:implant:{operation_id}"
    data: dict[str, Any] = {
        "text": text,
        "subject": subject,
        "weight": weight,
        "stage": stage,
        "truth_status": truth_status,
        "revision_status": "active",
        "enabled": enabled,
        "model_permission": "allowed" if enabled else "blocked",
        "permission_version": 1,
        "temporal_type": temporal_type,
        "temporal_validity": validity,
        "identity_aliases": aliases,
        "source": source_id,
        "revision_id": new_id(),
        "first_recorded_at": store.clock(),
    }

    with owner_fence(store, key):
        with store._transaction() as conn:
            store._require_ready(conn)
            store._write_fact(conn, key, fact_id, Domain(domain), 1, data, identity_checked=True)
            row, written = store._fact(conn, key, fact_id)
            _index_canonical_alias(store, conn, key, fact_id, written)
            evidence = {
                "source_id": source_id,
                "turn_id": source_id,
                "fragment": written["text"],
                "operation": "implant",
                "explicit": True,
                "revision_id": written["revision_id"],
            }
            conn.execute(
                "INSERT OR REPLACE INTO memory_evidence VALUES (?,?,?,?)",
                (key, source_id, fact_id, store.cipher.encrypt(Domain.EVIDENCE, key, f"{source_id}:{fact_id}", evidence)),
            )
            store._change(conn, key, fact_id, 1, "created", ("sync",))
            lore_version = store._lore_head(conn, key)
            return _build_fact_dto(row, written, store.clock(), lore_version)


def update_fact_surgical(store: Any, owner: str, fact_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    text = _validate_text(payload.get("text"))
    weight = _validate_weight(payload.get("weight"))
    stage = str(payload.get("stage") or "")
    if stage not in _ALLOWED_STAGES:
        raise ValueError("invalid stage")
    truth_status = str(payload.get("truthStatus") or "")
    if truth_status not in _ALLOWED_TRUTH_STATUSES:
        raise ValueError("invalid truthStatus")
    temporal_type = str(payload.get("temporalType") or "")
    validity = _normalize_temporal_validity(payload.get("temporalValidity"), temporal_type, require_bounded=True)
    aliases = _normalize_aliases(payload.get("identityAliases"))
    expected_revision = _validate_revision(payload.get("expectedRevision"), "expectedRevision")
    operation_id = _validate_operation_id(payload.get("operationId"))

    key = store.cipher.index("owner", owner)
    source_id = f"management:surgical_edit:{operation_id}"

    with owner_fence(store, key):
        with store._transaction() as conn:
            store._require_ready(conn)
            row = conn.execute("SELECT * FROM facts WHERE id=? AND owner=?", (fact_id, key)).fetchone()
            if row is None:
                raise KeyError(fact_id)
            if row["revision"] != expected_revision:
                raise VersionConflict("fact revision changed")
            previous = store.cipher.decrypt(Domain(row["domain"]), key, f"{fact_id}:{row['revision']}", row["body"])

            data = dict(previous)
            data["text"] = text
            data["weight"] = weight
            data["stage"] = stage
            data["truth_status"] = truth_status
            data["temporal_type"] = temporal_type
            data["temporal_validity"] = validity
            data["identity_aliases"] = aliases
            # Security invariant: surgical edit must never alter permission state.
            data["enabled"] = previous["enabled"]
            data["model_permission"] = previous["model_permission"]
            data["permission_version"] = previous.get("permission_version", 1)
            data["source"] = source_id

            aliases_or_identity_changed = (
                previous.get("text") != text
                or list(previous.get("identity_aliases") or []) != aliases
                or previous.get("temporal_type") != temporal_type
                or previous.get("temporal_validity") != validity
            )
            if aliases_or_identity_changed:
                conn.execute("DELETE FROM memory_aliases WHERE owner=? AND fact_id=?", (key, fact_id))

            new_revision = expected_revision + 1
            store._write_fact(conn, key, fact_id, Domain(row["domain"]), new_revision, data, identity_checked=True)
            new_row, written = store._fact(conn, key, fact_id)
            _index_canonical_alias(store, conn, key, fact_id, written)
            evidence = {
                "source_id": source_id,
                "turn_id": source_id,
                "fragment": written["text"],
                "operation": "surgical_edit",
                "explicit": True,
                "revision_id": written["revision_id"],
            }
            conn.execute(
                "INSERT OR REPLACE INTO memory_evidence VALUES (?,?,?,?)",
                (key, source_id, fact_id, store.cipher.encrypt(Domain.EVIDENCE, key, f"{source_id}:{fact_id}", evidence)),
            )
            store._change(conn, key, fact_id, new_revision, "updated", ("sync",))
            lore_version = store._lore_head(conn, key)
            return _build_fact_dto(new_row, written, store.clock(), lore_version)


def set_fact_permission(
    store: Any,
    owner: str,
    fact_id: str,
    *,
    enabled: bool,
    expected_revision: int,
    operation_id: str | None = None,
) -> int:
    if type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    _validate_revision(expected_revision, "expectedRevision")
    if operation_id is not None:
        operation_id = _validate_operation_id(operation_id)

    key = store.cipher.index("owner", owner)
    with store._transaction(write=False) as conn:
        store._require_ready(conn)
        exists = conn.execute("SELECT 1 FROM facts WHERE id=? AND owner=?", (fact_id, key)).fetchone()
        if exists is None:
            raise KeyError(fact_id)

    return store.set_permission(
        owner,
        fact_id,
        enabled=enabled,
        expected_revision=expected_revision,
        operation_id=operation_id,
    )


def rollback_fact(
    store: Any,
    owner: str,
    fact_id: str,
    *,
    target_revision: int,
    expected_revision: int,
    operation_id: str,
) -> dict[str, Any]:
    _validate_revision(target_revision, "targetRevision")
    _validate_revision(expected_revision, "expectedRevision")
    op_id = _validate_operation_id(operation_id)

    key = store.cipher.index("owner", owner)
    source_id = f"management:rollback:{target_revision}:{op_id}"

    with owner_fence(store, key):
        with store._transaction() as conn:
            store._require_ready(conn)
            row = conn.execute("SELECT * FROM facts WHERE id=? AND owner=?", (fact_id, key)).fetchone()
            if row is None:
                raise KeyError(fact_id)
            if row["revision"] != expected_revision:
                raise VersionConflict("fact revision changed")
            current = store.cipher.decrypt(Domain(row["domain"]), key, f"{fact_id}:{row['revision']}", row["body"])

            target_row = conn.execute(
                "SELECT * FROM memory_revisions WHERE fact_id=? AND revision=? AND owner=?",
                (fact_id, target_revision, key),
            ).fetchone()
            if target_row is None:
                raise KeyError(f"{fact_id}@{target_revision}")
            target = store.cipher.decrypt(
                Domain(target_row["domain"]),
                key,
                f"{fact_id}:{target_revision}",
                target_row["body"],
            )

            data = dict(current)
            data["text"] = target["text"]
            data["weight"] = target["weight"]
            data["stage"] = target["stage"]
            data["truth_status"] = target["truth_status"]
            data["temporal_type"] = target["temporal_type"]
            data["temporal_validity"] = target["temporal_validity"]
            data["identity_aliases"] = list(target.get("identity_aliases") or [])
            data["revision_status"] = "active"
            # Security invariant: rollback must preserve current head permission state.
            data["enabled"] = current["enabled"]
            data["model_permission"] = current["model_permission"]
            data["permission_version"] = current.get("permission_version", 1)
            data["source"] = source_id

            conn.execute("DELETE FROM memory_aliases WHERE owner=? AND fact_id=?", (key, fact_id))
            new_revision = expected_revision + 1
            store._write_fact(conn, key, fact_id, Domain(row["domain"]), new_revision, data, identity_checked=True)
            new_row, written = store._fact(conn, key, fact_id)
            _index_canonical_alias(store, conn, key, fact_id, written)
            evidence = {
                "source_id": source_id,
                "turn_id": source_id,
                "fragment": written["text"],
                "operation": f"rollback:{target_revision}",
                "explicit": True,
                "revision_id": written["revision_id"],
            }
            conn.execute(
                "INSERT OR REPLACE INTO memory_evidence VALUES (?,?,?,?)",
                (key, source_id, fact_id, store.cipher.encrypt(Domain.EVIDENCE, key, f"{source_id}:{fact_id}", evidence)),
            )
            store._change(conn, key, fact_id, new_revision, "updated", ("sync",))
            lore_version = store._lore_head(conn, key)
            return _build_fact_dto(new_row, written, store.clock(), lore_version)


def retract_fact(
    store: Any,
    owner: str,
    fact_id: str,
    *,
    expected_revision: int,
    operation_id: str,
) -> dict[str, Any]:
    _validate_revision(expected_revision, "expectedRevision")
    op_id = _validate_operation_id(operation_id)

    key = store.cipher.index("owner", owner)
    source_id = f"management:retract:{op_id}"

    with owner_fence(store, key):
        with store._transaction() as conn:
            store._require_ready(conn)
            row = conn.execute("SELECT * FROM facts WHERE id=? AND owner=?", (fact_id, key)).fetchone()
            if row is None:
                raise KeyError(fact_id)
            if row["revision"] != expected_revision:
                raise VersionConflict("fact revision changed")
            previous = store.cipher.decrypt(Domain(row["domain"]), key, f"{fact_id}:{row['revision']}", row["body"])

            data = dict(previous)
            data["revision_status"] = "retracted"
            data["truth_status"] = "rejected"
            data["enabled"] = False
            data["model_permission"] = "blocked"
            data["permission_version"] = previous.get("permission_version", 1) + 1
            data["source"] = source_id

            new_revision = expected_revision + 1
            # Keep memory_aliases intact as an anti-resurrection tombstone.
            store._write_fact(conn, key, fact_id, Domain(row["domain"]), new_revision, data, identity_checked=True)
            new_row, written = store._fact(conn, key, fact_id)
            _index_canonical_alias(store, conn, key, fact_id, written)
            evidence = {
                "source_id": source_id,
                "turn_id": source_id,
                "fragment": written["text"],
                "operation": "retract",
                "explicit": True,
                "revision_id": written["revision_id"],
            }
            conn.execute(
                "INSERT OR REPLACE INTO memory_evidence VALUES (?,?,?,?)",
                (key, source_id, fact_id, store.cipher.encrypt(Domain.EVIDENCE, key, f"{source_id}:{fact_id}", evidence)),
            )
            store._change(conn, key, fact_id, new_revision, "disabled", ("sync",))
            lore_version = store._lore_head(conn, key)
            return _build_fact_dto(new_row, written, store.clock(), lore_version)


def purge_fact_cascade(
    store: Any,
    owner: str,
    fact_id: str,
    *,
    expected_revision: int,
    confirm_suffix: str,
) -> dict[str, Any]:
    _validate_revision(expected_revision, "expectedRevision")
    suffix = confirm_suffix.strip() if isinstance(confirm_suffix, str) else ""
    if len(suffix) < 4 or not fact_id.lower().endswith(suffix.lower()):
        raise ValueError("confirmSuffix must match at least the last 4 characters of factId")

    key = store.cipher.index("owner", owner)
    with owner_fence(store, key):
        with store._transaction() as conn:
            store._require_ready(conn)
            row = conn.execute("SELECT * FROM facts WHERE id=? AND owner=?", (fact_id, key)).fetchone()
            if row is None:
                raise KeyError(fact_id)
            if row["revision"] != expected_revision:
                raise VersionConflict("fact revision changed")

            conn.execute("DELETE FROM facts WHERE owner=? AND id=?", (key, fact_id))
            conn.execute("DELETE FROM memory_revisions WHERE owner=? AND fact_id=?", (key, fact_id))
            conn.execute("DELETE FROM memory_evidence WHERE owner=? AND fact_id=?", (key, fact_id))
            conn.execute("DELETE FROM memory_aliases WHERE owner=? AND fact_id=?", (key, fact_id))
            conn.execute("DELETE FROM memory_ledger WHERE owner=? AND fact_id=?", (key, fact_id))
            conn.execute("DELETE FROM memory_permission_requests WHERE owner=? AND fact_id=?", (key, fact_id))
            conn.execute("DELETE FROM memory_correction_requests WHERE owner=? AND fact_id=?", (key, fact_id))
            store._change(conn, key, fact_id, expected_revision + 1, "purged", ("sync",))
            return {"purged": True, "factId": fact_id}


def list_pending_quarantine(store: Any, owner: str) -> list[dict[str, Any]]:
    key = store.cipher.index("owner", owner)
    with store._transaction(write=False) as conn:
        store._require_ready(conn)
        rows = conn.execute(
            "SELECT * FROM memory_pending WHERE owner=? ORDER BY source_id ASC, identity ASC",
            (key,),
        ).fetchall()
        return [_read_pending_item(store, conn, key, row)[1] for row in rows]


def resolve_pending_quarantine(store: Any, owner: str, payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    source_id = str(payload.get("sourceId") or "").strip()
    identity = str(payload.get("identity") or "").strip()
    if not source_id or not identity:
        raise ValueError("sourceId and identity are required")
    action = str(payload.get("action") or "")
    if action not in _ALLOWED_QUARANTINE_ACTIONS:
        raise ValueError("action must be one of approve, drop, block_alias")
    operation_id = _validate_operation_id(payload.get("operationId"))

    weight = _validate_weight(payload.get("weight", 6))
    stage = str(payload.get("stage") or "formal")
    if stage not in _ALLOWED_STAGES:
        raise ValueError("invalid stage")
    temporal_type = str(payload.get("temporalType") or "preference")
    validity = _normalize_temporal_validity(
        payload.get("temporalValidity"),
        temporal_type,
        require_bounded=(action == "approve"),
    )

    key = store.cipher.index("owner", owner)
    with owner_fence(store, key):
        with store._transaction() as conn:
            store._require_ready(conn)
            pending_row = conn.execute(
                "SELECT * FROM memory_pending WHERE owner=? AND source_id=? AND identity=?",
                (key, source_id, identity),
            ).fetchone()
            if pending_row is None:
                raise KeyError(f"{source_id}:{identity}")

            pending_raw, item = _read_pending_item(store, conn, key, pending_row)
            if action == "drop":
                conn.execute(
                    "DELETE FROM memory_pending WHERE owner=? AND source_id=? AND identity=?",
                    (key, source_id, identity),
                )
                return {"action": "drop", "fact": None}

            override_text = payload.get("text")
            if isinstance(override_text, str) and override_text.strip():
                fact_text = _validate_text(override_text)
            elif item["text"]:
                fact_text = _validate_text(item["text"])
            else:
                fact_text = f"[quarantine:{source_id}]"

            fact_id = new_id()
            extra_aliases: list[str] = []
            raw_alias = pending_raw.get("alias")
            if isinstance(raw_alias, str) and raw_alias.strip():
                extra_aliases.append(raw_alias.strip())

            if action == "approve":
                ev_source_id = f"management:quarantine_approve:{operation_id}"
                data: dict[str, Any] = {
                    "text": fact_text,
                    "subject": "user",
                    "weight": weight,
                    "stage": stage,
                    "truth_status": "accepted",
                    "revision_status": "active",
                    "enabled": True,
                    "model_permission": "allowed",
                    "permission_version": 1,
                    "temporal_type": temporal_type,
                    "temporal_validity": validity,
                    "identity_aliases": extra_aliases,
                    "source": ev_source_id,
                    "revision_id": new_id(),
                    "first_recorded_at": store.clock(),
                }
                change_action = "created"
                ev_op = "quarantine_approve"
            else:
                ev_source_id = f"management:quarantine_block:{operation_id}"
                data = {
                    "text": fact_text,
                    "subject": "user",
                    "weight": 0,
                    "stage": "candidate",
                    "truth_status": "rejected",
                    "revision_status": "retracted",
                    "enabled": False,
                    "model_permission": "blocked",
                    "permission_version": 1,
                    "temporal_type": temporal_type,
                    "temporal_validity": validity,
                    "identity_aliases": extra_aliases,
                    "source": ev_source_id,
                    "revision_id": new_id(),
                    "first_recorded_at": store.clock(),
                }
                change_action = "disabled"
                ev_op = "quarantine_block"

            store._write_fact(conn, key, fact_id, Domain.USER_FACT, 1, data, identity_checked=True)
            new_row, written = store._fact(conn, key, fact_id)
            _index_canonical_alias(store, conn, key, fact_id, written)
            evidence = {
                "source_id": ev_source_id,
                "turn_id": source_id,
                "fragment": written["text"],
                "operation": ev_op,
                "explicit": True,
                "revision_id": written["revision_id"],
            }
            conn.execute(
                "INSERT OR REPLACE INTO memory_evidence VALUES (?,?,?,?)",
                (key, ev_source_id, fact_id, store.cipher.encrypt(Domain.EVIDENCE, key, f"{ev_source_id}:{fact_id}", evidence)),
            )
            conn.execute(
                "DELETE FROM memory_pending WHERE owner=? AND source_id=? AND identity=?",
                (key, source_id, identity),
            )
            store._change(conn, key, fact_id, 1, change_action, ("sync",))
            lore_version = store._lore_head(conn, key)
            return {
                "action": action,
                "fact": _build_fact_dto(new_row, written, store.clock(), lore_version),
            }
