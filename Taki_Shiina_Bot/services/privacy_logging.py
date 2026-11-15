"""Handler-level logging boundary which never formats application payloads."""
from __future__ import annotations

import logging

from services.input_budget import RECENT_EXCHANGE_TURNS
import re
import sqlite3

CHECKER_FAULTS = frozenset(('invalid_json', 'invalid_verdict', 'missing_violations', 'invalid_memory_ids', 'claim_not_in_reply', 'claim_without_source', 'memory_without_claim'))

REJECT_REASONS = frozenset(('evidence', 'subject', 'negation', 'time', 'relationship', 'major_events', 'style', 'narration',
                            'backend_stage', 'delay_excuse', 'semantic_check', 'missed_answer', 'unsupported_state'))
EXTRACTION_REASONS = frozenset(("input_budget", "output_budget", "call_budget", "timeout", "invalid_json",
                                "invalid_fields", "candidate_identity", "evidence_span", "relation_coverage",
                                "time_relation", "commit_conflict", "storage_unavailable", "permission_denied",
                                "provider_unavailable", "model_budget"))

_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,79}\Z")


def _token(value, fallback: str) -> str:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else fallback


def sqlite_error_code(error):
    while error.__cause__ is not None:
        error = error.__cause__
    code = getattr(error, "sqlite_errorname", "unknown")
    return code if isinstance(code, str) and code.startswith("SQLITE_") and isinstance(getattr(sqlite3, code, None), int) else "unknown"


class _SanitisedLogRecord(logging.LogRecord):
    __slots__ = ("_privacy_exception_type", "_privacy_details")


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

    def __init__(self, *, allowed_events=()):
        super().__init__()
        self.allowed_events = frozenset(_token(event, "application") for event in allowed_events)

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        category = _token(record.name, "application")
        requested = getattr(record, "privacy_event", None)
        event = requested if isinstance(requested, str) and requested in self.allowed_events else category
        exception_type = "none"
        details = ""
        if isinstance(record, _SanitisedLogRecord):
            exception_type = record._privacy_exception_type
            details = record._privacy_details
        elif isinstance(record.exc_info, tuple) and record.exc_info and isinstance(record.exc_info[0], type):
            exception_type = _token(record.exc_info[0].__name__, "Exception")
            code = sqlite_error_code(record.exc_info[1]) if isinstance(record.exc_info[1], BaseException) else "unknown"
            details = f" sqlite={code}" if code != "unknown" else ""
        elif isinstance(record.args, tuple):
            exceptions = [arg for arg in record.args if isinstance(arg, BaseException)]
            if exceptions:
                exception_type = _token(type(exceptions[0]).__name__, "Exception")
                code = sqlite_error_code(exceptions[0])
                details = f" sqlite={code}" if code != "unknown" else ""
        elif isinstance(record.msg, BaseException):
            exception_type = _token(type(record.msg).__name__, "Exception")

        if category == "services.durable_worker" and record.msg == "worker_failure phase=%s exception=%s sqlite=%s kind=%s job=%s attempt=%s" and isinstance(record.args, tuple) and len(record.args) == 6:
            phase, name, code, kind, job, attempt = record.args
            phase = phase if isinstance(phase, str) and phase in {"claim", "unregistered kind", "renewal", "handler", "finish"} else "unknown"
            name = _token(name, "Exception")
            code = code if isinstance(code, str) and code.startswith("SQLITE_") and isinstance(getattr(sqlite3, code, None), int) else "unknown"
            kind = kind if isinstance(kind, str) and kind in {"chat", "extract", "deliver", "daily", "proactive", "interaction_reconcile"} else "unknown"
            job = job if isinstance(job, str) and re.fullmatch(r"[0-9a-f]{32}", job) else "unknown"
            attempt = attempt if type(attempt) is int and 0 <= attempt <= 10 else 0
            exception_type = name
            details = f" phase={phase.replace(' ', '_')} sqlite={code} kind={kind} job={job} attempt={attempt}"
        elif category == "services.chat_runtime" and record.msg == "extract_fault stage=%s reason=%s count=%s ms=%s" and isinstance(record.args, tuple) and len(record.args) == 4:
            stage, reason, count, elapsed = record.args
            stage = stage if type(stage) is str and stage in {"source", "permission", "candidates", "model", "commit"} else "unknown"
            reason = reason if type(reason) is str and reason in EXTRACTION_REASONS else "unknown"
            count, elapsed = (value if type(value) is int and 0 <= value <= 10_000_000 else "unknown" for value in (count, elapsed))
            details = f" extract_fault stage={stage} reason={reason} count={count} ms={elapsed}"
        elif category == "services.reply_check" and record.msg == "checker_fault reason=%s retry=%s" and isinstance(record.args, tuple) and len(record.args) == 2:
            reason, retry = record.args
            reason = reason if type(reason) is str and reason in CHECKER_FAULTS else "unknown"
            details = f" checker_fault reason={reason} retry={int(retry is True)}"
        elif category == "services.reply_check" and record.msg == "reply_rejected violations=%s rewrite=%s" and isinstance(record.args, tuple) and len(record.args) == 2:
            names, rewrite = record.args
            names = ",".join(name if name in REJECT_REASONS else "unknown" for name in names.split(",")[:13]) if type(names) is str and names else "none"
            details = f" reply_rejected violations={names} rewrite={int(rewrite is True)}"
        elif category == "services.reliable_chat_store" and record.msg == "recent_exchanges count=%s reason=%s" and isinstance(record.args, tuple) and len(record.args) == 2:
            count, reason = record.args
            count = count if type(count) is int and 0 <= count <= RECENT_EXCHANGE_TURNS else "unknown"
            reason = reason if type(reason) is str and reason in {"ok", "none", "superseded", "revoked", "expired", "context_budget", "epoch_changed", "memory_invalid", "source_missing"} else "unknown"
            details = f" recent_exchanges count={count} reason={reason}"
        elif category == "services.reliable_chat_store" and record.msg == "history_operation_invalid reason=missing_required_field" and not record.args:
            details = " history_operation_invalid reason=missing_required_field"
        elif category == "services.public_policy" and record.msg == "model_usage task=%s model=%s prompt=%s completion=%s cache_hit=%s job=%s attempt=%s" and isinstance(record.args, tuple) and len(record.args) == 7:
            task, model, prompt, completion, cache_hit, job, attempt = record.args
            task = task if isinstance(task, str) and task in {"chat", "chat_rewrite", "reply_check", "fact_extraction", "memory_relation_scan", "memory_adjudication", "daily_candidate", "daily_check", "proactive_chat", "proactive_check"} else "unknown"
            model = model if isinstance(model, str) and model in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro", "deepseek-chat", "deepseek-reasoner"} else "unknown"
            prompt, completion, cache_hit = (value if type(value) is int and 0 <= value <= 1000000000 else "unknown" for value in (prompt, completion, cache_hit))
            job = job if isinstance(job, str) and re.fullmatch(r"[0-9a-f]{32}", job) else "unknown"
            attempt = attempt if type(attempt) is int and 0 <= attempt <= 10 else 0
            details = f" task={task} model={model} prompt={prompt} completion={completion} cache_hit={cache_hit} job={job} attempt={attempt}"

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


def protect_log_handler(handler: logging.Handler, *, allowed_events=()) -> logging.Handler:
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


def install_privacy_logging(*, allowed_events=()) -> int:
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

        def privacy_record_factory(*args, **kwargs):
            return boundary.filter(previous_factory(*args, **kwargs))

        privacy_record_factory._privacy_boundary_factory = True
        logging.setLogRecordFactory(privacy_record_factory)
    return len(handlers)
