"""Versioned persona. Legacy scene endpoints cannot invent current activities."""
from __future__ import annotations

from typing import Any

from services.chat.public_policy import PERSONA, PERSONA_VERSION, RELATIONSHIP_VERSION
from services.security.permission_guard import PermissionGuard


class PromptService:
    def __init__(self, client: Any, memory_service: Any, notify_owner: Any, scene_cache: dict[Any, Any], user_memo: Any, logger: Any):
        self.client = client
        self.memory_service = memory_service
        self.notify_owner = notify_owner
        self.scene_cache = scene_cache
        self.user_memo = user_memo
        self.logger = logger
        self.permission_guard = getattr(memory_service, "permission_guard", None) or PermissionGuard(getattr(memory_service, "base_dir", None))

    def invalidate_scene(self, user_id: Any):
        self.scene_cache.pop(user_id, None)
        self.scene_cache.pop(str(user_id), None)

    async def generate_scene(self, user_id: Any):
        # Old schedulers/admin endpoints cannot invent an unrecorded activity.
        self.permission_guard.owner_context_allowed(user_id)
        self.invalidate_scene(user_id)
        return ""

    async def get_random_scene(self, user_id: Any):
        return await self.generate_scene(user_id)

    async def refresh_scene(self, user_id: Any):
        return await self.generate_scene(user_id)

    async def get_system_prompt(self, user_id: Any, *, allow_private_context: bool = True):
        self.permission_guard.owner_context_allowed(user_id)
        self.invalidate_scene(user_id)
        # Unmapped legacy profile/memo/scene prose is not qualified evidence.
        return (f"persona_version={PERSONA_VERSION}\nrelationship_version={RELATIONSHIP_VERSION}\n{PERSONA}\n"
                "用户事实、官方剧情和原创日常仅使用本轮提供的获准来源。缺少依据时自然接话或简短澄清。\n"
                "当用户要求在具体北京时间设置提醒时，先用立希口吻简短答应，再在回复最末尾附带隐藏系统标签 [[TIMER:HH:MM|提醒语]]（HH:MM 为 24 小时制北京时间）；该标签会被系统自动截取并生效，用户看不到，绝不要提及格式或让用户自己输入。未附带该标签时不得声称已设置成功。")
