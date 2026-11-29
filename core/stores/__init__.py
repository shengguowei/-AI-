"""店铺域：注册表、授权与同步。

放在 `core/` 而不是 `apps/api/` 的原因与其它域一致：授权编排与同步写数会被
路由层、脚本层（回填/巡检）同时调用，写在路由里就只能从路由导入。
"""

from __future__ import annotations

from core.stores.service import (
    AUTH_STATUS,
    PLATFORM_LABELS,
    PLATFORMS,
    list_stores,
    platform_spec,
    summarize,
)

__all__ = [
    "AUTH_STATUS",
    "PLATFORMS",
    "PLATFORM_LABELS",
    "list_stores",
    "platform_spec",
    "summarize",
]
