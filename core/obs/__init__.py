"""可观测性：调用链（span）、指标（metric）、告警（alert）。

设计取舍：
- 不引入 OpenTelemetry/Jaeger，避免为演示系统拉一整套后端；但**接口按 OTel 概念建模**
  （trace_id / span_id / parent_span_id / kind / status / attributes），后续接真实
  exporter 时只需加一个 Sink，不用改埋点。
- 写入一律走同一个 Session，与业务同事务；这样补偿、回滚时不会留下孤儿 span。
- 中间件这类无业务事务的场景用 `safe_*` 变体：单独短事务 + 吞异常，绝不能因为
  监控写失败把正常请求打挂。
"""

from core.obs.alerts import ack_alert, close_alert, list_alerts, raise_alert
from core.obs.metrics import record_metric, timeseries
from core.obs.tracer import record_span, span_tree

__all__ = [
    "ack_alert",
    "close_alert",
    "list_alerts",
    "raise_alert",
    "record_metric",
    "timeseries",
    "record_span",
    "span_tree",
]
