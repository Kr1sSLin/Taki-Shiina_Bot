"""复核因旧时间规则低分起步的活动事实；预览不包含原话。"""
from services.contracts import Domain
from services.chat_store.foundation_store import PermissionDenied
from services.memory.memory_policy import initial_weight, timestamp


def _candidate(store, conn, owner, row, data):
    identity = row["id"]
    proof = store._verified_memory_source(conn, owner, identity, data) is not None
    genesis = data
    if row["revision"] != 1:
        first = conn.execute("SELECT body FROM memory_revisions WHERE fact_id=? AND owner=? AND revision=1",
                             (identity, owner)).fetchone()
        genesis = store.cipher.decrypt(Domain.USER_FACT, owner, f"{identity}:1", first["body"]) if first else {}
    retention = timestamp(data.get("retention_until"))
    eligible = (
        proof and data.get("subject") == "user" and data["truth_status"] == "accepted"
        and data["revision_status"] == "active" and data["enabled"] and data["model_permission"] == "allowed"
        and (retention is None or store.clock() < retention)
        and genesis.get("weight") == 3 and genesis.get("stage") == "candidate"
        and genesis.get("truth_status") == "accepted" and genesis.get("subject") == "user"
        and genesis.get("source") == data.get("source") and genesis.get("revision_id") == data["revision_id"]
    )
    return {"fact_id": identity, "revision": row["revision"], "revision_id": data["revision_id"],
            "permission_version": data["permission_version"], "old_score": data["weight"]/10,
            "new_score": (initial_weight() if eligible else data["weight"])/10, "explicit_evidence": proof,
            "temporal_type": data["temporal_type"], "temporal_validity": data["temporal_validity"],
            "eligible": eligible}


def _target(data):
    return (data["stage"] == "candidate" and 3 <= data["weight"] < initial_weight()
            and (data["temporal_type"] == "plan" or
                 (data["temporal_type"] == "current_state" and data["temporal_validity"].get("precision") != "ongoing")))


def preview(store, account):
    owner = store.cipher.index("owner", account)
    with store._transaction(write=False) as conn:
        store._require_ready(conn)
        rows = conn.execute("SELECT id FROM facts WHERE owner=? AND domain=? ORDER BY id", (owner, Domain.USER_FACT))
        return [_candidate(store, conn, owner, row, data) for item in rows
                for row, data in [store._fact(conn, owner, item["id"])] if _target(data)]


def apply_preview(store, account, approved):
    owner = store.cipher.index("owner", account)
    result = {"updated": [], "skipped": [], "conflicts": []}
    with store._transaction() as conn:
        store._require_ready(conn)
        for expected in approved:
            if not expected["eligible"]:
                continue
            identity = expected["fact_id"]
            try:
                row, data = store._fact(conn, owner, identity)
            except PermissionDenied:
                result["conflicts"].append(identity)
                continue
            if row["domain"] != Domain.USER_FACT:
                result["conflicts"].append(identity)
                continue
            if (data["weight"] >= initial_weight() and data["stage"] == "formal"
                    and data["revision_id"] == expected["revision_id"]
                    and data["permission_version"] == expected["permission_version"]):
                result["skipped"].append(identity)
                continue
            if not _target(data) or _candidate(store, conn, owner, row, data) != expected:
                result["conflicts"].append(identity)
                continue
            revision = row["revision"] + 1
            data.update(weight=initial_weight(), stage="formal")
            store._write_fact(conn, owner, identity, Domain.USER_FACT, revision, data)
            store._change(conn, owner, identity, revision, "initial_weight_migrated", ("sync",))
            result["updated"].append(identity)
    return result
