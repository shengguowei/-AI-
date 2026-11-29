"""AI 治理接口：Prompt 版本、模型成本、离线评测与回归门禁。

对外要能回答三个问题：
1. 这次结果是谁写的 → `/ai/prompts`、`/ai/models`
2. 花了多少钱、值不值 → `/ai/models`（成本与预算）
3. 改了模型或提示词之后，有没有变差 → `/ai/eval/*`
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.agents import eval as eval_service
from core.agents import governance, prompt_audit, prompt_gray
from core.agents import routing as routing_service
from core.agents.pricing import pricing_table
from core.agents.prompts import all_templates
from core.agents.prompts import catalog as prompt_catalog
from core.auth.data_scope import DENY_ALL
from core.db.models import ActionLog, AgentRun, PromptSnapshot
from core.errors import ApiError, not_found

router = APIRouter(tags=["ai-governance"], dependencies=[Depends(require_any("ai:govern"))])


class EvalRunRequest(BaseModel):
    case_nos: list[str] | None = None
    note: str | None = Field(default=None, max_length=200)
    # trigger 只能是这三个值：manual 是人点的，schedule 是定时器，ci 是流水线。
    # 不接受任意字符串，否则门禁报告里会出现"trigger=test"这种无法归类的记录。
    trigger: str = Field(default="manual", pattern="^(manual|schedule|ci)$")


class CompareRequest(BaseModel):
    base_run_no: str
    candidate_run_no: str


@router.get("/ai/prompts")
def ai_prompts(ctx: Ctx) -> dict:
    """Prompt 版本清单：当前版本、历史版本、指纹、适用模型与变更记录。"""
    ctx.require("read")
    items = prompt_catalog()
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "agents": len(items),
                "with_meta": sum(1 for item in items if item["has_meta"]),
                # 没有变更记录的模板等于不可治理：提示词改了什么没人知道
                "missing_meta": [item["agent"] for item in items if not item["has_meta"]],
            },
        },
    )


@router.post("/ai/prompts/scan")
def ai_prompts_scan(ctx: Ctx) -> dict:
    """手动扫一遍提示词文件：登记新内容，为变化写审计。

    启动时本来就会自动扫一次，仍然保留手动入口，是因为"改完想立刻确认系统认出来了"
    不该靠重启服务来验证——而重启一次的生产成本，往往比改这句提示词还高。

    返回 `changed` 里的条目是**版本号没变、正文变了**的那些，它们最需要人看一眼。
    """
    report = prompt_audit.scan(ctx.session, actor=ctx.actor)
    ctx.session.commit()
    return respond(ctx, report)


@router.get("/ai/prompts/snapshots")
def ai_prompt_snapshots(
    ctx: Ctx,
    agent: str | None = Query(default=None, max_length=32),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict:
    """提示词内容登记表：每一份曾经生效过的正文。

    与 `/ai/prompts` 的区别：那个是"现在有哪些版本"，这里是"历史上出现过哪些正文"。
    同一版本号出现多行（多个 digest）就是被原地改过——`summary.rewritten` 直接点名。
    """
    ctx.require("read")
    stmt = select(PromptSnapshot)
    if agent:
        stmt = stmt.where(PromptSnapshot.agent == agent)
    stmt = stmt.order_by(
        PromptSnapshot.agent, PromptSnapshot.version, PromptSnapshot.first_seen_at.desc()
    ).limit(limit)
    rows = list(ctx.session.execute(stmt).scalars())
    live = {(item.agent, item.version, item.digest) for item in all_templates()}

    grouped: dict[tuple[str, str], list[PromptSnapshot]] = {}
    for row in rows:
        grouped.setdefault((row.agent, row.version), []).append(row)

    items = [
        {
            "agent": row.agent,
            "version": row.version,
            "digest": row.digest,
            "size": row.size,
            "path": row.path,
            "origin": row.origin,
            "attribution": row.origin_actor,
            "first_seen_at": row.first_seen_at.isoformat() if row.first_seen_at else None,
            "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else None,
            # 文件里现在是不是这份内容。false 不等于"作废"：可能是旧版本留档
            "current": (row.agent, row.version, row.digest) in live,
        }
        for row in rows
    ]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "contents": len(rows),
                "agents": len({row.agent for row in rows}),
                # 同一版本号对应多份内容 = 被原地改过。这是这张表存在的理由。
                "rewritten": sorted(
                    f"{name}/{version}" for (name, version), group in grouped.items() if len(group) > 1
                ),
            },
        },
    )


@router.get("/ai/prompts/changes")
def ai_prompt_changes(ctx: Ctx, limit: int = Query(default=50, ge=1, le=500)) -> dict:
    """提示词变更历史（读 `action_log`，不是另一份副本）。

    `unregistered=true` 的意思是：文件变了，但 `ai_release` 里查不到这个版本的发布记录。
    它不一定代表违规（可能正在灰度、可能只是本地开发），但它一定是"需要有人解释一句"的那一行。
    """
    ctx.require("read")
    decisions = list(prompt_audit.KIND_OF_DECISION)
    rows = list(
        ctx.session.execute(
            select(ActionLog)
            .where(ActionLog.decision.in_(decisions))
            .order_by(ActionLog.id.desc())
            .limit(limit)
        ).scalars()
    )
    items = []
    for row in rows:
        evidence = row.evidence or {}
        items.append(
            {
                "log_no": row.log_no,
                "kind": prompt_audit.KIND_OF_DECISION.get(row.decision, row.decision),
                "decision": row.decision,
                "agent": evidence.get("agent") or row.agent,
                "version": evidence.get("version") or row.prompt_version,
                "digest": evidence.get("digest"),
                "previous_digest": evidence.get("previous_digest"),
                "origin": evidence.get("origin"),
                "attribution": evidence.get("attribution"),
                "decision_by": row.decision_by,
                "decided_at": row.decision_at.isoformat() if row.decision_at else None,
                "release_no": evidence.get("release_no"),
                "unregistered": bool(evidence.get("unregistered")),
                "lines_added": evidence.get("lines_added"),
                "lines_removed": evidence.get("lines_removed"),
                "diff": evidence.get("diff"),
                "scanned_by": evidence.get("scanned_by"),
            }
        )
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "changed": sum(1 for item in items if item["kind"] == "changed"),
                "unregistered": sum(1 for item in items if item["unregistered"]),
            },
        },
    )


@router.get("/ai/models")
def ai_models(ctx: Ctx, window_minutes: int = Query(1440, ge=5, le=10080)) -> dict:
    """模型调用与成本视图：用了哪些模型、花了多少、成本来自估算还是账单口径。"""
    ctx.require("read")
    rows = ctx.session.execute(select(AgentRun).where(AgentRun.model.isnot(None)).limit(500)).scalars().all()
    by_model: dict[str, dict[str, Any]] = {}
    for row in rows:
        bucket = by_model.setdefault(
            row.model or "null",
            {"model": row.model or "null", "provider": row.model_provider, "runs": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0, "degraded": 0},
        )
        bucket["runs"] += 1
        bucket["tokens_in"] += int(row.tokens_in or 0)
        bucket["tokens_out"] += int(row.tokens_out or 0)
        bucket["cost_usd"] += float(row.cost_usd or 0)
        if row.degraded:
            bucket["degraded"] += 1
    items = sorted(by_model.values(), key=lambda item: item["cost_usd"], reverse=True)
    return respond(
        ctx,
        {
            "items": items,
            "pricing": pricing_table(),
            "budget": {
                "cost_budget_usd": ctx.settings.llm_cost_budget_usd,
                "token_budget": ctx.settings.llm_token_budget,
                # 预算为 0 时要说清楚是"没设限"，否则页面会显示"预算 0 美元"这种假告警
                "enabled": bool(ctx.settings.llm_cost_budget_usd or ctx.settings.llm_token_budget),
            },
            "window_minutes": window_minutes,
        },
    )


@router.post("/ai/eval/run")
def ai_eval_run(ctx: Ctx, payload: EvalRunRequest | None = None) -> dict:
    """跑一遍固定样本集。

    会真实触发 Agent 运行并产生模型成本，所以走 run_agent 能力闸门——
    只读角色能看报告，但不能靠点一下就把钱花出去。
    """
    ctx.require("run_agent")
    case_nos = payload.case_nos if payload else None
    if case_nos:
        unknown = [no for no in case_nos if no not in eval_service.CASES_BY_NO]
        if unknown:
            raise ApiError(400, "WH-400-EVAL_CASE_UNKNOWN", f"未知评测用例：{', '.join(unknown)}", {"unknown": unknown})
    report = eval_service.run_eval(
        ctx.session,
        ctx.clock,
        ctx.settings,
        case_nos=case_nos,
        actor=ctx.actor,
        trigger=payload.trigger if payload else "manual",
    )
    if payload and payload.note:
        report["note"] = payload.note
    return respond(ctx, report)


@router.get("/ai/eval/runs")
def ai_eval_runs(ctx: Ctx, limit: int = Query(20, ge=1, le=100)) -> dict:
    ctx.require("read")
    return respond(ctx, {"items": eval_service.list_runs(ctx.session, limit=limit)})


@router.get("/ai/eval/runs/{run_no}")
def ai_eval_run_detail(ctx: Ctx, run_no: str) -> dict:
    ctx.require("read")
    data = eval_service.get_run(ctx.session, run_no)
    if data is None:
        raise not_found("评测记录", run_no)
    return respond(ctx, data)


@router.post("/ai/eval/compare")
def ai_eval_compare(ctx: Ctx, payload: CompareRequest) -> dict:
    """与基线对比，给出上线门禁建议（pass / warn / block）。"""
    ctx.require("read")
    return respond(ctx, eval_service.compare_runs(ctx.session, payload.base_run_no, payload.candidate_run_no))


@router.get("/ai/routing")
def ai_routing(ctx: Ctx, lookback_hours: int = Query(24, ge=1, le=720)) -> dict:
    """模型路由视图：每个任务用什么档位、上限多少、候选模型现在健康不健康。

    与 `/ai/models` 的分工：那个回答"花了多少"，这个回答"为什么花在这个模型上"。
    """
    ctx.require("read")
    return respond(ctx, routing_service.routing_view(ctx.session, ctx.settings, lookback_hours=lookback_hours))


@router.get("/ai/routing/plan")
def ai_routing_plan(ctx: Ctx, agent: str = Query(..., min_length=2)) -> dict:
    """预演一次路由：不改任何状态，只回答"现在跑这个 Agent 会用哪个模型、为什么"。

    排查"为什么今天变慢/变贵"时最有价值的一步——不用真跑一次就能看到淘汰结果。
    """
    ctx.require("read")
    plan = routing_service.resolve_plan(ctx.session, ctx.settings, agent, {})
    return respond(ctx, plan.to_dict())


@router.get("/ai/eval/cases")
def ai_eval_cases(ctx: Ctx) -> dict:
    """样本集清单：跑之前能先看清要验什么。

    包含两部分：代码里固定的基线样本（`CASES`）与人工沉淀的回归样本
    （`ai_eval_sample`）。只列前者会让"这次为什么跑了 14 条"变成一个谜。
    """
    ctx.require("read")
    dynamic = eval_service.db_samples(ctx.session)
    rows = [
        {
            "case_no": case.case_no,
            "agent": case.agent,
            "kind": case.kind,
            "title": case.title,
            "input": case.input,
            "expect": case.expect,
            "note": case.note,
            "source": "baseline",
        }
        for case in eval_service.CASES
    ] + [
        {
            "case_no": case.case_no,
            "agent": case.agent,
            "kind": case.kind,
            "title": case.title,
            "input": case.input,
            "expect": case.expect,
            "note": case.note,
            "source": "sample",
        }
        for case in dynamic
    ]
    return respond(
        ctx,
        {
            "items": rows,
            "summary": {"baseline": len(eval_service.CASES), "samples": len(dynamic)},
        },
    )


# ---------------------------------------------------------------------------
# 闭环：门禁 / 发布台账 / 修订转样本 / 闭环视图
#
# 这三组端点补的是原来断掉的三根线，说明见 core/agents/governance.py 模块头。
# ---------------------------------------------------------------------------


class ReleaseRequest(BaseModel):
    agent: str = Field(min_length=2, max_length=32)
    prompt_version: str | None = Field(default=None, max_length=32)
    model: str | None = Field(default=None, max_length=64)
    reason: str | None = Field(default=None, max_length=300)


class SampleRequest(BaseModel):
    run_id: str = Field(min_length=4, max_length=32)
    revision_no: int | None = Field(default=None, ge=1)
    note: str | None = Field(default=None, max_length=500)


@router.get("/ai/gate")
def ai_gate(ctx: Ctx) -> dict:
    """当前发布门禁：最近一次评测的判定，以及它是否拦住发布。"""
    ctx.require("read")
    return respond(ctx, governance.gate_status(ctx.session))


@router.post("/ai/releases")
def ai_release(ctx: Ctx, payload: ReleaseRequest) -> dict:
    """登记一次 AI 能力发布。评测 block 时返回 409，并带回那次评测单号。"""
    ctx.require("read")
    result = governance.request_release(
        ctx.session,
        ctx.clock,
        actor=ctx.username or ctx.actor,
        agent=payload.agent,
        prompt_version=payload.prompt_version,
        model=payload.model,
        reason=payload.reason,
    )
    audit.record(
        ctx,
        "ai_released",
        {
            "release_no": result["release_no"],
            "agent": payload.agent,
            "prompt_version": payload.prompt_version,
            "model": payload.model,
            "eval_run_no": result["eval_run_no"],
            "verdict": result["verdict"],
        },
    )
    return respond(ctx, result)


@router.get("/ai/releases")
def ai_releases(ctx: Ctx, limit: int = Query(20, ge=1, le=100)) -> dict:
    ctx.require("read")
    rows = governance.list_releases(ctx.session, limit=limit)
    return respond(ctx, {"items": rows, "summary": {"total": len(rows)}})


@router.post("/ai/samples")
def ai_create_sample(ctx: Ctx, payload: SampleRequest) -> dict:
    """把一次人工修订沉淀成回归样本。样本的输入取自那次运行，而不是修订后的结论。"""
    ctx.require("read")
    result = governance.add_sample_from_revision(
        ctx.session,
        ctx.clock,
        actor=ctx.username or ctx.actor,
        run_id=payload.run_id,
        revision_no=payload.revision_no,
        note=payload.note,
    )
    audit.record(
        ctx,
        "ai_sample_created",
        {"case_no": result["case_no"], "agent": result["agent"], "source_ref": result["source_ref"]},
    )
    return respond(ctx, result)


@router.get("/ai/samples")
def ai_samples(ctx: Ctx, limit: int = Query(50, ge=1, le=200)) -> dict:
    ctx.require("read")
    rows = governance.list_samples(ctx.session, limit=limit)
    return respond(
        ctx,
        {
            "items": rows,
            "summary": {
                "total": len(rows),
                "from_revision": sum(1 for row in rows if row["source"] == "revision"),
                "enabled": sum(1 for row in rows if row["enabled"]),
            },
        },
    )


@router.get("/ai/closure")
def ai_closure(ctx: Ctx, days: int = Query(30, ge=1, le=365)) -> dict:
    """闭环视图：运行 → 采纳 → 修订 → 评测 → 发布。`gaps` 列出没在真正使用的那一环。"""
    ctx.require("read")
    return respond(ctx, governance.closure_summary(ctx.session, days=days))


# ---------------------------------------------------------------------------
# 提示词灰度：按 trace 稳定分桶，不覆盖调用方显式指定的版本
# ---------------------------------------------------------------------------


class GrayRuleRequest(BaseModel):
    agent: str = Field(min_length=2, max_length=32)
    versions: dict[str, int] = Field(description="版本 → 万分比权重，合计必须等于 10000")
    note: str | None = Field(default=None, max_length=200)


class GrayConfigRequest(BaseModel):
    rules: list[GrayRuleRequest]
    salt: str | None = Field(default=None, max_length=64)


@router.get("/ai/prompts/gray")
def ai_prompts_gray(ctx: Ctx) -> dict:
    ctx.require("read")
    return respond(ctx, prompt_gray.describe(ctx.settings))


@router.put("/ai/prompts/gray")
def ai_prompts_gray_put(ctx: Ctx, payload: GrayConfigRequest) -> dict:
    ctx.require("run_agent")
    from core.agents import prompts as prompt_service

    rules: dict[str, Any] = {}
    for item in payload.rules:
        available = set(prompt_service.versions(item.agent))
        if not available:
            raise ApiError(
                400, "WH-400-INVALID_ARGUMENT", f"未知 Agent：{item.agent}", {"agent": item.agent}
            )
        missing = sorted(set(item.versions) - available)
        if missing:
            raise ApiError(
                400,
                "WH-400-INVALID_ARGUMENT",
                f"{item.agent} 不存在这些版本：{', '.join(missing)}",
                {"agent": item.agent, "missing": missing},
            )
        rules[item.agent] = {"versions": item.versions, "note": item.note or ""}
    try:
        state = prompt_gray.save_state(rules, payload.salt or "wh-prompt-gray-v1", settings=ctx.settings)
    except ValueError as exc:
        raise ApiError(400, "WH-400-INVALID_ARGUMENT", str(exc)) from exc

    audit.record(ctx, "prompt_gray_updated", {"agents": sorted(rules), "salt": state["salt"]})
    return respond(ctx, state)


# ---------------------------------------------------------------------------
# 数据范围：账号可见哪些仓库、哪些店铺
# ---------------------------------------------------------------------------


class ScopeRequest(BaseModel):
    """一次范围写入。

    两个字段都可缺省，且**缺省与空数组语义不同**：
    - 缺省（None）= 不动这个维度，"我只想改店铺范围"不应该顺手把仓库范围清掉；
    - 空数组 = 显式全拒，落哨兵行。

    正因为这个区别，不能用 `default_factory=list`：那样缺省会被当成"清空"，
    一次只想改店铺的写入就会把某人的仓库权限全部收回，而界面上看不出发生了什么。
    """

    subject_type: str = Field(pattern="^(user|role)$")
    subject_id: str = Field(min_length=2, max_length=64)
    warehouses: list[str] | None = Field(default=None, max_length=100)
    stores: list[str] | None = Field(default=None, max_length=100)


@router.get("/ai/scopes")
def ai_scopes(ctx: Ctx, subject_type: str = "user", subject_id: str = "") -> dict:
    ctx.require("read")
    from sqlalchemy import select

    from core.db.models import DataScope, DataScopeStore

    def load(model, column):
        stmt = select(model).where(model.subject_type == subject_type)
        if subject_id:
            stmt = stmt.where(model.subject_id == subject_id)
        return ctx.session.execute(stmt.order_by(model.subject_id, column)).scalars().all()

    grouped: dict[str, dict[str, set[str]]] = {}
    for row in load(DataScope, DataScope.warehouse_code):
        bucket = grouped.setdefault(row.subject_id, {"warehouses": set(), "stores": set()})
        if row.warehouse_code != DENY_ALL:
            bucket["warehouses"].add(row.warehouse_code)
    for row in load(DataScopeStore, DataScopeStore.store_code):
        bucket = grouped.setdefault(row.subject_id, {"warehouses": set(), "stores": set()})
        if row.store_code != DENY_ALL:
            bucket["stores"].add(row.store_code)
    return respond(
        ctx,
        {
            "items": [
                {
                    "subject_type": subject_type,
                    "subject_id": key,
                    "warehouses": sorted(value["warehouses"]),
                    "stores": sorted(value["stores"]),
                }
                for key, value in sorted(grouped.items())
            ],
            # 有行但没有实际编码，说明这一维度是"显式全拒"。单独给一个布尔，
            # 前端不必靠"列表为空"猜——空列表也可能只是还没配。
            "note": "未配置的主体不限制（兼容存量账号）；空列表表示显式拒绝一切访问",
        },
    )


@router.put("/ai/scopes")
def ai_scopes_put(ctx: Ctx, payload: ScopeRequest) -> dict:
    ctx.require("run_agent")
    from sqlalchemy import delete, select

    from core.clock import DbClock
    from core.db.models import DataScope, DataScopeStore, Store, Warehouse
    from core.ids import ulid

    if payload.warehouses is None and payload.stores is None:
        raise ApiError(
            400,
            "WH-400-INVALID_ARGUMENT",
            "至少要给出 warehouses 或 stores 之一；两个都不给等于一次什么都没改的写入",
            {"subject_type": payload.subject_type, "subject_id": payload.subject_id},
        )

    now = DbClock(ctx.session).now()

    def replace(model, column, wanted: list[str], valid: set[str], label: str) -> list[str]:
        unknown = sorted(set(wanted) - valid)
        if unknown:
            raise ApiError(
                400,
                "WH-400-INVALID_ARGUMENT",
                f"不存在的{label}：{', '.join(unknown)}",
                {"unknown": unknown},
            )
        ctx.session.execute(
            delete(model).where(
                model.subject_type == payload.subject_type, model.subject_id == payload.subject_id
            )
        )
        # 空数组是一次显式授权动作，必须落一行哨兵；否则会被读成"未配置、不限制"。
        for code in (wanted or [DENY_ALL]):
            ctx.session.add(
                model(
                    id=ulid(),
                    subject_type=payload.subject_type,
                    subject_id=payload.subject_id,
                    **{column: code},
                    created_by=ctx.actor,
                    created_at=now,
                )
            )
        return wanted

    warehouses: list[str] | None = None
    stores: list[str] | None = None
    if payload.warehouses is not None:
        warehouses = replace(
            DataScope,
            "warehouse_code",
            sorted(set(payload.warehouses)),
            set(ctx.session.execute(select(Warehouse.code)).scalars().all()),
            "仓库",
        )
    if payload.stores is not None:
        stores = replace(
            DataScopeStore,
            "store_code",
            sorted(set(payload.stores)),
            set(ctx.session.execute(select(Store.code)).scalars().all()),
            "店铺",
        )
    ctx.session.flush()

    audit.record(
        ctx,
        "data_scope_updated",
        {
            "subject_type": payload.subject_type,
            "subject_id": payload.subject_id,
            # 没动的维度记 None 而不是 []：审计要能分辨"收紧了"和"没碰"。
            "warehouses": warehouses,
            "stores": stores,
        },
    )
    empty = [name for name, value in (("仓库", warehouses), ("店铺", stores)) if value == []]
    empty_text = "、".join(empty)
    return respond(
        ctx,
        {
            "subject_type": payload.subject_type,
            "subject_id": payload.subject_id,
            "warehouses": warehouses,
            "stores": stores,
            "note": f"空列表的{empty_text}维度表示显式拒绝一切访问（不是恢复不限制）" if empty else "",
        },
    )
