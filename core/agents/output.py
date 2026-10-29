"""七段式输出结构与强校验。

校验不通过一律 500（WH-500-INTERNAL）并记审计 —— 因为这是服务端约束，不是模型自由度。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from core.errors import internal

FORBIDDEN_PATTERNS = [
    r"已下单",
    r"已采购",
    r"已调账",
    r"已执行",
    r"已经下单",
    r"已完成采购",
    r"已报废",
]


class Evidence(BaseModel):
    id: str
    claim: str
    value: float | int | str | None = None
    unit: str | None = None
    source_table: str
    source_pk: str
    snapshot_version: str
    as_of: datetime | None = None
    # 人工补充的证据必须能与模型推断区分：manual=True 且 basis 必填
    manual: bool = False
    basis: str | None = None


class Hypothesis(BaseModel):
    id: str
    statement: str
    confidence: float = Field(ge=0, le=1)
    support: list[str] = Field(default_factory=list)
    falsify_if: str


class CollaborationItem(BaseModel):
    role: str
    ask: str
    due_hint: str | None = None


class ActionItem(BaseModel):
    action_id: str | None = None
    priority: int = 1
    action: str
    qty: int | None = None
    arrival_date: str | None = None
    cost: dict[str, str] | None = None
    cash_occupancy: dict[str, str] | None = None
    needs_approval: bool = True
    status: str = "draft"


class RiskGap(BaseModel):
    type: str
    detail: str
    impact: str


class ReviewPlan(BaseModel):
    after_days: int = 7
    metrics: list[str] = Field(default_factory=list)
    owner: str = "库存计划"


class AgentOutput(BaseModel):
    run_id: str
    agent: str
    agent_version: str
    status: str = "succeeded"
    degraded: bool = False
    conclusion: str
    evidence: list[Evidence] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    collaboration: list[CollaborationItem] = Field(default_factory=list)
    actions: list[ActionItem] = Field(default_factory=list)
    human_confirm: list[str] = Field(default_factory=list)
    risks_and_gaps: list[RiskGap] = Field(default_factory=list)
    review_plan: ReviewPlan = Field(default_factory=ReviewPlan)
    extra: dict[str, Any] = Field(default_factory=dict)
    # 人工修订痕迹：原始输出 r0，第一次修订 r1。没有这两个字段，
    # pydantic 会在 model_dump 时把修订信息静默丢掉，前端永远看不到人改过。
    revision_no: int = 0
    revised_by: str | None = None
    revised_at: str | None = None


def validate_output(output: AgentOutput) -> AgentOutput:
    # 1. 数字型证据必须可溯源
    for item in output.evidence:
        if item.value is not None and not (item.source_table and item.source_pk and item.snapshot_version):
            raise internal("证据缺少溯源字段", evidence_id=item.id, claim=item.claim)
    # 2. 假设必须可反证，且不超过 5 条
    if len(output.hypotheses) > 5:
        raise internal("假设超过 5 条，必须收敛", count=len(output.hypotheses))
    for hyp in output.hypotheses:
        if not hyp.falsify_if.strip():
            raise internal("假设缺少反证条件", hypothesis=hyp.id)
    # 3. 金额必须有币种
    for action in output.actions:
        if action.cost and not action.cost.get("currency"):
            raise internal("动作金额缺少币种", action=action.action)
        if action.cash_occupancy and not action.cash_occupancy.get("currency"):
            raise internal("现金占用缺少币种", action=action.action)
    # 4. 降级时必须登记风险与缺失
    if output.degraded and not output.risks_and_gaps:
        raise internal("degraded=true 时 risks_and_gaps 不得为空")
    # 5. 不得出现完成态措辞
    texts = [output.conclusion] + [action.action for action in output.actions] + [item.claim for item in output.evidence]
    for text in texts:
        for pattern in FORBIDDEN_PATTERNS:
            if re.search(pattern, text or ""):
                raise internal("输出出现完成态措辞，违反人工确认约束", pattern=pattern, text=text[:80])
    return output
