"""Lazy router exports for api.v1 without import-time side effects."""

from __future__ import annotations

from importlib import import_module
from typing import Any

_LAZY_ROUTERS: dict[str, str] = {
    "admin_router": "api.v1.admin",
    "interaction_router": "api.v1.interaction",
    "level_router": "api.v1.level",
    "points_router": "api.v1.points",
}


def __getattr__(name: str) -> Any:
    target = _LAZY_ROUTERS.get(name)
    if target is not None:
        router = import_module(target).router
        globals()[name] = router
        return router
    raise AttributeError(name)
