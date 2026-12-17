"""Text generation outside SQL; endpoint framing stays in protocol adapters."""

from __future__ import annotations

import asyncio
import base64
import binascii
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable, Literal, Sequence

from core.app_constants import EMOTIONAL_TRIGGERS
from services.application_service import ChatApplicationService
from services.chat_store.async_storage import gamification_call, retry_store_call, store_call
from services.contracts import Domain
from services.persona.daily_policy import time_context
from services.persona.mood_undercurrent import (
    ConfirmedGift,
    append_mood_if_within_budget,
    build_mood_block,
    evaluate_gift_resonance,
    evaluate_mood,
    format_gift_echoes,
    has_completed_daily_today,
    mood_enabled,
    parse_confirmed_gifts,
    resolve_turn_moment,
    select_recent_gift_echoes,
    should_inject_mood,
)
from services.chat.input_budget import (
    ModelBudgetExceeded, RECENT_EXCHANGE_TURNS, VISION_OUTPUT_BYTES,
    json_bytes, recent_exchanges_allowance, validate_output,
)
from services.memory.memory_extraction import (
    ADJUDICATION_RULES, ExtractionFault, ExtractionRepair, RELATION_RULES,
    adjudicated_facts, bind_extractions, candidate_pages, relative_day_windows,
    scan_matches, validate_extracted_facts,
)
from services.memory.memory_policy import timestamp
from services.security.owner_fence import start_guarded_call
from services.security.privacy import scrub_locations
from services.chat.prompts import chat_generation_prompts as _prompts
from services.chat.prompts.chat_generation_prompts import STATIC_CHAT_GUIDE
from services.chat.public_policy import PUBLIC_POLICY_VERSION, checked_completion, public_messages
from services.chat.reply_check import (
    GROUNDING_REJECTIONS, RECALL_GENERATION_RULE, SUMMARY_GENERATION_RULE,
    CheckerFault, ReplyChecker, ReplyRejected, is_fact_summary, llm_reply_check_enabled,
    recall_allowance, recent_recall, stated_current_and_plan_answer, stated_historical_answer,
    stated_location_acknowledgement, stated_plan_answer, stated_speech_correction, stated_summary_answer,
)
from services.chat.vision_limits import MAX_INLINE_IMAGE_BYTES, VisionTimeout, VisionUnavailable
from core.text_utils import inject_emojis, normalize_bubbles, sanitize_taki_reply, strip_polluted_tail

_ALLOWED_VIOLATION_KEYS: tuple[str, ...] = (
    "evidence", "subject", "negation", "time", "relationship",
    "major_events", "style", "narration", "backend_stage", "delay_excuse", "semantic_check",
)
_InvokeFn = Callable[[Callable[[], Awaitable[Any]]], Awaitable[Any]]


def _compact_candidates(candidates: Sequence[Any]) -> list[Any]:
    compact: list[Any] = []
    for item in candidates:
        if not isinstance(item, dict):
            compact.append(item)
            continue
        entry: dict[str, Any] = {"fact_id": item["fact_id"]}
        for key in ("text", "temporal_type"):
            if key in item:
                entry[key] = item[key]
        if item.get("truth_status") == "disputed":
            entry["truth_status"] = "disputed"
        validity = item.get("temporal_validity")
        if isinstance(validity, dict):
            clean_val = {k: v for k, v in validity.items() if v not in (None, "", "unknown")}
            if clean_val:
                entry["temporal_validity"] = clean_val
        compact.append(entry)
    return compact


def _format_memories_for_prompt(context: dict[str, Any]) -> str:
    lines: list[str] = []
    for ref in context.get("formal_memories", ()):
        note = ""
        if ref.get("recall_mode") == "historical" and ref.get("stated_at"):
            stated = datetime.fromtimestamp(timestamp(ref["stated_at"]), timezone(timedelta(hours=8)))
            note = _prompts.HISTORICAL_MEMORY_NOTE_TEMPLATE.format(month=stated.month, day=stated.day)
        elif str(ref.get("source", "")).startswith("legacy/unverified/"):
            note = _prompts.LEGACY_UNVERIFIED_MEMORY_NOTE
        lines.append(f"- [用户记忆] {ref['text']}{note}")
    for ref in context.get("character_daily", ()):
        ev = ref.get("event") or {}
        state = ref.get("event_state") or ev.get("status", "")
        c_date = ev.get("character_date", "")
        meta = "，".join(part for part in (f"状态：{state}" if state else "", f"东京日期：{c_date}" if c_date else "") if part)
        lines.append(f"- [立希日常] {ref['text']}" + (f"（{meta}）" if meta else ""))
    for ref in context.get("official_lore", ()):
        lines.append(f"- [官方剧情] {ref['text']}")
    return (_prompts.RETRIEVED_MEMORIES_HEADER + "\n".join(lines)) if lines else ""


def _max_rewrites() -> int:
    """同一次生成内允许的重写次数。默认轻量模式下最多对本地硬规则违规重写 1 次。"""
    try:
        value = int(os.getenv("TURN_MAX_REWRITES", "1"))
    except (TypeError, ValueError):
        value = 1
    try:
        budget = int(os.getenv("TURN_DRAFT_BUDGET", "5"))
    except (TypeError, ValueError):
        budget = 5
    cap = 7 if llm_reply_check_enabled() else 1
    return min(max(value, 0), max(budget - 1, 0), cap)


def _chat_temperature(env_name: str = "CHAT_TEMPERATURE", default: float = 1.05) -> float:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(0.0, min(2.0, value))


def _decode_image_bytes(image: Any, allowed: set[str], max_bytes: int) -> tuple[str, bytes]:
    if not isinstance(image, dict) or image.get("mimeType") not in allowed:
        raise ValueError("unsupported image type")
    data = image.get("dataBase64")
    if not isinstance(data, str) or len(data) > ((max_bytes + 2) // 3) * 4 + 4:
        raise ValueError("invalid image data")
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("invalid image data") from None
    if not raw or len(raw) > max_bytes or base64.b64encode(raw).decode("ascii") != data:
        raise ValueError("invalid image data")
    return image["mimeType"], raw


def _parse_json_response(response: Any) -> Any:
    try:
        raw = (response.choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        return json.loads(raw)
    except (IndexError, AttributeError, ValueError, TypeError) as error:
        raise ExtractionFault("invalid_json") from error


@dataclass
class _TurnContext:
    owner: str
    service: Any
    use_llm_checker: bool
    system: str
    static_system: str
    dynamic_env: str
    history: list[dict[str, Any]]
    tails: list[str]
    is_http: bool
    raw_user_text: str
    text: str
    memories: list[dict[str, Any]]
    char_time: dict[str, Any]
    context: dict[str, Any]
    recent_users: list[dict[str, Any]]
    turn_clock_ts: float = 0.0
    images: list[dict[str, Any]] = field(default_factory=list)
    clean_image_desc: str = ""
    plain_question: bool = False
    interactions: list[dict[str, Any]] = field(default_factory=list)
    emotional: str = ""


@dataclass
class _AssembledPrompt:
    messages: list[dict[str, Any]]
    input_allowance: int
    fact_summary: bool


class _SnapshotGuard:
    def __init__(self, snapshot: dict[str, Any], store: Any) -> None:
        self.snapshot, self.store, self.owner = snapshot, store, snapshot["owner"]

    def retry_budget(self) -> float:
        return self.snapshot["deadline"] - self.store.clock() if "deadline" in self.snapshot else 5

    async def storage(self, function: Callable[..., Any], *args: Any) -> Any:
        return await retry_store_call(function, *args, retry_seconds=self.retry_budget())

    async def __call__(self) -> None:
        await store_call(self.store.assert_snapshot, self.snapshot)

    async def invoke(self, factory: Callable[[], Awaitable[Any]]) -> Any:
        return await start_guarded_call(self.store, self.owner, self, factory, retry_seconds=self.retry_budget())


class TurnContextBuilder:
    def __init__(self, generator: TextGenerator) -> None:
        self._generator = generator

    async def build(self, snapshot: dict[str, Any], guard: _SnapshotGuard) -> _TurnContext:
        owner = snapshot["owner"]
        service = ChatApplicationService(
            self._generator.state, self._generator.history_store,
            self._generator.prompt_service, self._generator.weather_service,
        )
        use_llm_checker = llm_reply_check_enabled()
        if not use_llm_checker and hasattr(service, "cached_system_parts"):
            static_system, dynamic_env = await service.cached_system_parts(owner, allow_private_context=False)
            system = static_system
        else:
            _, system = await service.system_context(owner, allow_private_context=False)
            static_system, dynamic_env = system, ""
        # 任意历史没有事实级权限来源；仅允许仓库校验过的有界近期对话进入模型。
        history: list[dict[str, Any]] = []
        is_http = snapshot["sources"][-1].get("channel", "http") == "http"
        history, tails = service.history_context(history, limit=20 if is_http else 10, after_separator=not is_http)
        raw_user_text = scrub_locations("\n".join(source["text"] for source in snapshot["sources"]))
        memories = await guard.storage(guard.store.prepare_memories, snapshot, raw_user_text)
        clock_ts = guard.store.clock()
        char_time = {
            **time_context(clock_ts),
            "user_local": datetime.fromtimestamp(clock_ts, timezone(timedelta(hours=8))).isoformat(),
        }
        context = self._build_context_dict(snapshot, memories, char_time)
        recent_users = [source for exchange in context.get("recent_exchanges", []) for source in exchange["user"]]
        # No unmapped historical prose or summaries can bypass fact eligibility.
        return _TurnContext(
            owner=owner, service=service, use_llm_checker=use_llm_checker,
            system=system, static_system=static_system, dynamic_env=dynamic_env,
            history=history, tails=tails, is_http=is_http,
            raw_user_text=raw_user_text, text=raw_user_text,
            memories=memories, char_time=char_time, context=context, recent_users=recent_users,
            turn_clock_ts=clock_ts,
        )

    @staticmethod
    def _build_context_dict(snapshot: dict[str, Any], memories: list[dict[str, Any]], char_time: dict[str, Any]) -> dict[str, Any]:
        recent_block = (
            {"recent_exchanges": [{k: v for k, v in ex.items() if k != "turn_id"} for ex in snapshot["recent_exchanges"]]}
            if snapshot.get("recent_exchanges") else {}
        )
        return {
            "public_policy_version": PUBLIC_POLICY_VERSION, **recent_block, "allowed_history": [],
            "formal_memories": [ref for ref in memories if ref["domain"] == Domain.USER_FACT],
            "official_lore": [ref for ref in memories if ref["domain"] == Domain.OFFICIAL_LORE],
            "character_daily": [ref for ref in memories if ref["domain"] == Domain.CHARACTER_DAILY],
            "character_time": char_time,
            "current_input": [
                {"source_id": "source:" + s["client_message_id"], "text": s["text"],
                 "received_at": s.get("received_at"), "origin": "authenticated_user"}
                for s in snapshot["sources"]
            ],
        }

    @staticmethod
    def populate_signals(turn: _TurnContext, snapshot: dict[str, Any]) -> None:
        turn.plain_question = len(turn.context["current_input"]) == 1 and snapshot["sources"][0].get("intent") == "chat" and not turn.images
        if turn.plain_question and turn.use_llm_checker:
            recall = recent_recall(turn.context["current_input"][0]["text"], turn.recent_users)
            if recall:
                turn.context["recent_recall"] = recall
        turn.interactions = [source for source in snapshot["sources"] if source.get("intent") == "interaction"]
        if turn.interactions:
            turn.context["interaction_events"] = [
                {"source_id": "source:" + s["client_message_id"], "item": (s.get("metadata") or {}).get("item", {}), "kind": "virtual_gift"}
                for s in turn.interactions
            ]
        turn.emotional = next((instruction for keyword, instruction in EMOTIONAL_TRIGGERS.items() if keyword in turn.text), "")


class VisionInputEnricher:
    def __init__(self, generator: TextGenerator) -> None:
        self._generator = generator

    async def _describe(self, images: list[dict[str, Any]], raw_user_text: str) -> Any:
        try:
            return await self._generator.vision_provider(images, raw_user_text)
        except TimeoutError as error:
            raise VisionTimeout("vision request timed out") from error
        except ModelBudgetExceeded:
            raise
        except Exception as error:
            raise VisionUnavailable("vision request failed") from error

    async def enrich(self, turn: _TurnContext, snapshot: dict[str, Any], guard: _SnapshotGuard) -> None:
        images = await store_call(self._generator._source_images, snapshot["sources"])
        turn.images = images
        if not images:
            return
        if self._generator.vision_provider is None:
            raise VisionUnavailable("vision model is not configured")
        description = await guard.invoke(lambda: self._describe(images, turn.raw_user_text))
        if not isinstance(description, str) or not description.strip():
            raise VisionUnavailable("vision model returned no description")
        validate_output(description, VISION_OUTPUT_BYTES)
        clean_image_desc = scrub_locations(description.strip())
        turn.clean_image_desc = clean_image_desc
        turn.text += "\n\n图片内容：" + clean_image_desc
        turn.context["current_input"][-1]["image_description"] = {
            "origin": "vision_model", "text": clean_image_desc, "user_assertion": False,
        }


class PromptMessageAssembler:
    def __init__(self, generator: TextGenerator) -> None:
        self._generator = generator

    def assemble(self, turn: _TurnContext, snapshot: dict[str, Any]) -> _AssembledPrompt:
        return self._assemble_controlled(turn, snapshot) if turn.use_llm_checker else self._assemble_lightweight(turn, snapshot)

    def _assemble_lightweight(self, turn: _TurnContext, snapshot: dict[str, Any]) -> _AssembledPrompt:
        system_static = "\n\n".join(part for part in (turn.static_system, STATIC_CHAT_GUIDE) if part)
        history_messages: list[dict[str, Any]] = []
        recent_bot_replies: list[dict[str, Any]] = []
        for exchange in self._generator._select_cached_history_window(turn.owner, snapshot.get("recent_exchanges", [])):
            u_content = scrub_locations("\n".join(u["text"] for u in exchange["user"] if u.get("text")))
            b_content = scrub_locations(exchange.get("bot_reply") or "")
            if u_content:
                history_messages.append({"role": "user", "content": u_content})
            if b_content:
                history_messages.append({"role": "assistant", "content": b_content})
                recent_bot_replies.append({"role": "assistant", "content": b_content})
        if recent_bot_replies:
            _, turn.tails = turn.service.history_context(recent_bot_replies, limit=20 if turn.is_http else 10, after_separator=False)
        tail_parts = self._build_lightweight_tail_parts(turn, snapshot)
        raw_messages: list[dict[str, Any]] = [{"role": "system", "content": scrub_locations(system_static)}, *history_messages]
        if tail_parts:
            raw_messages.append({"role": "system", "content": scrub_locations("\n\n".join(tail_parts))})
        user_content = (
            f"{turn.raw_user_text}\n\n【本轮图片内容】：{turn.clean_image_desc}"
            if turn.images else turn.raw_user_text
        )
        raw_messages.append({"role": "user", "content": scrub_locations(user_content)})
        messages = public_messages(raw_messages, "chat")
        input_allowance = json_bytes(history_messages)
        mood_block, _ = self._prepare_mood_payload(turn, snapshot, fact_summary=False)
        if mood_block:
            messages, _ = append_mood_if_within_budget(
                messages, mood_block, mode="lightweight", input_allowance=input_allowance,
            )
        return _AssembledPrompt(messages, input_allowance, False)

    @staticmethod
    def _build_lightweight_tail_parts(turn: _TurnContext, snapshot: dict[str, Any]) -> list[str]:
        tail_parts: list[str] = []
        if turn.dynamic_env:
            tail_parts.append(f"{turn.dynamic_env}\n【角色所在东京日期】：{turn.char_time['character_date']}")
        memory_block = _format_memories_for_prompt(turn.context)
        if memory_block:
            tail_parts.append(memory_block)
        if snapshot.get("memory_clarification"):
            tail_parts.append(_prompts.LIGHTWEIGHT_CLARIFICATION_HINT)
        if turn.emotional:
            tail_parts.append(turn.emotional)
        if turn.images:
            tail_parts.append(_prompts.LIGHTWEIGHT_IMAGE_HINT_TEMPLATE.format(image_desc=turn.clean_image_desc))
        if turn.interactions:
            tail_parts.extend(t for s in turn.interactions if (t := (s.get("metadata") or {}).get("prompt_template", "")))
            tail_parts.append(_prompts.LIGHTWEIGHT_GIFT_HINT)
        return tail_parts

    def _assemble_controlled(self, turn: _TurnContext, snapshot: dict[str, Any]) -> _AssembledPrompt:
        fact_summary = turn.plain_question and is_fact_summary(turn.context)
        mood_block, gift_echoes = self._prepare_mood_payload(turn, snapshot, fact_summary=fact_summary)
        echo_allowance = 0
        if gift_echoes:
            echo_entries = [
                {
                    "source_id": g.source_id or f"gift_prev:{g.request_id}",
                    "turn_id": g.turn_id,
                    "item_id": g.item_id,
                    "item_name": g.item_name,
                    "confirmed_at": g.confirmed_at.astimezone(timezone.utc).isoformat(),
                    "expires_at": (g.confirmed_at.astimezone(timezone.utc) + timedelta(hours=24)).isoformat(),
                    "kind": "recent_virtual_gift_echo",
                }
                for g in gift_echoes
            ]
            turn.context["recent_gift_echoes"] = echo_entries
            echo_allowance = json_bytes({"recent_gift_echoes": echo_entries})
        system = (
            turn.system + _prompts.CONTROLLED_CONTEXT_PREFIX + json.dumps(turn.context, ensure_ascii=False)
            + _prompts.CONTROLLED_CURRENT_INPUT_RULE + _prompts.CONTROLLED_BOUNDARY_RULES
        )
        history_sources = (
            _prompts.CONTROLLED_HISTORY_SOURCES_WITH_RECENT if snapshot.get("recent_exchanges")
            else _prompts.CONTROLLED_HISTORY_SOURCES_ONLY_MEMORY
        )
        anchor = (
            _prompts.CONTROLLED_ANCHOR_PREFIX + history_sources + _prompts.CONTROLLED_ANCHOR_BODY
            + turn.emotional + _prompts.CONTROLLED_ADULT_RECOMMENDATION_RULE
            + self._build_memory_anchor_rules(turn, snapshot, fact_summary)
            + self._build_media_and_gift_anchor_rules(turn, snapshot)
        )
        messages = public_messages(turn.service.messages(system, turn.history, anchor, {"role": "user", "content": turn.text}), "chat")
        input_allowance = (
            (json_bytes(SUMMARY_GENERATION_RULE) if fact_summary else 0)
            + recall_allowance(turn.context, RECALL_GENERATION_RULE)
            + recent_exchanges_allowance(
                turn.context.get("recent_exchanges"),
                _prompts.CONTROLLED_CONTINUITY_INSTRUCTION + _prompts.CONTROLLED_RECENT_SOURCES_ALLOWANCE_SUFFIX,
            )
            + echo_allowance
        )
        if mood_block:
            messages, _ = append_mood_if_within_budget(
                messages, mood_block, mode="controlled", input_allowance=input_allowance,
            )
        return _AssembledPrompt(messages, input_allowance, fact_summary)

    @staticmethod
    def _prepare_mood_payload(
        turn: _TurnContext,
        snapshot: dict[str, Any],
        *,
        fact_summary: bool,
    ) -> tuple[str, tuple[ConfirmedGift, ...]]:
        if not mood_enabled() or not isinstance(turn.owner, str) or not turn.owner.strip():
            return "", ()
        turn_moment = resolve_turn_moment(snapshot, turn.turn_clock_ts)
        completed_daily = has_completed_daily_today(turn.context.get("character_daily", ()), turn_moment)
        past_gifts = parse_confirmed_gifts(snapshot.get("recent_confirmed_gifts"))
        reading = evaluate_mood(
            turn.owner,
            turn_moment,
            completed_daily_today=completed_daily,
            confirmed_gifts=past_gifts,
            apply_gifts=bool(past_gifts),
        )
        is_gift = bool(turn.interactions)
        echoes = () if is_gift else tuple(select_recent_gift_echoes(turn_moment, past_gifts))
        if not should_inject_mood(
            enabled=True,
            state=reading.state,
            card_flavor=reading.card.flavor,
            has_gift_echoes=bool(echoes),
            is_direct_answer=False,
            is_fact_summary=fact_summary,
            has_recent_recall=bool(turn.context.get("recent_recall")),
            memory_clarification=bool(snapshot.get("memory_clarification")),
            is_gift_turn=is_gift,
        ):
            return "", ()
        resonance_hint = ""
        if is_gift:
            current_item = ((turn.interactions[-1].get("metadata") or {}).get("item") or {})
            resonance_hint = evaluate_gift_resonance(str(current_item.get("id") or ""), reading.card.tag).prompt_hint
        echo_text = format_gift_echoes(turn_moment, echoes) if echoes else ""
        mood_block = build_mood_block(
            reading.state,
            card=reading.card,
            is_gift_turn=is_gift,
            resonance_hint=resonance_hint,
            echo_text=echo_text,
        )
        return mood_block, echoes

    @staticmethod
    def _build_memory_anchor_rules(turn: _TurnContext, snapshot: dict[str, Any], fact_summary: bool) -> str:
        parts = [
            _prompts.CONTROLLED_CONTINUITY_INSTRUCTION if snapshot.get("recent_exchanges") else "",
            _prompts.CONTROLLED_HISTORICAL_MEMORY_RULE if any(ref.get("recall_mode") == "historical" for ref in turn.memories) else "",
            _prompts.CONTROLLED_LEGACY_MEMORY_RULE if any(str(ref.get("source", "")).startswith("legacy/unverified/") for ref in turn.memories) else "",
            _prompts.CONTROLLED_CLARIFICATION_RULE if snapshot.get("memory_clarification") else "",
            SUMMARY_GENERATION_RULE if fact_summary else "",
            RECALL_GENERATION_RULE if turn.context.get("recent_recall") else "",
        ]
        return "".join(parts)

    @staticmethod
    def _build_media_and_gift_anchor_rules(turn: _TurnContext, snapshot: dict[str, Any]) -> str:
        rules = ""
        if turn.images:
            rules += _prompts.CONTROLLED_IMAGE_RULE
        elif turn.plain_question and ("图" in turn.text or "色块" in turn.text):
            rules += _prompts.CONTROLLED_NO_IMAGE_DRAWING_RULE
        if turn.plain_question and turn.text.startswith(("聊回", "说回", "接着聊")):
            rules += _prompts.CONTROLLED_TOPIC_RESUME_RULE
        if snapshot.get("memory_extraction_incomplete"):
            rules += _prompts.CONTROLLED_EXTRACTION_INCOMPLETE_RULE
        if turn.interactions:
            rules += "".join("\n\n" + (s.get("metadata") or {}).get("prompt_template", "") for s in turn.interactions)
            rules += _prompts.CONTROLLED_GIFT_INTERACTION_RULE
        elif "虚拟" in turn.text or "礼物" in turn.text:
            rules += _prompts.CONTROLLED_VIRTUAL_GIFT_CHAT_RULE
        return rules

    def build_rewrite_request(
        self, turn: _TurnContext, prompt: _AssembledPrompt, result: dict[str, Any],
        verdict: dict[str, Any], violations: list[str],
    ) -> tuple[list[dict[str, Any]], int, str]:
        rewrite_hint = self._build_rewrite_hint(turn, prompt.fact_summary, violations)
        rewrite_messages: list[dict[str, Any]] = [
            *prompt.messages, {"role": "assistant", "content": result["reply"]}, {"role": "system", "content": rewrite_hint},
        ]
        rewrite_allowance = prompt.input_allowance + json_bytes(rewrite_messages[-2])
        grounding = verdict.get("answer_grounding")
        if grounding:
            rewrite_messages[-1]["content"] += _prompts.REWRITE_GROUNDING_PREFIX + json.dumps(grounding, ensure_ascii=False)
            rewrite_allowance += json_bytes(grounding)
        spans = verdict.get("unsupported_spans")
        if spans:
            rewrite_messages[-1]["content"] += _prompts.REWRITE_UNSUPPORTED_SPANS_NOTE
            rewrite_messages.append({"role": "user", "content": json.dumps({"unsupported_spans": spans}, ensure_ascii=False)})
            rewrite_allowance += json_bytes(rewrite_messages[-1])
        return rewrite_messages, rewrite_allowance, ("chat_rewrite" if turn.use_llm_checker else "chat")

    @staticmethod
    def _build_rewrite_hint(turn: _TurnContext, fact_summary: bool, violations: list[str]) -> str:
        hint = _prompts.REWRITE_HINT_PREFIX + ", ".join(violations) + _prompts.REWRITE_HINT_BASE + _prompts.REWRITE_HINT_CONTINUOUS
        if turn.context.get("recent_recall"):
            hint += _prompts.REWRITE_HINT_RECALL
        elif fact_summary:
            hint += _prompts.REWRITE_HINT_FACT_SUMMARY
        elif "missed_answer" in violations:
            hint += _prompts.REWRITE_HINT_MISSED_ANSWER
        for key, clause in (
            ("subject", _prompts.REWRITE_HINT_SUBJECT),
            ("evidence", _prompts.REWRITE_HINT_EVIDENCE),
            ("negation", _prompts.REWRITE_HINT_NEGATION),
        ):
            if key in violations:
                hint += clause
        if "time" in violations or "unsupported_state" in violations:
            hint += _prompts.REWRITE_HINT_TIME
        if turn.images:
            hint += _prompts.REWRITE_HINT_IMAGE
        if turn.interactions:
            hint += _prompts.REWRITE_HINT_INTERACTION
        return hint


class DraftGenerationRunner:
    def __init__(self, generator: TextGenerator, assembler: PromptMessageAssembler) -> None:
        self._generator, self._assembler = generator, assembler

    @staticmethod
    def _resolve_direct_answer(turn: _TurnContext, fact_summary: bool) -> str | None:
        if not turn.use_llm_checker:
            return None
        if turn.context.get("recent_recall"):
            return turn.context["recent_recall"]["topic"]
        if fact_summary:
            return stated_summary_answer(turn.recent_users)
        if not turn.plain_question:
            return None
        current_text = turn.context["current_input"][0]["text"]
        return (
            stated_current_and_plan_answer(current_text, turn.recent_users)
            or stated_historical_answer(current_text, turn.recent_users, turn.context["formal_memories"])
            or stated_plan_answer(current_text, turn.recent_users)
            or stated_speech_correction(current_text)
            or stated_location_acknowledgement(current_text)
        )

    async def _generate_initial_draft(self, turn: _TurnContext, prompt: _AssembledPrompt, guard: _SnapshotGuard) -> dict[str, Any]:
        attempts, response = 1, None
        direct_answer = self._resolve_direct_answer(turn, prompt.fact_summary)
        if direct_answer:
            cleaned, timer_at, timer_text = direct_answer, None, None
        elif turn.interactions:
            rules = (turn.interactions[-1].get("metadata") or {}).get("retry_rules")
            response, attempts = await self._generator._interaction_response(
                prompt.messages, guard, guard.invoke, rules, prompt.input_allowance
            )
        else:
            response = await guard.invoke(lambda: checked_completion(
                self._generator.client, model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
                messages=prompt.messages, input_allowance=prompt.input_allowance,
                temperature=_chat_temperature(),
            ))
        if response is not None:
            cleaned, timer_at, timer_text = self._generator.parse_timer(response.choices[0].message.content or "")
        final = inject_emojis(sanitize_taki_reply(strip_polluted_tail(cleaned, turn.tails)))
        if not turn.use_llm_checker:
            final = normalize_bubbles(final)
        final = scrub_locations(final)
        if not final.strip():
            raise ValueError("model returned no usable reply")
        return self._build_result_payload(final, response, turn.interactions, attempts, timer_at, timer_text)

    @staticmethod
    def _build_result_payload(
        final: str, response: Any, interactions: list[dict[str, Any]], attempts: int, timer_at: Any, timer_text: Any,
    ) -> dict[str, Any]:
        usage = getattr(response, "usage", None)
        result: dict[str, Any] = {
            "reply": final, "model": os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
            "usage": {"promptTokens": getattr(usage, "prompt_tokens", 0), "completionTokens": getattr(usage, "completion_tokens", 0), "totalTokens": getattr(usage, "total_tokens", 0)},
        }
        if interactions:
            source = interactions[-1]
            metadata, item = source.get("metadata") or {}, (source.get("metadata") or {}).get("item") or {}
            result["interaction"] = {
                "requestId": source["request_id"], "itemId": item.get("id"), "itemName": item.get("name"),
                "itemIcon": item.get("icon", ""), "costPoints": item.get("cost_points"),
                "attachment": metadata.get("attachment"), "originDeviceId": source["device_id"],
            }
            result["attempts"] = attempts
        if timer_at and timer_text:
            result["timerInstruction"] = {"target": timer_at, "text": scrub_locations(timer_text)}
        return result

    async def _check_with_single_repair(
        self, result: dict[str, Any], context: dict[str, Any], guard: _SnapshotGuard, rechecked: bool,
    ) -> tuple[dict[str, Any], bool]:
        try:
            return await self._generator.checker(result, context, guard), rechecked
        except CheckerFault as error:
            reason = error.args[0]
            logging.getLogger("services.reply_check").warning("checker_fault reason=%s retry=%s", reason, not rechecked)
            if rechecked:
                raise
            rechecked = True
            try:
                return await self._generator.checker(result, context, guard, repair_reason=reason), rechecked
            except CheckerFault as retry_error:
                logging.getLogger("services.reply_check").warning("checker_fault reason=%s retry=%s", retry_error.args[0], False)
                raise

    async def _rewrite_draft(
        self, turn: _TurnContext, prompt: _AssembledPrompt, result: dict[str, Any],
        verdict: dict[str, Any], violations: list[str], guard: _SnapshotGuard,
    ) -> None:
        rewrite_messages, rewrite_allowance, retry_task = self._assembler.build_rewrite_request(turn, prompt, result, verdict, violations)
        retry = await guard.invoke(lambda: checked_completion(
            self._generator.client, model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
            messages=public_messages(rewrite_messages, retry_task), input_allowance=rewrite_allowance, temperature=0.5,
        ))
        cleaned, timer_at, timer_text = self._generator.parse_timer(retry.choices[0].message.content or "")
        rewritten = inject_emojis(sanitize_taki_reply(strip_polluted_tail(cleaned, turn.tails)))
        if not turn.use_llm_checker:
            rewritten = normalize_bubbles(rewritten)
        result["reply"] = scrub_locations(rewritten)
        if not result["reply"].strip():
            raise ReplyRejected("rewrite returned an empty reply")
        result.pop("timerInstruction", None)
        if timer_at and timer_text:
            result["timerInstruction"] = {"target": timer_at, "text": scrub_locations(timer_text)}

    async def run(self, turn: _TurnContext, prompt: _AssembledPrompt, snapshot: dict[str, Any], guard: _SnapshotGuard) -> dict[str, Any]:
        await guard.storage(guard.store.record_phase, snapshot, "context_ready")
        await guard.storage(guard.store.reserve_draft, snapshot)
        await guard.storage(guard.store.record_phase, snapshot, "generating")
        result = await self._generate_initial_draft(turn, prompt, guard)
        # The checked bytes are the final, sanitized bytes, including all bubbles
        # and hidden reminder text. A rewrite must pass the same gate again.
        rechecked, max_rewrites = False, _max_rewrites()
        allowed_violations = _ALLOWED_VIOLATION_KEYS + GROUNDING_REJECTIONS
        for rewrite in range(max_rewrites + 1):
            await guard.storage(guard.store.record_phase, snapshot, "checking")
            verdict, rechecked = await self._check_with_single_repair(result, turn.context, guard, rechecked)
            if verdict.get("approved") is True:
                result["check"] = verdict
                await guard.storage(guard.store.record_phase, snapshot, "ready_to_commit")
                return result
            violations = [key for key in verdict.get("violations", []) if key in allowed_violations]
            logging.getLogger("services.reply_check").warning("reply_rejected violations=%s rewrite=%s", ",".join(violations), bool(rewrite))
            if rewrite >= max_rewrites:
                raise ReplyRejected("complete reply rejected after %d rewrite(s)" % max_rewrites)
            await guard.storage(guard.store.reserve_draft, snapshot)
            await self._rewrite_draft(turn, prompt, result, verdict, violations, guard)
        return result


class TextGenerator:
    def __init__(
        self, state: Any, history_store: Any, prompt_service: Any, weather_service: Any,
        client: Any, parse_timer: Callable[[str], tuple[str, Any, Any]], *,
        interaction_retry_provider: Callable[[], dict[str, Any]] | None = None,
        vision_provider: Callable[[list[dict[str, Any]], str], Awaitable[str]] | None = None,
        checker: Any = None,
    ) -> None:
        self.state, self.history_store = state, history_store
        self.prompt_service, self.weather_service = prompt_service, weather_service
        self.client, self.parse_timer = client, parse_timer
        self.interaction_retry_provider = interaction_retry_provider
        self.vision_provider = vision_provider
        self.checker = checker or ReplyChecker(client)
        self._history_anchors: dict[str, str] = {}
        self._context_builder = TurnContextBuilder(self)
        self._vision_enricher = VisionInputEnricher(self)
        self._prompt_assembler = PromptMessageAssembler(self)
        self._draft_runner = DraftGenerationRunner(self, self._prompt_assembler)

    def _select_cached_history_window(self, owner: str, exchanges: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not exchanges:
            self._history_anchors.pop(owner, None)
            return []
        anchor = self._history_anchors.get(owner)
        if anchor is not None:
            for idx, item in enumerate(exchanges):
                if item.get("turn_id") == anchor:
                    return exchanges[idx:]
        # 锚点被 20 轮上限或 24h 淘汰时一次性裁到最近 10 轮，避免超过 20 轮后逐轮平移导致每轮缓存全失配。
        window = list(exchanges[-min(len(exchanges), 10):]) if len(exchanges) >= RECENT_EXCHANGE_TURNS else list(exchanges)
        new_anchor = window[0].get("turn_id")
        if new_anchor:
            if owner not in self._history_anchors and len(self._history_anchors) >= 1024:
                self._history_anchors.pop(next(iter(self._history_anchors)))
            self._history_anchors[owner] = new_anchor
        return window

    @staticmethod
    def _source_images(sources: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Decode a bounded image batch without changing any of its original bytes."""
        max_count = max(1, int(os.getenv("VISION_MAX_IMAGE_COUNT", "3")))
        max_bytes = max(1, int(os.getenv("VISION_MAX_IMAGE_MB", "20"))) * 1024 * 1024
        allowed = {mime.strip() for mime in os.getenv("VISION_ALLOWED_MIME", "image/jpeg,image/png").split(",") if mime.strip()}
        encoded_images: list[Any] = []
        for source in sources:
            metadata = source.get("metadata") or {}
            if not isinstance(metadata, dict) or not isinstance(metadata.get("images", []), list):
                raise ValueError("invalid image source metadata")
            encoded_images.extend(metadata.get("images", []))
        if len(encoded_images) > max_count:
            raise ValueError("too many images in one turn")
        decoded: list[dict[str, Any]] = []
        total_bytes = 0
        for image in encoded_images:
            mime_type, raw = _decode_image_bytes(image, allowed, max_bytes)
            total_bytes += len(raw)
            if total_bytes > MAX_INLINE_IMAGE_BYTES:
                raise ValueError("images exceed Gemini inline request budget")
            expected_hash = image.get("sha256")
            if expected_hash is not None and (not isinstance(expected_hash, str) or hashlib.sha256(raw).hexdigest() != expected_hash):
                raise ValueError("image digest mismatch")
            decoded.append({"mimeType": mime_type, "raw": raw})
        return decoded

    async def __call__(self, snapshot: dict[str, Any], store: Any) -> dict[str, Any]:
        guard = _SnapshotGuard(snapshot, store)
        turn = await self._context_builder.build(snapshot, guard)
        await self._vision_enricher.enrich(turn, snapshot, guard)
        self._context_builder.populate_signals(turn, snapshot)
        prompt = self._prompt_assembler.assemble(turn, snapshot)
        return await self._draft_runner.run(turn, prompt, snapshot, guard)

    async def _interaction_response(
        self, messages: list[dict[str, Any]], check_snapshot: Callable[[], Awaitable[None]],
        invoke: _InvokeFn, rules: dict[str, Any] | None = None, input_allowance: int = 0,
    ) -> tuple[Any, int]:
        """Retry generation within the accepted configuration; the turn caps all phases."""
        if rules is None:
            rules = await gamification_call(self.interaction_retry_provider) if self.interaction_retry_provider else {}
        max_attempts = int(rules.get("max_retries", 5) or 0) + 1
        deadline = time.monotonic() + float(rules.get("total_timeout_seconds", 60))
        attempt_timeout = float(rules.get("attempt_timeout_seconds", 20))
        last_error: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await check_snapshot()
            try:
                response = await asyncio.wait_for(
                    invoke(lambda: checked_completion(
                        self.client, model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
                        messages=messages, input_allowance=input_allowance,
                        temperature=_chat_temperature("INTERACTION_TEMPERATURE", 0.95),
                    )),
                    timeout=min(attempt_timeout, remaining),
                )
                if not (response.choices[0].message.content or "").strip():
                    raise ValueError("empty interaction reply")
                return response, attempt
            except ModelBudgetExceeded:
                raise
            except Exception as error:
                last_error = error
        raise RuntimeError("interaction model retry budget exhausted") from last_error

    async def extract(self, text: str) -> list[dict[str, Any]]:
        return await self.extract_with_context(text, [], None)

    async def _memory_json(
        self, rules: str, data: dict[str, Any], task: str, invoke: _InvokeFn | None,
        validate: Callable[[Any], Any], repair: ExtractionRepair,
    ) -> Any:
        inputs = json.dumps(scrub_locations(data), ensure_ascii=False)
        while True:
            response = await checked_completion(
                self.client, invoke=invoke, model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
                messages=public_messages([{"role": "system", "content": rules}, {"role": "user", "content": inputs}], task),
                temperature=0, response_format={"type": "json_object"}, extra_body={"thinking": {"type": "disabled"}},
            )
            try:
                return validate(_parse_json_response(response))
            except ExtractionFault as error:
                reason = error.args[0]
                if repair.used or reason not in ("invalid_json", "invalid_fields"):
                    raise
                repair.used = True
                rules += _prompts.MEMORY_JSON_REPAIR_TEMPLATE.format(reason=reason)

    async def extract_scanned(
        self, text: str, candidates: list[dict[str, Any]], now: Any, *, invoke: _InvokeFn,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        candidates = deepcopy(candidates)
        # Relation scans carry only IDs, text and revision metadata. Larger
        # bounded pages reduce round trips while retaining every candidate.
        pages = candidate_pages(candidates, page_bytes=48 * 1024, page_count=256)
        semaphore, repair, attempts = asyncio.Semaphore(4), ExtractionRepair(), 0

        async def guarded(factory: Callable[[], Awaitable[Any]]) -> Any:
            nonlocal attempts
            if attempts >= (len(pages) + 2) * 3:
                raise ExtractionFault("call_budget")
            attempts += 1
            return await invoke(factory)

        async def scan(page: list[dict[str, Any]]) -> list[dict[str, Any]]:
            async with semaphore:
                return await self._memory_json(
                    RELATION_RULES, {"allowed_matches": _compact_candidates(page), "current_input": text},
                    "memory_relation_scan", guarded, lambda payload: scan_matches(payload, page, text), repair,
                )

        async def extract() -> list[dict[str, Any]]:
            async with semaphore:
                return await self.extract_with_context(text, [], now, invoke=guarded, repair=repair)

        tasks = [asyncio.create_task(scan(page)) for page in pages] + [asyncio.create_task(extract())]
        try:
            outputs = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        matches, facts = [match for page in outputs[:-1] for match in page], outputs[-1]
        if len(matches) > 20 or len(facts) > 20:
            raise ExtractionFault("output_budget")
        if not matches and not facts:
            return [], []
        matched = {match["fact_id"] for match in matches}
        relevant = [candidate for candidate in candidates if candidate["fact_id"] in matched]
        windows = relative_day_windows(text, now)
        return await self._memory_json(
            ADJUDICATION_RULES,
            {"current_input": text, "allowed_matches": relevant, "matches": matches,
             "new_facts": [{"new_id": index, "fact": fact} for index, fact in enumerate(facts)]},
            "memory_adjudication", guarded,
            lambda payload: adjudicated_facts(payload, relevant, matches, facts, text, windows), repair,
        )

    async def extract_with_context(
        self, text: str, candidates: list[dict[str, Any]], now: Any, *,
        invoke: _InvokeFn | None = None, repair: ExtractionRepair | None = None,
    ) -> list[dict[str, Any]]:
        candidates, windows = deepcopy(candidates), relative_day_windows(text, now)

        def validate(payload: Any) -> list[dict[str, Any]]:
            return validate_extracted_facts(bind_extractions(payload, candidates, text, windows), text)

        return await self._memory_json(
            _prompts.FACT_EXTRACTION_RULES,
            {"allowed_matches": _compact_candidates(candidates), "timezone": "Asia/Shanghai",
             "now": now, "day_windows": windows, "current_input": text},
            "fact_extraction", invoke, validate, repair or ExtractionRepair(),
        )
