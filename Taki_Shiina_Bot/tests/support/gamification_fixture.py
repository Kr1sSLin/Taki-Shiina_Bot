"""互动积分/等级体系测试夹具：在临时目录里装配一整套服务（含 Fake DeepSeek 与可靠运行时）。"""

from __future__ import annotations

import base64
import logging
import os
import sys
import tempfile
from datetime import date
from types import SimpleNamespace
from typing import Any

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
TESTS_DIR = os.path.dirname(CURRENT_DIR)
PACKAGE_ROOT = os.path.dirname(TESTS_DIR)
for _path in (PACKAGE_ROOT, TESTS_DIR, CURRENT_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from core.app_state import AppState  # noqa: E402
from services.gamification.interaction_handler import InteractionHandler, parse_timer_instruction  # noqa: E402
from services.gamification.points_jobs import PointsJobs  # noqa: E402
from support.runtime_fixture import checker_response  # noqa: E402
from services.chat.chat_runtime import ChatRuntime  # noqa: E402
from services.chat_store.domain_cipher import DomainCipher  # noqa: E402
from services.gamification.gamification_service import GamificationService  # noqa: E402
from services.reliable_chat_store import ReliableChatStore  # noqa: E402
from services.chat.text_generation import TextGenerator  # noqa: E402

TEST_USER = "test-user"
TEST_KEY = base64.urlsafe_b64encode(b"1" * 32).decode("utf-8").rstrip("=")


def setup_crypto_env() -> None:
    os.environ["DATA_ENC_KEY"] = TEST_KEY
    os.environ["DATA_AUTO_MIGRATE"] = "0"
    os.environ["DATA_BACKUP_ON_MIGRATE"] = "0"


# ==================== Fake 外部依赖 ====================

class FakeCompletions:
    def __init__(self, outcomes: list[Any]):
        # outcomes 元素为字符串（成功）或异常实例（失败）
        self.outcomes = list(outcomes)
        self.calls = 0
        self.recorded_messages: list[Any] = []

    async def create(self, **kwargs):
        checked = checker_response(kwargs)
        if checked is not None:
            return checked
        self.calls += 1
        self.recorded_messages.append(kwargs.get("messages"))
        if not self.outcomes:
            raise RuntimeError("no_more_outcomes")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=outcome))],
            usage=None,
        )


class FakeDeepSeekClient:
    def __init__(self, outcomes: list[Any] | None = None):
        self.completions = FakeCompletions(outcomes or [])
        self.chat = SimpleNamespace(completions=self.completions)


class FakeWeatherService:
    async def get_weather_str(self, force: bool = True):
        return "【天气】：晴"


class FakePromptService:
    permission_guard = SimpleNamespace(owner_context_allowed=lambda owner: True)

    async def get_system_prompt(self, user_id: str, *, allow_private_context=True):
        return "【人设】：椎名立希"


class FakeHistoryStore:
    def __init__(self):
        self.save_count = 0

    def save(self, _data):
        self.save_count += 1


class _TestChatRuntime(ChatRuntime):
    async def wait(self, owner: str, turn_id: str, *, timeout: float = 125) -> dict[str, Any]:
        result = await super().wait(owner, turn_id, timeout=timeout)
        while any([await worker.run_once() for worker in self.workers]):
            pass
        return result


class Rig:
    """一整套服务 + 可靠运行时 + 事件收集器。"""

    def __init__(
        self,
        tmp_dir: str,
        ai_outcomes: list[Any] | None = None,
        retry_rules: dict | None = None,
        pending_text_provider=None,
        pending_flush_waiter=None,
    ):
        self.tmp_dir = tmp_dir
        self.logger = logging.getLogger("test-gamification")
        self.logger.addHandler(logging.NullHandler())
        self.gamification = GamificationService(
            base_dir=tmp_dir, logger=self.logger, default_user_id=TEST_USER
        )
        if retry_rules:
            self.gamification.config.update_sections(
                {"points_rules": {**self.gamification.config.get_points_rules(), "deepseek_retry": retry_rules}}
            )

        self.events: list[tuple[str, dict]] = []
        self.timeline: list[dict] = []
        self.alerts: list[str] = []
        self.client = FakeDeepSeekClient(ai_outcomes)
        self.state = AppState(history_file=os.path.join(tmp_dir, "chat_history.json"))
        self.history_store = FakeHistoryStore()
        self.prompt_service = FakePromptService()
        self.weather_service = FakeWeatherService()

        self.store = ReliableChatStore(
            os.path.join(tmp_dir, "foundation.sqlite3"), DomainCipher(b"r" * 32)
        )
        self.generator = TextGenerator(
            self.state,
            self.history_store,
            self.prompt_service,
            self.weather_service,
            self.client,
            parse_timer_instruction,
            interaction_retry_provider=lambda: self.gamification.config.get_points_rules().get("deepseek_retry", {}),
        )

        async def _extract(_text: str) -> list[dict[str, Any]]:
            return []

        self.runtime = _TestChatRuntime(
            self.store, self.generator, _extract, self._deliver_reliable, poll_interval=0.005
        )
        for worker in self.runtime.workers:
            worker.retry_delay = 0

        self.handler = InteractionHandler(
            config_service=self.gamification.config,
            points_service=self.gamification.points,
            makeup_card_service=self.gamification.makeup,
            level_service=self.gamification.level,
            client=self.client,
            prompt_service=self.prompt_service,
            weather_service=self.weather_service,
            state=self.state,
            history_store=self.history_store,
            append_timeline=self._append_timeline,
            broadcast_json=self._broadcast,
            pending_text_provider=pending_text_provider,
            pending_flush_waiter=pending_flush_waiter,
            logger=self.logger,
            alert_sender=self.alerts.append,
            runtime_provider=lambda: self.runtime,
        )
        self.runtime.configure_interactions(self.handler.reconcile_reliable)
        self.gamification.interaction = self.handler
        self.jobs = PointsJobs(
            gamification=self.gamification,
            logger=self.logger,
            broadcast_json=self._broadcast,
            alert_sender=self.alerts.append,
        )

    async def _deliver_reliable(self, delivery: dict[str, Any]) -> None:
        if delivery.get("target") != "chat":
            return
        result = delivery["result"]
        payload: dict[str, Any] = {
            "delta": "",
            "done": True,
            "messageId": result["messageId"],
            "finalContent": result["reply"],
            "timestamp": result["timestamp"],
            "requestIds": result["requestIds"],
            "contentType": result.get("contentType", "text"),
            "modelProvider": "deepseek",
            "eventId": result["eventId"],
            "deliveryId": result["deliveryId"],
            **result.get("interaction", {}),
        }
        if result.get("interaction"):
            gift = result["interaction"]
            payload.update(
                {
                    "messageKind": "interaction",
                    "interactionItemId": gift.get("itemId"),
                    "interactionItemName": gift.get("itemName"),
                    "interactionItemIcon": gift.get("itemIcon"),
                }
            )
        if "timerInstruction" in result:
            payload["timerInstruction"] = result["timerInstruction"]
        event: dict[str, Any] = {"type": "chat.reply.stream", "payload": payload}
        if result.get("requestIds"):
            event["requestId"] = result["requestIds"][-1]
        await self._broadcast(delivery["owner"], event)

    async def _broadcast(self, user_id: str, event: dict):
        self.events.append((user_id, event))

    async def _append_timeline(self, items: list[dict]):
        self.timeline.extend(items)

    # ---------- 便捷访问 ----------
    @property
    def points(self):
        return self.gamification.points

    @property
    def level(self):
        return self.gamification.level

    @property
    def makeup(self):
        return self.gamification.makeup

    def event_types(self) -> list[str]:
        return [event.get("type") for _user, event in self.events]

    def events_of(self, event_type: str) -> list[dict]:
        return [event for _user, event in self.events if event.get("type") == event_type]

    def ledger(self, user_id: str = TEST_USER) -> list[dict]:
        return self.points.get_history(user_id, page=1, page_size=100)["items"]


def make_rig(
    ai_outcomes: list[Any] | None = None,
    retry_rules: dict | None = None,
    pending_text_provider=None,
    pending_flush_waiter=None,
):
    """返回 (tmp_dir, rig)；调用方需在 with 语句中持有 tmp_dir 生命周期。"""
    tmp = tempfile.TemporaryDirectory()
    setup_crypto_env()
    rig = Rig(
        tmp.name,
        ai_outcomes=ai_outcomes,
        retry_rules=retry_rules,
        pending_text_provider=pending_text_provider,
        pending_flush_waiter=pending_flush_waiter,
    )
    return tmp, rig


def d(text: str) -> date:
    return date.fromisoformat(text)
