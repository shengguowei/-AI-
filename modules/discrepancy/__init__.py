"""A2 模块入口。"""

from __future__ import annotations

from core.agents.base import AgentMeta, FailurePolicy, HitlPolicy
from core.agents.registry import register_agent
from modules.discrepancy.agent import DiscrepancyAgent
from modules.discrepancy.tools import register as register_tools

TOOL_NAMES = [
    "get_stock_snapshot",
    "get_ledger_events",
    "get_operation_logs",
    "get_sync_logs",
    "get_count_result",
    "calc_diff_matrix",
    "score_hypotheses",
    "save_discrepancy_case",
    "create_review_ticket",
    "draft_count_task",
]

META = AgentMeta(
    name="discrepancy",
    version="1.0.0",
    purpose="账实差异：三口径对账、事件链重建、假设打分、复核工单（不调账）",
    allowed_tools=TOOL_NAMES,
    factory=lambda llm: DiscrepancyAgent(llm),
    enabled=True,
    phase="MVP",
    page="P3",
    prompt_version="v1",
    hitl_policy=[HitlPolicy(action_type="count_task", amount_threshold=None, approver_role="approver")],
    failure_policy=FailurePolicy(timeout_ms=6000, retries=2, on_llm_down="degrade"),
)


def register() -> None:
    register_tools()
    register_agent(META)
