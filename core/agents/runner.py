"""Agent 运行器：建 run → 执行 → 校验 → 落证据与审计 → 更新状态。

Runner 不直接碰数据库模型以外的业务逻辑，保证四个 Agent 走同一条执行带。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.agents.base import AgentRequest
from core.agents.llm import get_llm
from core.agents.output import AgentOutput, validate_output
from core.agents.registry import get_agent_meta
from core.config import Settings
from core.db.models import ActionLog, AgentRun, EvidenceItem
from core.domain import snapshot as snapshot_service
from core.errors import ApiError, ToolPermissionError, agent_disabled, internal, not_found
from core.ids import ulid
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
    ) -> dict[str, Any]:
        options = options or {}
        meta = get_agent_meta(agent_name)
        if meta is None:
            raise not_found("Agent", agent_name)
        if not meta.enabled:
            raise agent_disabled(agent_name)

        snapshot = snapshot_service.ensure_snapshot(self.session, self.clock)
        run_id = ulid()
        started = self.clock.now()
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
            trace_id=ulid(),
            started_at=started,
            tokens_in=0,
            tokens_out=0,
            cost_usd=0,
        )
        self.session.add(record)
        self.session.flush()

        ctx = ToolContext(
            session=self.session,
            clock=self.clock,
            settings=self.settings,
            agent=meta.name,
            run_id=run_id,
            snapshot_version=snapshot.snapshot_version,
        )
        executor = ToolExecutor(ctx, meta.allowed_tools)
        llm = get_llm(self.settings, str(options.get("llm_mode", "auto")))
        request = AgentRequest(input=payload, trigger=trigger, options=options, actor=actor, run_id=run_id)

        try:
            agent = meta.factory(llm)
            output = agent.run(ctx, executor, request)
            validate_output(output)
        except ToolPermissionError as exc:
            record.status = "failed"
            record.error_code = exc.code
            record.finished_at = self.clock.now()
            self.session.flush()
            raise ApiError(403, "WH-403-TOOL_NOT_ALLOWED", exc.message, {"tool": exc.tool, "agent": exc.agent}) from exc
        except ApiError as exc:
            record.status = "failed"
            record.error_code = exc.code
            record.finished_at = self.clock.now()
            self.session.flush()
            raise
        except Exception as exc:  # noqa: BLE001
            record.status = "failed"
            record.error_code = "WH-500-INTERNAL"
            record.finished_at = self.clock.now()
            self.session.flush()
            raise internal(f"Agent 执行异常：{type(exc).__name__}: {exc}", agent=agent_name) from exc

        usage = getattr(agent, "usage", {}) or {}
        record.status = "degraded" if output.degraded else "succeeded"
        record.degraded = output.degraded
        record.duration_ms = max(int((self.clock.now() - started).total_seconds() * 1000), len(executor.calls))
        record.tokens_in = int(usage.get("tokens_in", 0))
        record.tokens_out = int(usage.get("tokens_out", 0))
        record.finished_at = self.clock.now()
        self._persist_evidence(run_id, output)
        self._persist_action_log(meta.name, run_id, output, executor)
        # 证据 id 落库后才能确定，回写后再序列化，前端才能点证据跳到 /evidence/{id}
        record.output = output.model_dump(mode="json")
        self.session.flush()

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
        }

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

    def _persist_action_log(self, agent: str, run_id: str, output: AgentOutput, executor: ToolExecutor) -> None:
        seq = self.session.execute(select(func.count(ActionLog.id))).scalar_one() + 1
        self.session.add(
            ActionLog(
                id=ulid(),
                log_no=f"LOG-{seq:06d}",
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
                prompt_version="v1",
                model=executor.ctx.settings.llm_model or "null",
                tool_trace=executor.trace(),
                decision="suggested",
                trace_id=run_id,
                created_at=datetime.now(UTC),
            )
        )
