"""虚拟接口层。"""

from core.integrations.registry import (
    SPEC_BY_NAME,
    SPECS,
    Instrumented,
    IntegrationSpec,
    clear,
    get,
    items,
    reset_stats,
    set_fault,
    summary,
    wrap,
)

__all__ = [
    "SPECS",
    "SPEC_BY_NAME",
    "Instrumented",
    "IntegrationSpec",
    "clear",
    "get",
    "items",
    "reset_stats",
    "set_fault",
    "summary",
    "wrap",
]
