"""对外接口的虚拟实现层。

**目标不是"再造一套假数据"**，而是先把接口的形状固定下来：当真实系统
（WMS / OMS / ERP / TMS / SCM、平台订单、物流轨迹、银行流水）接进来时，
只替换实现，调用方一行不改。

所以这里刻意保留真实接口该有的全部特性：

- **有延迟**：调用方不能默认"取数不花钱"，否则真实接口一接上来就超时；
- **会失败**：可以按比例注入故障，用来验证熔断与降级路径真的能走通；
- **带来源**：每次返回都带 `source_system` / `as_of` / `quality_flag`，
  任何一路数都要能回答"这是哪来的、什么时候的、全不全"；
- **有契约版本**：接口变更时能查到换掉的是哪个版本，而不是靠回忆。

`kind` 是给运维看的：`virtual` 表示当前是仿真实现，`real` 表示已接真实系统。
`ADAPTER_MODE=live` 且没有真实实现时，`get_adapter` 会明确报错，**不会静默回落到仿真**——
静默回落最危险的地方在于：页面一切正常，数字却全是假的，而且没人会去查。
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from core.errors import tool_unavailable


@dataclass(frozen=True)
class IntegrationSpec:
    """一个外部系统的接口契约。方法清单就是"调用方被允许依赖的部分"。"""

    name: str
    label: str
    system: str
    methods: tuple[str, ...]
    contract_version: str = "1.0"
    notes: str = ""


SPECS: tuple[IntegrationSpec, ...] = (
    IntegrationSpec(
        name="wms",
        label="仓库管理系统",
        system="WMS",
        methods=("get_stock", "get_batches", "get_bins", "get_count_result", "get_operation_logs"),
        notes="库存四量、批次、库位、盘点结果与扫码日志。真实实现接 WMS OpenAPI 或中间库。",
    ),
    IntegrationSpec(
        name="oms",
        label="订单管理系统",
        system="OMS",
        methods=("get_reservations", "get_order_lines", "get_fulfillment_status", "get_sync_logs"),
        notes="订单行、预留、履约状态与平台同步回执。真实实现接各平台 OpenAPI。",
    ),
    IntegrationSpec(
        name="erp",
        label="企业资源计划",
        system="ERP",
        methods=("get_product", "get_cost", "get_purchase_orders", "get_approval_threshold"),
        notes="商品主数据、成本、采购单与审批额度。真实实现接 ERP 数据库视图或 API。",
    ),
    IntegrationSpec(
        name="tms",
        label="运输管理系统",
        system="TMS",
        methods=("get_shipments", "get_eta", "get_exceptions"),
        notes="运单、ETA 与运输异常。真实实现接货代/承运商轨迹接口。",
    ),
    IntegrationSpec(
        name="scm",
        label="供应链协同",
        system="SCM",
        methods=("get_leadtime", "get_capacity"),
        notes="供应商交期与产能。真实实现接供应商协同平台。",
    ),
    IntegrationSpec(
        name="bi",
        label="经营指标库",
        system="BI",
        methods=("get_metric",),
        notes="外部指标口径（如平台后台的流量与转化），只读。",
    ),
)

SPEC_BY_NAME: dict[str, IntegrationSpec] = {spec.name: spec for spec in SPECS}


@dataclass
class CallStats:
    calls: int = 0
    failures: int = 0
    total_ms: float = 0.0
    last_call_at: str | None = None
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "failures": self.failures,
            "avg_ms": round(self.total_ms / self.calls, 2) if self.calls else 0.0,
            "last_call_at": self.last_call_at,
            "last_error": self.last_error,
        }


class Instrumented:
    """给任意适配器套一层"真实世界"：延迟、故障、计数。

    用代理而不是改基类，是因为这些行为属于**运维关注点**，不该混进业务实现里。
    换真实适配器时，这层照样能套——它只管调用形状，不关心底层是仿真还是 HTTP。
    """

    kind = "virtual"

    def __init__(self, spec: IntegrationSpec, inner: Any, latency_ms: int = 0, failure_rate: float = 0.0) -> None:
        self._spec = spec
        self._inner = inner
        self.latency_ms = latency_ms
        self.failure_rate = failure_rate
        self.stats = CallStats()
        # 记录最近若干次调用，供"这个接口到底有没有被用过"这种问题现场取证
        self.recent: list[dict[str, Any]] = []

    # 非下划线属性走正常查找；下划线属性（_spec/_inner）不存在时直接抛，
    # 避免 __getattr__ 里访问 self._spec 造成无限递归。
    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        inner = self.__dict__.get("_inner")
        if inner is None:
            raise AttributeError(name)
        attr = getattr(inner, name)
        if callable(attr) and name in self._spec.methods:
            return self._instrument(name, attr)
        return attr

    @property
    def name(self) -> str:
        return self._spec.name

    @property
    def mode(self) -> str:
        return getattr(self._inner, "mode", "virtual")

    def health(self):
        base = self._inner.health()
        failed = self.stats.failures
        detail = base.detail or ""
        if failed:
            detail = f"{detail}（累计失败 {failed} 次）".strip()
        return base.model_copy(update={"mode": self.mode, "detail": detail})

    def _instrument(self, method: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.stats.calls += 1
            started = time.perf_counter()
            try:
                if self.latency_ms:
                    time.sleep(self.latency_ms / 1000)
                if self.failure_rate > 0 and random.random() < self.failure_rate:
                    raise tool_unavailable(
                        f"adapter:{self._spec.name}", f"虚拟接口注入故障：{method}"
                    )
                return fn(*args, **kwargs)
            except Exception as exc:
                self.stats.failures += 1
                self.stats.last_error = f"{method}: {exc}"[:200]
                raise
            finally:
                elapsed = (time.perf_counter() - started) * 1000
                self.stats.total_ms += elapsed
                self.stats.last_call_at = datetime.now(UTC).isoformat()
                self.recent.append({"method": method, "ms": round(elapsed, 2), "at": self.stats.last_call_at})
                del self.recent[:-20]

        return wrapper

    def describe(self) -> dict[str, Any]:
        return {
            "name": self._spec.name,
            "label": self._spec.label,
            "system": self._spec.system,
            "kind": self.kind,
            "mode": self.mode,
            "contract_version": self._spec.contract_version,
            "methods": list(self._spec.methods),
            "notes": self._spec.notes,
            "latency_ms": self.latency_ms,
            "failure_rate": self.failure_rate,
            "stats": self.stats.to_dict(),
            "recent_calls": list(self.recent[-5:]),
        }


_REGISTRY: dict[str, Instrumented] = {}


def wrap(name: str, adapter: Any, *, latency_ms: int = 0, failure_rate: float = 0.0) -> Any:
    """把适配器包成虚拟接口并登记。未知名字原样返回（不阻断旧路径）。"""
    spec = SPEC_BY_NAME.get(name)
    if spec is None:
        return adapter
    instrumented = Instrumented(spec, adapter, latency_ms=latency_ms, failure_rate=failure_rate)
    _REGISTRY[name] = instrumented
    return instrumented


def get(name: str) -> Instrumented | None:
    return _REGISTRY.get(name)


def items() -> list[dict[str, Any]]:
    return [item.describe() for item in _REGISTRY.values()]


def summary() -> dict[str, Any]:
    rows = items()
    return {
        "total": len(rows),
        "virtual": sum(1 for row in rows if row["kind"] == "virtual"),
        "real": sum(1 for row in rows if row["kind"] == "real"),
        "calls": sum(row["stats"]["calls"] for row in rows),
        "failures": sum(row["stats"]["failures"] for row in rows),
        "contract_versions": sorted({row["contract_version"] for row in rows}),
    }


def set_fault(name: str, *, latency_ms: int | None = None, failure_rate: float | None = None) -> dict[str, Any]:
    target = _REGISTRY.get(name)
    if target is None:
        raise tool_unavailable(f"adapter:{name}", "未注册该虚拟接口")
    if latency_ms is not None:
        target.latency_ms = max(0, min(int(latency_ms), 30_000))
    if failure_rate is not None:
        target.failure_rate = max(0.0, min(float(failure_rate), 1.0))
    return target.describe()


def reset_stats(name: str | None = None) -> None:
    targets = [t for t in _REGISTRY.values() if name is None or t.name == name]
    for target in targets:
        target.stats = CallStats()
        target.recent.clear()


def clear() -> None:
    _REGISTRY.clear()
