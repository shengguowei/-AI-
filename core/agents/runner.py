"""Agent 运行器：建 run → 执行 → 校验 → 落证据与审计 → 更新状态。

Runner 不直接碰数据库模型以外的业务逻辑，保证四个 Agent 走同一条执行带。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.agents import prompts as prompt_service
from core.agents import routing
from core.agents.base import AgentRequest
from core.agents.llm import NullLLM, get_llm
from core.agents.output import AgentOutput, validate_output
from core.agents.pricing import estimate_cost
from core.agents.prompts import resolve as resolve_prompt
from core.agents.registry import get_agent_meta
from core.config import Settings
from core.db.models import ActionLog, AgentRun, EvidenceItem
from core.db.sequence import format_code, next_value
from core.domain import snapshot as snapshot_service
from core.errors import ApiError, ToolPermissionError, agent_disabled, duplicate, internal, not_found
from core.ids import ulid
from core.obs.alerts import raise_alert
from core.obs.metrics import record_metric
from core.obs.tracer import record_span
from core.tools.spec import ToolContext, ToolExecutor

# 幂等键的有效期：过了这个窗口就当新任务。
# 太短挡不住"用户连点两下"，太长会让"确实想重跑一次"变成做不到。
IDEMPOTENCY_TTL_HOURS = 24

# 默认超时预算（毫秒）。PDF 里那条"任务不能可靠重试/状态在内存重启丢失"，
# 落到同步执行上能做的第一件事就是：超没超必须有据可查。
DEFAULT_RUN_TIMEOUT_MS = 60_000

# token 粗估：中文按 3 字符/token 折算（GPT 系对中文的实测区间是 2~3），
# 再加事实 JSON 的括号与键名开销。这个数只用于"输入明显超出预算时提前不出钱"，
# 不用于计费——计费一律用供应商返回的 usage。
_CHARS_PER_TOKEN = 3


def _estimate_input_tokens(template_text: str, payload: dict[str, Any]) -> int:
    import json

    chars = len(template_text or "") + len(json.dumps(payload or {}, ensure_ascii=False, default=str))
    return max(chars // _CHARS_PER_TOKEN, 0)


class AgentRunner:
    def __init__(self, session: Session, clock, settings: Settings) -> None:
        self.session = session
        self.clock = clock
        self.settings = settings

    # 终态：进了这些状态就不需要再动，也不会被回收
    TERMINAL = ("succeeded", "degraded", "failed", "cancelled", "timeout")
    # 可重试：失败、超时、被取消——三种都是"这件事没做成"，而不是"做成了但结果不好"。
    # degraded 不在此列：它是做成了、只是降级，再跑一次大概率还是降级（模型没配好）。
    RETRYABLE = ("failed", "timeout", "cancelled")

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
        idempotency_key: str | None = None,
        attempt_no: int = 1,
        max_attempts: int = 3,
        timeout_ms: int | None = None,
        retry_of: str | None = None,
        shop_scope: Any = None,
    ) -> dict[str, Any]:
        options = options or {}
        meta = get_agent_meta(agent_name)
        if meta is None:
            raise not_found("Agent", agent_name)
        if not meta.enabled:
            raise agent_disabled(agent_name)

        # 数据范围前置校验：越权在 Agent 执行之前就拒绝，
        # 不让 403 被工具的 _require 包成 400，也不浪费一次模型调用。
        if shop_scope is not None and shop_scope.warehouses is not None:
            from core.auth.data_scope import require_warehouse

            for key in ("warehouse_code", "warehouse"):
                if payload.get(key):
                    require_warehouse(shop_scope, str(payload[key]), actor=actor)

        # 幂等：同一把 key 重复提交不该再花一次模型钱。
        # 最典型的场景是事件重投——同一条盘点完成事件被推两次，
        # 没有幂等就是两笔模型账单和两条互相矛盾的结论。
        replay = self._replay_if_exists(idempotency_key, meta.name)
        if replay is not None:
            return replay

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
        # 提示词灰度：只影响"调用方没指定版本"的请求；同一 trace 永远落同一桶，
        # 保证重试与复盘拿到同一份提示词。决定写进 routing_reason，运行后可查。
        from core.agents import prompt_gray

        gray = prompt_gray.decide(
            meta.name,
            explicit_version=str(options.get("prompt_version")) if options.get("prompt_version") else None,
            trace_key=trace,
            available_versions=set(prompt_service.versions(meta.name)),
            settings=self.settings,
        )
        if gray.source == "gray" and gray.version:
            options = dict(options)
            options["prompt_version"] = gray.version
        gray_reason = f"提示词：{gray.reason}"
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
            idempotency_key=idempotency_key,
            attempt_no=max(int(attempt_no), 1),
            max_attempts=max(int(max_attempts), 1),
            timeout_ms=int(timeout_ms) if timeout_ms else None,
            cancel_requested=False,
            retry_of=retry_of,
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
            shop_scope=shop_scope,
        )
        executor = ToolExecutor(ctx, meta.allowed_tools)
        # 路由在调用模型之前：先按任务画像选模型、按近期健康度淘汰坏模型、
        # 按 token 预算决定这次到底出不出钱。决定过程要落库，否则"为什么是它写的"无解。
        prompt_template = resolve_prompt(meta.name)
        plan = routing.resolve_plan(
            self.session,
            self.settings,
            meta.name,
            options,
            estimated_input_tokens=_estimate_input_tokens(prompt_template.text if prompt_template else "", payload),
        )
        mode = str(options.get("llm_mode", "auto"))
        # 把运行级 trace 透传到中台：中台流水按 trace_id 反查，就能看到
        # "这次业务运行花了多少次模型调用"。不透传的话，调用与运行只能靠时间猜。
        hub_headers = {"X-Trace-Id": trace, "X-Hub-Agent": meta.name}
        if plan.selected:
            llm = routing.build_client(self.settings, plan, mode, extra_headers=hub_headers)
        elif not self.settings.llm_enabled or mode == "off":
            # 根本没配模型：仍走默认工厂，而不是在这里直接 new 一个 NullLLM——
            # 默认工厂是可替换的，注入替身才能验证"模型编数字时会不会被拦下"。
            llm = get_llm(self.settings, mode, extra_headers=hub_headers)
        else:
            # 配了模型但本次不该出钱（输入超预算 / 候选全被淘汰）：必须真的不调用
            llm = NullLLM()
        record.routing_policy = plan.policy
        record.routing_reason = f"{plan.reason}；{gray_reason}"[:240]
        record.cost_cap_usd = Decimal(str(plan.cost_cap_usd))
        self.session.flush()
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
        provenance = self._provenance(agent, meta, usage, plan)
        duration_ms = max(int((time.perf_counter() - started_perf) * 1000), 0)
        record.duration_ms = duration_ms
        # 超时不改写结论，但状态必须是 timeout：SLA 违约要能被筛出来，
        # 混在 succeeded 里只会让"全都成功了"看起来很漂亮。
        timed_out = record.timeout_ms is not None and duration_ms > record.timeout_ms
        if timed_out:
            record.status = "timeout"
            record.error_code = "WH-504-RUN_TIMEOUT"
        else:
            record.status = "degraded" if output.degraded else "succeeded"
        record.degraded = output.degraded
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
            status="timeout" if timed_out else ("degraded" if output.degraded else "ok"),
            error_code="WH-504-RUN_TIMEOUT" if timed_out else None,
            attributes={
                "evidence": len(output.evidence),
                "actions": len(output.actions),
                "tools": len(executor.calls),
                "degraded": output.degraded,
                "timed_out": timed_out,
            },
        )
        self._record_success_metrics(meta.name, record.duration_ms, output.degraded, run_id)
        self._record_llm_metrics(meta.name, provenance, plan.cost_cap_usd)
        if timed_out:
            raise_alert(
                self.session,
                code="RUN_TIMEOUT",
                detail=f"{meta.name} 运行耗时 {record.duration_ms} ms，超过预算 {record.timeout_ms} ms（提示词 {record.prompt_version}）",
                ref_type="run",
                ref_id=run_id,
                dedup_key=f"RUN_TIMEOUT:{meta.name}",
            )
            record_metric(
                self.session,
                name="run.count",
                labels={"agent": meta.name, "status": "timeout"},
                ok=False,
            )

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
                "routing": provenance["routing"],
            },
            # 任务可靠性回执：调用方要能看出"这是第几次"和"有没有超时"
            "reliability": {
                "attempt_no": record.attempt_no,
                "max_attempts": record.max_attempts,
                "retry_of": record.retry_of,
                "idempotency_key": record.idempotency_key,
                "timeout_ms": record.timeout_ms,
                "timed_out": timed_out,
                "retryable": record.status in self.RETRYABLE,
            },
        }

    def _replay_if_exists(self, key: str | None, agent_name: str) -> dict[str, Any] | None:
        """同一把幂等键已经跑过，就直接把上次结果还给调用方。

        只回放"终态"：上次还在跑就回放，等于把半截结论当成结论发出去。
        还在跑的情况抛 409——让调用方等或者换一把 key，而不是我们替它猜。
        """
        if not key:
            return None
        window_start = datetime.now(UTC) - timedelta(hours=IDEMPOTENCY_TTL_HOURS)
        row = self.session.execute(
            select(AgentRun)
            .where(
                AgentRun.idempotency_key == key,
                AgentRun.agent == agent_name,
                AgentRun.created_at >= window_start,
            )
            .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if row is None:
            return None
        if row.status not in self.TERMINAL:
            raise duplicate(
                f"幂等键 {key} 对应的上一次运行（{row.run_id}）还没有结束（{row.status}），请稍后重试或换一把键",
                run_id=row.run_id,
                status=row.status,
            )
        return {
            "run_id": row.run_id,
            "agent": row.agent,
            "agent_version": row.agent_version,
            "status": row.status,
            "degraded": row.degraded,
            "output": row.output or {},
            "tool_trace": self._tool_trace(row.run_id),
            "snapshot_version": row.snapshot_version,
            "duration_ms": row.duration_ms or 0,
            "trace_id": row.trace_id,
            "provenance": {
                "prompt_version": row.prompt_version,
                "prompt_digest": row.prompt_digest,
                "model": row.model,
                "model_provider": row.model_provider,
                "cost_usd": "0",
                "cost_source": "replay",
                "attempts": row.llm_attempts or [],
            },
            "reliability": {
                "attempt_no": row.attempt_no,
                "max_attempts": row.max_attempts,
                "retry_of": row.retry_of,
                "idempotency_key": row.idempotency_key,
                "timeout_ms": row.timeout_ms,
                "timed_out": row.status == "timeout",
                "retryable": row.status in self.RETRYABLE,
            },
            # 重放就是重放：不标出来，看报表的人会以为这次又花了一份模型钱
            "replayed": True,
        }

    def _tool_trace(self, run_id: str) -> list[dict[str, Any]]:
        """重放时把工具轨迹也还原出来，否则回放的结果少一半证据。"""
        from core.db.models import ToolCall

        rows = self.session.execute(
            select(ToolCall).where(ToolCall.run_id == run_id).order_by(ToolCall.seq)
        ).scalars().all()
        return [
            {
                "seq": row.seq,
                "tool_name": row.tool_name,
                "ok": row.ok,
                "elapsed_ms": row.elapsed_ms,
                "error_code": row.error_code,
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    def _provenance(self, agent, meta, usage: dict, plan: routing.RoutingPlan | None = None) -> dict[str, Any]:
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
            "routing": plan.to_dict() if plan else None,
        }

    def _record_llm_metrics(self, agent: str, provenance: dict[str, Any], cost_cap_usd: float = 0.0) -> None:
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
        # 成本上限与成本预算是两件事：预算是"这个数要去查一下"，上限是"这个模型以后别用了"。
        # 本次照常出结论（不拦业务），但这条告警是下一次路由淘汰它的依据。
        if cost_cap_usd and cost > cost_cap_usd:
            raise_alert(
                self.session,
                code="RUN_COST_OVER_CAP",
                detail=f"{agent} 单次模型成本 {cost:.6f} USD，超过上限 {cost_cap_usd:.6f} USD（模型 {provenance['model']}）；该模型后续可能被路由淘汰",
                ref_type="run",
                ref_id=agent,
                dedup_key=f"RUN_COST_OVER_CAP:{agent}",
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
