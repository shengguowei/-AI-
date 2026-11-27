"""把内部指标渲染成 Prometheus 文本格式。

为什么要有这一层：指标原先只存在自己的 SQLite 里，靠管理 API 读——**没有出口**
就等于"机器挂了没人知道，除非有人刚好打开控制台"。值班不该建立在"有人盯着"上。

口径约定：
- 窗口型指标（近 N 分钟的计数/分位）名字里带 `_window_`，值来自 `summary()` 的聚合。
  它们**不是**累计计数器，不能对它们套 `rate()`。显式写进名字，是为了让抓取端
  的人一眼看出语义，而不是抓回去之后才发现"这个 counter 会掉"。
- 进程型指标（up、队列深度）是真正的 gauge。
"""

from __future__ import annotations

import hmac
from typing import Any

from sqlalchemy.orm import Session

from core.obs import metrics

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def authorized(expected: str, supplied: str) -> bool:
    """抓取鉴权。`expected` 为空表示不校验（只适合同机/内网部署）。

    单独抽出来是为了能被直接测试：这条判断写在路由闭包里时，只能靠"起一个 app、
    改全局配置"来验证，改一次配置就污染整个测试会话。
    """
    if not expected:
        return True
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _line(name: str, labels: dict[str, Any] | None, value: float | int) -> str:
    if labels:
        body = ",".join(f'{k}="{_escape(str(v))}"' for k, v in labels.items())
        return f"{name}{{{body}}} {value}"
    return f"{name} {value}"


def _family(lines: list[str], name: str, kind: str, help_text: str) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {kind}")


def render(session: Session, *, window_minutes: int = 60) -> str:
    """返回文本响应体。窗口由调用方决定，默认与 /observability/summary 一致。"""
    data = metrics.summary(session, window_minutes=window_minutes)
    window = f"{window_minutes}m"
    lines: list[str] = []

    runs = data["runs"]
    _family(lines, "wh_agent_runs_window_total", "gauge", "近 N 分钟内的 Agent 运行数（窗口值，不是累计计数器）")
    lines.append(_line("wh_agent_runs_window_total", {"window": window, "status": "succeeded"}, runs["succeeded"]))
    lines.append(_line("wh_agent_runs_window_total", {"window": window, "status": "failed"}, runs["failed"]))
    # 降级单列：它是"能力受损但可用"，混进 failed 会让成功率长期难看，运维就会习惯性忽略它
    lines.append(_line("wh_agent_runs_window_total", {"window": window, "status": "degraded"}, runs["degraded"]))

    _family(lines, "wh_agent_run_duration_ms", "gauge", "Agent 运行时长的分位（窗口值）")
    for quantile, key in (("0.5", "p50_ms"), ("0.95", "p95_ms"), ("0.99", "p99_ms")):
        lines.append(_line("wh_agent_run_duration_ms", {"window": window, "quantile": quantile}, runs[key]))

    tools = data["tools"]
    _family(lines, "wh_tool_calls_window_total", "gauge", "近 N 分钟的工具调用数与其失败数")
    lines.append(_line("wh_tool_calls_window_total", {"window": window, "result": "ok"}, max(tools["total"] - tools["failed"], 0)))
    lines.append(_line("wh_tool_calls_window_total", {"window": window, "result": "failed"}, tools["failed"]))

    approvals = data["approvals"]
    _family(lines, "wh_approvals_pending", "gauge", "待处理审批数")
    lines.append(_line("wh_approvals_pending", None, approvals["pending"]))
    _family(lines, "wh_approvals_overdue", "gauge", "已超期未处理的审批数")
    lines.append(_line("wh_approvals_overdue", None, approvals["overdue"]))

    alerts = data["alerts"]
    _family(lines, "wh_alerts_open", "gauge", "未关闭告警数，按严重度分组")
    for severity in ("critical", "warning", "info"):
        lines.append(_line("wh_alerts_open", {"severity": severity}, alerts["by_severity"].get(severity, 0)))

    saturation = data["saturation"]
    _family(lines, "wh_queued_runs", "gauge", "排队中或运行中的 Agent 运行数（饱和度）")
    lines.append(_line("wh_queued_runs", None, saturation["queued_runs"]))
    _family(lines, "wh_unactioned_suggestions", "gauge", "AI 建议了但没人处理的条数")
    lines.append(_line("wh_unactioned_suggestions", None, saturation["unactioned_suggestions"]))

    _family(lines, "wh_up", "gauge", "本进程存活（抓取成功即为 1）")
    lines.append(_line("wh_up", None, 1))

    return "\n".join(lines) + "\n"
