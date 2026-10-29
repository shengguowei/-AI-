"""扩展性验收用假模块：只加适配器占位、一个工具、一个 Agent，不改 core。

验收方式（见 06 任务卡 T-085）：
    git diff core/ --stat   # 必须为空
    curl /api/v1/agents  # 能看到 inbound_forecast（enabled=false，返回 503）
"""

from __future__ import annotations

from core.agents.base import AgentMeta, BaseAgent, FailurePolicy
from core.agents.output import AgentOutput
from core.agents.registry import register_agent
from core.tools.registry import register_tool
from core.tools.spec import SourceMeta, ToolSpec


def _forecast_placeholder(ctx, sku: str) -> tuple[dict, SourceMeta]:
    return (
        {"sku": sku, "forecast": None, "note": "Phase 4 接入预测模块后实现，本模块只做注册演示"},
        SourceMeta(
            source_system="forecast:stub",
            snapshot_version=ctx.snapshot_version,
            as_of=ctx.clock.now(),
            quality_flag="missing",
        ),
    )


class InboundForecastAgent(BaseAgent):
    name = "inbound_forecast"
    version = "0.0.1"
    purpose = "到货预测（占位，未启用）"

    def run(self, ctx, tools, request) -> AgentOutput:  # type: ignore[override]
        raise NotImplementedError("Phase 4 实现")


META = AgentMeta(
    name="inbound_forecast",
    version="0.0.1",
    purpose="到货预测（占位模块，用于验证「只加不改」的扩展方式）",
    allowed_tools=["forecast_inbound"],
    factory=lambda llm: InboundForecastAgent(llm),
    enabled=False,
    phase="Phase 4",
    page="—",
    failure_policy=FailurePolicy(timeout_ms=3000, retries=0),
)


def register() -> None:
    register_tool(
        ToolSpec(
            name="forecast_inbound",
            type="query",
            domain="inbound",
            handler=_forecast_placeholder,
            description="到货预测（占位）",
            agent="inbound_forecast",
        )
    )
    register_agent(META)
