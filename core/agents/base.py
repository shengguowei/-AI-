"""Agent 基类与契约。新增模块继承 BaseAgent 并注册，不改本文件。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from core.agents.llm import LLMClient, LLMResult, brief
from core.agents.output import AgentOutput, Evidence
from core.tools.spec import ToolContext, ToolExecutor


class HitlPolicy(BaseModel):
    action_type: str
    amount_threshold: float | None = None
    approver_role: str = "approver"


class FailurePolicy(BaseModel):
    timeout_ms: int = 8000
    retries: int = 2
    on_llm_down: str = "degrade"  # degrade / fail
    on_tool_timeout: str = "degrade"


class AgentRequest(BaseModel):
    input: dict[str, Any] = Field(default_factory=dict)
    trigger: str = "manual"
    options: dict[str, Any] = Field(default_factory=dict)
    actor: str = "anonymous"
    run_id: str = ""


@dataclass
class AgentMeta:
    name: str
    version: str
    purpose: str
    allowed_tools: list[str]
    factory: Callable[..., BaseAgent]
    enabled: bool = True
    phase: str = "MVP"
    page: str = "P1"
    prompt_version: str = "v1"
    hitl_policy: list[HitlPolicy] = field(default_factory=list)
    failure_policy: FailurePolicy = field(default_factory=FailurePolicy)


class BaseAgent(ABC):
    name: str = "base"
    version: str = "1.0.0"
    purpose: str = ""
    prompt_version: str = "v1"

    def __init__(self, llm: LLMClient) -> None:
        self.llm = llm

    @abstractmethod
    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        """业务主流程。数值一律来自 tools，禁止在这里算。"""

    # ------------------------------------------------------------------
    def explain(self, system: str, payload: dict[str, Any], fallback: str) -> tuple[str, LLMResult]:
        user = brief(payload)
        result = self.llm.complete(system, user, fallback)
        return result.text, result

    def evidence(
        self,
        ctx: ToolContext,
        claim: str,
        value: Any,
        unit: str | None,
        source_table: str,
        source_pk: str,
        index: int,
    ) -> Evidence:
        from core.domain import snapshot as snapshot_service

        return Evidence(
            id=f"EV-{index:04d}",
            claim=claim,
            value=value,
            unit=unit,
            source_table=source_table,
            source_pk=source_pk,
            snapshot_version=snapshot_service.current_version(ctx.session) or ctx.snapshot_version,
            as_of=ctx.clock.now(),
        )
