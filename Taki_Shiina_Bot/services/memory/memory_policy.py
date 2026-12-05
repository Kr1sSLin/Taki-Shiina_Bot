"""PRD-02 eligibility. Scores, evidence, time and permission are independent."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import re
from typing import Any
import unicodedata


def normalized(value: str):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value).casefold()).strip("。.!！")


def memory_control(text: str):
    text = text.strip().strip("。.!！")
    restore = re.fullmatch(r"(.{1,200})(?:可以重新记着了|可以重新用了|可以再提了)", text)
    if restore:
        return "恢复使用", restore.group(1)
    match = re.fullmatch(r"(?:请)?(以后别再提|以后不要再提|不要再提|别再提|停止使用|恢复使用|重新允许使用|删除|删掉|彻底删除)(.{1,200})", text)
    return match.groups() if match else None


def timestamp(value: Any):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid timestamp")
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("time must include timezone")
        result = parsed.astimezone(timezone.utc).timestamp()
    if not math.isfinite(result):
        raise ValueError("invalid timestamp")
    return result


def initial_weight():
    return 6

def eligible(data: dict[str, Any], now: float, *, domain: str = "user_fact", lore_version: Any = None, historical: bool = False):
    legacy_approved = (domain == "user_fact" and data.get("legacy_source") == "user_memories.json"
                       and data.get("legacy_use_approved") is True and data.get("truth_status") == "pending")
    if domain == "user_fact" and data.get("subject") != "user":
        return False
    if not (data.get("enabled") is True and data.get("model_permission") == "allowed"
            and data.get("stage") == "formal" and data.get("weight", 0) >= 6
            and (data.get("truth_status") == "accepted" or legacy_approved) and data.get("revision_status") == "active"):
        return False
    if data.get("retention_until") is not None and now >= timestamp(data["retention_until"]):
        return False
    if historical:
        return (domain == "user_fact" and data.get("truth_status") == "accepted"
                and data.get("temporal_type") in ("current_state", "plan"))
    validity = data.get("temporal_validity") or {}
    start, end = timestamp(validity.get("from")), timestamp(validity.get("until"))
    if data.get("temporal_type") in ("current_state", "plan"):
        # An unbounded transient assertion must never become a permanent state.
        ongoing = data.get("temporal_type") == "current_state" and validity.get("precision") == "ongoing"
        if (end is None and not ongoing) or (start is not None and now < start) or (end is not None and now >= end):
            return False
    elif start is not None and now < start:
        return False
    if data.get("temporal_type") == "preference" and end is not None and now >= end:
        return False
    if domain == "official_lore" and (not data.get("source_verified") or data.get("lore_version") != lore_version):
        return False
    return True


# 仅完整匹配只读的历史追问；同句附带自述或纠正仍按常规提取。
TEMPORAL_RECALL_QUERY = re.compile(
    r"(?:那)?我(?:之前说自己|之前说|当时|刚才)(?:在|去了)(?:哪(?:儿|里)?|什么地方)"
    r"|现在(?:你)?知道我在哪(?:儿|里)?吗"
    r"|(?:计划日期过了[，,])?我说过(?:自己)?已经(?:拿到|买到|订到)[^。？！？，；\n]{1,12}吗"
    r"|(?:请)?(?:最后)?把现在(?:和|与)计划分开说"
)
def is_temporal_recall_query(text: str):
    return TEMPORAL_RECALL_QUERY.fullmatch(text.strip().rstrip("。？！?!")) is not None


def relevance(query: str, text: str):
    """Small deterministic lexical rank; no model is given ineligible bodies."""
    # 同义归一仅用于排序，不改变事实身份、证据和权限目标匹配。
    query, text = (normalized(value).replace("用户", "").replace("画画", "绘画") for value in (query, text))
    if not query or not text:
        return 0
    if query in text or text in query:
        return max(1, min(len(query), len(text)))
    terms = set(re.findall(r"[a-z0-9_]+", query))
    pairs = {query[i:i+2] for i in range(len(query)-1) if all("\u3400" <= c <= "\u9fff" for c in query[i:i+2])}
    return sum(len(term) for term in terms | pairs if term in text)
