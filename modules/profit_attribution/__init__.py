"""A5 模块入口。"""

from __future__ import annotations

from core.agents.base import AgentMeta, FailurePolicy
from core.agents.registry import register_agent
from modules.profit_attribution.agent import ProfitAttributionAgent
from modules.profit_attribution.tools import register as register_tools

TOOL_NAMES = [
    "get_profit_books",
    "calc_profit_attribution",
    "get_channel_contribution",
    "get_rate_bridge",
    "get_expense_composition",
    "get_period_state",
]

META = AgentMeta(
    name="profit_attribution",
    version="1.0.0",
    purpose="利润异常归因：六因素精确拆解、渠道与费率对比、核查建议（只读，不改账）",
    allowed_tools=TOOL_NAMES,
    factory=lambda llm: ProfitAttributionAgent(llm),
    enabled=True,
    phase="MVP",
    # 面板嵌在「利润报表」页里（前端路由 f8），不单开一页：
    # 归因回答的是"这张表为什么长这样"，离开报表就没有锚点。
    # 这里的 page 要与实际落点一致，否则助手给用户指的说明是另一页的。
    page="f8",
    prompt_version="v1",
    # 没有写动作，所以不需要审批链上的 hitl_policy。
    # 保留空列表是刻意的：将来真有人给它加写工具，这里必须先补策略才能上线，
    # 空列表比一条形式上的策略更能拦住这件事。
    hitl_policy=[],
    failure_policy=FailurePolicy(timeout_ms=8000, retries=2, on_llm_down="degrade"),
)


def register() -> None:
    register_tools()
    register_agent(META)
