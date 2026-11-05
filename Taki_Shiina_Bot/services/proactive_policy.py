"""Pure Beijing-time eligibility rules for proactive conversations."""
from datetime import datetime, timedelta, timezone
import hashlib


BEIJING = timezone(timedelta(hours=8), "Asia/Shanghai")
MIN_RECONTACT_SECONDS = 48 * 3600


def period_keys(now):
    local = datetime.fromtimestamp(now, BEIJING)
    day = local.date()
    return day.isoformat(), (day - timedelta(days=day.weekday())).isoformat()


def in_window(now):
    local = datetime.fromtimestamp(now, BEIJING)
    return 9 <= local.hour < 23


def eligible(now, state, day_count, week_count):
    if not state["enabled"] or not in_window(now) or day_count >= 1 or week_count >= 4:
        return False
    unanswered = state["unanswered"]
    return unanswered == 0 or (unanswered == 1 and now - state["last_sent_at"] >= MIN_RECONTACT_SECONDS)


def opportunity_due(owner, now):
    local = datetime.fromtimestamp(now, BEIJING)
    day = local.date().isoformat()
    minute = int.from_bytes(hashlib.sha256((owner + ":" + day).encode()).digest()[:4], "big") % (14 * 60)
    current = local.hour * 60 + local.minute
    return 9 * 60 + minute <= current < 9 * 60 + minute + 1


def state_after_send(state, now):
    return {**state, "unanswered": state["unanswered"] + 1, "last_sent_at": now,
            "version": state["version"] + 1}


def state_after_user_message(state):
    return {**state, "unanswered": 0, "last_sent_at": None, "version": state["version"] + 1}


# Scheduled greetings: (start minute of Beijing day, window length in minutes).
# The night window crosses midnight; it belongs to the Beijing day it starts on.
GREETING_WINDOWS = {"morning": (9 * 60, 180), "night": (23 * 60, 120)}
GREETING_QUIET_SECONDS = 2 * 3600


def greeting_window(owner, scenario, day):
    """Return (trigger, end) timestamps for one owner's greeting on a Beijing day."""
    start_minute, length = GREETING_WINDOWS[scenario]
    start = datetime.combine(day, datetime.min.time(), BEIJING) + timedelta(minutes=start_minute)
    offset = int.from_bytes(hashlib.sha256(f"{owner}:{day.isoformat()}:greeting:{scenario}".encode()).digest()[:4], "big") % length
    return (start + timedelta(minutes=offset)).timestamp(), (start + timedelta(minutes=length)).timestamp()


def greetings_due(owner, now):
    """(scenario, day_iso) pairs whose random trigger has passed but whose window is still open."""
    today = datetime.fromtimestamp(now, BEIJING).date()
    due = []
    for day in (today - timedelta(days=1), today):
        for scenario in GREETING_WINDOWS:
            trigger, end = greeting_window(owner, scenario, day)
            if trigger <= now < end:
                due.append((scenario, day.isoformat()))
    return due
