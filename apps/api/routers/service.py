"""客服部：工单、SLA、客户声音。

客服域原有 `returns/*` 的退货分级流程，但没有"工单"这个载体——退货单记录的是
"货回来了"，工单记录的是"客户在等一个答复"。两者时间尺度不同：退货单按天，
工单按小时，SLA 也挂在工单上。所以这一层复用 `task_ticket`（`type=service_case`），
不新开表：同一张表能同时承载质量线索、盘点任务与客服工单，是它本来就有的设计。

SLA 按优先级给出，且**逾期按业务时钟判定**——演示时把时钟拨快三天，
所有工单会立刻变成逾期，这比静态的红色标签更能说明这套系统在盯什么。
"""

from __future__ import annotations

from datetime import UTC, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from apps.api.paging import PageQ
from core.db.models import ReturnCase, TaskTicket
from core.db.sequence import next_code
from core.errors import invalid_argument, not_found, state_conflict
from core.ids import ulid
from core.paging import PageParams, paginate_stmt

router = APIRouter(
    prefix="/service", tags=["service"], dependencies=[Depends(require_any("service:read"))]
)

# SLA 小时数。urgent 4 小时不是拍脑袋：平台对"未发货/物流丢件"类咨询的
# 首次响应要求普遍在 24 小时内，内部给 4 小时是为了留出升级与补偿的时间。
SLA_HOURS = {"urgent": 4, "high": 8, "normal": 24, "low": 72}
PRIORITY_LABELS = {"urgent": "紧急", "high": "高", "normal": "普通", "low": "低"}
STATUS_LABELS = {"open": "待处理", "pending": "处理中", "resolved": "已解决", "closed": "已关闭"}
# 状态机：只允许这些迁移。少写一条会把"已关闭"的工单重新打开变成可能。
TRANSITIONS = {
    "open": {"pending", "resolved"},
    "pending": {"resolved", "open"},
    "resolved": {"closed", "pending"},
    "closed": set(),
}

REASON_LABELS = {
    "SIZE_MISMATCH": "尺码不符",
    "DAMAGED": "运输破损",
    "NOT_AS_DESCRIBED": "描述不符",
    "QUALITY_DEFECT": "质量缺陷",
    "WRONG_ITEM": "错发漏发",
    "LOGISTICS": "物流异常",
    "REFUND": "退款进度",
}


class TicketRequest(BaseModel):
    summary: str = Field(min_length=4, description="客户问题摘要")
    priority: str = Field(default="normal", pattern="^(urgent|high|normal|low)$")
    reason_code: str = "OTHER"
    sku: str | None = None
    return_case_id: str | None = None
    assignee: str | None = None


class TransitionRequest(BaseModel):
    status: str
    note: str = ""


def _aware(value):
    """SQLite 取回的时间是 naive，业务时钟是 aware。

    直接比较会 TypeError，而且只在"库里已有数据"时才复现——空库测试全绿，
    演示第一屏就 500。统一在这里补齐，避免每个用到时间的函数各写一遍。
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _priority(ticket: TaskTicket) -> str:
    """优先级以列为准，payload 兜底。

    双写之后两处应当一致，但存在一个极短的窗口：老库刚 ALTER 加列、回填还没跑的
    那几毫秒里列是 NULL。这时退回读 payload，读接口就不会因为"迁移时序"短暂失真。
    """
    return ticket.priority or (ticket.payload or {}).get("priority") or "normal"


def _row(ticket: TaskTicket, now) -> dict:
    payload = ticket.payload or {}
    priority = _priority(ticket)
    overdue_hours = 0
    if ticket.due_at and ticket.status not in ("resolved", "closed"):
        delta = (now - _aware(ticket.due_at)).total_seconds() / 3600
        overdue_hours = max(0, int(delta))
    return {
        "ticket_id": ticket.id,
        "ticket_no": ticket.ticket_no,
        "type": ticket.type,
        "sku": ticket.sku,
        "return_case_id": ticket.return_case_id,
        "summary": payload.get("summary"),
        "reason_code": payload.get("reason_code"),
        "reason_label": REASON_LABELS.get(payload.get("reason_code") or "", payload.get("reason_code")),
        "channel": payload.get("channel", "平台站内信"),
        "priority": priority,
        "priority_label": PRIORITY_LABELS.get(priority),
        "status": ticket.status,
        "status_label": STATUS_LABELS.get(ticket.status, ticket.status),
        "assignee": ticket.assignee,
        "created_at": ticket.created_at.isoformat(),
        "due_at": ticket.due_at.isoformat() if ticket.due_at else None,
        "closed_at": ticket.closed_at.isoformat() if ticket.closed_at else None,
        "overdue_hours": overdue_hours,
        "sla_breached": overdue_hours > 0,
        "notes": payload.get("notes", []),
    }


@router.get("/tickets")
def tickets(
    ctx: Ctx,
    pg: PageQ,
    status: str | None = None,
    priority: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    ctx.require("read")
    if priority and priority not in PRIORITY_LABELS:
        # 不做这个校验的话，参数写错（比如 priority=highh）会安静地返回空列表，
        # 前端只能显示"暂无工单"——用错误换来一个看起来正常的空页面是最坏的降级。
        raise invalid_argument("未知的优先级", priority=priority, allowed=sorted(PRIORITY_LABELS))
    stmt = select(TaskTicket).where(TaskTicket.type == "service_case")
    if status:
        stmt = stmt.where(TaskTicket.status == status)
    if priority:
        # 过滤交给数据库。之前在内存里过滤，`limit` 先截断再筛，30 条 urgent 里
        # 只要最新的 10 条含少数 urgent，返回的就会少于 10 条，而且不报错。
        stmt = stmt.where(TaskTicket.priority == priority)
    params = pg if pg.enabled else PageParams(page=1, page_size=limit)
    rows, pagination = paginate_stmt(ctx.session, stmt.order_by(TaskTicket.created_at.desc(), TaskTicket.id.desc()), params)
    now = ctx.clock.now()
    items = [_row(row, now) for row in rows]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "open": len([item for item in items if item["status"] == "open"]),
                "pending": len([item for item in items if item["status"] == "pending"]),
                "breached": len([item for item in items if item["sla_breached"]]),
            },
        },
    )


@router.post("/tickets")
def create_ticket(ctx: Ctx, payload: TicketRequest) -> dict:
    ctx.require("draft")
    ctx.require_perm("service:case")
    if payload.return_case_id:
        case = ctx.session.get(ReturnCase, payload.return_case_id)
        if case is None:
            raise not_found("退货单", payload.return_case_id)
    hours = SLA_HOURS.get(payload.priority, 24)
    now = ctx.clock.now()
    due = now + timedelta(hours=hours)
    ticket = TaskTicket(
        id=ulid(),
        ticket_no=next_code(
            ctx.session, "service_ticket", prefix="SVC", width=4, middle=ctx.clock.today().strftime("%Y%m%d")
        ),
        type="service_case",
        sku=payload.sku,
        return_case_id=payload.return_case_id,
        payload={
            "summary": payload.summary,
            "reason_code": payload.reason_code,
            "priority": payload.priority,
            "channel": "平台站内信",
            "notes": [],
            "sla_hours": hours,
        },
        status="open",
        # 双写：列给查询，payload 给兼容（Agent 与老前端仍读 payload）。
        # 只写一处的话，要么列表按优先级筛不到新建的单，要么 Agent 读不到优先级。
        priority=payload.priority,
        assignee=payload.assignee or ctx.display_name,
        due_at=due,
        created_at=now,
    )
    ctx.session.add(ticket)
    ctx.session.flush()
    return respond(
        ctx,
        {
            "ticket_id": ticket.id,
            "ticket_no": ticket.ticket_no,
            "status": ticket.status,
            "priority": payload.priority,
            "sla_hours": hours,
            "due_at": due.isoformat(),
            "assignee": ticket.assignee,
        },
    )


@router.post("/tickets/{ticket_id}/transition")
def transition(ctx: Ctx, ticket_id: str, payload: TransitionRequest) -> dict:
    """流转工单。解决必须写处理说明——没有说明的"已解决"等于没解决。"""
    ctx.require("draft")
    ctx.require_perm("service:case")
    ticket = ctx.session.get(TaskTicket, ticket_id)
    if ticket is None:
        raise not_found("客服工单", ticket_id)
    allowed = TRANSITIONS.get(ticket.status, set())
    if payload.status not in allowed:
        raise state_conflict(
            f"工单不能从 {STATUS_LABELS.get(ticket.status, ticket.status)} 变为 "
            f"{STATUS_LABELS.get(payload.status, payload.status)}",
            current=ticket.status,
            allowed=sorted(allowed),
        )
    if payload.status == "resolved" and len(payload.note.strip()) < 4:
        raise invalid_argument("标记已解决必须填写处理说明", min_length=4)

    before = ticket.status
    ticket.status = payload.status
    data = dict(ticket.payload or {})
    notes = list(data.get("notes", []))
    notes.append({"at": ctx.clock.now().isoformat(), "by": ctx.actor, "status": payload.status, "note": payload.note})
    data["notes"] = notes
    ticket.payload = data
    if payload.status == "closed":
        ticket.closed_at = ctx.clock.now()
    ctx.session.flush()
    # 流转必须留痕。客服的每一次状态变更都是对外承诺的推进（尤其"已解决"），
    # 只写 payload.notes 的话，审计页看不到，跨模块追问"这单谁关的"只能靠翻工单详情。
    # 注意顺序：先 flush 再记，且只在成功路径上——校验失败抛异常时不会走到这里。
    audit.record(
        ctx,
        "service_ticket_transitioned",
        {
            "ticket_id": ticket.id,
            "ticket_no": ticket.ticket_no,
            "before": before,
            "after": payload.status,
            "note": payload.note,
        },
    )
    now = ctx.clock.now()
    return respond(ctx, {"ticket_id": ticket.id, "before": before, **{k: v for k, v in _row(ticket, now).items() if k in ("status", "status_label", "sla_breached", "overdue_hours", "closed_at")}})


@router.get("/sla")
def sla(ctx: Ctx) -> dict:
    """SLA 概览：按优先级看积压与逾期，按原因看客户在抱怨什么。"""
    ctx.require("read")
    now = ctx.clock.now()
    rows = ctx.session.execute(
        select(TaskTicket).where(TaskTicket.type == "service_case")
    ).scalars().all()
    by_priority: dict[str, dict] = {
        key: {"priority": key, "label": label, "total": 0, "open": 0, "breached": 0, "sla_hours": SLA_HOURS[key]}
        for key, label in PRIORITY_LABELS.items()
    }
    reasons: dict[str, dict] = {}
    for ticket in rows:
        data = ticket.payload or {}
        bucket = by_priority.get(_priority(ticket))
        if bucket:
            bucket["total"] += 1
            if ticket.status not in ("resolved", "closed"):
                bucket["open"] += 1
                if ticket.due_at and _aware(ticket.due_at) < now:
                    bucket["breached"] += 1
        code = data.get("reason_code") or "OTHER"
        reason = reasons.setdefault(code, {"reason_code": code, "label": REASON_LABELS.get(code, code), "count": 0, "open": 0})
        reason["count"] += 1
        if ticket.status not in ("resolved", "closed"):
            reason["open"] += 1
    return respond(
        ctx,
        {
            "by_priority": list(by_priority.values()),
            "by_reason": sorted(reasons.values(), key=lambda item: item["count"], reverse=True),
            "open_total": sum(bucket["open"] for bucket in by_priority.values()),
            "breached_total": sum(bucket["breached"] for bucket in by_priority.values()),
            "as_of": now.isoformat(),
        },
    )


@router.get("/voice")
def voice(ctx: Ctx, days: int = 30) -> dict:
    """客户声音：退货原因与工单原因的合并视图，运营看的是"哪类问题在反复出现"。"""
    ctx.require("read")
    ctx.require_perm("service:read")
    since = ctx.clock.now() - timedelta(days=days)
    return_rows = ctx.session.execute(
        select(ReturnCase.reason_code, func.count(ReturnCase.id), func.coalesce(func.sum(ReturnCase.qty), 0))
        .where(ReturnCase.created_at >= since)
        .group_by(ReturnCase.reason_code)
    ).all()
    ticket_rows = ctx.session.execute(
        select(TaskTicket).where(TaskTicket.type == "service_case", TaskTicket.created_at >= since)
    ).scalars().all()
    ticket_counts: dict[str, int] = {}
    for ticket in ticket_rows:
        code = (ticket.payload or {}).get("reason_code") or "OTHER"
        ticket_counts[code] = ticket_counts.get(code, 0) + 1
    merged: dict[str, dict] = {}
    for code, count, qty in return_rows:
        key = code or "OTHER"
        merged[key] = {"reason_code": key, "label": REASON_LABELS.get(key, key), "returns": int(count), "qty": int(qty), "tickets": 0}
    for code, count in ticket_counts.items():
        row = merged.setdefault(code, {"reason_code": code, "label": REASON_LABELS.get(code, code), "returns": 0, "qty": 0, "tickets": 0})
        row["tickets"] = count
    items = sorted(merged.values(), key=lambda item: item["returns"] + item["tickets"], reverse=True)
    return respond(ctx, {"window_days": days, "items": items})
