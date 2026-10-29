"""A1 模块入口：注册工具与 Agent。新增模块照抄这个结构即可，不改 core。"""

from __future__ import annotations

from core.agents.base import AgentMeta, FailurePolicy, HitlPolicy
from core.agents.registry import register_agent
from modules.inventory_risk.agent import InventoryRiskAgent
from modules.inventory_risk.tools import register as register_tools

TOOL_NAMES = [
    "get_inventory_position",
    "get_sales_velocity",
    "get_inbound_orders",
    "get_supplier_leadtime",
    "get_promotion_plan",
    "calc_coverage_days",
    "calc_net_requirement",
    "simulate_daily_balance",
    "compare_sourcing_options",
    "search_replenishment_policy",
    "draft_purchase_request",
]

META = AgentMeta(
    name="inventory_risk",
    version="1.0.0",
    purpose="补货与库存风险：覆盖天数、逐日 B(t)、净需求、方案对比、采购草稿",
    allowed_tools=TOOL_NAMES,
    factory=lambda llm: InventoryRiskAgent(llm),
    enabled=True,
    phase="MVP",
    page="P2",
    prompt_version="v1",
    hitl_policy=[
        HitlPolicy(action_type="purchase_request", amount_threshold=0, approver_role="approver"),
    ],
    failure_policy=FailurePolicy(timeout_ms=8000, retries=2, on_llm_down="degrade"),
)


def register() -> None:
    register_tools()
    register_agent(META)
