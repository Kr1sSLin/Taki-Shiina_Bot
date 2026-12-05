"""Handler-level logging boundary which never formats application payloads."""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
import logging
import re
import sqlite3
from typing import Any

from services.chat.input_budget import RECENT_EXCHANGE_TURNS

CHECKER_FAULTS = frozenset(('invalid_json', 'invalid_verdict', 'missing_violations', 'invalid_memory_ids', 'claim_not_in_reply', 'claim_without_source', 'memory_without_claim'))

REJECT_REASONS = frozenset(('evidence', 'subject', 'negation', 'time', 'relationship', 'major_events', 'style', 'narration',
                            'backend_stage', 'delay_excuse', 'semantic_check', 'missed_answer', 'unsupported_state'))
EXTRACTION_REASONS = frozenset(("input_budget", "output_budget", "call_budget", "timeout", "invalid_json",
                                "invalid_fields", "candidate_identity", "evidence_span", "relation_coverage",
                                "time_relation", "commit_conflict", "storage_unavailable", "permission_denied",
                                "provider_unavailable", "model_budget"))

_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,79}\Z")
_JOB_HEX_RE = re.compile(r"[0-9a-f]{32}")
_WORKER_PHASES = frozenset(("claim", "unregistered kind", "renewal", "handler", "finish"))
_WORKER_KINDS = frozenset(("chat", "extract", "deliver", "daily", "proactive", "interaction_reconcile"))
_EXTRACT_STAGES = frozenset(("source", "permission", "candidates", "model", "commit"))
_RECENT_EXCHANGE_REASONS = frozenset((
    "ok", "none", "superseded", "revoked", "expired", "context_budget", "epoch_changed", "memory_invalid", "source_missing",
))
_MODEL_USAGE_TASKS = frozenset((
    "chat", "chat_rewrite", "reply_check", "fact_extraction", "memory_relation_scan",
    "memory_adjudication", "daily_candidate", "daily_check", "proactive_chat", "proactive_check",
))
_MODEL_USAGE_MODELS = frozenset((
    "deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner",
))


def _token(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else fallback


def _sanitize_sqlite_code(code: Any) -> str:
    if isinstance(code, str) and code.startswith("SQLITE_") and isinstance(getattr(sqlite3, code, None), int):
        return code
    return "unknown"


def _sanitize_log_value(
    val: Any,
    *,
    allowed: Collection[str] | None = None,
    int_max: int | None = None,
    pattern: re.Pattern[str] | None = None,
    fallback: Any = "unknown",
    strict_str: bool = False,
) -> Any:
    if int_max is not None:
        return val if type(val) is int and 0 <= val <= int_max else fallback
    is_str = type(val) is str if strict_str else isinstance(val, str)
    if not is_str:
        return fallback
    if allowed is not None:
        return val if val in allowed else fallback
    if pattern is not None:
        return val if pattern.fullmatch(val) else fallback
    return val if _TOKEN.fullmatch(val) else fallback


def sqlite_error_code(error: BaseException) -> str:
    while error.__cause__ is not None:
        error = error.__cause__
    return _sanitize_sqlite_code(getattr(error, "sqlite_errorname", "unknown"))


class _SanitisedLogRecord(logging.LogRecord):
    __slots__ = ("_privacy_exception_type", "_privacy_details")


def _extract_exception_info(record: logging.LogRecord) -> tuple[str, str]:
    if isinstance(record, _SanitisedLogRecord):
        return record._privacy_exception_type, record._privacy_details
    if isinstance(record.exc_info, tuple) and record.exc_info and isinstance(record.exc_info[0], type):
        exception_type = _token(record.exc_info[0].__name__, "Exception")
        code = sqlite_error_code(record.exc_info[1]) if isinstance(record.exc_info[1], BaseException) else "unknown"
        return exception_type, f" sqlite={code}" if code != "unknown" else ""
    if isinstance(record.args, tuple):
        exceptions = [arg for arg in record.args if isinstance(arg, BaseException)]
        if not exceptions:
            return "none", ""
        exception_type = _token(type(exceptions[0]).__name__, "Exception")
        code = sqlite_error_code(exceptions[0])
        return exception_type, f" sqlite={code}" if code != "unknown" else ""
    if isinstance(record.msg, BaseException):
        return _token(type(record.msg).__name__, "Exception"), ""
    return "none", ""


def _format_worker_failure(args: Any, exception_type: str, details: str) -> tuple[str, str]:
    if not isinstance(args, tuple) or len(args) != 6:
        return exception_type, details
    phase, name, code, kind, job, attempt = args
    phase = _sanitize_log_value(phase, allowed=_WORKER_PHASES)
    name = _token(name, "Exception")
    code = _sanitize_sqlite_code(code)
    kind = _sanitize_log_value(kind, allowed=_WORKER_KINDS)
    job = _sanitize_log_value(job, pattern=_JOB_HEX_RE)
    attempt = _sanitize_log_value(attempt, int_max=10, fallback=0)
    return name, f" phase={phase.replace(' ', '_')} sqlite={code} kind={kind} job={job} attempt={attempt}"


def _format_extract_fault(args: Any, exception_type: str, details: str) -> tuple[str, str]:
    if not isinstance(args, tuple) or len(args) != 4:
        return exception_type, details
    stage, reason, count, elapsed = args
    stage = _sanitize_log_value(stage, allowed=_EXTRACT_STAGES, strict_str=True)
    reason = _sanitize_log_value(reason, allowed=EXTRACTION_REASONS, strict_str=True)
    count = _sanitize_log_value(count, int_max=10_000_000)
    elapsed = _sanitize_log_value(elapsed, int_max=10_000_000)
    return exception_type, f" extract_fault stage={stage} reason={reason} count={count} ms={elapsed}"


def _format_checker_fault(args: Any, exception_type: str, details: str) -> tuple[str, str]:
    if not isinstance(args, tuple) or len(args) != 2:
        return exception_type, details
    reason, retry = args
    reason = _sanitize_log_value(reason, allowed=CHECKER_FAULTS, strict_str=True)
    return exception_type, f" checker_fault reason={reason} retry={int(retry is True)}"


def _format_reply_rejected(args: Any, exception_type: str, details: str) -> tuple[str, str]:
    if not isinstance(args, tuple) or len(args) != 2:
        return exception_type, details
    names, rewrite = args
    sanitized = (
        ",".join(name if name in REJECT_REASONS else "unknown" for name in names.split(",")[:13])
        if type(names) is str and names
        else "none"
    )
    return exception_type, f" reply_rejected violations={sanitized} rewrite={int(rewrite is True)}"


def _format_recent_exchanges(args: Any, exception_type: str, details: str) -> tuple[str, str]:
    if not isinstance(args, tuple) or len(args) != 2:
        return exception_type, details
    count, reason = args
    count = _sanitize_log_value(count, int_max=RECENT_EXCHANGE_TURNS)
    reason = _sanitize_log_value(reason, allowed=_RECENT_EXCHANGE_REASONS, strict_str=True)
    return exception_type, f" recent_exchanges count={count} reason={reason}"


def _format_history_operation_invalid(args: Any, exception_type: str, details: str) -> tuple[str, str]:
    if args:
        return exception_type, details
    return exception_type, " history_operation_invalid reason=missing_required_field"


def _format_model_usage(args: Any, exception_type: str, details: str) -> tuple[str, str]:
    if not isinstance(args, tuple) or len(args) != 7:
        return exception_type, details
    task, model, prompt, completion, cache_hit, job, attempt = args
    task = _sanitize_log_value(task, allowed=_MODEL_USAGE_TASKS)
    model = _sanitize_log_value(model, allowed=_MODEL_USAGE_MODELS)
    prompt = _sanitize_log_value(prompt, int_max=1_000_000_000)
    completion = _sanitize_log_value(completion, int_max=1_000_000_000)
    cache_hit = _sanitize_log_value(cache_hit, int_max=1_000_000_000)
    job = _sanitize_log_value(job, pattern=_JOB_HEX_RE)
    attempt = _sanitize_log_value(attempt, int_max=10, fallback=0)
    return exception_type, f" task={task} model={model} prompt={prompt} completion={completion} cache_hit={cache_hit} job={job} attempt={attempt}"


_StructuredFormatter = Callable[[Any, str, str], tuple[str, str]]
_STRUCTURED_LOG_FORMATTERS: dict[tuple[str, str], _StructuredFormatter] = {
    ("services.durable_worker", "worker_failure phase=%s exception=%s sqlite=%s kind=%s job=%s attempt=%s"): _format_worker_failure,
    ("services.chat_runtime", "extract_fault stage=%s reason=%s count=%s ms=%s"): _format_extract_fault,
    ("services.reply_check", "checker_fault reason=%s retry=%s"): _format_checker_fault,
    ("services.reply_check", "reply_rejected violations=%s rewrite=%s"): _format_reply_rejected,
    ("services.reliable_chat_store", "recent_exchanges count=%s reason=%s"): _format_recent_exchanges,
    ("services.reliable_chat_store", "history_operation_invalid reason=missing_required_field"): _format_history_operation_invalid,
    ("services.public_policy", "model_usage task=%s model=%s prompt=%s completion=%s cache_hit=%s job=%s attempt=%s"): _format_model_usage,
}


class PrivacyLogFilter(logging.Filter):
    """Keep event category, severity, timing and exception class only.

    Attach to every output handler, including handlers owned by third-party
    libraries. Application messages, interpolation arguments, exception text,
    traceback/stack data and arbitrary extra fields are never formatted. An
    explicit ``privacy_event`` is accepted only from the constructor's static
    allowlist; otherwise the logger's category is used. No model call is made.
    Uses replacement records supported by the locked Python 3.14 environment
    (Python 3.12+), so multiple handlers retain the same exception class.
    """

    def __init__(self, *, allowed_events: Iterable[str] = ()) -> None:
        super().__init__()
        self.allowed_events = frozenset(_token(event, "application") for event in allowed_events)

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        category = _token(record.name, "application")
        requested = getattr(record, "privacy_event", None)
        event = requested if isinstance(requested, str) and requested in self.allowed_events else category
        exception_type, details = _extract_exception_info(record)
        formatter = _STRUCTURED_LOG_FORMATTERS.get((category, record.msg)) if isinstance(record.msg, str) else None
        if formatter is not None:
            exception_type, details = formatter(record.args, exception_type, details)

        safe = _SanitisedLogRecord(
            name=category, level=record.levelno, pathname="", lineno=record.lineno,
            msg=f"event={event} exception={exception_type}{details}", args=(), exc_info=None,
            func=_token(record.funcName, "unknown"), sinfo=None,
        )
        safe._privacy_exception_type = exception_type
        safe._privacy_details = details
        for field in ("created", "msecs", "relativeCreated"):
            value = getattr(record, field, None)
            if isinstance(value, (int, float)):
                setattr(safe, field, value)
        for field in ("threadName", "processName", "taskName"):
            if hasattr(safe, field):
                setattr(safe, field, _token(getattr(safe, field), "worker"))
        return safe


def protect_log_handler(handler: logging.Handler, *, allowed_events: Iterable[str] = ()) -> logging.Handler:
    """Idempotently attach the privacy boundary to an existing output handler."""
    formatter = handler.formatter
    if formatter is not None and any(
        base.__module__ == "uvicorn.logging" and base.__name__ == "AccessFormatter"
        for base in type(formatter).__mro__
    ):
        # Uvicorn's access formatter unpacks five original HTTP arguments.
        # Those arguments contain the URI and cannot cross this boundary.
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    if not any(isinstance(item, PrivacyLogFilter) for item in handler.filters):
        handler.addFilter(PrivacyLogFilter(allowed_events=allowed_events))
    return handler


def install_privacy_logging(*, allowed_events: Iterable[str] = ()) -> int:
    """Protect every currently registered root or third-party output handler.

    A safe record factory also prevents standard message/exception fields from
    leaking through handlers added later. Custom structured handlers still need
    protect_log_handler: logging adds arbitrary ``extra`` fields after invoking
    a record factory. Call again after adding any such output handlers.
    Filtering the root logger alone would not protect propagated records.
    """
    loggers = [logging.getLogger()]
    loggers.extend(item for item in list(logging.Logger.manager.loggerDict.values()) if isinstance(item, logging.Logger))
    handlers = {handler for logger in loggers for handler in logger.handlers}
    for handler in handlers:
        protect_log_handler(handler, allowed_events=allowed_events)
    previous_factory = logging.getLogRecordFactory()
    if not getattr(previous_factory, "_privacy_boundary_factory", False):
        boundary = PrivacyLogFilter()

        def privacy_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            return boundary.filter(previous_factory(*args, **kwargs))

        privacy_record_factory._privacy_boundary_factory = True
        logging.setLogRecordFactory(privacy_record_factory)
    return len(handlers)
