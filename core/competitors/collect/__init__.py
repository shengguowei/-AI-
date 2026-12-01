"""竞品采集端口（P1a）。

只出接口不出实现：`manual_csv` 与 `keepa_api`（需配凭据）可用，`http_api` / `rpa` 是桩
（调用返回 501）。`comp_snapshot.source` 记的就是采集器的 `name`，所以"数据从哪来"永远可查。

分层：`base` 只有形状与契约（无库无网），`registry` 管开关与构造，
`manual_csv` / `keepa_api` / `stubs` 是适配器，`ingest` 是唯一认识数据库的那一层。
"""

from core.competitors.collect.base import (
    COLLECTOR_DEGRADED,
    COLLECTOR_OK,
    COLLECTOR_UNCONFIGURED,
    CollectArtifact,
    Collector,
    CollectorHealth,
    CollectRequest,
    CollectResult,
    RawCapture,
    collect_checked,
    contract_problems,
)

__all__ = [
    "COLLECTOR_DEGRADED",
    "COLLECTOR_OK",
    "COLLECTOR_UNCONFIGURED",
    "CollectArtifact",
    "CollectRequest",
    "CollectResult",
    "Collector",
    "CollectorHealth",
    "RawCapture",
    "collect_checked",
    "contract_problems",
]
