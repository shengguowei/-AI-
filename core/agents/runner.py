"""Agent 运行器：建 run → 执行 → 校验 → 落证据与审计 → 更新状态。

Runner 不直接碰数据库模型以外的业务逻辑，保证四个 Agent 走同一条执行带。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.agents.base import AgentRequest
from core.agents.llm import get_llm
from core.agents.output import AgentOutput, validate_output
from core.agents.pricing import estimate_cost
from core.agents.registry import get_agent_meta
from core.config import Settings
from core.db.models import ActionLog, AgentRun, EvidenceItem
from core.db.sequence import format_code, next_value
from core.domain import snapshot as snapshot_service
from core.errors import ApiError, ToolPermissionError, agent_disabled, internal, not_found
from core.ids import ulid
from core.obs.alerts import raise_alert
from core.obs.metrics import record_metric
from core.obs.tracer import record_span
from core.tools.spec import ToolContext, ToolExecutor


class AgentRunner:
    def __init__(self, session: Session, clock, settings: Settings) -> None:
        self.session = session
        self.clock = clock
        self.settings = settings

    def run(
        self,
        agent_name: str,
        payload: dict[str, Any],
        *,
        trigger: str = "manual",
        actor: str = "anonymous",
        options: dict[str, Any] | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
    ) -> dict[str, Any]:
        options = options or {}
        meta = get_agent_meta(agent_name)
        if meta is None:
            raise not_found("Agent", agent_name)
        if not meta.enabled:
            raise agent_disabled(agent_name)

        snapshot = snapshot_service.ensure_snapshot(self.session, self.clock)
        run_id = ulid()
        # started 用业务时钟（要写进证据与审计），started_perf 用真实时钟（要算耗时）。
        # 混用会导致时间旅行后所有运行耗时都变成 0，监控全是假的。
        started = self.clock.now()
        started_perf = time.perf_counter()
        # span 的时间轴必须统一用墙钟：tool span 与请求 span 都是墙钟，
        # agent span 若用业务时钟，时间旅行后它在瀑布图里会和自己的子节点排到不同年份。
        started_wall = datetime.now(UTC)
        trace = trace_id or ulid()
        record = AgentRun(
            id=ulid(),
            run_id=run_id,
            agent=meta.name,
            agent_version=meta.version,
            trigger=trigger,
            status="running",
            input=payload,
            output=None,
            degraded=False,
            snapshot_version=snapshot.snapshot_version,
            trace_id=trace,
            started_at=started,
            tokens_in=0,
            tokens_out=0,
            cost_usd=0,
            created_at=datetime.now(UTC),
        )
        self.session.add(record)
        self.session.flush()

        run_span = record_span(
            self.session,
            trace_id=trace,
            run_id=run_id,
            parent_span_id=parent_span_id,
            name=f"agent.{meta.name}",
            kind="agent",
            started_at=started_wall,
            attributes={"agent": meta.name, "agent_version": meta.version, "trigger": trigger, "actor": actor},
        )

        ctx = ToolContext(
            session=self.session,
            clock=self.clock,
            settings=self.settings,
            agent=meta.name,
            run_id=run_id,
            snapshot_version=snapshot.snapshot_version,
            trace_id=trace,
            parent_span_id=run_span.span_id,
        )
        executor = ToolExecutor(ctx, meta.allowed_tools)
        llm = get_llm(self.settings, str(options.get("llm_mode", "auto")))
        request = AgentRequest(input=payload, trigger=trigger, options=options, actor=actor, run_id=run_id)

        try:
            agent = meta.factory(llm)
            output = agent.run(ctx, executor, request)
            self._attach_grounding(agent, output)
            validate_output(output)
        except ToolPermissionError as exc:
            self._finish_failed(record, run_span, trace, exc.code, started_perf, executor)
            raise ApiError(403, "WH-403-TOOL_NOT_ALLOWED", exc.message, {"tool": exc.tool, "agent": exc.agent}) from exc
        except ApiError as exc:
            self._finish_failed(record, run_span, trace, exc.code, started_perf, executor)
            raise
        except Exception as exc:  # noqa: BLE001
            self._finish_failed(record, run_span, trace, "WH-500-INTERNAL", started_perf, executor)
            raise internal(f"Agent 执行异常：{type(exc).__name__}: {exc}", agent=agent_name) from exc

        usage = getattr(agent, "usage", {}) or {}
        provenance = self._provenance(agent, meta, usage)
        record.status = "degraded" if output.degraded else "succeeded"
        record.degraded = output.degraded
        record.duration_ms = max(int((time.perf_counter() - started_perf) * 1000), 0)
        record.tokens_in = int(usage.get("tokens_in", 0))
        record.tokens_out = int(usage.get("tokens_out", 0))
        record.prompt_version = provenance["prompt_version"]
        record.prompt_digest = provenance["prompt_digest"]
        record.model = provenance["model"]
        record.model_provider = provenance["model_provider"]
        record.llm_attempts = provenance["attempts"]
        record.cost_usd = Decimal(provenance["cost"]["cost_usd"])
        record.finished_at = self.clock.now()
        self._persist_evidence(run_id, output)
        self._persist_action_log(meta.name, run_id, output, executor, provenance)
        # 证据 id 落库后才能确定，回写后再序列化，前端才能点证据跳到 /evidence/{id}
        record.output = output.model_dump(mode="json")
        self.session.flush()

        self._close_span(
            run_span,
            duration_ms=record.duration_ms,
            status="degraded" if output.degraded else "ok",
            attributes={
                "evidence": len(output.evidence),
                "actions": len(output.actions),
                "tools": len(executor.calls),
                "degraded": output.degraded,
            },
        )
        self._record_success_metrics(meta.name, record.duration_ms, output.degraded, run_id)
        self._record_llm_metrics(meta.name, provenance)

        return {
            "run_id": run_id,
            "agent": meta.name,
            "agent_version": meta.version,
            "status": record.status,
            "degraded": output.degraded,
            "output": output.model_dump(mode="json"),
            "tool_trace": executor.trace(),
            "snapshot_version": snapshot.snapshot_version,
            "duration_ms": record.duration_ms,
            "trace_id": trace,
            # 结果可还原：把「哪个提示词 + 哪个模型 + 多少钱」直接回给调用方，
            # 前端能在结论旁边展示来源，不必再查一次运行详情
            "provenance": {
                "prompt_version": provenance["prompt_version"],
                "prompt_digest": provenance["prompt_digest"],
                "model": provenance["model"],
                "model_provider": provenance["model_provider"],
                "cost_usd": provenance["cost"]["cost_usd"],
                "cost_source": provenance["cost"]["cost_source"],
                "attempts": provenance["attempts"],
            },
        }

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    def _provenance(self, agent, meta, usage: dict) -> dict[str, Any]:
        """把「这次结果是谁写的」拼成可落库的证据。

        三件事缺一不可：
        1. 提示词版本 + 内容指纹（版本号不变、内容被改也能发现）；
        2. 实际模型 + 供应商（回退发生过就要看得见）；
        3. 成本与尝试链（失败原因、重试次数、最终延迟）。
        """
        from core.agents.prompts import resolve as resolve_prompt

        template = getattr(agent, "last_prompt", None)
        if template is None:
            template = resolve_prompt(meta.name)
        result = getattr(agent, "last_llm_result", None)
        model = getattr(result, "model", None) or (self.settings.llm_model if self.settings.llm_enabled else "null")
        tokens_in = int(usage.get("tokens_in", 0))
        tokens_out = int(usage.get("tokens_out", 0))
        cost = getattr(result, "cost", None) or estimate_cost(model, tokens_in, tokens_out)
        return {
            "prompt_version": template.version if template else (meta.prompt_version or "v1"),
            "prompt_digest": template.digest if template else None,
            "model": model,
            "model_provider": getattr(result, "provider", None) or "none",
            "attempts": list(getattr(result, "attempts", None) or []),
            "cost": cost,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
        }

    def _record_llm_metrics(self, agent: str, provenance: dict[str, Any]) -> None:
        """成本与 token 单列指标：只按 run 聚合看不出"是哪个模型在烧钱"。"""
        labels = {"agent": agent, "model": provenance["model"] or "null"}
        cost = float(provenance["cost"]["cost_usd"])
        record_metric(self.session, name="llm.cost_usd", value=cost, labels=labels)
        record_metric(self.session, name="llm.tokens_in", value=float(provenance.get("tokens_in", 0) or 0), labels=labels)
        budget = float(getattr(self.settings, "llm_cost_budget_usd", 0) or 0)
        if budget > 0 and cost > budget:
            raise_alert(
                self.session,
                code="RUN_COST_OVER_BUDGET",
                detail=f"{agent} 单次模型成本 {cost:.6f} USD，超过预算 {budget:.6f} USD（模型 {provenance['model']}，提示词 {provenance['prompt_version']}）",
                ref_type="run",
                ref_id=agent,
                dedup_key=f"RUN_COST_OVER_BUDGET:{agent}",
            )
        token_budget = int(getattr(self.settings, "llm_token_budget", 0) or 0)
        used = int(provenance.get("tokens_in", 0) or 0) + int(provenance.get("tokens_out", 0) or 0)
        if token_budget > 0 and used > token_budget:
            raise_alert(
                self.session,
                code="RUN_TOKEN_OVER_BUDGET",
                detail=f"{agent} 单次 token 用量 {used}，超过预算 {token_budget}",
                ref_type="run",
                ref_id=agent,
                dedup_key=f"RUN_TOKEN_OVER_BUDGET:{agent}",
            )

    def _finish_failed(self, record: AgentRun, run_span, trace: str, code: str, started_perf: float, executor: ToolExecutor) -> None:
        record.status = "failed"
        record.error_code = code
        # 失败也要能还原：否则"这次为什么错"只能看到错误码，看不到当时用的是哪套提示词
        failed_meta = get_agent_meta(record.agent)
        record.prompt_version = (failed_meta.prompt_version if failed_meta else None) or "v1"
        record.model = self.settings.llm_model or ("null" if not self.settings.llm_enabled else None)
        record.duration_ms = max(int((time.perf_counter() - started_perf) * 1000), 0)
        record.finished_at = self.clock.now()
        self.session.flush()
        self._close_span(run_span, duration_ms=record.duration_ms, status="error", error_code=code)
        raise_alert(
            self.session,
            code="RUN_FAILED",
            detail=f"{record.agent} 运行失败：{code}",
            ref_type="run",
            ref_id=record.run_id,
            dedup_key=f"RUN_FAILED:{record.run_id}",
        )
        record_metric(
            self.session,
            name="run.duration_ms",
            value=float(record.duration_ms),
            labels={"agent": record.agent, "status": "failed"},
            ok=False,
        )
        record_metric(self.session, name="run.count", labels={"agent": record.agent, "status": "failed"}, ok=False)

    def _close_span(self, span, *, duration_ms: int, status: str, error_code: str | None = None, attributes: dict | None = None) -> None:
        span.duration_ms = duration_ms
        span.status = status
        span.error_code = error_code
        if attributes:
            merged = dict(span.attributes or {})
            merged.update(attributes)
            span.attributes = merged
        self.session.flush()

    def _record_success_metrics(self, agent: str, duration_ms: int, degraded: bool, run_id: str) -> None:
        status = "degraded" if degraded else "succeeded"
        record_metric(self.session, name="run.count", labels={"agent": agent, "status": status})
        record_metric(self.session, name="run.duration_ms", value=float(duration_ms), labels={"agent": agent, "status": status})
        if degraded:
            raise_alert(
                self.session,
                code="RUN_DEGRADED",
                detail=f"{agent} 以降级模式运行（未启用 LLM），结论来自确定性计算与规则",
                ref_type="run",
                ref_id=run_id,
                dedup_key=f"RUN_DEGRADED:{agent}",
            )
        if duration_ms >= self.settings.slow_run_ms:
            raise_alert(
                self.session,
                code="RUN_SLOW",
                detail=f"{agent} 运行耗时 {duration_ms}ms，超过阈值 {self.settings.slow_run_ms}ms",
                ref_type="run",
                ref_id=run_id,
                dedup_key=f"RUN_SLOW:{run_id}",
            )

    # ------------------------------------------------------------------
    def _persist_evidence(self, run_id: str, output: AgentOutput) -> None:
        for item in output.evidence:
            # Agent 里的 EV-0001 只在单次运行内唯一，加 run 前缀避免跨运行主键撞车
            evidence_id = f"{run_id[:10]}-{item.id}"
            item.id = evidence_id
            self.session.add(
                EvidenceItem(
                    id=evidence_id,
                    run_id=run_id,
                    claim=item.claim,
                    value_num=item.value if isinstance(item.value, (int, float)) else None,
                    value_text=str(item.value) if item.value is not None and not isinstance(item.value, (int, float)) else None,
                    unit=item.unit,
                    source_table=item.source_table,
                    source_pk=item.source_pk,
                    snapshot_version=item.snapshot_version,
                    as_of=item.as_of or self.clock.now(),
                    locator=f"{item.source_table}#{item.source_pk}",
                    created_at=datetime.now(UTC),
                )
            )

    @staticmethod
    def _attach_grounding(agent, output) -> None:
        """把数字落地校验的结果写进风险清单与 extra。

        模型编了数字时，`explain()` 已经把结论换成模板了；这里保证**这件事被看见**——
        否则"降级"看起来只是没配 LLM，没人知道模型刚才试图编一个数。
        """
        report = getattr(agent, "last_grounding", None)
        if report is None:
            return
        output.extra["numeric_grounding"] = report.to_dict()
        if not report.unsupported:
            return
        from core.agents.output import RiskGap

        output.risks_and_gaps.append(
            RiskGap(
                type="numeric_grounding",
                detail=f"模型输出含无出处的数字：{'、'.join(report.unsupported[:5])}，已回落规则模板",
                impact="结论文字由模板生成，数值与方案不受影响；请核对提示词或输入事实是否缺字段",
            )
        )

    def _persist_action_log(self, agent: str, run_id: str, output: AgentOutput, executor: ToolExecutor, provenance: dict[str, Any] | None = None) -> None:
        seq = next_value(self.session, "action_log")
        self.session.add(
            ActionLog(
                id=ulid(),
                log_no=format_code("LOG", seq, width=6),
                run_id=run_id,
                agent=agent,
                suggestion={
                    "conclusion": output.conclusion,
                    "actions": [action.model_dump(mode="json") for action in output.actions],
                },
                evidence=[item.model_dump(mode="json") for item in output.evidence],
                snapshot_version=self.session.execute(
                    select(AgentRun.snapshot_version).where(AgentRun.run_id == run_id)
                ).scalar_one_or_none(),
                # 写死 v1 等于把"这次用的提示词版本"永久留成谜：改了提示词查不出是哪次开始变的
                prompt_version=(provenance or {}).get("prompt_version") or "v1",
                model=(provenance or {}).get("model") or executor.ctx.settings.llm_model or "null",
                tool_trace=executor.trace(),
                tokens_in=int((provenance or {}).get("tokens_in") or 0),
                tokens_out=int((provenance or {}).get("tokens_out") or 0),
                cost_usd=Decimal(str((provenance or {}).get("cost", {}).get("cost_usd", "0") or "0")),
                decision="suggested",
                trace_id=run_id,
                created_at=datetime.now(UTC),
            )
        )
