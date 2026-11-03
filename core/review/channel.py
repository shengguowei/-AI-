"""审核与决策通道。

**这一层要回答的问题不是"能不能批"，而是"这件事有没有人在管"。**

改造前系统的审批只有两个动作：通过、驳回。缺的是中间那一整段：

- 一张单**躺在池子里没人认领**，三个人都以为对方在看；
- 卡了三天**没有任何人知道**，因为没人统计"放了多久"；
- 驳回理由是自由文本，"金额不对""不行""再看看"写什么的都有，
  月底想统计"最常被驳回的原因"时一条也算不出来；
- 审核人觉得金额不对，只能驳回让发起人重做，**自己改一个数字就能过的事要来回两天**；
- 批完之后**没有人抽查**，批错也不会被发现。

国内商家后台（千牛工作台、京东商家后台、拼多多商家后台）在同一个问题上收敛到了
几乎相同的机制：统一待办池 → 认领 → 倒计时 → 结构化原因 → 批量/抽检。这一层照这个
骨架做，但有三处**刻意不照搬**，因为它们的前提在 B2B 财务与库存场景下不成立：

1. **不做"超时自动同意"。** 淘宝退款超时自动同意，兜的是买家体验，方向对外；
   这里的每一张单都是"要不要花这笔钱 / 要不要认这笔差异"，自动同意等于无人签字放行。
   超时只允许升级（小二介入）或告警，`auto_approve` 在 `_check_timeout_action()` 里硬拒。
2. **不做"改一下就通过"。** 改后通过（modify）必须把原单驳回、按修改后的内容**重新
   提交审批**。否则审核人只要改一个数字，就能让一笔 5 万的单绕过三级签字。
3. **批量只对低风险开放。** 后台一键批量同意是给"同一类、已确认过"的琐事用的；
   金额大的单被批量点掉，是这类功能最典型的事故。

状态机（审核事项自身，与业务单据状态两套并行）：

    pending ──claim──→ claimed ──release/租约到期──→ pending
       │                  │
       ├──decide──→ decided（终态，可被抽检打回）
       ├──escalate──→ escalated ──decide──→ decided
       ├──return──→ returned ──补充后重新认领──→ pending
       └──sla 超时──→ escalated / returned（或仅记 alert）

业务单据的状态仍以原表为准：这里 approve 一张审批单，走的是 `ActionService.decide`，
和执行通道同一条路，不另开一条"审核通过"的旁路。
"""

from __future__ import annotations

import logging
import random
import threading
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from core.db.models import (
    OPEN_APPROVAL_STATUSES,
    OPEN_REVIEW_STATUSES,
    ActionRequest,
    Approval,
    DiscrepancyCase,
    FbaClaim,
    FbaShipment,
    InboundOrder,
    InboundOrderLine,
    ReviewEvent,
    ReviewItem,
    ReviewRule,
    Supplier,
)
from core.db.sequence import next_code
from core.errors import forbidden, invalid_argument, not_found, rule_violation, state_conflict
from core.gate import approval as approval_gate
from core.gate.rules import can_decide
from core.ids import ulid
from core.tools.action import ActionService

SOURCE_LABELS: dict[str, str] = {
    "approval": "审批单",
    "fba_claim": "索赔工单",
    "discrepancy": "账实差异",
}

STATUS_LABELS: dict[str, str] = {
    "pending": "待认领",
    "claimed": "处理中",
    "escalated": "已升级",
    "returned": "待补充",
    "decided": "已决策",
    "timed_out": "已超时",
    "cancelled": "已出池",
}

DECISION_LABELS: dict[str, str] = {
    "approve": "采纳",
    "modify": "改后重提",
    "reject": "驳回",
    "escalate": "升级",
    "request_info": "要求补充",
    "auto_escalate": "超时升级",
    "auto_return": "超时退回",
}

RISK_LABELS: dict[str, str] = {"low": "低", "medium": "中", "high": "高"}

# 允许的超时动作。没有 auto_approve：见模块说明第 1 条。
TIMEOUT_ACTIONS: dict[str, str] = {
    "escalate": "升级给上级（小二介入）",
    "alert": "仅告警，留给人处理",
    "return": "退回发起方补充材料",
}

# 升级去向。运营/客服/物流在部门里没有"主管"这一层角色，直接升到管理层——
# 宁可多一级签字，也不要让单子升到一个不存在的岗位上（那等于升了个寂寞）。
ESCALATE_TO: dict[str, str] = {
    "wh_operator": "wh_manager",
    "wh_manager": "exec",
    "pur_buyer": "pur_manager",
    "pur_manager": "pur_head",
    "pur_head": "exec",
    "ops_specialist": "exec",
    "cs_agent": "exec",
    "log_coordinator": "exec",
    "fin_analyst": "fin_controller",
    "fin_controller": "exec",
    "exec": "exec",
}

# 驳回原因码。**枚举而不是自由文本**，这是审核台和"审批页 + 一个输入框"最大的区别：
# 原因可统计，才能回答"这个月为什么驳了 40 单"；原因自由，统计出来全是同义词。
REASON_CODES: dict[str, list[dict[str, str]]] = {
    "approval": [
        {"code": "amount_over", "label": "金额超出授权范围", "hint": "需拆单、重新报价，或走更高一级审批"},
        {"code": "demand_invalid", "label": "需求本身不成立", "hint": "预测或库存数有误，先修数再提单"},
        {"code": "supplier_invalid", "label": "供应商不合规", "hint": "资质/报价/交期不满足，需重新比价"},
        {"code": "timing_wrong", "label": "时机不对", "hint": "当前库存或在途足够，暂不需要下单"},
        {"code": "evidence_missing", "label": "依据不足", "hint": "缺报价单、缺测算过程，补齐再说"},
        {"code": "wrong_process", "label": "应走其他流程", "hint": "该由售后/财务修正/差异核销处理"},
    ],
    "fba_claim": [
        {"code": "evidence_missing", "label": "证据不齐", "hint": "缺装箱单/签收单/开箱照片，提交必被驳回"},
        {"code": "qty_disputed", "label": "差异数量存疑", "hint": "与货代或仓库数据对不上，先核对再索赔"},
        {"code": "window_urgent", "label": "窗口临近，先提交", "hint": "剩余不足 7 天，先把工单递上去再补材料"},
    ],
    "discrepancy": [
        {"code": "count_unreliable", "label": "盘点数据存疑", "hint": "需二次复盘，不能按这次数字核销"},
        {"code": "owner_unclear", "label": "责任方未定", "hint": "先定责再核销，否则损失无人承担"},
        {"code": "evidence_missing", "label": "缺少佐证", "hint": "缺照片/交接单/系统流水"},
    ],
}

# 默认规则。`any` 是兜底档，具体风险等级可以单独覆盖。
DEFAULT_RULES: tuple[tuple[str, str, int, str, str], ...] = (
    # (source_type, risk_level, sla_hours, timeout_action, assign_role)
    # 审批单的真实截止时间是审批单自己的 24h 过期，这里只作为兜底。
    ("approval", "any", 24, "escalate", "pur_manager"),
    ("fba_claim", "high", 24, "escalate", "log_coordinator"),
    ("fba_claim", "any", 72, "alert", "log_coordinator"),
    ("discrepancy", "high", 12, "escalate", "wh_manager"),
    ("discrepancy", "any", 48, "alert", "wh_manager"),
)


# ---------------------------------------------------------------------------
# 时间与视图
# ---------------------------------------------------------------------------


def _aware(value: datetime | None) -> datetime | None:
    """SQLite 读回来的 datetime 是 naive，直接和 aware 的 now 相减会 TypeError。

    这类错误只在"读了库再算时间"的路径上出现，单测用内存对象时不会触发，
    上线后才炸——所以统一在这里补 UTC，不给每处调用点各写一遍的机会。
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _hours_left(now: datetime, due_at: datetime | None) -> float | None:
    due = _aware(due_at)
    if due is None:
        return None
    return round((due - now).total_seconds() / 3600, 2)


def _iso(value: datetime | None) -> str | None:
    value = _aware(value)
    return value.isoformat() if value else None


def _dec(value: Decimal | float | None) -> float | None:
    return None if value is None else float(Decimal(str(value)))


def reason_options(source_type: str) -> list[dict[str, str]]:
    """前端下拉用。空来源返回空列表，而不是抛错：新来源还没配原因码时，
    页面应该显示"该来源暂无预设原因"，不是整页 500。"""
    return REASON_CODES.get(source_type, [])


def _reason_label(source_type: str, code: str | None) -> str | None:
    if not code:
        return None
    for item in REASON_CODES.get(source_type, []):
        if item["code"] == code:
            return item["label"]
    return code


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------


def seed_rules(session: Session, *, now: datetime | None = None) -> int:
    """补默认规则（幂等）。与审批规则同样的纪律：只补缺，不覆盖管理员的修改。"""
    now = now or datetime.now(UTC)
    existing = {(row.source_type, row.risk_level) for row in session.execute(select(ReviewRule)).scalars()}
    added = 0
    for source_type, risk, sla, action, role in DEFAULT_RULES:
        if (source_type, risk) in existing:
            continue
        session.add(
            ReviewRule(
                id=ulid(),
                source_type=source_type,
                risk_level=risk,
                sla_hours=sla,
                timeout_action=action,
                assign_role=role,
                active=True,
                updated_at=now,
            )
        )
        added += 1
    if added:
        session.flush()
    return added


def _rule_for(session: Session, source_type: str, risk: str) -> ReviewRule | None:
    rows = (
        session.execute(
            select(ReviewRule).where(ReviewRule.source_type == source_type, ReviewRule.active.is_(True))
        )
        .scalars()
        .all()
    )
    specific = next((row for row in rows if row.risk_level == risk), None)
    if specific is not None:
        return specific
    return next((row for row in rows if row.risk_level == "any"), None)


def _sla_of(session: Session, source_type: str, risk: str) -> tuple[int, str, str]:
    rule = _rule_for(session, source_type, risk)
    if rule is None:
        return 24, "escalate", "exec"
    return int(rule.sla_hours), rule.timeout_action, rule.assign_role


def check_timeout_action(action: str) -> None:
    """把"不允许自动通过"这条约束放在服务层，而不是只在文档里写一句。

    配置接口、升级接口都从这里过一道：能配出 `auto_approve` 的系统，
    迟早会有人在压力下把它打开。
    """
    if action == "auto_approve":
        raise rule_violation(
            "审核超时不允许自动通过：这里每一张单都涉及资金或库存，"
            "无人签字放行等于没有审批。请选择升级（escalate）、告警（alert）或退回（return）",
            rule="REVIEW-NO-AUTO-APPROVE",
        )
    if action not in TIMEOUT_ACTIONS:
        raise invalid_argument(f"未知超时动作：{action}", allowed=sorted(TIMEOUT_ACTIONS))


# ---------------------------------------------------------------------------
# 事项构建：从业务对象生成待审项
# ---------------------------------------------------------------------------


def _risk_of_approval(approval: Approval, action: ActionRequest | None, order: InboundOrder | None) -> str:
    if action is not None and action.risk_level == "high":
        return "high"
    if approval.biz_type == "finance_fix":
        # 改历史财务数字永远是高风险：它不会错在"金额大小"上，而错在"改的是过去"。
        return "high"
    amount = Decimal(str(approval.amount)) if approval.amount is not None else Decimal("0")
    if amount >= Decimal("5000"):
        return "high"
    if amount >= Decimal("1000"):
        return "medium"
    if order is not None and order.status != "pending_approval":
        return "medium"
    return "low"


def _approval_suggested(session: Session, approval: Approval, action: ActionRequest | None) -> dict[str, Any]:
    if action is not None:
        return {
            "kind": "action",
            "action_no": action.action_no,
            "action_type": action.action_type,
            "agent": action.agent,
            "run_id": action.run_id,
            "payload": action.payload,
            "risk_level": action.risk_level,
            # 置信度来自 Agent 输出；没有就留 None，**不编一个 0.8**。
            "confidence": (action.payload or {}).get("confidence") if isinstance(action.payload, dict) else None,
            "rationale": (action.payload or {}).get("rationale") if isinstance(action.payload, dict) else None,
        }
    order = session.get(InboundOrder, approval.biz_id)
    if order is None:
        return {"kind": "unknown", "note": "源单据已不存在（可能被演示重置清掉）"}
    lines = session.execute(
        select(InboundOrderLine.sku, InboundOrderLine.qty_ordered).where(
            InboundOrderLine.inbound_order_id == order.id
        )
    ).all()
    supplier = session.get(Supplier, order.supplier_id) if order.supplier_id else None
    return {
        "kind": "purchase_order",
        "po_no": order.po_no,
        "supplier": supplier.name if supplier else order.supplier_id,
        "warehouse_code": order.warehouse_code,
        "lines": [{"sku": row.sku, "qty": int(row.qty_ordered)} for row in lines],
    }


def build_approval_item(session: Session, approval: Approval, now: datetime) -> ReviewItem:
    action = session.get(ActionRequest, approval.biz_id)
    order = session.get(InboundOrder, approval.biz_id) if action is None else None
    risk = _risk_of_approval(approval, action, order)
    sla, timeout_action, default_role = _sla_of(session, "approval", risk)

    steps = approval_gate.steps_of(session, approval.id)
    current = approval_gate.current_step(steps)
    assign_role = current.role if current is not None else default_role

    # 审批单的真实截止时间就是它自己的过期时间。用 SLA 覆盖它会让两边对不上：
    # 审核台显示"还剩 6 小时"，审批单却已经过期作废了。
    due = _aware(approval.expires_at) or (now + timedelta(hours=sla))
    hours = max(1, int((due - now).total_seconds() // 3600) or 1)

    amount = Decimal(str(approval.amount)) if approval.amount is not None else None
    biz_label = {
        "purchase_request": "采购单审批",
        "finance_fix": "财务数据修正",
    }.get(approval.biz_type, approval.biz_type)
    if action is not None:
        biz_label = f"{biz_label}（{action.action_type}）"
    money = f"{amount:,.2f} {approval.currency or ''}".strip() if amount is not None else "无金额"
    level_text = f"第 {current.level} 级 {current.label}" if current is not None else "单级审批"

    review_no = next_code(session, "review", prefix="RV", middle=now.strftime("%Y%m"))
    item = ReviewItem(
        id=ulid(),
        review_no=review_no,
        source_type="approval",
        source_id=approval.id,
        source_no=approval.approval_no,
        title=f"{biz_label} {approval.approval_no}",
        summary=(
            f"{money} · 发起人 {approval.requested_by} · {level_text} · "
            f"审批单还剩 {hours:.0f} 小时"
        ),
        risk_level=risk,
        amount=amount,
        currency=approval.currency,
        suggested=_approval_suggested(session, approval, action),
        status="pending",
        assign_role=assign_role,
        sla_hours=hours,
        due_at=due,
        timeout_action=timeout_action,
        snapshot_version=approval.snapshot_version,
        created_at=now,
        updated_at=now,
    )
    return item


def _claim_days_left(claim: FbaClaim, today: date) -> int:
    return (claim.window_end - today).days


def build_claim_item(session: Session, claim: FbaClaim, now: datetime, today: date) -> ReviewItem:
    days_left = _claim_days_left(claim, today)
    risk = "high" if days_left <= 30 else ("medium" if days_left <= 90 else "low")
    sla, timeout_action, assign_role = _sla_of(session, "fba_claim", risk)
    # 索赔的截止时间是硬截止（窗口一过就是永久损失），不能被 SLA 往后推。
    due = datetime.combine(claim.window_end, time(23, 59), tzinfo=UTC)
    if due < now:
        due = now

    shipment = session.get(FbaShipment, claim.shipment_id)
    review_no = next_code(session, "review", prefix="RV", middle=now.strftime("%Y%m"))
    return ReviewItem(
        id=ulid(),
        review_no=review_no,
        source_type="fba_claim",
        source_id=claim.id,
        source_no=claim.claim_no,
        title=f"FBA 索赔 {claim.claim_no} · {claim.sku}",
        summary=(
            f"货件 {claim.shipment_no} · 短少 {claim.qty_short} / 破损 {claim.qty_damaged} 件 · "
            f"窗口剩 {max(days_left, 0)} 天（{claim.window_end.isoformat()}）"
        ),
        risk_level=risk,
        amount=None,
        currency="USD",
        suggested={
            "kind": "claim",
            "claim_type": claim.claim_type,
            "sku": claim.sku,
            "qty_short": int(claim.qty_short),
            "qty_damaged": int(claim.qty_damaged),
            "window_end": claim.window_end.isoformat(),
            "days_left": days_left,
            "fulfillment_center": shipment.fulfillment_center if shipment else None,
            "evidence_required": True,
        },
        evidence=claim.evidence,
        status="pending",
        assign_role=assign_role,
        sla_hours=max(1, int((due - now).total_seconds() // 3600) or sla),
        due_at=due,
        timeout_action=timeout_action,
        created_at=now,
        updated_at=now,
    )


def build_discrepancy_item(session: Session, case: DiscrepancyCase, now: datetime) -> ReviewItem:
    amount = Decimal(str(case.diff_amount))
    risk = "high" if abs(int(case.diff_qty)) >= 50 or amount >= Decimal("1000") else "medium"
    sla, timeout_action, assign_role = _sla_of(session, "discrepancy", risk)
    review_no = next_code(session, "review", prefix="RV", middle=now.strftime("%Y%m"))
    return ReviewItem(
        id=ulid(),
        review_no=review_no,
        source_type="discrepancy",
        source_id=case.id,
        source_no=case.case_no,
        title=f"账实差异 {case.case_no} · {case.sku}",
        summary=(
            f"{case.warehouse_code} 账面 {case.book_qty} / 实盘 {case.actual_qty} / 差 {case.diff_qty} 件 · "
            f"影响 {amount:,.2f} {case.currency} · 已挂 {case.duration_days} 天"
        ),
        risk_level=risk,
        amount=amount,
        currency=case.currency,
        suggested={
            "kind": "discrepancy",
            "sku": case.sku,
            "warehouse_code": case.warehouse_code,
            "book_qty": int(case.book_qty),
            "actual_qty": int(case.actual_qty),
            "diff_qty": int(case.diff_qty),
            "trust_score": _dec(case.trust_score),
            "source": case.source,
        },
        status="pending",
        assign_role=assign_role,
        sla_hours=sla,
        due_at=now + timedelta(hours=sla),
        timeout_action=timeout_action,
        snapshot_version=case.snapshot_version,
        created_at=now,
        updated_at=now,
    )


def ensure_items(session: Session, clock) -> int:
    """把"还没进池"的业务对象补进来。幂等：按 (source_type, source_id) 唯一键去重。

    为什么是"读的时候补"而不是"建单时推"：业务单据有三个来源（Agent 动作、
    人工下单、平台回执），每个来源都改一遍推送逻辑，漏一个就少一类待办，而且
    漏了不会有任何报错。读时对齐只有一个入口，漏不掉；代价是每次列表请求多几条
    查询，在演示与中小体量下可以接受。

    **已决策的事项不会被重新拉回池子**（唯一键挡住）。驳回一张差异单之后刷新又出现
    一张一模一样的，人只会学会无视这个列表。
    """
    now = clock.now()
    today = clock.today()
    created = 0

    known = {
        (row.source_type, row.source_id)
        for row in session.execute(select(ReviewItem.source_type, ReviewItem.source_id)).all()
    }
    fresh: list[ReviewItem] = []

    def _add(item: ReviewItem) -> bool:
        """单条入池。并发下另一个请求可能刚好插了同一条（唯一键冲突），
        这时跳过即可——**一条重复不该让整页 500**。"""
        try:
            with session.begin_nested():
                session.add(item)
                session.flush()
        except IntegrityError:
            return False
        fresh.append(item)
        return True

    approvals = (
        session.execute(select(Approval).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))).scalars().all()
    )
    for approval in approvals:
        if ("approval", approval.id) in known:
            continue
        if _add(build_approval_item(session, approval, now)):
            created += 1

    claims = (
        session.execute(select(FbaClaim).where(FbaClaim.status == "open")).scalars().all()
    )
    for claim in claims:
        if claim.window_end < today:
            # 窗口已过的索赔不该再进"待决策"：它已经没有任何可执行的动作了。
            continue
        if ("fba_claim", claim.id) in known:
            continue
        if _add(build_claim_item(session, claim, now, today)):
            created += 1

    cases = (
        session.execute(
            select(DiscrepancyCase).where(DiscrepancyCase.status.in_(("open", "reviewing")))
        )
        .scalars()
        .all()
    )
    for case in cases:
        if ("discrepancy", case.id) in known:
            continue
        if _add(build_discrepancy_item(session, case, now)):
            created += 1

    if created:
        # 只为**本次新建**的事项记入池轨迹。按 created_at == now 回查会把同一时刻
        # 上一轮已建的事项也写一遍，轨迹里就会出现重复的"入池"。
        for item in fresh:
            # now 必须是业务时钟：默认值取的是墙钟，演示库的业务时间停在几天前，
            # 轨迹里就会出现"入池 11/3、超时 10/4"这种时间倒流的记录。
            _event(session, item, "created", actor="system:review", note="自动入池", now=now)
        session.flush()
    return created


# 读接口上的"补池子 + 扫超时"是**写操作**。直接挂在请求事务上会出两类事故：
#  ① 请求先做了一堆 SELECT（身份校验、权限查询），事务里已经持有读快照，
#     再升级为写会拿到 SQLITE_BUSY —— 表现是打开页面偶发 500「database is locked」；
#  ② 两个请求同时补池子，各自都看不到对方未提交的行，于是都插一遍，
#     撞 (source_type, source_id) 唯一键。
# 所以维护动作单独开一个短事务、提交即释放写锁，并在进程内串行。写锁只持有几毫秒，
# 读请求永远不会被它挡住。
_MAINTAIN_LOCK = threading.Lock()


def maintain(clock) -> dict[str, int]:
    """读接口前的维护：补池子 + 出池 + 超时。失败不影响读。"""
    from core.db.session import session_scope

    result = {"created": 0, "cancelled": 0, "released": 0, "escalated": 0, "alerted": 0, "returned": 0}
    with _MAINTAIN_LOCK:
        try:
            with session_scope() as session:
                result["created"] = ensure_items(session, clock)
                result.update(sweep(session, clock))
        except OperationalError:
            # 维护是"尽力而为"：补不上池子顶多少几条待办，不该让整页 500。
            logging.getLogger("wh.review").warning("审核池维护失败（数据库忙），本轮跳过", exc_info=True)
    return result


def _event(
    session: Session,
    item: ReviewItem,
    action: str,
    *,
    actor: str,
    role: str | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    reason_code: str | None = None,
    note: str | None = None,
    payload: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> ReviewEvent:
    event = ReviewEvent(
        id=ulid(),
        review_id=item.id,
        action=action,
        actor=actor,
        role=role,
        from_status=from_status,
        to_status=to_status,
        reason_code=reason_code,
        note=note,
        payload=payload,
        created_at=now or datetime.now(UTC),
    )
    session.add(event)
    return event


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------


def item_view(item: ReviewItem, *, now: datetime, actor: str | None = None, role: str | None = None) -> dict[str, Any]:
    hours = _hours_left(now, item.due_at)
    open_ = item.status in OPEN_REVIEW_STATUSES
    return {
        "review_id": item.id,
        "review_no": item.review_no,
        "source_type": item.source_type,
        "source_label": SOURCE_LABELS.get(item.source_type, item.source_type),
        "source_id": item.source_id,
        "source_no": item.source_no,
        "title": item.title,
        "summary": item.summary,
        "risk_level": item.risk_level,
        "risk_label": RISK_LABELS.get(item.risk_level, item.risk_level),
        "amount": _dec(item.amount),
        "currency": item.currency,
        "status": item.status,
        "status_label": STATUS_LABELS.get(item.status, item.status),
        "assignee": item.assignee,
        "assign_role": item.assign_role,
        "decision": item.decision,
        "decision_label": DECISION_LABELS.get(item.decision or "", item.decision),
        "reason_code": item.reason_code,
        "reason_label": _reason_label(item.source_type, item.reason_code),
        "decision_note": item.decision_note,
        "decided_by": item.decided_by,
        "decided_by_role": item.decided_by_role,
        "decided_at": _iso(item.decided_at),
        "claimed_at": _iso(item.claimed_at),
        "claim_expires_at": _iso(item.claim_expires_at),
        "due_at": _iso(item.due_at),
        "hours_left": hours,
        # 前端据此把"还剩 3 小时"标红。等待中的单没有 hours_left 会让排序/标色
        # 全靠前端重算，两边一旦口径不同就会出现"列表说 3 小时、详情说已超时"。
        "overdue": bool(open_ and hours is not None and hours < 0),
        "urgent": bool(open_ and hours is not None and 0 <= hours <= 6),
        "sla_hours": item.sla_hours,
        "timeout_action": item.timeout_action,
        "timeout_action_label": TIMEOUT_ACTIONS.get(item.timeout_action, item.timeout_action),
        "escalate_level": item.escalate_level,
        "rework_count": item.rework_count,
        "sample_status": item.sample_status,
        "sampled_by": item.sampled_by,
        "sampled_at": _iso(item.sampled_at),
        "sample_note": item.sample_note,
        "is_mine": bool(actor and item.assignee == actor),
        "can_claim": bool(open_ and (item.assignee is None or item.assignee == actor)),
        # 前端据此决定决策按钮是否可点；真正的越权拦截在 decide() 与 ActionService 里。
        "can_decide": bool(open_ and role),
        "created_at": _iso(item.created_at),
        "updated_at": _iso(item.updated_at),
        "viewer": {"actor": actor, "role": role},
    }


def item_detail(session: Session, item: ReviewItem, *, now: datetime, actor: str, role: str) -> dict[str, Any]:
    data = item_view(item, now=now, actor=actor, role=role)
    data["suggested"] = item.suggested
    data["final_action"] = item.final_action
    data["evidence"] = item.evidence
    data["snapshot_version"] = item.snapshot_version
    data["source"] = biz_view(session, item)
    data["events"] = [event_view(row) for row in events_of(session, item.id)]
    data["reason_options"] = reason_options(item.source_type)
    data["allowed_decisions"] = allowed_decisions(item)
    return data


def event_view(row: ReviewEvent) -> dict[str, Any]:
    return {
        "event_id": row.id,
        "action": row.action,
        "action_label": {
            "created": "入池",
            "claimed": "认领",
            "released": "释放认领",
            "claim_expired": "认领超时释放",
            "approved": "采纳",
            "rejected": "驳回",
            "modified": "改后重提",
            "escalated": "升级",
            "requested_info": "要求补充",
            "sla_timeout": "SLA 超时",
            "level_advanced": "本级通过",
            "sampled": "抽检",
            "rework": "抽检打回",
        }.get(row.action, row.action),
        "actor": row.actor,
        "role": row.role,
        "from_status": row.from_status,
        "to_status": row.to_status,
        "reason_code": row.reason_code,
        "note": row.note,
        "payload": row.payload,
        "created_at": _iso(row.created_at),
    }


def events_of(session: Session, review_id: str) -> list[ReviewEvent]:
    return list(
        session.execute(
            select(ReviewEvent)
            .where(ReviewEvent.review_id == review_id)
            .order_by(ReviewEvent.created_at, ReviewEvent.id)
        )
        .scalars()
        .all()
    )


def allowed_decisions(item: ReviewItem) -> list[str]:
    """这张单现在允许哪些决策。

    索赔不允许"驳回"：内部审核把一张索赔单否掉，等于这笔钱静默消失，
    而它的正确处置是补充证据（request_info）或升级（escalate）。
    """
    if item.status not in OPEN_REVIEW_STATUSES:
        return []
    base = ["approve", "escalate", "request_info"]
    if item.source_type == "approval":
        base.insert(1, "modify")
        base.insert(2, "reject")
    elif item.source_type == "discrepancy":
        base.insert(1, "reject")
    return base


def biz_view(session: Session, item: ReviewItem) -> dict[str, Any] | None:
    """决策时人真正需要看的业务上下文。

    审核台上"看一眼单号就点通过"是最危险的用法，所以这里不只回单号：
    审批单给分级进度与动作 payload，索赔给窗口与差异数量，差异给账实与金额。
    """
    if item.source_type == "approval":
        approval = session.get(Approval, item.source_id)
        if approval is None:
            return None
        steps = approval_gate.steps_of(session, approval.id)
        current = approval_gate.current_step(steps)
        return {
            "biz_no": approval.approval_no,
            "biz_type": approval.biz_type,
            "status": approval.status,
            "requested_by": approval.requested_by,
            "requested_at": _iso(approval.requested_at),
            "expires_at": _iso(approval.expires_at),
            "steps": [
                {
                    "level": step.level,
                    "role": step.role,
                    "label": step.label,
                    "status": step.status,
                    "decided_by": step.decided_by,
                    "decided_at": _iso(step.decided_at),
                    "note": step.note,
                }
                for step in steps
            ],
            "current_level": current.level if current else None,
        }
    if item.source_type == "fba_claim":
        claim = session.get(FbaClaim, item.source_id)
        if claim is None:
            return None
        return {
            "biz_no": claim.claim_no,
            "status": claim.status,
            "shipment_no": claim.shipment_no,
            "sku": claim.sku,
            "claim_type": claim.claim_type,
            "qty_short": int(claim.qty_short),
            "qty_damaged": int(claim.qty_damaged),
            "window_end": claim.window_end.isoformat(),
            "evidence": claim.evidence or [],
            "amount_usd": _dec(claim.amount_usd),
        }
    if item.source_type == "discrepancy":
        case = session.get(DiscrepancyCase, item.source_id)
        if case is None:
            return None
        return {
            "biz_no": case.case_no,
            "status": case.status,
            "sku": case.sku,
            "warehouse_code": case.warehouse_code,
            "book_qty": int(case.book_qty),
            "actual_qty": int(case.actual_qty),
            "diff_qty": int(case.diff_qty),
            "diff_amount": _dec(case.diff_amount),
            "currency": case.currency,
            "resolution": case.resolution,
        }
    return None


# ---------------------------------------------------------------------------
# 认领
# ---------------------------------------------------------------------------

CLAIM_MINUTES = 15


def _get(session: Session, review_id: str) -> ReviewItem:
    item = session.get(ReviewItem, review_id)
    if item is None:
        raise not_found("审核事项", review_id)
    return item


def claim(session: Session, review_id: str, *, actor: str, role: str, clock) -> ReviewItem:
    item = _get(session, review_id)
    now = clock.now()
    if item.status not in OPEN_REVIEW_STATUSES:
        raise state_conflict(f"事项状态为「{STATUS_LABELS.get(item.status, item.status)}」，不能认领", current=item.status)
    holder = item.assignee
    lease = _aware(item.claim_expires_at)
    if holder and holder != actor and lease and lease > now:
        raise state_conflict(f"已被 {holder} 认领（租约到 {lease.isoformat()}），同一时刻只允许一个人处理", current=item.status)

    before = item.status
    item.assignee = actor
    item.status = "claimed"
    item.claimed_at = now
    # 租约而不是永久占有：点开抽屉去开会的人不会记得回来释放，
    # 而单子卡在"处理中"和卡在"待认领"对其他人没有区别——都是看不见。
    item.claim_expires_at = now + timedelta(minutes=CLAIM_MINUTES)
    item.updated_at = now
    _event(session, item, "claimed", actor=actor, role=role, from_status=before, to_status="claimed", now=now)
    session.flush()
    return item


def release(session: Session, review_id: str, *, actor: str, role: str, clock) -> ReviewItem:
    item = _get(session, review_id)
    if item.status != "claimed":
        raise state_conflict("只有处理中的事项可以释放", current=item.status)
    if item.assignee not in (actor, None) and role not in ("admin", "exec", "wh_manager", "pur_head"):
        raise forbidden("只有认领人本人或主管可以释放", assignee=item.assignee)
    now = clock.now()
    item.assignee = None
    item.status = "pending"
    item.claimed_at = None
    item.claim_expires_at = None
    item.updated_at = now
    _event(session, item, "released", actor=actor, role=role, from_status="claimed", to_status="pending", now=now)
    session.flush()
    return item


# ---------------------------------------------------------------------------
# 决策
# ---------------------------------------------------------------------------


def _close(
    session: Session,
    item: ReviewItem,
    *,
    decision: str,
    actor: str,
    role: str,
    reason_code: str | None,
    note: str | None,
    final_action: dict[str, Any] | None = None,
    now: datetime,
) -> None:
    item.status = "decided"
    item.decision = decision
    item.reason_code = reason_code
    item.decision_note = note
    item.decided_by = actor
    item.decided_by_role = role
    item.decided_at = now
    item.assignee = None
    item.claim_expires_at = None
    if final_action is not None:
        item.final_action = final_action
    item.updated_at = now


def decide(
    session: Session,
    review_id: str,
    *,
    decision: str,
    actor: str,
    role: str,
    reason_code: str = "",
    note: str = "",
    changes: dict[str, Any] | None = None,
    evidence: list[str] | None = None,
    clock,
) -> dict[str, Any]:
    """五分支决策：采纳 / 改后重提 / 驳回 / 升级 / 要求补充。

    每个分支的校验都在动手之前完成（先校验后写库），因为审批通道里一旦写了一半
    再抛错，事务回滚是对的，但错误信息会变成"数据库状态异常"而不是"你缺了证据"。
    """
    item = _get(session, review_id)
    now = clock.now()
    if item.status not in OPEN_REVIEW_STATUSES:
        raise state_conflict(
            f"事项状态为「{STATUS_LABELS.get(item.status, item.status)}」，不可重复决策",
            current=item.status,
        )
    if decision not in allowed_decisions(item):
        raise invalid_argument(
            f"当前事项不支持「{decision}」", allowed=allowed_decisions(item), source_type=item.source_type
        )
    if item.assignee and item.assignee != actor:
        raise forbidden("该事项已被其他人认领，请先释放或等其处理", assignee=item.assignee)

    if decision in ("reject", "request_info") and not reason_code:
        # 原因码必填是这套机制能不能统计的前提。允许空，就等于回到自由文本时代。
        raise invalid_argument("必须选择原因码（原因可统计，才知道下个月该改什么）")
    if reason_code and reason_code not in {row["code"] for row in reason_options(item.source_type)}:
        raise invalid_argument(f"原因码 {reason_code} 不适用于{item.source_type}", allowed=reason_options(item.source_type))
    if decision == "reject" and len(note.strip()) < 5:
        raise invalid_argument("驳回说明不少于 5 个字：只选原因码不写具体情况，发起人仍然不知道该怎么改")
    if decision in ("escalate", "request_info") and len(note.strip()) < 4:
        raise invalid_argument("请写明升级理由 / 需要补充什么材料")

    reason_text = _reason_label(item.source_type, reason_code)
    effect: dict[str, Any] = {"decision": decision}

    # 升级与要求补充**不触碰业务单据**：它们的语义是"这件事换个人看 / 让发起方补材料"，
    # 不是"批了"。若也走来源处理器，`_decide_approval` 会因为没有 escalate 分支而报错，
    # 更糟的是可能误推进状态。
    if decision in ("escalate", "request_info"):
        pass
    elif item.source_type == "approval":
        effect.update(
            _decide_approval(
                session,
                item,
                decision=decision,
                actor=actor,
                role=role,
                note=note,
                reason_text=reason_text,
                changes=changes,
                now=now,
                clock=clock,
            )
        )
    elif item.source_type == "fba_claim":
        effect.update(
            _decide_claim(
                session,
                item,
                decision=decision,
                actor=actor,
                role=role,
                note=note,
                reason_text=reason_text,
                evidence=evidence,
                now=now,
                clock=clock,
            )
        )
    elif item.source_type == "discrepancy":
        effect.update(
            _decide_discrepancy(
                session, item, decision=decision, actor=actor, role=role, note=note, reason_text=reason_text, now=now
            )
        )

    # 审批通过但还有下一级：这张单**没有决策完**，不能落 decided。
    # 落了的话，第二级的人就再也看不到它了——审批单还挂着，审核台却说处理完了。
    if effect.pop("advanced", False):
        item.status = "pending"
        item.assignee = None
        item.claim_expires_at = None
        item.updated_at = now
    elif decision == "escalate":
        _escalate(session, item, actor=actor, role=role, note=note, now=now, reason_code=reason_code)
    elif decision == "request_info":
        item.status = "returned"
        item.assignee = None
        item.claim_expires_at = None
        item.due_at = now + timedelta(hours=max(1, item.sla_hours))
        item.sla_action_at = None
        item.updated_at = now
        _event(
            session,
            item,
            "requested_info",
            actor=actor,
            role=role,
            from_status="claimed",
            to_status="returned",
            reason_code=reason_code,
            note=note,
            now=now,
        )
    else:
        _close(
            session,
            item,
            decision=decision,
            actor=actor,
            role=role,
            reason_code=reason_code or None,
            note=note or None,
            final_action=effect.get("final_action"),
            now=now,
        )
        _event(
            session,
            item,
            {"approve": "approved", "modify": "modified", "reject": "rejected"}.get(decision, decision),
            actor=actor,
            role=role,
            from_status="claimed",
            to_status="decided",
            reason_code=reason_code or None,
            note=note or None,
            payload={"effect": effect},
            now=now,
        )

    session.flush()
    effect["review"] = item_view(item, now=now, actor=actor, role=role)
    return effect


def _decide_approval(
    session: Session,
    item: ReviewItem,
    *,
    decision: str,
    actor: str,
    role: str,
    note: str,
    reason_text: str | None,
    changes: dict[str, Any] | None,
    now: datetime,
    clock,
) -> dict[str, Any]:
    approval = session.get(Approval, item.source_id)
    if approval is None:
        raise not_found("审批单", item.source_id)
    if not can_decide(role, approval.biz_type):
        raise forbidden(
            f"角色 {role} 不能审批 {approval.biz_type} 类单据", role=role, biz_type=approval.biz_type
        )
    service = ActionService(session, clock)

    if decision == "approve":
        service.decide(approval.id, "approve", actor=actor, role=role, reason=note)
        session.refresh(approval)
        if approval.status in OPEN_APPROVAL_STATUSES:
            steps = approval_gate.steps_of(session, approval.id)
            current = approval_gate.current_step(steps)
            item.assign_role = current.role if current else item.assign_role
            item.due_at = _aware(approval.expires_at) or item.due_at
            _event(
                session,
                item,
                "level_advanced",
                actor=actor,
                role=role,
                from_status="claimed",
                to_status="pending",
                note=f"第 {current.level} 级（{current.label}）通过，转下一级" if current else "本级通过",
                payload={"approval_status": approval.status},
                now=now,
            )
            return {"advanced": True, "approval_status": approval.status, "next_level": current.level if current else None}
        return {"approval_status": approval.status, "approval_no": approval.approval_no}

    if decision == "reject":
        reason = f"[{reason_text or '驳回'}] {note}".strip()
        service.decide(approval.id, "reject", actor=actor, role=role, reason=reason)
        return {"approval_status": "rejected", "approval_no": approval.approval_no}

    if decision == "modify":
        # 改后重提：原单驳回 + 按修改后的内容重新建单走审批。
        # **不是**"改一下就算通过"——那等于审核人自己给自己放行。
        action = session.get(ActionRequest, approval.biz_id)
        if action is None:
            raise rule_violation(
                "人工采购单不支持改后重提：请驳回后由采购员修改订单再提交，"
                "否则审核人可以绕过金额档位直接放行",
                rule="REVIEW-MODIFY-NO-ORDER",
            )
        if not changes:
            raise invalid_argument("改后重提必须给出修改内容（changes），否则与原建议没有区别")
        payload = dict(action.payload or {})
        payload.update(changes)
        service.decide(
            approval.id,
            "reject",
            actor=actor,
            role=role,
            reason=f"[审核修改后重提] {note or '按审核意见调整'}",
        )
        created = service.create(
            action_type=action.action_type,
            payload=payload,
            agent=f"human:{actor}",
            run_id=action.run_id or "",
            snapshot_version=action.snapshot_version,
            risk_level=action.risk_level,
            requires_approval=True,
            # 金额未知就不传：宁可走单级审批，也不要拿一个猜出来的金额去套三级档位。
            # 重提的单必须在审批链里重新签一遍，这是"改后重提"的全部意义。
            business_key=f"review:{item.review_no}",
            actor=actor,
        )
        return {
            "approval_status": "rejected",
            "resubmitted": {
                "action_id": created.get("action_id"),
                "action_no": created.get("action_no"),
                "approval_no": created.get("approval_no"),
                "payload": payload,
            },
            "final_action": {"action": action.action_type, "payload": payload, "changes": changes},
        }

    raise invalid_argument(f"审批单不支持 {decision}")


def _decide_claim(
    session: Session,
    item: ReviewItem,
    *,
    decision: str,
    actor: str,
    role: str,
    note: str,
    reason_text: str | None,
    evidence: list[str] | None,
    now: datetime,
    clock,
) -> dict[str, Any]:
    claim_row = session.get(FbaClaim, item.source_id)
    if claim_row is None:
        raise not_found("索赔工单", item.source_id)

    if decision == "approve":
        if claim_row.status != "open":
            raise state_conflict(
                f"工单当前为 {claim_row.status}，不能重复提交", current=claim_row.status
            )
        if claim_row.window_end < clock.today():
            raise state_conflict(
                f"索赔窗口已于 {claim_row.window_end.isoformat()} 到期，不能再提交", current=claim_row.status
            )
        # 证据不足时**不提交**：这一步放过去，等于让一张必被平台驳回的工单占掉窗口，
        # 而且会在"已提交"的状态下掩盖差异还没被真正追讨的事实。
        # 证据以**工单当前挂着的**为准，不信审核事项里的快照：
        # 事项是入池那一刻的副本，工单上可能后来补了材料（也可能被删了）。
        # 拿旧快照去提交，等于用一份已经不存在于任何地方的材料去过审。
        merged = list(evidence or [])
        if not merged:
            merged = list(claim_row.evidence or [])
        if not merged:
            raise rule_violation(
                "提交索赔必须附带证据（装箱单 / 签收单 / 开箱照片）。"
                "没有证据的提交基本必被平台驳回，还会白占窗口期",
                rule="REVIEW-CLAIM-NO-EVIDENCE",
            )
        claim_row.status = "submitted"
        claim_row.submitted_at = now
        claim_row.evidence = merged
        if note:
            claim_row.note = note
        claim_row.updated_at = now
        return {"claim_status": "submitted", "claim_no": claim_row.claim_no, "evidence": merged}

    if decision == "escalate":
        return {"claim_status": claim_row.status, "note": "索赔升级：由上级决定是否先行提交或补充证据"}

    raise invalid_argument(f"索赔工单不支持 {decision}（内部驳回会让这笔钱静默消失）")


def _decide_discrepancy(
    session: Session,
    item: ReviewItem,
    *,
    decision: str,
    actor: str,
    role: str,
    note: str,
    reason_text: str | None,
    now: datetime,
) -> dict[str, Any]:
    case = session.get(DiscrepancyCase, item.source_id)
    if case is None:
        raise not_found("差异案件", item.source_id)
    if decision == "approve":
        case.status = "resolved"
        # resolution 用固定枚举而不是自由文本：月度损耗报表按它分组。
        case.resolution = "review_approved"
        case.updated_at = now
        return {"case_status": case.status, "resolution": case.resolution}
    if decision == "reject":
        # 不核销就是维持原状——差异还在，继续查。这里刻意不改 case 状态：
        # 驳回的是"这次核销申请"，不是"差异不存在"。
        case.updated_at = now
        return {"case_status": case.status, "note": f"{reason_text or ''} {note}".strip()}
    if decision == "escalate":
        return {"case_status": case.status}
    raise invalid_argument(f"差异案件不支持 {decision}")


# ---------------------------------------------------------------------------
# 升级与超时
# ---------------------------------------------------------------------------


def _supervisor_of(role: str) -> str:
    return ESCALATE_TO.get(role, "exec")


def _escalate(
    session: Session,
    item: ReviewItem,
    *,
    actor: str,
    role: str | None,
    note: str,
    now: datetime,
    reason_code: str | None = None,
    auto: bool = False,
) -> None:
    before = item.status
    target = _supervisor_of(item.assign_role)
    item.assign_role = target
    item.status = "escalated"
    item.assignee = None
    item.claim_expires_at = None
    item.escalate_level = int(item.escalate_level or 1) + 1
    item.due_at = now + timedelta(hours=max(1, item.sla_hours))
    item.sla_action_at = now if auto else item.sla_action_at
    item.updated_at = now
    _event(
        session,
        item,
        "escalated",
        actor=actor,
        role=role,
        from_status=before,
        to_status="escalated",
        reason_code=reason_code,
        note=note,
        payload={"to_role": target, "level": item.escalate_level, "auto": auto},
        now=now,
    )


def _sync_closed_sources(session: Session, now: datetime) -> int:
    """源单据已经终结的事项，自动出池。

    没有这一步会出现最尴尬的一类脏数据：审批单在 P6 批完了，审核台上还挂着
    "待认领"，点进去发现单据早就是 approved。人一旦遇到两次这种情况，
    就再也不会相信这个列表。
    """
    cancelled = 0
    items = (
        session.execute(select(ReviewItem).where(ReviewItem.status.in_(OPEN_REVIEW_STATUSES))).scalars().all()
    )
    for item in items:
        done = False
        if item.source_type == "approval":
            approval = session.get(Approval, item.source_id)
            done = approval is None or approval.status not in OPEN_APPROVAL_STATUSES
        elif item.source_type == "fba_claim":
            claim = session.get(FbaClaim, item.source_id)
            done = claim is None or claim.status != "open"
        elif item.source_type == "discrepancy":
            case = session.get(DiscrepancyCase, item.source_id)
            done = case is None or case.status in ("resolved", "closed")
        if not done:
            continue
        before = item.status
        item.status = "cancelled"
        item.assignee = None
        item.claim_expires_at = None
        item.updated_at = now
        _event(
            session,
            item,
            "cancelled",
            actor="system:review",
            from_status=before,
            to_status="cancelled",
            note="源单据已终结，自动出池",
            now=now,
        )
        cancelled += 1
    if cancelled:
        session.flush()
    return cancelled


def sweep(session: Session, clock) -> dict[str, int]:
    """释放过期认领 + 执行超时动作。每次读列表前跑一遍。

    与审批的 `sweep_expired` 同一取舍：演示环境没有调度器，而"打开页面就能看到
    已经升级的单子"比"等一个定时任务"更容易验证。所有动作都是按时间确定的，
    重复调用只有第一次生效（`sla_action_at` 挡住）。
    """
    now = clock.now()
    released = 0
    escalated = 0
    alerted = 0
    returned = 0

    # 先出池再谈超时：已经结束的单子不该再触发升级。
    cancelled = _sync_closed_sources(session, now)

    claimed = (
        session.execute(select(ReviewItem).where(ReviewItem.status == "claimed")).scalars().all()
    )
    for item in claimed:
        lease = _aware(item.claim_expires_at)
        if lease is not None and lease <= now:
            item.assignee = None
            item.status = "pending"
            item.claimed_at = None
            item.claim_expires_at = None
            item.updated_at = now
            _event(
                session,
                item,
                "claim_expired",
                actor="system:review",
                from_status="claimed",
                to_status="pending",
                note=f"认领超过 {CLAIM_MINUTES} 分钟未处理，自动释放",
                now=now,
            )
            released += 1

    open_items = (
        session.execute(select(ReviewItem).where(ReviewItem.status.in_(OPEN_REVIEW_STATUSES))).scalars().all()
    )
    for item in open_items:
        due = _aware(item.due_at)
        if due is None or due > now or item.sla_action_at is not None:
            continue
        action = item.timeout_action or "escalate"
        if action == "escalate":
            if item.escalate_level >= 3:
                # 三级还压着，说明流程本身有问题。继续升是自欺欺人，
                # 记告警让人看：这类单子不该靠 SLA 消化。
                item.sla_action_at = now
                _event(
                    session,
                    item,
                    "sla_timeout",
                    actor="system:review",
                    from_status=item.status,
                    to_status=item.status,
                    note="已达最高升级层级仍未处理，仅告警",
                    now=now,
                )
                alerted += 1
                continue
            _escalate(
                session,
                item,
                actor="system:review",
                role=None,
                note=f"超过 SLA（{item.sla_hours} 小时）未处理，自动升级至 {_supervisor_of(item.assign_role)}",
                now=now,
                auto=True,
            )
            escalated += 1
        elif action == "return":
            before = item.status
            item.status = "returned"
            item.assignee = None
            item.due_at = now + timedelta(hours=max(1, item.sla_hours))
            item.sla_action_at = now
            item.updated_at = now
            _event(
                session,
                item,
                "sla_timeout",
                actor="system:review",
                from_status=before,
                to_status="returned",
                note="超过 SLA 未处理，退回发起方补充材料",
                now=now,
            )
            returned += 1
        else:
            item.sla_action_at = now
            item.updated_at = now
            _event(
                session,
                item,
                "sla_timeout",
                actor="system:review",
                from_status=item.status,
                to_status=item.status,
                note=f"超过 SLA（{item.sla_hours} 小时）未处理，已告警",
                now=now,
            )
            alerted += 1

    if released or escalated or alerted or returned:
        session.flush()
    return {
        "cancelled": cancelled,
        "released": released,
        "escalated": escalated,
        "alerted": alerted,
        "returned": returned,
    }


# ---------------------------------------------------------------------------
# 批量与抽检
# ---------------------------------------------------------------------------


def batch_approve(
    session: Session,
    ids: list[str],
    *,
    actor: str,
    role: str,
    note: str,
    clock,
) -> dict[str, Any]:
    """批量采纳。只对**低风险审批单**开放，并且逐条返回结果。

    两条限制都来自真实事故：
    - 不限制风险等级，批量按钮就成了"一键放行所有钱"；
    - 不逐条返回，用户以为全成功，其实一半因为超时被拒了，事后没人知道哪几条没批。
    """
    if not ids:
        raise invalid_argument("请选择要处理的事项")
    if len(ids) > 20:
        raise invalid_argument("单次批量最多 20 条：再多就不是「已确认过的一批」，而是没看就点")
    results: list[dict[str, Any]] = []
    ok = 0
    for review_id in ids:
        item = session.get(ReviewItem, review_id)
        if item is None:
            results.append({"review_id": review_id, "ok": False, "message": "事项不存在"})
            continue
        if item.risk_level != "low":
            results.append(
                {
                    "review_id": review_id,
                    "review_no": item.review_no,
                    "ok": False,
                    "message": f"风险等级为「{RISK_LABELS.get(item.risk_level, item.risk_level)}」，不允许批量处理",
                }
            )
            continue
        if item.source_type != "approval":
            results.append(
                {"review_id": review_id, "review_no": item.review_no, "ok": False, "message": "该来源不支持批量"}
            )
            continue
        try:
            decide(
                session,
                review_id,
                decision="approve",
                actor=actor,
                role=role,
                note=note or "低风险批量采纳",
                clock=clock,
            )
            ok += 1
            results.append({"review_id": review_id, "review_no": item.review_no, "ok": True, "message": "已采纳"})
        except Exception as exc:  # noqa: BLE001 - 单条失败不应中断整批
            results.append(
                {
                    "review_id": review_id,
                    "review_no": item.review_no,
                    "ok": False,
                    "message": getattr(exc, "message", str(exc)),
                }
            )
    return {"total": len(ids), "ok": ok, "failed": len(ids) - ok, "results": results}


def sample(
    session: Session,
    review_id: str,
    *,
    verdict: str,
    note: str,
    actor: str,
    role: str,
    clock,
) -> ReviewItem:
    """抽检复核。不合格 → 打回重审（而不是悄悄改结论）。

    打回重审的意义在于：原来那个决定要留下痕迹，谁批的、为什么被认定不合格，
    都要能查到。直接改结论会让"审核准确率"这条指标永远好看。
    """
    item = _get(session, review_id)
    now = clock.now()
    if item.status != "decided":
        raise state_conflict("只有已决策的事项可以抽检", current=item.status)
    if verdict not in ("pass", "fail"):
        raise invalid_argument("抽检结论只能是 pass / fail")
    if verdict == "fail" and len(note.strip()) < 5:
        raise invalid_argument("认定不合格必须写清问题，否则被打回的人不知道错在哪")

    item.sample_status = "passed" if verdict == "pass" else "failed"
    item.sampled_by = actor
    item.sampled_at = now
    item.sample_note = note or None
    item.updated_at = now
    _event(
        session,
        item,
        "sampled",
        actor=actor,
        role=role,
        from_status="decided",
        to_status="decided",
        note=note or ("抽检通过" if verdict == "pass" else "抽检不合格"),
        payload={"verdict": verdict},
        now=now,
    )
    if verdict == "fail":
        item.status = "pending"
        item.assignee = None
        item.decision = None
        item.reason_code = None
        item.decision_note = None
        item.decided_at = None
        item.assign_role = item.decided_by_role or item.assign_role
        item.rework_count = int(item.rework_count or 0) + 1
        item.due_at = now + timedelta(hours=max(1, item.sla_hours))
        item.sla_action_at = None
        _event(
            session,
            item,
            "rework",
            actor=actor,
            role=role,
            from_status="decided",
            to_status="pending",
            note=f"抽检不合格，打回重审（第 {item.rework_count} 次）",
            now=now,
        )
    session.flush()
    return item


# ---------------------------------------------------------------------------
# 指标与规则
# ---------------------------------------------------------------------------


def overview(session: Session, *, actor: str, role: str, clock, days: int = 7) -> dict[str, Any]:
    now = clock.now()
    items = session.execute(select(ReviewItem)).scalars().all()
    open_items = [item for item in items if item.status in OPEN_REVIEW_STATUSES]
    # 管理员按"全部未认领"算：它的角色名不会出现在任何 assign_role 里，
    # 按角色匹配会让管理员的"待我处理"永远是 0。
    if role == "admin":
        mine = [item for item in open_items if item.assignee is None]
    else:
        mine = [
            item
            for item in open_items
            if item.assignee == actor or (item.assignee is None and item.assign_role == role)
        ]
    overdue = [item for item in open_items if (_aware(item.due_at) or now) < now]
    unassigned = [item for item in open_items if item.assignee is None]

    since = now - timedelta(days=days)
    decided = [item for item in items if item.decided_at and (_aware(item.decided_at) or now) >= since]
    closed = [item for item in decided if item.decision in ("approve", "modify", "reject")]
    adopted = [item for item in closed if item.decision in ("approve", "modify")]
    modified = [item for item in closed if item.decision == "modify"]
    durations: list[float] = []
    for item in decided:
        started = _aware(item.created_at)
        ended = _aware(item.decided_at)
        # 负值只可能来自脏时间线（决定时间早于入池时间）。计进平均会把 KPI 变成负数，
        # 读起来像"平均比提交还早处理完"，比少一个样本更误导。
        if started is None or ended is None or ended < started:
            continue
        durations.append((ended - started).total_seconds() / 60)
    sampled = [item for item in items if item.sample_status in ("passed", "failed")]
    passed = [item for item in sampled if item.sample_status == "passed"]

    by_source: dict[str, int] = {}
    for item in open_items:
        by_source[item.source_type] = by_source.get(item.source_type, 0) + 1

    by_reason: dict[str, int] = {}
    for item in items:
        if item.reason_code:
            key = f"{item.source_type}:{item.reason_code}"
            by_reason[key] = by_reason.get(key, 0) + 1

    return {
        "open_total": len(open_items),
        "mine": len(mine),
        "unassigned": len(unassigned),
        "overdue": len(overdue),
        "escalated": len([item for item in open_items if item.status == "escalated"]),
        "returned": len([item for item in open_items if item.status == "returned"]),
        "decided_window": len(decided),
        "decided_today": len(
            [item for item in items if item.decided_at and (_aware(item.decided_at) or now).date() == now.date()]
        ),
        "avg_minutes": round(sum(durations) / len(durations), 1) if durations else None,
        # 采纳率与"改后采纳率"分开：把 modify 混进 approve 会让人以为建议本身够好，
        # 而实际上每两条就有一条被人改过。
        "adoption_rate": round(len(adopted) / len(closed), 3) if closed else None,
        "modified_rate": round(len(modified) / len(closed), 3) if closed else None,
        "sample_pass_rate": round(len(passed) / len(sampled), 3) if sampled else None,
        "sample_total": len(sampled),
        "rework_total": sum(int(item.rework_count or 0) for item in items),
        "by_source": by_source,
        "by_reason": by_reason,
        "window_days": days,
    }


def rules_view(session: Session) -> list[dict[str, Any]]:
    rows = session.execute(select(ReviewRule).order_by(ReviewRule.source_type, ReviewRule.risk_level)).scalars().all()
    return [
        {
            "rule_id": row.id,
            "source_type": row.source_type,
            "source_label": SOURCE_LABELS.get(row.source_type, row.source_type),
            "risk_level": row.risk_level,
            "risk_label": RISK_LABELS.get(row.risk_level, row.risk_level),
            "sla_hours": int(row.sla_hours),
            "timeout_action": row.timeout_action,
            "timeout_action_label": TIMEOUT_ACTIONS.get(row.timeout_action, row.timeout_action),
            "assign_role": row.assign_role,
            "active": bool(row.active),
            "updated_at": _iso(row.updated_at),
        }
        for row in rows
    ]


def update_rule(
    session: Session,
    rule_id: str,
    *,
    sla_hours: int | None = None,
    timeout_action: str | None = None,
    assign_role: str | None = None,
    active: bool | None = None,
    clock,
) -> ReviewRule:
    row = session.get(ReviewRule, rule_id)
    if row is None:
        raise not_found("审核规则", rule_id)
    if timeout_action is not None:
        check_timeout_action(timeout_action)
        row.timeout_action = timeout_action
    if sla_hours is not None:
        if sla_hours < 1 or sla_hours > 720:
            raise invalid_argument("SLA 必须在 1~720 小时之间", sla_hours=sla_hours)
        row.sla_hours = sla_hours
    if assign_role is not None:
        row.assign_role = assign_role
    if active is not None:
        row.active = active
    row.updated_at = clock.now()
    session.flush()
    return row


def pick_samples(session: Session, *, limit: int, days: int, clock) -> list[ReviewItem]:
    """按比例随机抽取已决策事项。抽检必须随机——只抽"看着可疑的"，
    这条机制就退化成复核自己已经怀疑的东西。"""
    since = clock.now() - timedelta(days=days)
    rows = [
        item
        for item in session.execute(select(ReviewItem).where(ReviewItem.status == "decided")).scalars().all()
        if item.sampled_at is None
        and item.decided_at is not None
        and (_aware(item.decided_at) or since) >= since
    ]
    if not rows:
        return []
    limit = max(1, min(limit, 20))
    if limit >= len(rows):
        return rows
    return random.sample(rows, limit)
