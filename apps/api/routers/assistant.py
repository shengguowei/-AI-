"""全局 AI 助手：自然语言问数、操作指引、页面导航。

这不是"再做一个聊天框"，而是把系统里已经算好的东西用一句话问出来。四条约束
写在实现里，而不是写在文档里：

1. **AI 不是越权后门**。每个意图都声明所需权限点，`_dispatch` 在**执行取数之前**
   就完成权限判定。没权限的意图根本不会跑 handler —— 不是"查出来再决定说不说"，
   后者一旦有人加了日志或缓存，数值就漏了。答案里也不会出现任何数字。
2. **问数全部确定性计算，LLM 不碰数字**。库存金额、断货天数、待审批张数都直接
   读库或复用既有工具（`core.tools.query`），否则模型会把 12,345 说成 12,000，
   而这类错误在演示里最难被发现也最致命。
3. **每条结论必须能溯源**。数据类回答一律带 `citations`（表名 + 主键），
   前端点得进去；这与页面上的证据表是同一套口径。
4. **不知道就说不知道**。没命中任何意图时返回 `kind="unknown"` 与可问清单，
   不编一个"根据系统数据……"的漂亮空话。

第 5 条是体验约束：**引导类问题回前端渲染**。问"这页怎么用"时后端只返回
`kind="page_help"` 与页面 key，具体文案由前端 `help/content.ts` 提供 ——
同一份说明只有一个真值源，不会出现"AI 说三步、帮助中心说四步"。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.agents.llm import get_llm
from core.db.models import (
    OPEN_APPROVAL_STATUSES,
    Approval,
    DiscrepancyCase,
    InboundOrder,
    InboundOrderLine,
    InboundQcCase,
    InventorySnapshot,
    InventorySnapshotLine,
    ReturnCase,
    TaskTicket,
)
from core.domain import snapshot as snapshot_service
from core.errors import invalid_argument
from core.tools import query as query_tools
from core.tools.spec import ToolContext

# 助手本身对"登录后能看到工作台"的人开放；具体能问什么由每个意图的 permissions 决定。
# 只校验 workbench:view 是不够的——`profile:view` 的角色（例如只有账号页的岗位）
# 也该能用助手问"我有哪些权限"，所以这里用任一放行。
router = APIRouter(
    prefix="/assistant",
    tags=["assistant"],
    dependencies=[Depends(require_any("workbench:view", "profile:view"))],
)

# 页面 key → 该页的权限点。action 只给 key，前端用自己那份 PAGES 过滤，
# 避免"后端推荐了一个点进去 403 的页面"。
ACTION_PAGE_PERMISSION: dict[str, str] = {
    "p0": "workbench:cross",
    "p1": "workbench:cross",
    "p2": "replenishment:read",
    "p3": "discrepancy:read",
    "p4": "aging:read",
    "p5": "returns:read",
    "p6": "approval:read",
    "p12": "purchase:read",
    "p13": "promotion:read",
    "p14": "service:read",
    "p15": "finance:read",
    "p16": "logistics:read",
    "p22": "fba:read",
    "p23": "review:read",
    "p17": "inbound:read",
    "p18": "profile:view",
}


# --------------------------------------------------------------------------- #
# 通用小工具
# --------------------------------------------------------------------------- #


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _money(value: Any) -> str:
    """金额统一千分位、两位小数。表格里也用字符串，避免前端各自决定精度。"""
    try:
        return f"{Decimal(str(value)):,.2f}"
    except Exception:  # noqa: BLE001 - 展示层不该因为脏数据挂掉
        return str(value)


def _int(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except Exception:  # noqa: BLE001
        return str(value)


def _table(columns: list[tuple[str, str]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """表格结构统一：列定义与行同源，前端不需要猜字段含义。"""
    return {"columns": [{"key": key, "label": label} for key, label in columns], "rows": rows}


def _cite(table: str, pk: Any, label: str) -> dict[str, str]:
    return {"table": table, "pk": str(pk), "label": label}


def _action(page: str, label: str) -> dict[str, str]:
    return {"page": page, "label": label, "permission": ACTION_PAGE_PERMISSION.get(page, "")}


@dataclass
class AskCtx:
    """一次提问的上下文。带 `tool_ctx` 是为了复用既有查询工具，不另写一套取数。"""

    ctx: Ctx
    tool_ctx: ToolContext
    question: str

    @property
    def session(self):
        return self.ctx.session


# --------------------------------------------------------------------------- #
# 各意图的取数实现
# --------------------------------------------------------------------------- #


def _snapshot_rows(ctx: AskCtx) -> list[InventorySnapshotLine]:
    version = snapshot_service.current_version(ctx.session)
    if not version:
        return []
    return list(
        ctx.session.execute(
            select(InventorySnapshotLine)
            .join(InventorySnapshot, InventorySnapshot.id == InventorySnapshotLine.snapshot_id)
            .where(InventorySnapshot.snapshot_version == version)
        )
        .scalars()
        .all()
    )


def _inventory_value(ctx: AskCtx) -> dict[str, Any]:
    rows = _snapshot_rows(ctx)
    version = snapshot_service.current_version(ctx.session)
    if not rows:
        return _answer(
            kind="data",
            answer="当前还没有库存快照，无法给出金额。请先在「仿真控制台」生成快照，或等待下一次同步任务。",
            actions=[_action("p7", "生成快照")],
        )
    stock_value = sum((Decimal(str(row.amount)) for row in rows), Decimal("0"))
    total_qty = sum(row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty for row in rows)
    sellable = sum(row.available_qty for row in rows)
    over_90 = sum(
        row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty for row in rows if row.age_days > 90
    )
    currency = rows[0].currency or "USD"

    by_wh: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = by_wh.setdefault(row.warehouse_code, {"qty": 0, "amount": Decimal("0")})
        item["qty"] += row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty
        item["amount"] += Decimal(str(row.amount))

    table_rows = [
        {"warehouse": code, "qty": _int(item["qty"]), "amount": _money(item["amount"])}
        for code, item in sorted(by_wh.items(), key=lambda kv: kv[1]["amount"], reverse=True)
    ]
    share = (over_90 / total_qty * 100) if total_qty else 0
    return _answer(
        kind="data",
        answer=(
            f"当前库存金额 {_money(stock_value)} {currency}，共 {_int(total_qty)} 件，"
            f"其中可售 {_int(sellable)} 件。库龄超 90 天的货占 {share:.1f}%，"
            f"口径为快照 {version}。"
        ),
        facts=[
            {"label": "库存金额", "value": f"{_money(stock_value)} {currency}"},
            {"label": "总件数", "value": _int(total_qty)},
            {"label": "可售件数", "value": _int(sellable)},
            {"label": "超 90 天占比", "value": f"{share:.1f}%"},
            {"label": "快照版本", "value": str(version or "—")},
        ],
        table=_table(
            [("warehouse", "仓库"), ("qty", "总件数"), ("amount", "金额")],
            table_rows,
        ),
        citations=[_cite("inventory_snapshot", version or "—", f"快照 {version}（{len(rows)} 行明细）")],
        actions=[_action("p15", "打开资金与成本"), _action("p1", "打开全局概览")],
    )


def _stockout(ctx: AskCtx) -> dict[str, Any]:
    rows = query_tools.risk_rows(ctx.tool_ctx)
    risky = [row for row in rows if row["level"] != "green"]
    if not risky:
        return _answer(
            kind="data",
            answer="当前没有红色或黄色库存风险的 SKU，最低覆盖天数也在 30 天以上。",
            facts=[{"label": "风险 SKU 数", "value": "0"}],
            citations=[_cite("inventory_snapshot", snapshot_service.current_version(ctx.session) or "—", "库存快照")],
            actions=[_action("p2", "打开补货与断货")],
        )
    reds = [row for row in risky if row["level"] == "red"]
    head = reds[0] if reds else risky[0]
    # coverage 是 float，直接 f-string 会输出「4.0 天」。展示层宁可多写一行格式化，
    # 也不要让用户在「4 天」和「4.0 天」两种写法之间怀疑口径。
    def _days(value: Any) -> str:
        return "—" if value is None else f"{float(value):g} 天"

    gap_text = f"，预计 {head['gap_date']} 首次缺货" if head.get("gap_date") else ""
    table_rows = []
    for row in risky[:8]:
        table_rows.append(
            {
                "sku": row["sku"],
                "warehouse": row["warehouse_code"],
                "available": _int(row["available_qty"]),
                "coverage": _days(row.get("coverage_days")),
                "gap_date": row.get("gap_date") or "—",
                "level": "断货风险" if row["level"] == "red" else "需关注",
            }
        )
    return _answer(
        kind="data",
        answer=(
            f"共 {len(risky)} 个 SKU 存在库存风险，其中 {len(reds)} 个红色（≤14 天）。"
            f"最紧的是 {head['sku']} @ {head['warehouse_code']}，可用 {head['available_qty']} 件、"
            f"覆盖 {_days(head.get('coverage_days'))}{gap_text}。"
        ),
        facts=[
            {"label": "红色风险", "value": f"{len(reds)} 个 SKU"},
            {"label": "需关注", "value": f"{len(risky) - len(reds)} 个 SKU"},
            {"label": "最短覆盖", "value": _days(head.get("coverage_days"))},
        ],
        table=_table(
            [
                ("sku", "SKU"),
                ("warehouse", "仓库"),
                ("available", "可用"),
                ("coverage", "覆盖天数"),
                ("gap_date", "首个缺口日"),
                ("level", "风险等级"),
            ],
            table_rows,
        ),
        citations=[
            _cite("inventory_snapshot_line", f"{row['sku']}@{row['warehouse_code']}", f"{row['sku']} 库存明细")
            for row in risky[:3]
        ],
        actions=[_action("p2", "打开补货与断货"), _action("p12", "去下采购单")],
    )


def _pending_approval(ctx: AskCtx) -> dict[str, Any]:
    rows = list(
        ctx.session.execute(
            select(Approval)
            .where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
            .order_by(Approval.requested_at.asc(), Approval.id)
        )
        .scalars()
        .all()
    )
    now = datetime.now(UTC)
    if not rows:
        return _answer(
            kind="data",
            answer="当前没有待处理的审批单，审批队列是空的。",
            facts=[{"label": "待审批", "value": "0 张"}],
            actions=[_action("p6", "打开审批与审计")],
        )
    expired = [row for row in rows if row.expires_at and (row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=UTC)) < now]
    oldest = rows[0]
    oldest_at = oldest.requested_at if oldest.requested_at.tzinfo else oldest.requested_at.replace(tzinfo=UTC)
    hours = (now - oldest_at).total_seconds() / 3600
    expired_ids = {id(row) for row in expired}
    oldest = rows[0]
    oldest_at = oldest.requested_at if oldest.requested_at.tzinfo else oldest.requested_at.replace(tzinfo=UTC)
    hours = (now - oldest_at).total_seconds() / 3600
    table_rows = [
        {
            "approval_no": row.approval_no,
            "biz_type": row.biz_type,
            "amount": f"{_money(row.amount)} {row.currency or ''}".strip() if row.amount is not None else "—",
            "requested_by": row.requested_by,
            "status": "已超时待失效" if id(row) in expired_ids else "待审批",
        }
        for row in rows[:8]
    ]
    return _answer(
        kind="data",
        answer=(
            f"有 {len(rows)} 张审批单在等决定，最早一张 {oldest.approval_no} 已停留 {hours:.1f} 小时。"
            + (f"其中 {len(expired)} 张已超过 24 小时有效期，需要重新提交或尽快处理。" if expired else "")
        ),
        facts=[
            {"label": "待审批", "value": f"{len(rows)} 张"},
            {"label": "已超期", "value": f"{len(expired)} 张"},
            {"label": "最长停留", "value": f"{hours:.1f} 小时"},
        ],
        table=_table(
            [
                ("approval_no", "审批单号"),
                ("biz_type", "业务类型"),
                ("amount", "金额"),
                ("requested_by", "提交人"),
                ("status", "状态"),
            ],
            table_rows,
        ),
        citations=[_cite("approval", row.approval_no, f"审批单 {row.approval_no}") for row in rows[:3]],
        actions=[_action("p6", "去审批")],
    )


def _discrepancy(ctx: AskCtx) -> dict[str, Any]:
    rows = list(
        ctx.session.execute(
            select(DiscrepancyCase)
            .where(DiscrepancyCase.status.in_(["open", "reviewing"]))
            .order_by(DiscrepancyCase.detected_at.desc(), DiscrepancyCase.id.desc())
        )
        .scalars()
        .all()
    )
    if not rows:
        return _answer(
            kind="data",
            answer="当前没有未闭环的账实差异，库存可信度没有扣分项。",
            facts=[{"label": "未闭环差异", "value": "0 单"}],
            actions=[_action("p3", "打开账实差异")],
        )
    total_diff = sum(abs(row.diff_qty) for row in rows)
    table_rows = [
        {
            "case_no": row.case_no,
            "sku": row.sku,
            "warehouse": row.warehouse_code,
            "diff_qty": f"{row.diff_qty:+d}",
            "status": {"open": "待复核", "reviewing": "复核中"}.get(row.status, row.status),
            "detected_at": _iso(row.detected_at) or "—",
        }
        for row in rows[:8]
    ]
    return _answer(
        kind="data",
        answer=(
            f"有 {len(rows)} 单账实差异未闭环，累计偏差 {total_diff} 件。"
            f"最新一单 {rows[0].case_no} 是 {rows[0].sku} @ {rows[0].warehouse_code}，差 {rows[0].diff_qty:+d} 件。"
            "未闭环差异会拉低库存可信度，补货建议会一并收紧。"
        ),
        facts=[
            {"label": "未闭环差异", "value": f"{len(rows)} 单"},
            {"label": "累计偏差", "value": f"{total_diff} 件"},
        ],
        table=_table(
            [
                ("case_no", "差异单号"),
                ("sku", "SKU"),
                ("warehouse", "仓库"),
                ("diff_qty", "差异件数"),
                ("status", "状态"),
                ("detected_at", "发现时间"),
            ],
            table_rows,
        ),
        citations=[_cite("discrepancy_case", row.case_no, f"差异单 {row.case_no}") for row in rows[:3]],
        actions=[_action("p3", "打开账实差异")],
    )


def _returns(ctx: AskCtx) -> dict[str, Any]:
    rows = list(
        ctx.session.execute(
            select(ReturnCase)
            .where(ReturnCase.qc_status.in_(["pending", "in_progress"]))
            .order_by(ReturnCase.created_at.desc(), ReturnCase.id.desc())
        )
        .scalars()
        .all()
    )
    if not rows:
        return _answer(
            kind="data",
            answer="当前没有待质检的退货单。",
            facts=[{"label": "待质检退货", "value": "0 单"}],
            actions=[_action("p5", "打开退货分级")],
        )
    qty = sum(row.qty for row in rows)
    table_rows = [
        {
            "rma_no": row.rma_no,
            "sku": row.sku,
            "qty": _int(row.qty),
            "reason": row.reason_code or "—",
            "qc_status": "待质检" if row.qc_status == "pending" else "质检中",
        }
        for row in rows[:8]
    ]
    return _answer(
        kind="data",
        answer=(
            f"有 {len(rows)} 单退货已回仓待质检，共 {qty} 件。"
            "未完成质检的退货不计入可售库存，所以它们既不在货架上、也不在账上的可售量里。"
        ),
        facts=[
            {"label": "待质检退货", "value": f"{len(rows)} 单"},
            {"label": "待判定件数", "value": f"{qty} 件"},
        ],
        table=_table(
            [("rma_no", "退货单号"), ("sku", "SKU"), ("qty", "件数"), ("reason", "原因码"), ("qc_status", "质检状态")],
            table_rows,
        ),
        citations=[_cite("return_case", row.rma_no, f"退货单 {row.rma_no}") for row in rows[:3]],
        actions=[_action("p5", "打开退货分级")],
    )


def _aging(ctx: AskCtx) -> dict[str, Any]:
    rows = _snapshot_rows(ctx)
    aged = [row for row in rows if row.age_days > 90]
    if not rows:
        return _answer(kind="data", answer="当前没有库存快照，无法判断库龄。", actions=[_action("p7", "生成快照")])
    if not aged:
        return _answer(
            kind="data",
            answer="当前没有库龄超过 90 天的库存，暂时不需要清货处置。",
            facts=[{"label": "超 90 天", "value": "0 行"}],
            actions=[_action("p4", "打开库龄与处置")],
        )
    total = sum(row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty for row in aged)
    amount = sum((Decimal(str(row.amount)) for row in aged), Decimal("0"))
    by_sku: dict[str, dict[str, Any]] = {}
    for row in aged:
        item = by_sku.setdefault(row.sku, {"qty": 0, "days": 0, "amount": Decimal("0")})
        item["qty"] += row.available_qty + row.reserved_qty + row.unsellable_qty + row.frozen_qty
        item["days"] = max(item["days"], row.age_days)
        item["amount"] += Decimal(str(row.amount))
    table_rows = [
        {"sku": sku, "qty": _int(item["qty"]), "max_age": f"{item['days']} 天", "amount": _money(item["amount"])}
        for sku, item in sorted(by_sku.items(), key=lambda kv: kv[1]["qty"], reverse=True)
    ]
    return _answer(
        kind="data",
        answer=f"库龄超 90 天的库存有 {total} 件、金额 {_money(amount)}，涉及 {len(by_sku)} 个 SKU。",
        facts=[
            {"label": "超 90 天件数", "value": _int(total)},
            {"label": "占用金额", "value": _money(amount)},
            {"label": "涉及 SKU", "value": f"{len(by_sku)} 个"},
        ],
        table=_table(
            [("sku", "SKU"), ("qty", "件数"), ("max_age", "最长库龄"), ("amount", "金额")],
            table_rows,
        ),
        citations=[_cite("inventory_snapshot_line", row.sku, f"{row.sku} 库龄明细") for row in aged[:3]],
        actions=[_action("p4", "打开库龄与处置")],
    )


def _inbound_qc(ctx: AskCtx) -> dict[str, Any]:
    lines = list(
        ctx.session.execute(
            select(InboundOrderLine).where(InboundOrderLine.qc_state.notin_(["sellable", "rejected"]))
        )
        .scalars()
        .all()
    )
    cases = list(
        ctx.session.execute(select(InboundQcCase).where(InboundQcCase.status == "open")).scalars().all()
    )
    if not lines and not cases:
        return _answer(
            kind="data",
            answer="当前没有在检的入库行，也没有未闭环的质检异常。",
            facts=[{"label": "在检行", "value": "0"}],
            actions=[_action("p17", "打开入库质检")],
        )
    table_rows = [
        {
            "sku": line.sku,
            "qty": _int(line.qty_ordered),
            "state": line.qc_state,
            "cycle": f"第 {line.qc_cycle} 轮",
        }
        for line in lines[:8]
    ]
    route_label = {"rework": "返工", "investigation": "调查", "rejection": "拒收转运"}
    open_desc = "、".join(sorted({route_label.get(case.route, case.route) for case in cases})) or "无"
    return _answer(
        kind="data",
        answer=(
            f"有 {len(lines)} 行货在质检流程中，尚未计入可售；"
            f"{len(cases)} 个异常未闭环（类型：{open_desc}）。"
            "这些货要等八道卡点全过、执行「转可售」之后才会出现在库存里。"
        ),
        facts=[
            {"label": "在检行", "value": f"{len(lines)} 行"},
            {"label": "未闭环异常", "value": f"{len(cases)} 个"},
        ],
        table=_table(
            [("sku", "SKU"), ("qty", "订购数"), ("state", "当前卡点"), ("cycle", "轮次")],
            table_rows,
        ),
        citations=[_cite("inbound_order_line", line.sku, f"{line.sku} 在检行") for line in lines[:3]],
        actions=[_action("p17", "打开入库质检")],
    )


def _logistics(ctx: AskCtx) -> dict[str, Any]:
    rows = list(
        ctx.session.execute(
            select(InboundOrderLine, InboundOrder)
            .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
            .where(InboundOrder.status == "open")
            .order_by(InboundOrderLine.expected_arrival_date.asc(), InboundOrderLine.id)
        ).all()
    )
    if not rows:
        return _answer(
            kind="data",
            answer="当前没有在途批次，没有等待到仓的货。",
            facts=[{"label": "在途行", "value": "0"}],
            actions=[_action("p16", "打开在途与入仓")],
        )
    qty = sum(line.qty_open for line, _ in rows)
    table_rows = [
        {
            "po_no": order.po_no,
            "sku": line.sku,
            "qty_open": _int(line.qty_open),
            "eta": _iso(line.expected_arrival_date) or "—",
            "mode": "海运" if line.mode == "sea" else line.mode,
        }
        for line, order in rows[:8]
    ]
    first_eta = _iso(rows[0][0].expected_arrival_date) or "未定"
    return _answer(
        kind="data",
        answer=(
            f"有 {len(rows)} 行货在途，未到仓 {qty} 件，最早一批预计 {first_eta} 到仓。"
            "在途算进覆盖天数，但不算可用库存——补货建议已经把它们考虑进去了。"
        ),
        facts=[
            {"label": "在途行", "value": f"{len(rows)} 行"},
            {"label": "在途件数", "value": _int(qty)},
            {"label": "最早到仓", "value": first_eta},
        ],
        table=_table(
            [("po_no", "采购单"), ("sku", "SKU"), ("qty_open", "未到件数"), ("eta", "预计到仓"), ("mode", "运输方式")],
            table_rows,
        ),
        citations=[_cite("inbound_order_line", line.sku, f"{order.po_no} / {line.sku}") for line, order in rows[:3]],
        actions=[_action("p16", "打开在途与入仓")],
    )


def _service(ctx: AskCtx) -> dict[str, Any]:
    rows = list(
        ctx.session.execute(
            select(TaskTicket).where(TaskTicket.status == "open").order_by(TaskTicket.created_at.desc(), TaskTicket.id.desc())
        )
        .scalars()
        .all()
    )
    if not rows:
        return _answer(
            kind="data",
            answer="当前没有未关闭的客服工单。",
            facts=[{"label": "未关闭工单", "value": "0"}],
            actions=[_action("p14", "打开客服工单")],
        )
    urgent = [row for row in rows if (row.priority or "normal") in ("urgent", "high")]
    table_rows = [
        {
            "ticket_no": row.ticket_no,
            "type": row.type,
            "sku": row.sku or "—",
            "priority": row.priority or "normal",
            "due_at": _iso(row.due_at) or "—",
        }
        for row in rows[:8]
    ]
    return _answer(
        kind="data",
        answer=(
            f"有 {len(rows)} 张工单未关闭，其中 {len(urgent)} 张是紧急/高优先级。"
            "超过 SLA 未处理的工单会在工作台标红。"
        ),
        facts=[
            {"label": "未关闭工单", "value": f"{len(rows)} 张"},
            {"label": "紧急/高", "value": f"{len(urgent)} 张"},
        ],
        table=_table(
            [("ticket_no", "工单号"), ("type", "类型"), ("sku", "SKU"), ("priority", "优先级"), ("due_at", "到期")],
            table_rows,
        ),
        citations=[_cite("task_ticket", row.ticket_no, f"工单 {row.ticket_no}") for row in rows[:3]],
        actions=[_action("p14", "打开客服工单")],
    )


def _purchase(ctx: AskCtx) -> dict[str, Any]:
    rows = list(
        ctx.session.execute(
            select(InboundOrder, func.count(InboundOrderLine.id))
            .join(InboundOrderLine, InboundOrderLine.inbound_order_id == InboundOrder.id)
            .where(InboundOrder.status == "open")
            .group_by(InboundOrder.id)
            .order_by(InboundOrder.created_at.desc(), InboundOrder.id.desc())
        ).all()
    )
    if not rows:
        return _answer(
            kind="data",
            answer="当前没有未完成（open）的采购单。",
            facts=[{"label": "未完成采购单", "value": "0"}],
            actions=[_action("p12", "打开采购管理")],
        )
    table_rows = [
        {"po_no": order.po_no, "warehouse": order.warehouse_code, "lines": _int(count), "currency": order.currency}
        for order, count in rows[:8]
    ]
    return _answer(
        kind="data",
        answer=f"有 {len(rows)} 张采购单未完成。下单金额按所选供应商报价计价；未指定报价时回落到最近一次批次成本。",
        facts=[{"label": "未完成采购单", "value": f"{len(rows)} 张"}],
        table=_table(
            [("po_no", "采购单号"), ("warehouse", "入仓"), ("lines", "行数"), ("currency", "币种")],
            table_rows,
        ),
        citations=[_cite("inbound_order", order.po_no, f"采购单 {order.po_no}") for order, _ in rows[:3]],
        actions=[_action("p12", "打开采购管理")],
    )


# --------------------------------------------------------------------------- #
# 引导类：只回答"去哪、按什么顺序做"，不查库
# --------------------------------------------------------------------------- #

GUIDES: dict[str, dict[str, Any]] = {
    "guide_purchase": {
        "title": "怎么补货下单",
        "page": "p12",
        "steps": [
            "在「补货与断货」看哪个 SKU 红了，点进去确认缺口日与数量。",
            "到「采购管理」的建议页签，系统按 45 天覆盖算出净需求，可以直接改量。",
            "确认供应商与报价（比价列会给最低价和最快交期两个候选），再提交。",
            "金额超过 5,000 会多一级审批；提交后到「审批与审计」跟踪。",
        ],
        "note": "低于 MOQ 或交期晚于缺口日会被拦下，带 force 可以照下但会写进审计。",
    },
    "guide_inbound_qc": {
        "title": "入库质检怎么走",
        "page": "p17",
        "steps": [
            "货还在供应商那边时先过发货前四关：资格、标签、包装、抽检。",
            "发出后在「在途与入仓」看 ETA，到仓点「确认到仓」进入接收四关。",
            "接收四关顺序固定：扫描、外箱、内物一致性、合规复核，不能跳关。",
            "八关全过后点「转可售」，这批货才真正写进库存与可售分段。",
        ],
        "note": "任一处不合格必须选原因码和回流路径；拒收是整轮作废、从第一关重来。",
    },
    "guide_approval": {
        "title": "审批怎么批",
        "page": "p6",
        "steps": [
            "「审批与审计」左边是待办队列，按提交时间排，24 小时有效。",
            "点开一行能看到业务摘要（单号、供应商、SKU 数、件数、仓），不用跳来跳去。",
            "多级审批要按级次顺序放行，上一级没批下一级按钮是灰的。",
            "驳回必须写满 5 个字的原因，会连同时间一起写进审计。",
        ],
        "note": "审批单超时会失效，需要回到业务页重新提交。",
    },
    "guide_permission": {
        "title": "为什么我看不到某些菜单",
        "page": "p11",
        "steps": [
            "菜单是按权限点渲染的：没有 `finance:read` 就看不到「资金与成本」。",
            "「我的账号」里能看到自己完整的权限清单与所属部门。",
            "需要新权限找管理员在「角色权限」里调整，改完刷新即生效。",
        ],
        "note": "越权访问会被记一条 403 审计，不是静默忽略。",
    },
}


# --------------------------------------------------------------------------- #
# 意图表
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Intent:
    key: str
    title: str
    keywords: tuple[str, ...]
    permissions: tuple[str, ...]
    handler: Callable[[AskCtx], dict[str, Any]]
    # 引导类意图的正文 key，与前端 help/content.ts 的 key 对齐
    guide: str = ""


INTENTS: tuple[Intent, ...] = (
    Intent("inventory_value", "库存金额", ("库存金额", "库存总值", "存货金额", "占用资金", "库存值多少", "库存值多少钱"),
           ("workbench:cross", "finance:read"), _inventory_value),
    Intent("stockout", "断货风险", ("断货", "缺货", "库存风险", "覆盖天数", "补什么", "该补"),
           ("replenishment:read",), _stockout),
    Intent("pending_approval", "待审批", ("待审批", "审批单", "待我批", "审批队列", "待办审批"),
           ("approval:read",), _pending_approval),
    Intent("discrepancy", "账实差异", ("差异", "账实", "盘点差", "对不上"),
           ("discrepancy:read",), _discrepancy),
    Intent("returns", "退货", ("退货", "rma", "退回", "待质检退货"),
           ("returns:read",), _returns),
    Intent("aging", "库龄", ("库龄", "滞销", "超90", "超过90", "清货", "老库存"),
           ("aging:read",), _aging),
    Intent("inbound_qc", "入库质检", ("质检", "卡点", "在检", "八关", "入库卡"),
           ("inbound:read",), _inbound_qc),
    Intent("logistics", "在途", ("在途", "到仓", "eta", "物流", "什么时候到"),
           ("logistics:read",), _logistics),
    Intent("service", "客服工单", ("工单", "客诉", "客服", "sla"),
           ("service:read",), _service),
    Intent("purchase", "采购单", ("采购单", "采购建议", "下了哪些单", "供应商报价"),
           ("purchase:read",), _purchase),
    Intent("guide_purchase", "补货下单怎么做", ("怎么下单", "怎么采购", "如何采购", "怎么补货", "下单流程"),
           ("purchase:read",), lambda ctx: _guide_answer("guide_purchase"), guide="guide_purchase"),
    Intent("guide_inbound_qc", "入库质检怎么做", ("怎么做质检", "质检流程", "入库流程", "怎么入库", "怎么转可售", "哪几关", "几关"),
           ("inbound:read",), lambda ctx: _guide_answer("guide_inbound_qc"), guide="guide_inbound_qc"),
    Intent("guide_approval", "审批怎么批", ("怎么审批", "审批流程", "怎么批", "在哪审批"),
           ("approval:read",), lambda ctx: _guide_answer("guide_approval"), guide="guide_approval"),
    Intent("guide_permission", "权限说明", ("为什么看不到", "没有权限", "权限怎么看", "菜单不全"),
           ("profile:view",), lambda ctx: _guide_answer("guide_permission"), guide="guide_permission"),
)


def _guide_answer(key: str) -> dict[str, Any]:
    guide = GUIDES[key]
    site = ACTION_PAGE_PERMISSION.get(guide["page"], "")
    steps = "；".join(f"{index + 1}. {step}" for index, step in enumerate(guide["steps"]))
    data = _answer(
        kind="guide",
        guide_key=key,
        answer=f"{guide['title']}：{steps}。注意：{guide['note']}",
        facts=[
            {"label": "步骤数", "value": f"{len(guide['steps'])} 步"},
            {"label": "说明来源", "value": "使用说明 · 同一份文档"},
        ],
        citations=[{"table": "help_doc", "pk": key, "label": f"使用说明 · {guide['title']}"}],
        actions=[{"page": guide["page"], "label": "打开对应页面", "permission": site}],
    )
    # 同时给结构化步骤：助手前端要把步骤渲染成有序列表，从一大段文字里
    # 再切一次既脆又慢；文本版保留给不支持富渲染的调用方。
    data["steps"] = list(guide["steps"])
    return data


def _answer(
    *,
    kind: str,
    answer: str,
    facts: list[dict[str, str]] | None = None,
    table: dict[str, Any] | None = None,
    citations: list[dict[str, str]] | None = None,
    actions: list[dict[str, str]] | None = None,
    guide_key: str = "",
    intent: str = "",
) -> dict[str, Any]:
    return {
        "kind": kind,
        "intent": intent,
        "guide_key": guide_key or None,
        "answer": answer,
        "facts": facts or [],
        "table": table,
        "citations": citations or [],
        "actions": actions or [],
    }


# --------------------------------------------------------------------------- #
# 意图识别
# --------------------------------------------------------------------------- #


def _score(question: str, intent: Intent) -> int:
    """命中关键词越具体，分越高。

    用「最长命中词的长度 × 10 + 命中个数」而不是简单计数：否则「库存金额」这种
    具体问题会被「库存」这个泛词抢走。长度是中文里最便宜的"具体度"代理指标，
    比维护一张同义词权重表可靠得多。
    """
    hits = [word for word in intent.keywords if word in question]
    if not hits:
        return 0
    return max(len(word) for word in hits) * 10 + len(hits)


def _match(question: str) -> tuple[Intent | None, int]:
    normalized = question.strip().lower()
    best: Intent | None = None
    best_score = 0
    for intent in INTENTS:
        score = _score(normalized, intent)
        if score > best_score:
            best, best_score = intent, score
    return best, best_score


def _llm_route(ctx: Ctx, question: str) -> str | None:
    """规则没命中时，让模型在**给定标签集合**里选一个。

    注意这是分类不是生成：模型只输出一个已有 key，选不出来就返回空。
    这样即使模型乱答，最坏结果是"回到未知"而不是"编一段不存在的库存数据"。
    """
    if not ctx.settings.llm_enabled:
        return None
    options = "、".join(f"{intent.key}={intent.title}" for intent in INTENTS)
    # 助手是唯一绕开 AgentRun 的调用路径；带 trace 后，它在中台流水里
    # 也能归到"助手"这个 agent 下，不再是查不到来源的花费。
    llm = get_llm(ctx.settings, extra_headers={"X-Trace-Id": ctx.trace_id, "X-Hub-Agent": "assistant"})
    result = llm.complete(
        "你是电商中台助手的问题分类器。只能输出候选列表中的一个 key，不要输出任何其他文字。"
        f"候选：{options}。无法归类时输出 none。",
        question,
        fallback="none",
    )
    parts = (result.text or "").strip().strip("`'\"。 ").split()
    key = parts[0] if parts else "none"
    return key if any(intent.key == key for intent in INTENTS) else None


def _intent_by_key(key: str) -> Intent | None:
    for intent in INTENTS:
        if intent.key == key:
            return intent
    return None


def _allowed(ctx: Ctx, intent: Intent) -> bool:
    return any(ctx.has_perm(permission) for permission in intent.permissions)


def _denied_answer(ctx: Ctx, intent: Intent) -> dict[str, Any]:
    """没权限时不返回任何数值，只说清楚"缺哪个权限、找谁开"。

    这里刻意不用 403：对话里抛 HTTP 错误会让前端只能弹一个红色提示，
    用户不知道该怎么办。200 + 明确说明才能把"为什么看不到"讲明白。
    """
    missing = " / ".join(intent.permissions)
    return _answer(
        kind="forbidden",
        intent=intent.key,
        answer=(
            f"这个问题需要「{intent.title}」相关的权限（{missing}），当前账号（{ctx.role}）没有。"
            "可以在「我的账号」查看自己的权限清单，需要的话找管理员在「角色权限」里开。"
        ),
        facts=[{"label": "所需权限", "value": missing}],
        actions=[_action("p11", "查看我的权限")],
    )


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=200, description="用户原话")
    page: str | None = Field(default=None, description="当前所在页面 key，用于「这页怎么用」")


@router.post("/ask")
def ask(ctx: Ctx, payload: AskRequest) -> dict:
    ctx.require("read")
    tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
    ask_ctx = AskCtx(ctx=ctx, tool_ctx=tool_ctx, question=payload.question)

    question = payload.question.strip()
    # Pydantic 的 min_length 只挡住空串，挡不住"三个空格"。空白问题一旦进到意图匹配，
    # 会以 score=0 落到 unknown，用户看到的是"这个问题我回答不了"——把"你没输入"
    # 说成"我不会"，是最容易被误认为系统坏了的一类提示。
    if not question:
        raise invalid_argument("问题不能为空")
    # 「这页怎么用」「这个页面看不懂」：交给前端用本地帮助文档渲染，
    # 后端不认识页面文案，硬答只会两处口径打架。
    page_words = ("这页", "这个页面", "本页", "当前页", "怎么用", "看不懂", "什么意思")
    if payload.page and any(word in question for word in page_words):
        data = _answer(
            kind="page_help",
            answer="这一页的说明在帮助抽屉里，包含解决什么问题、字段口径和操作步骤。",
            actions=[_action(payload.page, "查看本页说明")],
        )
        data["page"] = payload.page
        return respond(ctx, data)

    intent, score = _match(question)
    if intent is None or score == 0:
        key = _llm_route(ctx, question)
        intent = _intent_by_key(key) if key else None

    if intent is None:
        data = _answer(
            kind="unknown",
            answer=(
                "这个问题我没法从系统数据里回答。我可以回答库存金额、断货风险、待审批、账实差异、"
                "退货待质检、库龄、入库质检卡点、在途批次、客服工单、采购单，"
                "也可以告诉你怎么下单、怎么走质检、怎么审批。换个问法或点下面的示例试试。"
            ),
            actions=[_action("p18", "打开使用说明")],
        )
        data["suggestions"] = [item["question"] for item in _suggestion_items(ctx)[:4]]
        return respond(ctx, data)

    if not _allowed(ctx, intent):
        return respond(ctx, _denied_answer(ctx, intent))

    data = intent.handler(ask_ctx)
    data["intent"] = intent.key
    data["title"] = intent.title
    data["suggestions"] = [
        item["question"] for item in _suggestion_items(ctx) if item.get("intent") != intent.key
    ][:3]
    return respond(ctx, data)


def _suggestion_items(ctx: Ctx) -> list[dict[str, str]]:
    """按权限给建议问题。没权限的问题不给出来——那不是"引导"，是诱导点击。"""
    catalog: list[tuple[str, str, tuple[str, ...]]] = [
        ("stockout", "现在有哪些 SKU 有断货风险？", ("replenishment:read",)),
        ("inventory_value", "当前库存金额是多少？", ("workbench:cross", "finance:read")),
        ("pending_approval", "有几张审批单在等我处理？", ("approval:read",)),
        ("inbound_qc", "有多少货卡在入库质检？", ("inbound:read",)),
        ("discrepancy", "有没有未闭环的账实差异？", ("discrepancy:read",)),
        ("returns", "有多少退货待质检？", ("returns:read",)),
        ("aging", "库龄超过 90 天的货有多少？", ("aging:read",)),
        ("logistics", "在途的货什么时候到仓？", ("logistics:read",)),
        ("service", "有多少工单还没关闭？", ("service:read",)),
        ("purchase", "我下了哪些采购单还没到？", ("purchase:read",)),
        ("guide_purchase", "怎么补货下单？", ("purchase:read",)),
        ("guide_inbound_qc", "入库质检要走哪几关？", ("inbound:read",)),
        ("guide_approval", "审批怎么批？", ("approval:read",)),
    ]
    return [
        {"intent": intent, "question": question}
        for intent, question, permissions in catalog
        if any(ctx.has_perm(permission) for permission in permissions)
    ]


@router.get("/suggestions")
def suggestions(ctx: Ctx) -> dict:
    ctx.require("read")
    items = _suggestion_items(ctx)
    return respond(
        ctx,
        {
            "items": items,
            # 一个都问不了的时候，至少还能问"我有哪些权限"
            "fallback": [{"intent": "guide_permission", "question": "我有哪些权限？"}],
        },
    )


# --------------------------------------------------------------------------- #
# 待办聚合：顶部铃铛角标与下拉清单
# --------------------------------------------------------------------------- #


def _todo(
    key: str,
    title: str,
    count: int,
    page: str,
    *,
    severity: str = "info",
    detail: str = "",
    items: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "title": title,
        "count": count,
        "page": page,
        "permission": ACTION_PAGE_PERMISSION.get(page, ""),
        "severity": severity,
        "detail": detail,
        "items": items or [],
    }


@router.get("/todos")
def todos(ctx: Ctx) -> dict:
    """跨模块待办。**只统计当前账号有权限的模块**，角标数字不能泄露别人的工作量。"""
    ctx.require("read")
    items: list[dict[str, Any]] = []

    if ctx.has_perm("approval:read"):
        rows = list(
            ctx.session.execute(
                select(Approval)
                .where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
                .order_by(Approval.requested_at.asc(), Approval.id)
                .limit(5)
            )
            .scalars()
            .all()
        )
        count = ctx.session.execute(
            select(func.count(Approval.id)).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))
        ).scalar_one()
        items.append(
            _todo(
                "approval",
                "待审批",
                int(count),
                "p6",
                severity="warn" if count else "info",
                detail=f"最早一张 {rows[0].approval_no} 提交于 {(_iso(rows[0].requested_at) or '—')[:16]}"
                if rows
                else "",
                items=[{"label": f"{row.approval_no} · {row.biz_type}", "page": "p6"} for row in rows],
            )
        )

    if ctx.has_perm("inbound:read"):
        count = ctx.session.execute(
            select(func.count(InboundOrderLine.id)).where(
                InboundOrderLine.qc_state.notin_(["sellable", "rejected"])
            )
        ).scalar_one()
        open_cases = ctx.session.execute(
            select(func.count(InboundQcCase.id)).where(InboundQcCase.status == "open")
        ).scalar_one()
        items.append(
            _todo(
                "inbound_qc",
                "在检未放行",
                int(count),
                "p17",
                severity="warn" if open_cases else "info",
                detail=f"{open_cases} 个异常未闭环，八关全过才能转可售" if open_cases else "按顺序推进当前卡点",
            )
        )

    if ctx.has_perm("replenishment:read"):
        tool_ctx = ToolContext(session=ctx.session, clock=ctx.clock, settings=ctx.settings)
        risky = [row for row in query_tools.risk_rows(tool_ctx) if row["level"] != "green"]
        reds = [row for row in risky if row["level"] == "red"]
        items.append(
            _todo(
                "stockout",
                "库存风险",
                len(risky),
                "p2",
                severity="danger" if reds else ("warn" if risky else "info"),
                detail=f"其中 {len(reds)} 个红色（≤14 天）" if reds else "无红色风险",
                items=[{"label": f"{row['sku']} · 覆盖 {float(row['coverage_days']):g} 天", "page": "p2"} for row in risky[:3] if row.get("coverage_days") is not None],
            )
        )

    if ctx.has_perm("discrepancy:read"):
        count = ctx.session.execute(
            select(func.count(DiscrepancyCase.id)).where(DiscrepancyCase.status.in_(["open", "reviewing"]))
        ).scalar_one()
        items.append(_todo("discrepancy", "账实差异待复核", int(count), "p3", severity="warn" if count else "info"))

    if ctx.has_perm("returns:read"):
        count = ctx.session.execute(
            select(func.count(ReturnCase.id)).where(ReturnCase.qc_status.in_(["pending", "in_progress"]))
        ).scalar_one()
        items.append(_todo("returns", "退货待质检", int(count), "p5", severity="warn" if count else "info"))

    if ctx.has_perm("service:read"):
        count = ctx.session.execute(
            select(func.count(TaskTicket.id)).where(TaskTicket.status == "open")
        ).scalar_one()
        urgent = ctx.session.execute(
            select(func.count(TaskTicket.id)).where(
                TaskTicket.status == "open", TaskTicket.priority.in_(["urgent", "high"])
            )
        ).scalar_one()
        items.append(
            _todo(
                "service",
                "未关闭工单",
                int(count),
                "p14",
                severity="danger" if urgent else ("warn" if count else "info"),
                detail=f"{urgent} 张紧急/高优先级" if urgent else "",
            )
        )

    if ctx.has_perm("logistics:read"):
        count = ctx.session.execute(
            select(func.count(InboundOrderLine.id))
            .join(InboundOrder, InboundOrder.id == InboundOrderLine.inbound_order_id)
            .where(InboundOrder.status == "open")
        ).scalar_one()
        items.append(_todo("logistics", "在途未到仓", int(count), "p16", severity="info"))

    total = sum(item["count"] for item in items)
    danger = sum(item["count"] for item in items if item["severity"] == "danger")
    return respond(ctx, {"total": total, "danger": danger, "items": items})
