"""Mood Undercurrent Engine v3.5: 14 safe Tokyo mood cards + P2-B gift resonance & 24h echoes.

Pure, zero-database deterministic engine driven by a fixed 24-hour Tokyo sliding
window plus optional read-only confirmed non-refunded virtual gifts from the last
24 hours. Never modifies PERSONA / PUBLIC_POLICY / PROMPT_VERSIONS and never
exposes numeric scores, internal state IDs, card IDs, or unverified activities.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import os
import random
from typing import Any, Literal, Sequence

from services.chat.input_budget import MODEL_INPUT_BYTES, json_bytes

MOOD_ENABLED_ENV = "PERSONA_MOOD_ENABLED"
MOOD_VERSION = "v3-5"
POOL_VERSION = "v3-5"

TOKYO = timezone(timedelta(hours=9), "Asia/Tokyo")

BASELINE = 50.0
DECAY = 0.32
WINDOW_HOURS = 24
HYSTERESIS = 3.5
LOW_THRESHOLD = 41.5
HIGH_THRESHOLD = 58.5
DAILY_COMPLETED_NUDGE = 3.5

# P2-B (Option C): unified 24h rolling window for BOTH diminishing returns and cap.
# Eliminates the v2 bug where rolling count + Tokyo calendar-day cap caused 0 gain from day 2.
GIFT_BASE_DELTA = 8.0
GIFT_DIMINISH: tuple[float, ...] = (1.0, 0.6, 0.35, 0.2)
GIFT_ROLLING_24H_CAP = 18.0
MAX_GIFT_ECHOES = 3

MoodState = Literal["low_battery", "steady", "warm_engaged"]
CardTag = Literal["sleepy", "neutral", "tired", "restless", "focus_low", "good"]


@dataclass(frozen=True)
class MoodCard:
    """Backend-only hourly mood card. Never asserts any unverified daily activity."""

    card_id: str
    tag: CardTag
    delta: float
    weight: int
    flavor: str = ""


@dataclass(frozen=True)
class GiftResonance:
    """Pure read-only resonance result for a virtual gift against a mood card."""

    bonus: float
    neutralizes_card: bool
    prompt_hint: str
    kind: str


@dataclass(frozen=True)
class ConfirmedGift:
    """Read-only projection of a confirmed, non-refunded gift within the last 24 hours."""

    request_id: str
    item_id: str
    item_name: str
    confirmed_at: datetime
    source_id: str = ""
    turn_id: str = ""


@dataclass(frozen=True)
class MoodReading:
    """Internal mood snapshot. Never pass score / state / card_id / pool_version to model or client."""

    state: MoodState
    score: float
    target_hour_key: str
    tokyo_period: str
    card: MoodCard
    mood_version: str = MOOD_VERSION
    pool_version: str = POOL_VERSION
    applied_gift_count: int = 0


# 14 Safe Mood Cards across 4 Tokyo periods (calibrated over 262,728 hours: ~21% / ~55% / ~24%).
_PERIOD_CARD_POOLS: tuple[tuple[tuple[int, ...], str, float, tuple[MoodCard, ...]], ...] = (
    (
        (2, 3, 4, 5, 6, 7),
        "late_night_quiet",
        47.0,
        (
            MoodCard("night_still", "sleepy", 0.0, 5, "夜深了，语气比平时更安静平缓，不拖沓也不亢奋。"),
            MoodCard("night_hazy", "sleepy", -8.0, 3, "脑子稍微有点沉，说话更省字、更直接，懒得绕弯。"),
        ),
    ),
    (
        (8, 9, 10, 11, 12, 13, 14, 15, 16),
        "daytime",
        50.0,
        (
            MoodCard("day_steady", "neutral", 0.0, 6, ""),
            MoodCard("day_dull", "tired", -9.0, 3, "提不起太大劲，偏省电，喜欢直奔重点、不太想接绕弯子的话题。"),
            MoodCard("day_sharp", "good", 9.0, 3, "思路挺清楚，抓对方话里细节的眼力更准，随口吐槽一针见血。"),
            MoodCard("day_soft_smug", "good", 16.0, 1, "心情明显顺当，防备松下来不少；聊到熊猫、咖啡或音乐这类固定爱好时，嘴上克制但藏不住点小得意。"),
        ),
    ),
    (
        (17, 18, 19, 20, 21),
        "evening",
        51.0,
        (
            MoodCard("eve_steady", "neutral", 0.0, 4, ""),
            MoodCard("eve_drained", "tired", -10.0, 3, "耗得有点累，不太想动脑子，更乐意听轻松省心的事，话少但稳。"),
            MoodCard("eve_itchy", "restless", -16.0, 1, "心里稍微憋着点不痛快的闷劲，语气偏冷偏硬，但绝不拿对方出气，也不解释原因。"),
            MoodCard("eve_lively", "good", 14.0, 3, "状态很顺手，兴致明显上来了，愿意顺着对方话头多接半步、偶尔带点干脆的冷幽默。"),
        ),
    ),
    (
        (22, 23, 0, 1),
        "night_focus",
        52.0,
        (
            MoodCard("late_mellow", "neutral", 3.0, 4, "夜里节奏慢下来了，语气比白天松一点，不急不躁。"),
            MoodCard("late_stuck", "focus_low", -12.0, 2, "脑子像卡在半道上，略有点较真和拧巴，聊到节奏、细节或正事时会抠得更直白。"),
            MoodCard("late_clear", "good", 11.0, 3, "夜越深脑子反而越清楚，注意力集中，接话干脆利落、眼神很毒。"),
            MoodCard("late_spark", "good", 18.0, 1, "难得有点来劲的兴奋感，聊到音乐、鼓、编曲或有意思的小细节时，话会不自觉多半句，但嘴上仍克制。"),
        ),
    ),
)

ALL_MOOD_CARDS: tuple[MoodCard, ...] = tuple(
    card for _, _, _, cards in _PERIOD_CARD_POOLS for card in cards
)

_GIFT_RESONANCE_TABLE: dict[tuple[str, CardTag], GiftResonance] = {
    ("coffee", "tired"): GiftResonance(
        6.0, True, "这杯刚好踩在你需要提神或缓神的点上，嘴上克制但领情明显更真心一点。", "counter_match",
    ),
    ("coffee", "focus_low"): GiftResonance(
        6.0, True, "这杯刚好踩在思路卡着、需要缓神的点上，嘴上克制但领情明显更真心一点。", "counter_match",
    ),
    ("coffee", "sleepy"): GiftResonance(
        -5.0, False, "这个点送咖啡有点微妙，可以轻吐槽一下时机，但还是顺势收下陪他熬。", "timing_tease",
    ),
    ("energy_bar", "tired"): GiftResonance(
        6.0, True, "刚好精力见底时递过来，顺手接下，别扭里透着一句实在的领情。", "counter_match",
    ),
    ("energy_bar", "focus_low"): GiftResonance(
        6.0, True, "刚好思路卡着时递过来，顺手接下，别扭里透着一句实在的领情。", "counter_match",
    ),
    ("gamepad", "restless"): GiftResonance(
        6.0, True, "正好需要换换脑子，挑衅接战的劲头更足，先前的闷劲散掉大半。", "distraction_match",
    ),
    ("gamepad", "good"): GiftResonance(
        4.0, False, "本来兴致就高，接战比平时更痛快，带点较劲。", "synergy",
    ),
    ("white_dragon", "restless"): GiftResonance(
        4.0, True, "正好撞上你憋着股闷劲想损人两句的点：借题发挥嘴硬怼回去或顺手没收替他管着，把闷劲散掉（你自己不抽烟，绝不写成你要抽）。", "banter_confiscate",
    ),
    ("white_dragon", "focus_low"): GiftResonance(
        4.0, True, "正好撞上思路卡着想松口气的点：借题发挥嘴硬管他少抽点或顺手没收收着（你自己不抽烟，绝不写成你要抽）。", "banter_confiscate",
    ),
}

_WHITE_DRAGON_DEFAULT_RESONANCE = GiftResonance(
    0.0, False, "顺手收下替他管着，按原本的嘴炮或关心路线回应（你自己不抽烟，绝不写成你要抽）。", "banter_default",
)
_NEUTRAL_RESONANCE = GiftResonance(0.0, False, "", "normal")


def mood_enabled() -> bool:
    return os.getenv(MOOD_ENABLED_ENV, "0").strip() == "1"


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, round(value, 2)))


def tokyo_hour_start(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("moment must be timezone-aware")
    return moment.astimezone(TOKYO).replace(minute=0, second=0, microsecond=0)


def hour_key(moment: datetime) -> str:
    return tokyo_hour_start(moment).strftime("%Y-%m-%dT%H")


def resolve_turn_moment(snapshot: dict[str, Any], fallback_clock_ts: float) -> datetime:
    """Anchor a turn's mood timestamp to its latest received source so retries stay deterministic."""
    sources = snapshot.get("sources") or ()
    if sources and isinstance(sources[-1], dict):
        raw = sources[-1].get("received_at")
        if isinstance(raw, (int, float)):
            ts = float(raw)
            if ts > 1e11:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, timezone.utc)
        if isinstance(raw, str) and raw.strip():
            text = raw.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
                return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
    return datetime.fromtimestamp(float(fallback_clock_ts), timezone.utc)


def has_completed_daily_today(character_daily: Sequence[dict[str, Any]], target_moment: datetime) -> bool:
    """Return True if an audited PRD-04 daily event was completed on today's Tokyo date."""
    today_tokyo = tokyo_hour_start(target_moment).date().isoformat()
    for ref in character_daily or ():
        if not isinstance(ref, dict):
            continue
        ev = ref.get("event") if isinstance(ref.get("event"), dict) else {}
        status = ref.get("event_state") or ev.get("status")
        c_date = ev.get("character_date")
        if status == "completed" and c_date == today_tokyo:
            return True
    return False


def parse_confirmed_gifts(raw_gifts: Sequence[dict[str, Any]] | None) -> list[ConfirmedGift]:
    """Convert snapshot read-only gift dicts into validated ConfirmedGift entries."""
    parsed: list[ConfirmedGift] = []
    for entry in raw_gifts or ():
        if not isinstance(entry, dict):
            continue
        request_id = str(entry.get("request_id") or "").strip()
        item_id = str(entry.get("item_id") or "").strip()
        item_name = str(entry.get("item_name") or "").strip()
        if not (request_id and item_id and item_name):
            continue
        moment: datetime | None = None
        raw_ts = entry.get("received_at")
        if isinstance(raw_ts, (int, float)):
            ts = float(raw_ts)
            if ts > 1e11:
                ts /= 1000.0
            moment = datetime.fromtimestamp(ts, timezone.utc)
        elif isinstance(entry.get("confirmed_at"), str):
            text = entry["confirmed_at"].strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(text)
                moment = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
            except ValueError:
                moment = None
        if moment is None:
            continue
        parsed.append(
            ConfirmedGift(
                request_id=request_id,
                item_id=item_id,
                item_name=item_name,
                confirmed_at=moment,
                source_id=str(entry.get("source_id") or ""),
                turn_id=str(entry.get("turn_id") or ""),
            )
        )
    return parsed


def _period_for_hour(hour: int) -> tuple[str, float, tuple[MoodCard, ...]]:
    for hours, label, mu, cards in _PERIOD_CARD_POOLS:
        if hour in hours:
            return label, mu, cards
    raise ValueError(f"invalid hour: {hour}")


def draw_hour_card(owner: str, hkey: str, *, pool_version: str = POOL_VERSION) -> tuple[str, float, MoodCard]:
    """Deterministically draw the period anchor and mood card for (owner, hour_key)."""
    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("owner must be a non-empty string")
    hour = int(hkey[-2:])
    label, mu, cards = _period_for_hour(hour)
    digest = hashlib.sha256(f"{owner}|{hkey}|{pool_version}".encode("utf-8")).digest()
    seed = int.from_bytes(digest[:8], "big")
    card = random.Random(seed).choices(cards, [c.weight for c in cards])[0]
    return label, mu, card


def draw_hour_impulse(owner: str, hkey: str, *, pool_version: str = POOL_VERSION) -> tuple[str, float, float]:
    """Compatibility helper returning (period_label, mu, card.delta)."""
    label, mu, card = draw_hour_card(owner, hkey, pool_version=pool_version)
    return label, mu, card.delta


def evaluate_gift_resonance(item_id: str, card_tag: CardTag) -> GiftResonance:
    """Pure read-only resonance lookup for (item_id, current_card_tag)."""
    key = (str(item_id or "").strip(), card_tag)
    if key in _GIFT_RESONANCE_TABLE:
        return _GIFT_RESONANCE_TABLE[key]
    if key[0] == "white_dragon":
        return _WHITE_DRAGON_DEFAULT_RESONANCE
    return _NEUTRAL_RESONANCE


def classify_state(score: float, previous: MoodState | None = None) -> MoodState:
    """Classify score into one of 3 states with symmetric hysteresis."""
    if previous == "low_battery" and score < LOW_THRESHOLD + HYSTERESIS:
        return "low_battery"
    if previous == "warm_engaged" and score > HIGH_THRESHOLD - HYSTERESIS:
        return "warm_engaged"
    if previous == "steady" and (LOW_THRESHOLD - HYSTERESIS) <= score <= (HIGH_THRESHOLD + HYSTERESIS):
        return "steady"
    if score < LOW_THRESHOLD:
        return "low_battery"
    if score > HIGH_THRESHOLD:
        return "warm_engaged"
    return "steady"


def _valid_window_gifts(
    target_moment: datetime,
    confirmed_gifts: Sequence[ConfirmedGift],
) -> list[ConfirmedGift]:
    target_utc = target_moment.astimezone(timezone.utc)
    window_start = target_utc - timedelta(hours=WINDOW_HOURS)
    seen_ids: set[str] = set()
    valid: list[ConfirmedGift] = []
    for gift in confirmed_gifts:
        if not gift.request_id or gift.request_id in seen_ids:
            continue
        if gift.confirmed_at.tzinfo is None:
            continue
        ts_utc = gift.confirmed_at.astimezone(timezone.utc)
        if window_start < ts_utc <= target_utc:
            seen_ids.add(gift.request_id)
            valid.append(gift)
    valid.sort(key=lambda g: (g.confirmed_at.astimezone(timezone.utc), g.request_id))
    return valid


def _compute_rolling_gift_deltas(
    target_moment: datetime,
    confirmed_gifts: Sequence[ConfirmedGift],
    card_by_hour: dict[str, MoodCard],
) -> tuple[dict[str, float], int]:
    """Compute per-hour gift boosts under a single unified 24h rolling window.

    Each gift evaluates resonance against the mood card of its OWN Tokyo hour, and
    any given hour's card can receive a resonance neutralization bonus at most once.
    """
    valid = _valid_window_gifts(target_moment, confirmed_gifts)
    per_hour: dict[str, float] = {}
    neutralized_hours: set[str] = set()
    used = 0.0
    applied = 0

    for idx, gift in enumerate(valid):
        hk = hour_key(gift.confirmed_at)
        slot_card = card_by_hour.get(hk)
        resonance = evaluate_gift_resonance(gift.item_id, slot_card.tag) if slot_card else _NEUTRAL_RESONANCE
        bonus = resonance.bonus
        if resonance.neutralizes_card:
            if hk in neutralized_hours:
                bonus = 0.0
            else:
                neutralized_hours.add(hk)
        factor = GIFT_DIMINISH[idx] if idx < len(GIFT_DIMINISH) else 0.0
        raw = max(0.0, GIFT_BASE_DELTA + bonus) * factor
        boost = round(min(raw, max(0.0, GIFT_ROLLING_24H_CAP - used)), 2)
        if boost <= 0.0:
            continue
        per_hour[hk] = round(per_hour.get(hk, 0.0) + boost, 2)
        used = round(used + boost, 2)
        applied += 1
    return per_hour, applied


def select_recent_gift_echoes(
    now: datetime,
    confirmed_gifts: Sequence[ConfirmedGift],
    *,
    limit: int = MAX_GIFT_ECHOES,
) -> list[ConfirmedGift]:
    """Return up to `limit` most recent confirmed gifts within 24h (oldest to newest)."""
    if limit <= 0 or not confirmed_gifts:
        return []
    valid = _valid_window_gifts(now, confirmed_gifts)
    return valid[-limit:]


def format_gift_echoes(now: datetime, echoes: Sequence[ConfirmedGift]) -> str:
    """Format up to 3 recent confirmed virtual gifts as natural, non-fabricating echo notes."""
    if not echoes:
        return ""
    now_utc = now.astimezone(timezone.utc)
    lines: list[str] = []
    for gift in echoes[:MAX_GIFT_ECHOES]:
        elapsed_sec = max(0.0, (now_utc - gift.confirmed_at.astimezone(timezone.utc)).total_seconds())
        if elapsed_sec < 2700:
            age_text = "不久前"
        else:
            hours = max(1, min(24, int(round(elapsed_sec / 3600.0))))
            age_text = f"约 {hours} 小时前"
        if gift.item_id == "white_dragon":
            lines.append(f"{age_text}对方在 App 里递过虚拟礼物「{gift.item_name}」（你收下管着了，自己不抽）")
        else:
            lines.append(f"{age_text}对方在 App 里送过虚拟礼物「{gift.item_name}」")
    return "；".join(lines)


def evaluate_mood(
    owner: str,
    now: datetime,
    *,
    completed_daily_today: bool = False,
    confirmed_gifts: Sequence[ConfirmedGift] = (),
    apply_gifts: bool = False,
    pool_version: str = POOL_VERSION,
) -> MoodReading:
    """Evaluate Taki's mood state & active card purely over the last 24 Tokyo hours ending at `now`."""
    target = tokyo_hour_start(now)
    slots: list[tuple[str, str, float, MoodCard]] = []
    card_by_hour: dict[str, MoodCard] = {}
    for offset in range(WINDOW_HOURS - 1, -1, -1):
        slot = target - timedelta(hours=offset)
        slot_key = slot.strftime("%Y-%m-%dT%H")
        period_label, mu, card = draw_hour_card(owner, slot_key, pool_version=pool_version)
        slots.append((slot_key, period_label, mu, card))
        card_by_hour[slot_key] = card

    gift_by_hour: dict[str, float] = {}
    applied_gifts = 0
    if apply_gifts and confirmed_gifts:
        gift_by_hour, applied_gifts = _compute_rolling_gift_deltas(now, confirmed_gifts, card_by_hour)

    score = BASELINE
    state: MoodState = "steady"
    last_period = "daytime"
    last_card = slots[-1][3]
    target_key = hour_key(target)

    for idx, (slot_key, period_label, mu, card) in enumerate(slots):
        extra = gift_by_hour.get(slot_key, 0.0)
        if idx == len(slots) - 1 and completed_daily_today:
            extra += DAILY_COMPLETED_NUDGE
        score = _clamp(score + (mu - score) * DECAY + card.delta + extra)
        state = classify_state(score, state)
        last_period = period_label
        last_card = card

    return MoodReading(
        state=state,
        score=score,
        target_hour_key=target_key,
        tokyo_period=last_period,
        card=last_card,
        mood_version=MOOD_VERSION,
        pool_version=pool_version,
        applied_gift_count=applied_gifts,
    )


def should_inject_mood(
    *,
    enabled: bool,
    state: MoodState,
    card_flavor: str = "",
    has_gift_echoes: bool = False,
    is_direct_answer: bool = False,
    is_fact_summary: bool = False,
    has_recent_recall: bool = False,
    memory_clarification: bool = False,
    is_gift_turn: bool = False,
) -> bool:
    """Deterministic guard that skips only system-flagged machine paths (never NLP chitchat routing)."""
    if not enabled:
        return False
    if is_direct_answer or is_fact_summary or has_recent_recall or memory_clarification:
        return False
    if state == "steady" and not card_flavor and not is_gift_turn and not has_gift_echoes:
        return False
    return True


def build_mood_block(
    state: MoodState,
    *,
    card: MoodCard | None = None,
    is_gift_turn: bool = False,
    resonance_hint: str = "",
    echo_text: str = "",
) -> str:
    """Build the concise mood + card flavor + optional gift resonance/echo prompt block."""
    flavor = (card.flavor if card is not None else "").strip()
    hint = (resonance_hint or "").strip()
    echo = (echo_text or "").strip()

    if state == "steady" and not flavor and not is_gift_turn and not hint and not echo:
        return ""

    if state == "low_battery":
        mood_line = f"情绪底色：精力偏省电。{flavor}闲聊或发图通常只用 1 句极短直白的话收住，不铺垫、不反问、不刻意接梗。"
        guard = "底线：对方难过或求助时用“话少但稳”的方式直接接住或给第一步，绝不怼人；不编造也不否认排练或打工，绝不说自己“话少”或提情绪原因。"
    elif state == "warm_engaged":
        mood_line = (
            f"情绪底色：状态难得顺手松弛，愿意顺着对方多聊半步。{flavor}"
            "抓对方话里或图里的具体细节接一句（歪楼吐槽、冷幽默联想或自然追问都行），"
            "别硬凑“先点评再二选一反问（是A还是B）”和“确实/换谁都/算你识相/你也真行”套话；"
            "收到礼物时别扭里的领情更藏不住，顺手接住对方附言。"
        )
        guard = "底线：保持立希短促平实口吻（不撒娇、不加软化语气词），绝不编造图里没画的细节或自己没提过的经历、排练或打工，不升级关系。"
    else:
        base_steady = flavor if flavor else ("状态平稳，按平时节奏自然收下即可。" if is_gift_turn else "状态平稳，按平时节奏回应即可。")
        mood_line = f"情绪底色：{base_steady}"
        guard = "底线：保持立希短促平实口吻，不编造自己没提过的经历、排练或打工，不直接说出或解释当前状态。"

    parts = ["【立希当前状态】（只调语气，绝不直接说出或解释状态）", mood_line]
    if hint:
        parts.append(f"本轮互动共振：{hint}")
    if echo:
        parts.append(f"近期小事（话题合适时可顺嘴轻带半句，不必强行提及，绝不编造现实饮用、抽烟或共同活动）：{echo}")
    parts.append(guard)
    return "\n".join(parts)


def append_mood_if_within_budget(
    messages: Sequence[dict[str, Any]],
    mood_block: str,
    *,
    mode: Literal["lightweight", "controlled"] = "lightweight",
    input_allowance: int = 0,
    max_input_bytes: int = MODEL_INPUT_BYTES,
) -> tuple[list[dict[str, Any]], bool]:
    """Attach `mood_block` without ever trimming user text, images, history, or memories.

    Reserves 256 bytes for completion kwargs (`model`, `temperature`, `max_tokens`).
    Returns (updated_messages, injected).
    """
    original = deepcopy(list(messages))
    block = (mood_block or "").strip()
    if not block or not original:
        return original, False

    candidate = deepcopy(original)
    insert_idx = len(candidate) - 1 if candidate[-1].get("role") == "user" else len(candidate)
    prev_idx = insert_idx - 1
    if prev_idx >= 1 and candidate[prev_idx].get("role") == "system":
        sep = "\n\n" if mode == "lightweight" else "\n"
        candidate[prev_idx]["content"] = f"{candidate[prev_idx]['content']}{sep}{block}"
    elif mode == "lightweight":
        candidate.insert(insert_idx, {"role": "system", "content": block})
    else:
        return original, False

    if json_bytes({"messages": candidate}) + 256 > max_input_bytes + max(0, int(input_allowance)):
        return original, False
    return candidate, True
