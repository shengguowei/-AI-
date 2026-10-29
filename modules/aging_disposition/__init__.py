"""A3 模块入口。"""

from __future__ import annotations

from core.agents.base import AgentMeta, FailurePolicy, HitlPolicy
from core.agents.registry import register_agent
from modules.aging_disposition.agent import AgingDispositionAgent
from modules.aging_disposition.tools import register as register_tools

TOOL_NAMES = [
    "get_batch_aging",
    "get_sellable_status",
    "get_demand_signal",
    "get_listing_status",
    "get_return_reasons",
    "calc_aging_buckets",
    "calc_holding_cost",
    "simulate_disposition",
    "search_disposition_policy",
    "draft_action_ticket",
    "draft_transfer_request",
]

META = AgentMeta(
    name="aging_disposition",
    version="1.0.0",
    purpose="库龄与滞销：矩阵、交叉分组、净回收比较、处置草稿",
    allowed_tools=TOOL_NAMES,
    factory=lambda llm: AgingDispositionAgent(llm),
    enabled=True,
    phase="MVP",
    page="P4",
    prompt_version="v1",
    hitl_policy=[
        HitlPolicy(action_type="transfer_request", amount_threshold=None, approver_role="approver"),
        HitlPolicy(action_type="disposition", amount_threshold=None, approver_role="approver"),
    ],
    failure_policy=FailurePolicy(timeout_ms=6000, retries=2, on_llm_down="degrade"),
)


def register() -> None:
    register_tools()
    register_agent(META)
