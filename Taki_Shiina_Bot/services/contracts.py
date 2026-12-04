"""Stage A shared identities. Adapters supply authenticated owner, never the model."""
from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
import sqlite3
from typing import Any, Protocol
from uuid import uuid4


def new_id() -> str:
    return uuid4().hex


class Domain(StrEnum):
    USER_FACT = "user_fact"
    CHARACTER_DAILY = "character_daily"
    OFFICIAL_LORE = "official_lore"
    SOURCE_MESSAGE = "source_message"
    EVIDENCE = "evidence"
    DERIVED = "derived"
    JOB = "job"
    EVENT = "event"
    DELIVERY = "delivery"


@dataclass(frozen=True)
class ChatCommand:
    owner: str
    request_id: str
    client_message_id: str
    device_id: str
    text: str
    context_revision: int = 0
    channel: str = "http"
    intent: str = "chat"
    metadata: dict | None = None

    def __post_init__(self):
        if not all(isinstance(v, str) and v.strip() for v in (self.owner, self.request_id, self.client_message_id, self.device_id, self.text)):
            raise ValueError("chat identity and text are required")
        if any(len(v) > 200 for v in (self.owner, self.request_id, self.client_message_id, self.device_id)):
            raise ValueError("chat identity is too long")
        if self.intent not in ("chat", "interaction") or (self.metadata is not None and not isinstance(self.metadata, dict)):
            raise ValueError("unsupported chat intent or metadata")
        if self.metadata is not None and "images" in self.metadata:
            images = self.metadata["images"]
            if not isinstance(images, list):
                raise ValueError("images must be a list")
            for image in images:
                if not isinstance(image, dict) or set(image) != {"mimeType", "dataBase64", "sha256"}:
                    raise ValueError("invalid image source")
                mime, encoded, digest = image["mimeType"], image["dataBase64"], image["sha256"]
                if not isinstance(mime, str) or not mime.startswith("image/") or not isinstance(encoded, str) or not isinstance(digest, str):
                    raise ValueError("invalid image source")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise ValueError("invalid image source") from exc
                if not raw or base64.b64encode(raw).decode("ascii") != encoded or hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("invalid image source")


@dataclass(frozen=True)
class LogicalTurn:
    source_message_ids: tuple[str, ...]
    created_at: float
    deadline: float
    turn_id: str = field(default_factory=new_id)
    generation: int = 1
    status: str = "pending"


@dataclass(frozen=True)
class FactRef:
    fact_id: str
    revision: int


@dataclass(frozen=True)
class GenerationContext:
    turn_id: str
    generation: int
    source_message_ids: tuple[str, ...]
    eligibility: tuple[FactRef, ...]
    prompt_version: str
    deadline: float


class ChatStoreFacade(Protocol):
    """Leaf protocol breaking static AST import cycles between ReliableChatStore and collaborators."""

    cipher: Any
    clock: Callable[[], float]
    require_checks: bool
    _extracting_turn_id: str | None
    _daily: Any
    _proactive: Any
    _context: Any
    _lifecycle: Any

    def _transaction(self, *, write: bool = True) -> AbstractContextManager[sqlite3.Connection]: ...
    def _require_ready(self, conn: sqlite3.Connection) -> None: ...
    def _meta(self, conn: sqlite3.Connection) -> dict[str, Any]: ...
    def _set_meta(self, conn: sqlite3.Connection, value: dict[str, Any]) -> None: ...
    def _enqueue(self, conn: sqlite3.Connection, owner: str, kind: str, identity: str, payload: dict[str, Any]) -> str: ...
    def enqueue(self, owner: str, kind: str, identity: str, payload: dict[str, Any], *, delay: float = 0) -> str: ...
    def _lease(self, conn: sqlite3.Connection, job: dict[str, Any]) -> sqlite3.Row: ...
    def _turn(self, conn: sqlite3.Connection, turn_id: str) -> tuple[sqlite3.Row, dict[str, Any]]: ...
    def _save_turn(self, conn: sqlite3.Connection, row: sqlite3.Row, value: dict[str, Any], *, status: str | None = None, generation: int | None = None) -> None: ...
    def _change(self, conn: sqlite3.Connection, owner: str, entity_id: str, revision: int, action: str, targets: tuple[str, ...]) -> str: ...
    def _fact(self, conn: sqlite3.Connection, owner: str, fact_id: str) -> tuple[sqlite3.Row, dict[str, Any]]: ...
    def _write_fact(self, conn: sqlite3.Connection, owner: str, fact_id: str, domain: Domain, revision: int, data: dict[str, Any], *, identity_checked: bool = False, bypass_daily_guard: bool = False) -> None: ...
    def _model_eligible(self, conn: sqlite3.Connection, owner: str, row: sqlite3.Row, data: dict[str, Any]) -> bool: ...
    def _eligible(self, conn: sqlite3.Connection, owner: str, dependencies: Iterable[dict[str, Any]]) -> bool: ...
    def _lore_head(self, conn: sqlite3.Connection, owner: str) -> str | None: ...
    def _validate_memories(self, conn: sqlite3.Connection, owner: str, refs: Iterable[dict[str, Any]], *, strict_revision: bool = True) -> None: ...
    def _commit_memory_usage(self, conn: sqlite3.Connection, owner: str, turn_id: str, refs: list[dict[str, Any]]) -> None: ...
    def _extraction_revision_head(self, conn: sqlite3.Connection, owner: str) -> int: ...
    def _apply_evidence(self, conn: sqlite3.Connection, owner: str, source_id: str, turn_id: str, text: str, item: Any, permission_state: dict[str, Any]) -> str | None: ...
    def _check_reply_delivery(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any]) -> None: ...
    def _require_complete_check(self, result: dict[str, Any]) -> None: ...
    def _revoke_reply(self, conn: sqlite3.Connection, row: sqlite3.Row, body: dict[str, Any], reason: str) -> None: ...
    def _move_interaction_jobs(self, conn: sqlite3.Connection, owner_key: str, source_id: str, turn_id: str) -> None: ...
    def _confirm_payment(self, conn: sqlite3.Connection, source: sqlite3.Row, row: sqlite3.Row, body: dict[str, Any]) -> None: ...
    def assert_snapshot(self, snapshot: dict[str, Any]) -> None: ...
    def select_memories(self, owner: str, query: str, **kwargs: Any) -> list[dict[str, Any]]: ...
    def fact_page(self, owner: str, *, cursor: int = 0, since: int = 0, limit: int = 200) -> dict[str, Any]: ...
