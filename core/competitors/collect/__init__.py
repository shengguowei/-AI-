"""竞品采集端口（P1a）与采集作业（P1b-2）。

只出接口不出实现：`manual_csv` 与 `keepa_api`（需配凭据）可用，`http_api` / `rpa` 是桩
（调用返回 501）。`comp_snapshot.source` 记的就是采集器的 `name`，所以"数据从哪来"永远可查。

分层：`base` 只有形状与契约（无库无网），`registry` 管开关与构造，
`manual_csv` / `keepa_api` / `stubs` 是适配器，`ingest` 是"导入路径 → 端口 → 库"的桥，
`jobs` 是"定时作业 → 端口 → 库"的执行器。两个调用方共用同一个端口，所以换采集器
对它们都是零改动。

`ingest` 与 `jobs` 的提交粒度**故意不同**：导入是一个文件一份意图，整批；作业是每只
竞品一次外部调用，逐目标隔离（理由写在 `jobs` 的模块注释第 2 条）。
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
