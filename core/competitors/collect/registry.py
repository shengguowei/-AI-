"""采集器注册表与开关。

默认值必须是**最保守的那一个**：不配 `COMPETITOR_COLLECTORS` 时只有 `manual_csv` 可用。
即使哪天有人把抓取实现合并进来，也要显式改一行配置才会跑起来——这不是防自己人，
是防"哪天顺手部署了 master"。采集违规的代价（封号、法务）落在业务侧，不在代码里。
"""

from __future__ import annotations

from typing import Any

from core.competitors.collect.base import (
    COLLECTOR_UNCONFIGURED,
    Collector,
    CollectorHealth,
    CollectRequest,
    CollectResult,
    collect_checked,
)
from core.competitors.collect.keepa_api import KeepaApiCollector
from core.competitors.collect.manual_csv import ManualCsvCollector
from core.competitors.collect.stubs import HttpApiCollector, RpaCollector
from core.config import get_settings
from core.errors import collect_disabled, invalid_argument

# 注册顺序即展示顺序：把"现在真能用"的排第一，读的人第一眼就看见默认选项。
COLLECTORS: dict[str, type[Collector]] = {
    "manual_csv": ManualCsvCollector,
    "keepa_api": KeepaApiCollector,
    "http_api": HttpApiCollector,
    "rpa": RpaCollector,
}


def known() -> tuple[str, ...]:
    """仓库里注册了哪些适配器（与是否启用无关）。"""
    return tuple(COLLECTORS)


def configured() -> tuple[str, ...]:
    """这份部署启用了哪些（读 `COMPETITOR_COLLECTORS`，默认只有 manual_csv）。"""
    return tuple(get_settings().competitor_collectors)


def enabled(name: str) -> bool:
    """未注册的名字一律视为未启用：配置写错时不"就近猜一个"，直接不干活。"""
    return name in COLLECTORS and name in configured()


def build(name: str, **options: Any) -> Collector:
    """构造适配器。**这里是开关的唯一入口**，不要在别处直接 `ManualCsvCollector(...)`。

    未知名字是 400（配置/调用方写错），未启用是 501（这份部署没开这个能力）——
    两者混成一个码，排障时就分不清"配错了"还是"没开"。
    """
    cls = COLLECTORS.get(name)
    if cls is None:
        raise invalid_argument(
            f"未知采集器 {name}", rule="COMP-COLLECT-UNKNOWN", known=list(COLLECTORS)
        )
    if not enabled(name):
        raise collect_disabled(name, configured())
    return cls(**options)


def collect(collector: Collector, request: CollectRequest) -> CollectResult:
    """取数并校验契约。业务代码请走这个，不要直接调 `collector.collect()`。"""
    return collect_checked(collector, request)


def probe_all() -> list[CollectorHealth]:
    """探活全表，给运维/面板用。

    未启用的也列出来（带 unconfigured 说明）："有这个能力但没开"与"压根没有这个能力"
    在排障时是完全不同的结论，只列启用的那些等于把前者藏起来。
    """
    health: list[CollectorHealth] = []
    for name, cls in COLLECTORS.items():
        if not enabled(name):
            health.append(
                CollectorHealth(
                    name=name,
                    status=COLLECTOR_UNCONFIGURED,
                    detail="未在 COMPETITOR_COLLECTORS 中启用",
                    requires_network=bool(getattr(cls, "requires_network", False)),
                )
            )
            continue
        health.append(cls().probe())
    return health
