"""元数据、口径、制度检索、健康检查。"""

from __future__ import annotations

from fastapi import APIRouter, Query
from sqlalchemy import select

from apps.api.deps import Ctx
from apps.api.envelope import respond
from core.agents.registry import list_agents
from core.calc import FormulaRegistry
from core.db.models import PolicyDoc, Warehouse
from core.gate.rules import ALL_RULES, ROLE_CAPABILITIES
from core.tools.query import trust_score
from core.tools.rag import search_policy
from core.tools.registry import catalog
from core.tools.spec import ToolContext

router = APIRouter(prefix="/meta", tags=["meta"])

DICTIONARIES = {
    "ledger_event_type": ["receipt", "issue", "transfer_in", "transfer_out", "return_in", "adj_increase", "adj_decrease", "freeze", "unfreeze"],
    "batch_quality_status": ["good", "damaged", "pending_qc", "scrapped"],
    "sellable_status": ["available", "reserved", "frozen", "unsellable"],
    "approval_status": ["pending", "partially_approved", "approved", "rejected", "expired"],
    "action_status": ["draft", "pending", "approved", "executed", "rejected", "expired", "failed"],
    "action_type": ["purchase_request", "transfer_request", "disposition", "count_task", "review_ticket", "write_back_sellable"],
    "grading": ["sellable", "refurbish", "liquidate", "scrap"],
    "refund_status": ["none", "requested", "done"],
    "physical_status": ["not_returned", "in_transit", "received"],
    "qc_status": ["pending", "in_progress", "passed", "failed"],
    "run_status": ["queued", "running", "succeeded", "failed", "degraded", "cancelled"],
    "fault_code": [
        "F1_SHORT_RECEIPT",
        "F2_LATE_ARRIVAL",
        "F3_MISPLACE_BIN",
        "F4_RESERVATION_LEAK",
        "F5_DUPLICATE_RECEIPT",
        "F6_NEGATIVE_STOCK",
        "F7_RETURN_NO_QC",
    ],
    "quality_flag": ["ok", "stale", "partial", "missing"],
    "risk_level": ["red", "yellow", "green"],
    "error_code": [
        "WH-400-INVALID_ARGUMENT",
        "WH-401-UNAUTHENTICATED",
        "WH-403-FORBIDDEN",
        "WH-403-TOOL_NOT_ALLOWED",
        "WH-404-NOT_FOUND",
        "WH-409-DUPLICATE",
        "WH-409-NOT_APPROVED",
        "WH-409-STALE_SNAPSHOT",
        "WH-422-RULE_VIOLATION",
        "WH-422-CONSTRAINT_INFEASIBLE",
        "WH-429-RATE_LIMITED",
        "WH-500-INTERNAL",
        "WH-503-TOOL_UNAVAILABLE",
        "WH-503-AGENT_DISABLED",
    ],
    "currency": ["USD", "CNY", "EUR", "JPY"],
}

CALIBER = [
    {
        "key": "coverage_days",
        "title": "覆盖天数",
        "formula": "可售 ÷ 7 日均日销",
        "note": "日均必须带窗口；不含在途，含在途的口径叫可供天数",
    },
    {
        "key": "net_requirement",
        "title": "净需求",
        "formula": "日均 ×（交期 + 复核周期）+ 安全库存 − 可售 − 保护期内到货，再按箱规上取整",
        "note": "只有可售日 ≤ 首次缺口日的在途才可抵扣",
    },
    {
        "key": "aging",
        "title": "库龄",
        "formula": "分析日 − 批次首次入库日",
        "note": "调拨、退货回仓均不重置计龄起点；平台库龄与全链路库龄双列",
    },
    {
        "key": "holding_cost",
        "title": "持有成本",
        "formula": "占用金额 × 年化 28% × 天数 ÷ 365，向下取整到 10",
        "note": "30 天口径对应 210 USD（360 件 × 26 USD）",
    },
    {
        "key": "diff",
        "title": "账实差异",
        "formula": "实盘 − 账面",
        "note": "复核前只称差异，不称丢失；金额 = 差异 × 单位成本",
    },
    {
        "key": "trust_score",
        "title": "库存可信度",
        "formula": "1 − |差异|/账面 × 2 − 0.02 × 异常项数",
        "note": "异常项：收货缺口、扫码缺失、同步缺回执、预留泄漏",
    },
]


@router.get("/dictionaries")
def dictionaries(ctx: Ctx) -> dict:
    ctx.require("read")
    return respond(ctx, DICTIONARIES)


@router.get("/warehouses")
def warehouses(ctx: Ctx) -> dict:
    ctx.require("read")
    rows = ctx.session.execute(select(Warehouse).order_by(Warehouse.is_primary.desc())).scalars().all()
    return respond(
        ctx,
        [
            {
                "code": row.code,
                "name": row.name,
                "region": row.region,
                "timezone": row.timezone,
                "is_primary": row.is_primary,
                "active": row.active,
            }
            for row in rows
        ],
    )


@router.get("/caliber")
def caliber(ctx: Ctx) -> dict:
    ctx.require("read")
    return respond(ctx, CALIBER)


@router.get("/agents")
def agents(ctx: Ctx) -> dict:
    ctx.require("read")
    return respond(ctx, {"agents": list_agents(), "tools": catalog(), "formulas": FormulaRegistry.list()})


@router.get("/roles")
def roles(ctx: Ctx) -> dict:
    ctx.require("read")
    return respond(
        ctx,
        {
            "roles": {role: sorted(caps) for role, caps in ROLE_CAPABILITIES.items()},
            "rules": ALL_RULES,
            "trust_score": trust_score(ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)),
        },
    )


@router.get("/policies")
def policies(ctx: Ctx) -> dict:
    ctx.require("read")
    rows = ctx.session.execute(select(PolicyDoc).order_by(PolicyDoc.doc_code)).scalars().all()
    return respond(
        ctx,
        [
            {
                "doc_code": row.doc_code,
                "title": row.title,
                "version": row.version,
                "effective_from": row.effective_from.isoformat(),
            }
            for row in rows
        ],
    )


@router.get("/policies/search")
def policy_search(ctx: Ctx, q: str = Query(..., min_length=1), top_k: int = 3) -> dict:
    ctx.require("read")
    data, source = search_policy(
        ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings), query=q, top_k=min(top_k, 10)
    )
    return respond(ctx, {"query": q, "results": data, "quality_flag": source.quality_flag})


@router.get("/knowledge")
def knowledge_meta(ctx: Ctx) -> dict:
    """知识库运行模式：前端 P44 用它驱动两件事，仅此而已。

    1. `rag_embed_mode`：解析成**实际生效值**（auto → 配了 LLM 是 hub，否则 hashing）。
       前端不该自己推断 llm_enabled——那是后端事实；如果在这里返回原始的 "auto"，
       页面就得复制一遍 build_embedder 的判定逻辑，两处口径迟早漂移。
    2. `rag_multi_tenant`：租户 Tab 的显隐依据。关着时前端**不渲染** Tab，
       而不是渲染出来点进去吃 404——"资源不存在"不该以可点击的 Tab 形式出现。

    不放 rag_max_chunks 之类的运行参数：那些是容量事实，页面层不拿它做判断，
    503 时后端错误码自会说明原因。
    """
    settings = ctx.settings
    embed_mode = settings.rag_embed_mode
    if embed_mode == "auto":
        # 与 build_embedder 的 auto 分支同一判定口径（embedding.py §build_embedder）
        embed_mode = "hub" if settings.llm_enabled else "hashing"
    return respond(ctx, {"rag_embed_mode": embed_mode, "rag_multi_tenant": settings.rag_multi_tenant})
