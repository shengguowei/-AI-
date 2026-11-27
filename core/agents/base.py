"""Agent 基类与契约。新增模块继承 BaseAgent 并注册，不改本文件。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from core.agents.grounding import GroundingReport, audit_text, grounding_hint
from core.agents.llm import LLMClient, LLMResult, brief
from core.agents.output import AgentOutput, Evidence
from core.agents.prompts import PromptTemplate
from core.agents.prompts import resolve as resolve_prompt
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
        # 最近一次数字落地校验的结果，runner 会读它写进 risks_and_gaps
        self.last_grounding: GroundingReport | None = None
        # 本次实际使用的提示词模板（版本 + 内容指纹），runner 会读它落库。
        # 没有它，运行记录里的 prompt_version 只能是硬编码常量，改了提示词查不出来。
        self.last_prompt: PromptTemplate | None = None
        # 最近一次模型调用的完整结果（含尝试顺序、失败原因、成本），runner 会读它落库
        self.last_llm_result: LLMResult | None = None

    # ------------------------------------------------------------------
    def load_prompt(self, request: AgentRequest, fallback_path: Path | None = None) -> str:
        """取本次要用的提示词正文，并把模板挂到 self.last_prompt。

        优先走版本登记表（`modules/<agent>/prompts/vN.md`）；模块尚未按约定放文件时，
        退化成"把当前文件当成 v1"，但 digest 仍然算——保证任何一次运行都能还原提示词。
        """
        
        version = request.options.get("prompt_version") if request.options else None
        template = resolve_prompt(self.name, str(version) if version else None)
        if template is None and fallback_path is not None:
            from core.agents.prompts import digest_of

            text = Path(fallback_path).read_text(encoding="utf-8")
            template = PromptTemplate(
                agent=self.name,
                version=str(version or "v1"),
                text=text,
                # 用 digest_of 而不是就地算一次 sha256：指纹算法（含行尾归一化）
                # 只允许有一个定义，否则"同一份内容"在登记表和未登记路径上会算出两个值。
                digest=digest_of(text),
                path=str(fallback_path),
                changelog=[{"version": str(version or "v1"), "date": None, "note": "未纳入版本登记的即用文件"}],
            )
        self.last_prompt = template
        return template.text if template else ""

    @abstractmethod
    def run(self, ctx: ToolContext, tools: ToolExecutor, request: AgentRequest) -> AgentOutput:
        """业务主流程。数值一律来自 tools，禁止在这里算。"""

    # ------------------------------------------------------------------
    def explain(self, system: str, payload: dict[str, Any], fallback: str) -> tuple[str, LLMResult]:
        """调模型写措辞，并核对它有没有编数字。

        模型返回的每个数字都必须在 `payload` 里出现过——对不上就整段回落到模板。
        宁可文字机械一点，也不能让一句"建议下单 775 件"里出现我们没算过的数。
        """
        # 把「可引用的数字」直接摆到模型面前：护栏在出字之后才生效，
        # 但先告诉它边界，能显著减少"整段被回退成模板"的情况。
        user = f"{grounding_hint(payload)}\n\n事实数据（JSON，唯一数字来源）：\n{brief(payload)}"
        result = self.llm.complete(system, user, fallback)
        # 留痕用：运行器要把它写进 agent_run.llm_attempts，回答"这次是谁写的、试了几次"
        self.last_llm_result = result
        if result.degraded:
            # 已经是模板了，没有可核对的东西
            self.last_grounding = GroundingReport(checked=0, unsupported=[])
            return result.text, result

        report = audit_text(result.text, payload)
        self.last_grounding = report
        if report.unsupported:
            return fallback, LLMResult(
                text=fallback,
                model=result.model,
                provider=result.provider,
                tokens_in=result.tokens_in,
                tokens_out=result.tokens_out,
                degraded=True,
                error=f"numeric_grounding: 无出处的数字 {report.summary()}",
                attempts=result.attempts,
                duration_ms=result.duration_ms,
                cost=result.cost,
            )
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
