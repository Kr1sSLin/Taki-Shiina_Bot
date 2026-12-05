"""互动礼物 · 发送处理器（PRD §3.2 handlers/interaction_handler.py）。

职责：参数与幂等校验（`_validate_and_prepare_gift`）→ 持久入单与扣款确认（`_charge_and_accept_turn`）
→ 防抖合并等待与收口/退款补偿（`_await_and_reconcile_turn`）。可靠运行时不可用时统一返回 `50301`。
"""

from __future__ import annotations

import asyncio, logging, os, re, time, uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

from services.application_service import ChatApplicationService
from services.chat_store.async_storage import gamification_call
from services.chat.chat_runtime import ChatFailed
from services.contracts import ChatCommand
from services.chat_store.file_lock import FileLockTimeoutError
from services.chat_store.foundation_store import PermissionDenied
from services.chat.input_budget import InputTooLong, validate_text
from services.gamification.interaction_config_service import ConfigUnavailableError
from services.gamification.points_events import level_changed_event, makeup_card_changed_event, points_changed_event
from services.gamification.points_service import InsufficientPointsError, InteractionLimitError, LedgerReconciliationError
from services.security.privacy import redact_locations
from services.gamification.progress_store import SOURCE_INTERACTION
from core.time_utils import get_business_today_str

CODE_OK, CODE_INVALID_PARAM, CODE_INSUFFICIENT_POINTS, CODE_ITEM_NOT_FOUND = 0, 40200, 40201, 40202
CODE_DAILY_LIMIT, CODE_AI_FAILED_REFUNDED, CODE_STORAGE_FAILED_REFUNDED = 40203, 40204, 40205
CODE_SERVICE_UNAVAILABLE, CODE_CONFIG_UNAVAILABLE = 50301, 50303
DEFAULT_FALLBACK_TEXT = "这次没能完成，请稍后再试。"
TIMER_PATTERN = re.compile(r"\[\[TIMER:(\d{1,2}:\d{2})\|(.*?)\]\]")

_ERROR_CODE_TEXT: dict[int, str] = {
    CODE_INSUFFICIENT_POINTS: "INSUFFICIENT_POINTS", CODE_ITEM_NOT_FOUND: "ITEM_NOT_FOUND",
    CODE_AI_FAILED_REFUNDED: "AI_FAILED_REFUNDED", CODE_STORAGE_FAILED_REFUNDED: "STORAGE_FAILED_REFUNDED",
    CODE_INVALID_PARAM: "INVALID_PARAM", CODE_DAILY_LIMIT: "INTERACTION_DAILY_LIMIT",
    CODE_CONFIG_UNAVAILABLE: "INTERACTION_UNAVAILABLE", CODE_SERVICE_UNAVAILABLE: "SERVICE_UNAVAILABLE",
}


def parse_timer_instruction(raw_reply: str) -> tuple[str, str | None, str | None]:
    match = TIMER_PATTERN.search(raw_reply or "")
    if not match:
        return raw_reply, None, None
    return TIMER_PATTERN.sub("", raw_reply).strip(), match.group(1), match.group(2)


def _recovery_action_for(error_code: int) -> str:
    if error_code in (CODE_INSUFFICIENT_POINTS, CODE_DAILY_LIMIT, CODE_CONFIG_UNAVAILABLE):
        return "refresh_then_retry"
    if error_code == CODE_SERVICE_UNAVAILABLE:
        return "retry_same_request"
    return "resend_new_request" if error_code in (CODE_AI_FAILED_REFUNDED, CODE_STORAGE_FAILED_REFUNDED) else "edit_input"


def _is_storage_failure(error: Exception) -> bool:
    return isinstance(error, FileLockTimeoutError) or not isinstance(error, (ChatFailed, TimeoutError)) or getattr(error, "category", "") == "storage"


@dataclass
class InteractionSendResult:
    ok: bool
    user_id: str
    item_id: str
    request_id: str
    error_code: int = CODE_OK
    message: str = "ok"
    item: dict[str, Any] | None = None
    duplicate: bool = False
    charged: int = 0
    refunded: bool = False
    balance: int = 0
    reply: str | None = None
    message_id: str | None = None
    attempts: int = 0
    fallback_text: str | None = None
    timer_instruction: dict[str, Any] | None = None
    level_event: dict[str, Any] | None = None
    rewards: list[dict[str, Any]] = field(default_factory=list)
    merged_request_ids: list[str] = field(default_factory=list)
    operation: dict[str, Any] | None = None

    def to_http_data(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "success": self.ok, "itemId": self.item_id, "requestId": self.request_id,
            "balance": self.balance, "charged": self.charged, "refunded": self.refunded, "duplicate": self.duplicate,
        }
        if self.merged_request_ids:
            data["mergedRequestIds"], data["mergedCount"] = list(self.merged_request_ids), len(self.merged_request_ids)
        if self.operation:
            data.update(self.operation)
        if self.item:
            data["item"] = {"id": self.item.get("id"), "name": self.item.get("name"), "icon": self.item.get("icon"), "costPoints": self.item.get("cost_points")}
        if self.reply is not None:
            data["reply"], data["messageId"] = self.reply, self.message_id
        if self.fallback_text is not None:
            data["fallbackText"] = self.fallback_text
        if self.timer_instruction:
            data["timerInstruction"] = self.timer_instruction
        if not self.ok:
            data["errorCode"], data["messageText"] = self._error_code_text(), self.message
            if not self.operation:
                action = _recovery_action_for(self.error_code)
                data.update(retryable=action in ("refresh_then_retry", "retry_same_request"), recoveryAction=action, requestIds=[self.request_id, *self.merged_request_ids])
        return data

    def _error_code_text(self) -> str:
        return _ERROR_CODE_TEXT.get(self.error_code, "UNKNOWN")


class InteractionHandler:
    def __init__(
        self, *, config_service: Any, points_service: Any, makeup_card_service: Any, level_service: Any,
        client: Any, prompt_service: Any, weather_service: Any, state: Any, history_store: Any,
        append_timeline: Callable[[list[dict[str, Any]]], Any], broadcast_json: Callable[[str, dict[str, Any]], Any],
        pending_text_provider: Callable[[str], list[str]] | None = None,
        pending_flush_waiter: Callable[[str], Any] | None = None,
        logger: logging.Logger | None = None, alert_sender: Callable[[str], Any] | None = None,
        runtime_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.config_service, self.points_service = config_service, points_service
        self.makeup_card_service, self.level_service = makeup_card_service, level_service
        self.client, self.prompt_service, self.weather_service = client, prompt_service, weather_service
        self.state, self.history_store = state, history_store
        self.append_timeline, self.broadcast_json = append_timeline, broadcast_json
        self.logger = logger or logging.getLogger(__name__)
        self.alert_sender, self.runtime_provider = alert_sender, runtime_provider
        self.pending_text_provider: Callable[[str], list[str]] | None = pending_text_provider
        self.pending_flush_waiter = pending_flush_waiter
        self._recent_results: dict[tuple[str, str], InteractionSendResult] = {}

    async def _balance(self, user_id: str) -> int:
        return int(await gamification_call(self.points_service.get_balance, user_id))

    @staticmethod
    def _fail(user_id: str, item_id: str, request_id: str, error_code: int, message: str, **extra: Any) -> InteractionSendResult:
        return InteractionSendResult(False, user_id, item_id, request_id, error_code=error_code, message=message, **extra)

    # ==================== 菜单（FR-1 / FR-5） ====================
    def list_items(self, user_id: str) -> dict[str, Any]:
        config = self.config_service.get_config()
        items = sorted((item for item in config["interaction_items"] if item["is_active"]), key=lambda item: (item["sort_order"], item["id"]))
        balance = self.points_service.get_balance(user_id)
        return {
            "balance": balance,
            "items": [
                {
                    "id": item["id"], "name": item["name"], "icon": item.get("icon", ""), "iconUrl": item.get("icon_url", ""),
                    "costPoints": int(item["cost_points"]), "sortOrder": int(item["sort_order"]), "affordable": balance >= int(item["cost_points"]),
                }
                for item in items
            ],
            "dailyLimit": config["points_rules"]["interaction_daily_limit"],
            "configRevision": config["revision"],
            "degraded": self.config_service.degraded,
        }

    # ==================== 发送（6.3 状态机，仅走可靠运行时） ====================
    async def send(
        self, user_id: str, item_id: str, request_id: str | None = None,
        device_id: str | None = None, attachment: str | None = None,
    ) -> InteractionSendResult:
        async with self.state.sessions.session(user_id):
            return await self._send(user_id, item_id, request_id, device_id, attachment)

    async def _send(
        self, user_id: str, item_id: str, request_id: str | None, device_id: str | None, attachment: str | None,
    ) -> InteractionSendResult:
        """`attachment`（O5）：送礼时用户输入框里的附言，随礼物一起交给模型。"""
        request_id = (request_id or "").strip() or uuid.uuid4().hex
        attachment = redact_locations((attachment or "").strip())
        try:
            runtime = self.runtime_provider() if self.runtime_provider is not None else None
        except PermissionDenied:
            runtime = None
        if runtime is None:
            return self._fail(user_id, item_id, request_id, CODE_SERVICE_UNAVAILABLE, "服务暂时不可用，请稍后重试")
        return await self._send_reliable(runtime, user_id, item_id, request_id, device_id, attachment)

    async def _send_reliable(
        self, runtime: Any, user_id: str, item_id: str, request_id: str, device_id: str | None, attachment: str,
    ) -> InteractionSendResult:
        """Keep the points ledger's rules; SQL owns the single durable chat result."""
        prepared, early = await self._validate_and_prepare_gift(runtime, user_id, item_id, request_id, attachment)
        if early is not None or prepared is None:
            return early  # type: ignore[return-value]
        existing, item, metadata, cost, result = prepared
        try:
            turn_id, rejected = await self._charge_and_accept_turn(runtime, user_id, item, request_id, device_id, attachment, existing, metadata, cost, result)
            if rejected is not None or turn_id is None:
                return rejected  # type: ignore[return-value]
            return await self._await_and_reconcile_turn(runtime, user_id, item, request_id, attachment, existing, metadata, result, turn_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            durable = await self._recover_reliable(runtime, user_id, item, request_id, result, error)
            return result if durable is None else await self._complete_reliable(user_id, metadata, result, durable)

    async def _validate_and_prepare_gift(
        self, runtime: Any, user_id: str, item_id: str, request_id: str, attachment: str,
    ) -> tuple[tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any], int, InteractionSendResult] | None, InteractionSendResult | None]:
        """阶段一：参数校验、幂等前检与配置快照准备。"""
        existing = await runtime.request(user_id, request_id)
        charge = await gamification_call(self.points_service.find_ledger_entry, user_id, f"item_send:{user_id}:{request_id}")
        refund = await gamification_call(self.points_service.find_ledger_entry, user_id, f"item_refund:{user_id}:{request_id}")
        if existing:
            item, metadata, early = await self._validate_existing_gift(runtime, user_id, item_id, request_id, attachment, existing)
        else:
            item, metadata, early = await self._prepare_new_gift_metadata(user_id, item_id, request_id, attachment, charge)
        if early is not None:
            return None, early
        if charge and charge.get("related_item_id") != item_id:
            return None, self._fail(user_id, item_id, request_id, CODE_INVALID_PARAM, "请求标识已用于其他物品", balance=await self._balance(user_id))
        cost = abs(int(charge["change_amount"])) if charge else int(item["cost_points"])
        balance = await self._balance(user_id)
        if refund:
            return None, self._fail(
                user_id, item_id, request_id, CODE_AI_FAILED_REFUNDED, "此前互动失败，积分已退回",
                item=item, duplicate=True, refunded=True, balance=balance, fallback_text=DEFAULT_FALLBACK_TEXT,
            )
        result = InteractionSendResult(True, user_id, item_id, request_id, item=item, duplicate=charge is not None, balance=balance)
        return (existing, item, metadata, cost, result), None

    async def _validate_existing_gift(
        self, runtime: Any, user_id: str, item_id: str, request_id: str, attachment: str, existing: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any], InteractionSendResult | None]:
        source = existing["source"]
        metadata, item = source.get("metadata") or {}, (source.get("metadata") or {}).get("item") or {}
        if source.get("intent") != "interaction" or item.get("id") != item_id or metadata.get("attachment", "") != attachment:
            return item, metadata, self._fail(user_id, item_id, request_id, CODE_INVALID_PARAM, "请求标识已用于其他输入", balance=await self._balance(user_id))
        if existing["operation"]["status"] == "failed":
            runtime.start()
            op = existing["operation"]
            return item, metadata, self._fail(
                user_id, item_id, request_id, op["failureCode"], "此前操作已失败，请重新发送",
                item=item, duplicate=True, refunded=op["refundStatus"] == "refunded", operation=op, balance=await self._balance(user_id),
            )
        return item, metadata, None

    async def _prepare_new_gift_metadata(
        self, user_id: str, item_id: str, request_id: str, attachment: str, charge: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, Any], InteractionSendResult | None]:
        try:
            validate_text(attachment)
        except InputTooLong as error:
            return {}, {}, self._fail(user_id, item_id, request_id, CODE_INVALID_PARAM, str(error))
        if charge:
            return {}, {}, self._fail(user_id, item_id, request_id, CODE_CONFIG_UNAVAILABLE, "原扣款缺少请求意图，需核账后恢复", duplicate=True, balance=await self._balance(user_id))
        try:
            config, item = await gamification_call(self.config_service.interaction_snapshot, item_id)
        except ConfigUnavailableError:
            return {}, {}, self._fail(user_id, item_id, request_id, CODE_CONFIG_UNAVAILABLE, "送礼配置暂不可用，请稍后重试", balance=await self._balance(user_id))
        if not item or not item.get("is_active"):
            return {}, {}, self._fail(user_id, item_id, request_id, CODE_ITEM_NOT_FOUND, "物品不存在或已下架", balance=await self._balance(user_id))
        metadata: dict[str, Any] = {
            "item": {key: item.get(key) for key in ("id", "name", "icon", "cost_points")},
            "attachment": attachment, "business_date": get_business_today_str(),
            "prompt_template": await gamification_call(self.config_service.render_prompt, item, config=config),
            "retry_rules": config["points_rules"]["deepseek_retry"], "config_revision": config["revision"],
            "daily_limit": config["points_rules"]["interaction_daily_limit"], "merge_after_payment": not attachment,
        }
        return item, metadata, None

    async def _charge_and_accept_turn(
        self, runtime: Any, user_id: str, item: dict[str, Any], request_id: str, device_id: str | None,
        attachment: str, existing: dict[str, Any] | None, metadata: dict[str, Any], cost: int, result: InteractionSendResult,
    ) -> tuple[str | None, InteractionSendResult | None]:
        """阶段二：持久意图入单、账本扣款、补签卡首发检查与付款门确认。"""
        turn_id: str | None = existing["turn_id"] if existing else None
        if turn_id is None:
            text = f"{item.get('icon', '')} {item['name']}".strip() + (f" · {attachment}" if attachment else "")
            cmd = ChatCommand(user_id, request_id, f"interaction_user_{request_id}", device_id or "interaction", text, channel="ws", intent="interaction", metadata=metadata)
            turn_id = (await runtime.accept([cmd], delay=20 if not attachment else 0))[0]["turn_id"]
        cfg = {"revision": metadata.get("config_revision", 1), "points_rules": {"interaction_daily_limit": metadata.get("daily_limit")}}
        try:
            deduction = await runtime.charge_interaction(
                user_id, request_id,
                lambda: self.points_service.deduct_for_item(user_id, str(item["id"]), cost, request_id, metadata.get("business_date") or get_business_today_str(), config_snapshot=cfg),
            )
        except (InsufficientPointsError, InteractionLimitError, LedgerReconciliationError) as rejection:
            return None, await self._reject_unpaid_turn(runtime, user_id, item, request_id, rejection)
        result.duplicate, result.charged, result.balance = not deduction.created, (cost if deduction.created else 0), await self._balance(user_id)
        if deduction.created:
            await self._push(user_id, points_changed_event(deduction.entry, balance=result.balance))
            await self._grant_initial_makeup_card(user_id)
        return await runtime.confirm_interaction(user_id, request_id), None

    async def _reject_unpaid_turn(
        self, runtime: Any, user_id: str, item: dict[str, Any], request_id: str, rejection: Exception,
    ) -> InteractionSendResult:
        await runtime.cancel(user_id, (await runtime.request(user_id, request_id))["turn_id"])
        code = CODE_INSUFFICIENT_POINTS if isinstance(rejection, InsufficientPointsError) else (CODE_DAILY_LIMIT if isinstance(rejection, InteractionLimitError) else CODE_CONFIG_UNAVAILABLE)
        operation = await runtime.record_interaction_failure(user_id, request_id, "rejected", "none", code)
        return self._fail(user_id, str(item["id"]), request_id, code, str(rejection), item=item, operation=operation, balance=await self._balance(user_id))

    async def _grant_initial_makeup_card(self, user_id: str) -> None:
        try:
            if await gamification_call(self.makeup_card_service.ensure_initial_grant, user_id):
                await self._push(user_id, makeup_card_changed_event(await gamification_call(self.makeup_card_service.get_summary, user_id), "MONTHLY_GRANT"))
        except Exception as error:
            self.logger.warning("interaction makeup grant failed (%s)", type(error).__name__)

    async def _await_and_reconcile_turn(
        self, runtime: Any, user_id: str, item: dict[str, Any], request_id: str, attachment: str,
        existing: dict[str, Any] | None, metadata: dict[str, Any], result: InteractionSendResult, turn_id: str,
    ) -> InteractionSendResult:
        """阶段三：防抖合并等待、排程生成等待与收口/失败补偿。"""
        if not attachment and self.pending_flush_waiter is not None and existing is None:
            await self._push(user_id, {"type": "chat.typing", "payload": {"typing": True, "stage": "interaction_merge"}})
            try:
                await self.pending_flush_waiter(user_id)
            except Exception as error:
                self.logger.warning("interaction merge wait failed (%s)", type(error).__name__)
        await self._push(user_id, {"type": "chat.typing", "payload": {"typing": True, "stage": "interaction"}})
        await runtime.ready(user_id, [turn_id])
        try:
            durable = await runtime.wait(user_id, turn_id, timeout=125)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            durable = await self._recover_reliable(runtime, user_id, item, request_id, result, error)
            if durable is None:
                return result
        return await self._complete_reliable(user_id, metadata, result, durable)

    async def _recover_reliable(
        self, runtime: Any, user_id: str, item: dict[str, Any], request_id: str, result: InteractionSendResult, error: Exception,
    ) -> dict[str, Any] | None:
        self.logger.warning("interaction operation failed (%s)", type(error).__name__)
        recovered = await runtime.request(user_id, request_id)
        durable = await runtime.cancel(user_id, recovered["turn_id"]) if recovered else None
        if durable is not None:
            return durable
        charge = await gamification_call(self.points_service.find_ledger_entry, user_id, f"item_send:{user_id}:{request_id}")
        refund_amount = abs(int(charge["change_amount"])) if charge is not None else 0
        if charge is not None:
            result.refunded = await self._refund_charge(user_id, item, request_id, refund_amount)
        storage_failure = _is_storage_failure(error)
        result.ok, result.error_code = False, (CODE_STORAGE_FAILED_REFUNDED if storage_failure else CODE_AI_FAILED_REFUNDED)
        result.message = "互动失败，积分已退回" if result.refunded else ("消息保存失败，未扣积分" if charge is None else "互动失败，请联系管理员核对积分")
        result.balance, result.fallback_text = await self._balance(user_id), (DEFAULT_FALLBACK_TEXT if result.refunded else None)
        if recovered:
            refund_state = "refunded" if result.refunded else ("pending" if charge else "none")
            result.operation = await runtime.record_interaction_failure(user_id, request_id, "storage" if storage_failure else "generation", refund_state, result.error_code)
            result.merged_request_ids = [rid for rid in result.operation["requestIds"] if rid != request_id]
        if not storage_failure and result.refunded:
            self._alert(f"⚠️ 互动回复生成失败（已退款）\n物品: {item.get('id', 'unknown')}（退回 {refund_amount} 积分）")
        await self._push(user_id, {"type": "chat.typing", "payload": {"typing": False}})
        await self._push(user_id, {
            "type": "bot.error", "requestId": request_id,
            "payload": {"errorCode": result._error_code_text(), "message": result.message, **(result.operation or {"requestIds": [request_id]})},
        })
        return None

    async def _complete_reliable(
        self, user_id: str, metadata: dict[str, Any], result: InteractionSendResult, durable: dict[str, Any],
    ) -> InteractionSendResult:
        result.reply, result.message_id = durable["reply"], durable["messageId"]
        result.timer_instruction, result.attempts = durable.get("timerInstruction"), durable.get("attempts", 1)
        result.merged_request_ids = [rid for rid in durable.get("requestIds", []) if rid != result.request_id]
        try:
            await self._record_success_activity(user_id, metadata.get("business_date"), result)
        except Exception as error:
            self.logger.warning("interaction activity deferred (%s)", type(error).__name__)
        await self._push(user_id, {"type": "chat.typing", "payload": {"typing": False}})
        return result

    async def _record_success_activity(
        self, user_id: str, business_date: str | None = None, result: InteractionSendResult | None = None,
    ) -> None:
        activity = await gamification_call(
            self.points_service.record_user_activity, user_id, source=SOURCE_INTERACTION,
            today=date.fromisoformat(business_date) if business_date else None,
        )
        for entry in activity.rewards:
            await self._push(user_id, points_changed_event(entry))
        event = level_changed_event(activity.level) if activity.level is not None and activity.level.level_changed else None
        if event is not None:
            await self._push(user_id, event)
        if result is not None:
            result.rewards, result.balance, result.level_event = [dict(entry) for entry in activity.rewards], activity.balance, event

    async def reconcile_reliable(self, source: dict[str, Any]) -> None:
        """Compensate an unconfirmed durable intent after a crash, exactly once."""
        if source.get("intent") != "interaction":
            raise ValueError("reconciliation requires an interaction source")
        if source.get("completed"):
            await self._record_success_activity(source["owner"], source["metadata"].get("business_date"))
            return
        runtime = self.runtime_provider() if self.runtime_provider else None
        if runtime is None:
            raise RuntimeError("reconciliation runtime is unavailable")
        owner, request_id, item = source["owner"], source["request_id"], source["metadata"]["item"]
        charge = await gamification_call(self.points_service.find_ledger_entry, owner, f"item_send:{owner}:{request_id}")
        if charge is not None:
            amount = int(charge.get("change_amount", 0))
            if charge.get("related_item_id") != item["id"] or amount >= 0:
                raise ValueError("reconciliation charge identity is inconsistent")
            refund = await gamification_call(self.points_service.find_ledger_entry, owner, f"item_refund:{owner}:{request_id}")
            if refund is None:
                if not await self._refund_charge(owner, item, request_id, -amount):
                    raise RuntimeError("interaction refund remains unresolved")
            elif refund.get("related_item_id") != item["id"] or int(refund.get("change_amount", 0)) != -amount:
                raise ValueError("reconciliation refund identity is inconsistent")
        await runtime.cancel(owner, source["turn_id"])
        operation = await runtime.record_interaction_failure(owner, request_id, "generation", "refunded" if charge else "none")
        await self._push(owner, {
            "type": "bot.error", "requestId": request_id,
            "payload": {"errorCode": "AI_FAILED_REFUNDED" if charge else "INTERACTION_REJECTED", "message": "操作未完成，请重新发送", **operation},
        })

    async def _refund_charge(self, user_id: str, item: dict[str, Any], request_id: str, cost: int) -> bool:
        """Refund an interaction charge exactly once via the points ledger key."""
        try:
            refund = await gamification_call(
                self.points_service.refund_item, user_id=user_id, item_id=item["id"], amount=cost,
                idempotency_key=request_id, business_date=get_business_today_str(), note=f"互动失败退回（{item['name']}）",
            )
            if refund.created:
                await self._push(user_id, points_changed_event(refund.entry, balance=await self._balance(user_id)))
            return True
        except Exception as exc:
            self.logger.exception("[互动] 积分退回失败，需人工核对 (%s)", type(exc).__name__)
            self._alert(f"❗ 互动积分退回失败\n物品: {item.get('id', 'unknown')}\n金额: {cost}\n错误: {type(exc).__name__}")
            return False

    # ==================== 内部：上下文组装与后台预览（FR-7） ====================
    async def build_prompt_preview(self, user_id: str, item_id: str, attachment: str = "") -> dict[str, Any] | None:
        """返回发送给 DeepSeek 的完整 messages（供后台 `/api/v1/admin/interaction-prompt-preview` 核对）。"""
        item = await gamification_call(self.config_service.get_item, item_id)
        if not item or not item.get("is_active"):
            return None
        messages, _polluted = await self._build_messages(user_id, item, attachment=attachment)
        return {
            "itemId": item["id"], "itemName": item["name"], "costPoints": item.get("cost_points"),
            "model": os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"), "temperature": 0.8,
            "promptTemplateId": item.get("prompt_template_id"),
            "promptTemplate": await gamification_call(self.config_service.render_prompt, item),
            "attachment": attachment or None, "messageCount": len(messages), "messages": messages,
        }

    async def _build_messages(self, user_id: str, item: dict[str, Any], attachment: str = "", config: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
        history = self.state.user_chat_history.setdefault(user_id, [])
        service = ChatApplicationService(self.state, self.history_store, self.prompt_service, self.weather_service)
        _, system_content = await service.system_context(user_id)
        recent_history, polluted_tails = service.history_context(history if getattr(service, "legacy_allowed", True) else [], limit=10, after_separator=True)
        interaction_prompt = await gamification_call(self.config_service.render_prompt, item, config=config)
        attachment = (attachment or "").strip()
        pending_text = "" if attachment else self._pending_user_texts(user_id)
        pending_block = f"\n【他刚刚还说】：{pending_text}" if pending_text else ""
        anchor_prompt = (
            "【强制提醒】：保持“酷但笨拙”人设；禁止动作叙事；回复长短跟随内容。"
            "\n【注意力锚定】：只针对本次互动事件回复，不要回应历史中已结束的话题。"
            "\n【去重要求】：避免复用最近10次回复的开头词、句式骨架和结尾口头禅。"
            f"\n【禁止时间戳】：历史消息中的【时间】标记仅供你理解时间线，绝对禁止在回复中输出时间戳。{pending_block}\n\n{interaction_prompt}"
        )
        user_turn = f"（{item.get('icon', '')}{item['name']}）{attachment}" if attachment else f"（{item.get('icon', '')}{item['name']}）"
        return service.messages(system_content, recent_history, anchor_prompt, {"role": "user", "content": user_turn}), polluted_tails

    def _pending_user_texts(self, user_id: str, limit: int = 160) -> str:
        """取该用户尚未进入模型处理的输入（防抖缓冲里的文字），供预览参考。"""
        if not self.pending_text_provider:
            return ""
        try:
            texts = self.pending_text_provider(user_id) or []
        except Exception as exc:
            self.logger.warning("[互动] 读取待处理消息失败 (%s)", type(exc).__name__)
            return ""
        return " ".join(text.strip() for text in texts if text and text.strip())[-limit:].strip()

    # ==================== 内部：事件推送与脱敏告警 ====================
    async def push_event(self, user_id: str, event: dict[str, Any]) -> None:
        """对外暴露的事件推送入口（补签、定时任务等复用同一条 WS 通道）。"""
        await self._push(user_id, event)

    async def _push(self, user_id: str, event: dict[str, Any]) -> None:
        if event.get("type") == "bot.error":
            event.setdefault("payload", {}).setdefault("timestamp", int(time.time() * 1000))
        try:
            await self.broadcast_json(user_id, event)
        except Exception as exc:
            self.logger.warning("[互动] 推送事件失败 (%s)", type(exc).__name__)

    def _alert(self, text: str) -> None:
        if not self.alert_sender:
            return
        try:
            self.alert_sender(text)
        except Exception as exc:
            self.logger.warning("[互动] 飞书告警发送失败 (%s)", type(exc).__name__)
