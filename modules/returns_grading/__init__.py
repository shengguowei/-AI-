"""A4 模块入口。"""

from __future__ import annotations

from core.agents.base import AgentMeta, FailurePolicy, HitlPolicy
from core.agents.registry import register_agent
from modules.returns_grading.agent import ReturnsGradingAgent
from modules.returns_grading.tools import register as register_tools

TOOL_NAMES = [
    "get_return_case",
    "get_return_reason_text",
    "analyze_return_image",
    "search_grading_rules",
    "calc_disposition_value",
    "propose_grading",
    "create_qc_task",
    "write_back_sellable",
]

META = AgentMeta(
    name="returns_grading",
    version="1.0.0",
    purpose="退货回仓质检分流：三态核对、图像辅助分级、质检任务（不直接回写可售）",
    allowed_tools=TOOL_NAMES,
    factory=lambda llm: ReturnsGradingAgent(llm),
    enabled=True,
    phase="MVP",
    page="P5",
    prompt_version="v1",
    hitl_policy=[HitlPolicy(action_type="write_back_sellable", amount_threshold=None, approver_role="approver")],
    failure_policy=FailurePolicy(timeout_ms=6000, retries=2, on_llm_down="degrade"),
)


def register() -> None:
    register_tools()
    register_agent(META)
