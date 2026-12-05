import random
import re
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher


def inject_emojis(text):
    if random.random() < 0.90:
        text = re.sub(r'^[…。\.\s]+', '', text)

    emoji_pattern = re.compile(r'[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF\U0001F900-\U0001F9FF\u2600-\u27BF\u2300-\u23FF]+')
    return emoji_pattern.sub('', text).strip()


_TIME_STAMP_TOKEN_RE = re.compile(
    r'[【\[\(（]\s*'
    r'(?:'
    r'(?:\d{1,4}[年月/.-]\d{1,2}(?:[月/.-]\d{1,2})?日?(?:\s*\d{1,2}:\d{2})?)'  # 日期(+时间)
    r'|'
    r'\d{1,2}:\d{2}'  # 纯时间
    r')'
    r'\s*[】\]\)）]'
)


def sanitize_taki_reply(text):
    # 先过滤动作叙事，减少模型输出中不符合聊天体的描述。
    text = re.sub(r'\*[^*\n]+\*', '', text)
    text = re.sub(r'（[^）\n]{2,}）', '', text)
    text = re.sub(r'\([^)\n]*[\u4e00-\u9fff][^)\n]*\)', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()

    # 剥离模型模仿输出的时间戳，如 [8-22 17:22]、【08-22 17:22】、[17:22]
    text = _TIME_STAMP_TOKEN_RE.sub('', text).lstrip()

    while "………" in text:
        text = text.replace("………", "……")

    text = text.replace("……。", "……")
    text = text.replace("。。", "。")
    text = text.replace("！！", "！")
    text = text.replace("？？", "？")

    return text


_OPEN_TO_CLOSE_QUOTE = {"“": "”", "「": "」", "『": "』"}
_CLOSE_QUOTES = set(_OPEN_TO_CLOSE_QUOTE.values())
_SENTENCE_END_CHARS = frozenset("。！？；")


def _split_long_sentence_line(line: str, threshold: int = 22) -> list[str]:
    if len(line) <= threshold:
        return [line]
    parts: list[str] = []
    buf: list[str] = []
    quote_stack: list[str] = []
    n = len(line)
    for idx, ch in enumerate(line):
        buf.append(ch)
        if ch in _OPEN_TO_CLOSE_QUOTE:
            quote_stack.append(_OPEN_TO_CLOSE_QUOTE[ch])
            continue
        if quote_stack and ch == quote_stack[-1]:
            quote_stack.pop()
            continue
        if not quote_stack and ch in _SENTENCE_END_CHARS and idx < n - 1:
            if line[idx + 1] in _SENTENCE_END_CHARS or line[idx + 1] in _CLOSE_QUOTES:
                continue
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts or [line]


def _split_comma_runon_line(line: str, threshold: int = 28) -> list[str]:
    if len(line) <= threshold:
        return [line]
    quote_stack: list[str] = []
    comma_positions: list[int] = []
    for idx, ch in enumerate(line):
        if ch in _OPEN_TO_CLOSE_QUOTE:
            quote_stack.append(_OPEN_TO_CLOSE_QUOTE[ch])
        elif quote_stack and ch == quote_stack[-1]:
            quote_stack.pop()
        elif not quote_stack and ch == "，":
            comma_positions.append(idx)
    if len(comma_positions) < 2:
        return [line]
    valid = [pos for pos in comma_positions if pos >= 6 and (len(line) - pos - 1) >= 6]
    if not valid:
        return [line]
    mid = len(line) // 2
    split_at = min(valid, key=lambda pos: abs(pos - mid))
    left = line[:split_at].strip()
    right = line[split_at + 1 :].strip()
    return [p for p in (left, right) if p] or [line]


def _merge_two_bubbles(left: str, right: str) -> str:
    if not left:
        return right
    if not right:
        return left
    if left[-1] in "，、":
        return f"{left}{right}"
    if left[-1] in "。！？；…":
        return f"{left}{right}"
    return f"{left}，{right}"


def normalize_bubbles(text: str, max_bubbles: int = 3) -> str:
    raw_lines = [line.strip() for line in (text or "").split("\n") if line.strip()]
    if not raw_lines:
        return (text or "").strip()

    expanded: list[str] = []
    for line in raw_lines:
        for seg in _split_long_sentence_line(line, threshold=22):
            expanded.extend(_split_comma_runon_line(seg, threshold=28))

    bubbles = [b.strip() for b in expanded if b.strip()]
    while len(bubbles) > max_bubbles:
        best_idx = min(
            range(len(bubbles) - 1),
            key=lambda i: len(bubbles[i]) + len(bubbles[i + 1]),
        )
        merged = _merge_two_bubbles(bubbles[best_idx], bubbles[best_idx + 1])
        bubbles = bubbles[:best_idx] + [merged] + bubbles[best_idx + 2 :]

    period_keep_limit = 8 if len(bubbles) == 1 else 6
    cleaned: list[str] = []
    for bubble in bubbles:
        if len(bubble) > period_keep_limit and bubble.endswith("。") and not bubble.endswith("……。"):
            bubble = bubble[:-1].rstrip()
        if bubble:
            cleaned.append(bubble)

    return "\n".join(cleaned)


def _normalize_for_similarity(text: str) -> str:
    if not text:
        return ""
    collapsed = re.sub(r"\s+", "", text)
    return collapsed.strip()


def is_repetitive_reply(candidate: str, recent_replies: list[str], threshold: float = 0.88) -> bool:
    cand = _normalize_for_similarity(candidate)
    if not cand:
        return False
    for reply in recent_replies[-10:]:
        base = _normalize_for_similarity(reply)
        if not base:
            continue
        score = SequenceMatcher(None, cand, base).ratio()
        if score >= threshold:
            return True
    return False


def detect_polluted_tails(recent_replies: list[str], min_repeat: int = 3) -> list[str]:
    counts: dict[str, int] = {}
    canonical: dict[str, str] = {}
    for reply in recent_replies:
        lines = [line.strip() for line in (reply or "").split("\n") if line.strip()]
        if not lines:
            continue
        candidates = [lines[-1]]
        if len(lines) >= 2:
            candidates.append(f"{lines[-2]}\n{lines[-1]}")
        for tail in candidates:
            norm = _normalize_for_similarity(tail)
            if len(norm) < 8:
                continue
            counts[norm] = counts.get(norm, 0) + 1
            canonical.setdefault(norm, tail)

    polluted = [canonical[norm] for norm, cnt in counts.items() if cnt >= min_repeat]
    polluted.sort(key=len, reverse=True)
    return polluted


def strip_polluted_tail(text: str, polluted_tails: list[str]) -> str:
    cleaned = (text or "").rstrip()
    if not cleaned or not polluted_tails:
        return cleaned

    changed = True
    while changed:
        changed = False
        for tail in polluted_tails:
            tail_norm = (tail or "").strip()
            if not tail_norm:
                continue
            if cleaned.endswith(tail_norm):
                cleaned = cleaned[: -len(tail_norm)].rstrip()
                changed = True
                break
    return cleaned


def clean_short_term_history(messages: list[dict], min_repeat: int = 3) -> tuple[list[dict], list[str]]:
    assistant_replies = [m.get("content", "") for m in messages if m.get("role") == "assistant"]
    polluted_tails = detect_polluted_tails(assistant_replies, min_repeat=min_repeat)
    if not polluted_tails:
        return messages, []

    cleaned_messages: list[dict] = []
    for m in messages:
        if m.get("role") != "assistant":
            cleaned_messages.append(m)
            continue
        content = strip_polluted_tail(m.get("content", ""), polluted_tails)
        if content.strip():
            cleaned = dict(m)
            cleaned["content"] = content
            cleaned_messages.append(cleaned)
    return cleaned_messages, polluted_tails


def with_history_timestamp(m: dict) -> dict:
    """history 消息带 ts 时,在 content 前加北京时间时间戳,否则原样返回"""
    ts = m.get("ts")
    if not ts or m.get("role") not in ("user", "assistant"):
        return m
    beijing = datetime.fromtimestamp(ts / 1000, timezone(timedelta(hours=8)))
    out = dict(m)
    out["content"] = f"【{beijing.strftime('%m-%d %H:%M')}】{m['content']}"
    return out


def compute_debounce_window(bot_last, now_utc, debounce_base, debounce_extended, debounce_extend_window):
    if not bot_last:
        return debounce_base

    seconds_since_response = (now_utc - bot_last).total_seconds()
    if seconds_since_response < debounce_extend_window:
        return debounce_extended
    return debounce_base


def extract_timer_instruction(raw_reply):
    timer_pattern = r"\[\[TIMER:(\d{1,2}:\d{2})\|(.*?)\]\]"
    match = re.search(timer_pattern, raw_reply or "")
    if not match:
        return raw_reply, None, None

    target_time_str = match.group(1)
    reminder_text = match.group(2)
    cleaned_reply = re.sub(timer_pattern, "", raw_reply or "").strip()
    return cleaned_reply, target_time_str, reminder_text
