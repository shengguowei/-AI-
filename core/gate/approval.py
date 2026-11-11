"""审批闸门：状态机 + 分级审批 + 过期 + 驳回原因必填。

**单级与分级并存，不是一个开关。** 规矩是「有没有金额」：

- 没有金额的单（Agent 的动作建议、人工修订）→ 单级审批，一个审批人一次决定就终态。
  这类单的"金额"本来就不确定（建议稿没锁价），拿它去卡审批档位是假的精确；
- 有金额的单（人工下的采购单）→ 按规则表展开成 1~3 级，逐级签字。

因此 `approval_step` 里有没有行，决定这张单走哪条路。读代码时先看 `steps_of()`。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import (
    OPEN_APPROVAL_STATUSES,
    Approval,
    ApprovalRule,
    ApprovalStep,
    InboundOrder,
)
from core.errors import forbidden, invalid_argument, not_found, stale_snapshot
from core.ids import ulid

DEFAULT_TTL_HOURS = 24

# 审批链的默认配置：同一 biz_type 下，第几级、谁来批、从多少金额起生效。
# 放在代码里而不是只放库里，是为了让"新建一个空库"也能立刻提交采购单；
# 库里那几行是它的副本，管理员改库不会被代码覆盖（seed 只补缺、不覆盖）。
DEFAULT_RULES: tuple[tuple[str, int, str, str, Decimal], ...] = (
    # (biz_type, level, role, label, min_amount)
    ("purchase_request", 1, "pur_manager", "采购主管", Decimal("0")),
    ("purchase_request", 2, "pur_head", "采购负责人", Decimal("5000")),
    ("purchase_request", 3, "exec", "管理层", Decimal("20000")),
    # 财务数据修正。审批人刻意是管理层而不是财务自己人：提交人是财务主管
    # （`fin_controller`），同组再设一道只是"同事互批"，而这道审批要回答的是
    # "改历史数字这件事，部门之外有人知道并同意了吗"。
    ("finance_fix", 1, "exec", "管理层", Decimal("0")),
    # 库存三类写单据。审批人统一是仓储主管（`wh_manager`），提交人是
    # 仓储作业员（`wh_operator`）——同一个人既盘又批，盘点就变成了"自己给自己发合格证"。
    # `core.gate.approval` 还会额外拦一道"发起人不能批自己"，那是第二重保险。
    ("stock_count", 1, "wh_manager", "仓储主管", Decimal("0")),
    ("stock_transfer", 1, "wh_manager", "仓储主管", Decimal("0")),
    # 报损按金额分级：500 美元以上要管理层知道。小额破损天天有，都堆到管理层会
    # 让审批变成纯点确认；而大额报损接近"资产核销"，得有人真的看一眼。
    ("stock_scrap", 1, "wh_manager", "仓储主管", Decimal("0")),
    ("stock_scrap", 2, "exec", "管理层", Decimal("500")),
)


def seed_rules(session: Session, *, now: datetime | None = None) -> int:
    """把默认规则补进库（幂等：已存在同 biz_type+level 就跳过）。返回新增行数。

    只补不覆盖：管理员把 2 级的阈值从 5,000 改成 8,000 之后，重启不能变回去，
    否则"审批额度被人偷偷调回去"永远查不出来。
    """
    now = now or datetime.now(UTC)
    existing = {
        (row.biz_type, row.level)
        for row in session.execute(select(ApprovalRule)).scalars().all()
    }
    added = 0
    for biz_type, level, role, label, min_amount in DEFAULT_RULES:
        if (biz_type, level) in existing:
            continue
        session.add(
            ApprovalRule(
                id=ulid(),
                biz_type=biz_type,
                level=level,
                role=role,
                label=label,
                min_amount=min_amount,
                active=True,
                updated_at=now,
            )
        )
        added += 1
    if added:
        session.flush()
    return added


def rules_for(session: Session, biz_type: str) -> list[ApprovalRule]:
    """取某类单据的规则，按级别升序。库为空时回落到代码里的默认值。"""
    rows = (
        session.execute(
            select(ApprovalRule)
            .where(ApprovalRule.biz_type == biz_type, ApprovalRule.active.is_(True))
            .order_by(ApprovalRule.level)
        )
        .scalars()
        .all()
    )
    if rows:
        return list(rows)
    return [
        ApprovalRule(
            id=f"fallback-{level}",
            biz_type=biz_type,
            level=level,
            role=role,
            label=label,
            min_amount=min_amount,
            active=True,
            updated_at=datetime.now(UTC),
        )
        for biz_type_, level, role, label, min_amount in DEFAULT_RULES
        if biz_type_ == biz_type
    ]


def expand_steps(
    session: Session,
    approval: Approval,
    amount: Decimal,
    *,
    now: datetime | None = None,
) -> list[ApprovalStep]:
    """按金额把审批单展开成若干级。金额没有超过某级阈值，那一级就不生成。

    没有金额（`amount is None`）时**不展开**：单级审批，行为与改造前完全一致。
    这是刻意保留的向后兼容路径，也是"建议稿不锁价、不套额度"的口径。
    """
    if amount is None:
        return []
    now = now or datetime.now(UTC)
    steps: list[ApprovalStep] = []
    for rule in rules_for(session, approval.biz_type):
        if Decimal(str(amount)) < Decimal(str(rule.min_amount)):
            continue
        step = ApprovalStep(
            id=ulid(),
            approval_id=approval.id,
            level=rule.level,
            role=rule.role,
            label=rule.label,
            status="pending",
            created_at=now,
        )
        session.add(step)
        steps.append(step)
    session.flush()
    return steps


def steps_of(session: Session, approval_id: str) -> list[ApprovalStep]:
    return list(
        session.execute(
            select(ApprovalStep)
            .where(ApprovalStep.approval_id == approval_id)
            .order_by(ApprovalStep.level)
        )
        .scalars()
        .all()
    )


def steps_of_many(session: Session, approval_ids: list[str]) -> list[ApprovalStep]:
    """批量取级次，按 approval_id / level 排序。

    列表页里逐单查级次是 N+1：14 张采购单就是 14 次往返，页面上体现为
    "表格先出来、进度列慢半拍"。一次 `in_()` 就够。
    """
    if not approval_ids:
        return []
    return list(
        session.execute(
            select(ApprovalStep)
            .where(ApprovalStep.approval_id.in_(approval_ids))
            .order_by(ApprovalStep.approval_id, ApprovalStep.level)
        )
        .scalars()
        .all()
    )


def current_step(steps: list[ApprovalStep]) -> ApprovalStep | None:
    """当前该谁批：级别最小的那个 pending 级。

    不按"最后一个已批 + 1"推算：那样一旦某级被跳过（配置调整、人工置 skipped），
    就会算到一个不存在的级别上，单据从此没人能批。
    """
    for step in steps:
        if step.status == "pending":
            return step
    return None


def create_approval(
    session: Session,
    *,
    approval_no: str,
    biz_type: str,
    biz_id: str,
    requested_by: str,
    snapshot_version: str,
    amount=None,
    currency: str | None = None,
    now: datetime | None = None,
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> Approval:
    now = now or datetime.now(UTC)
    approval = Approval(
        id=ulid(),
        approval_no=approval_no,
        biz_type=biz_type,
        biz_id=biz_id,
        status="pending",
        requested_by=requested_by,
        requested_at=now,
        amount=amount,
        currency=currency,
        expires_at=now + timedelta(hours=ttl_hours),
        snapshot_version=snapshot_version,
        created_at=now,
    )
    session.add(approval)
    session.flush()
    # 这里**不自动展开**分级。原因：Agent 的 `purchase_request` 动作同样带金额
    # （单价 × 数量），若按金额自动分级，一条 8,000 美元的补货建议会要求三级签字，
    # 而它的审批人本来就由 `ACTION_TYPE_ROLES` 按动作类型指定。两套口径同时生效，
    # 结果是"谁该批"说不清。分级只给人工采购单（对供应商的承诺）用，
    # 由 `purchasing.submit` 显式调用 `expand_steps()`。
    return approval


def get_approval(session: Session, approval_id: str) -> Approval:
    approval = session.get(Approval, approval_id)
    if approval is None:
        raise not_found("审批单", approval_id)
    return approval


def decide(
    session: Session,
    approval_id: str,
    decision: str,
    *,
    actor: str,
    reason: str = "",
    now: datetime | None = None,
    role: str | None = None,
) -> Approval:
    approval = get_approval(session, approval_id)
    now = now or datetime.now(UTC)
    steps = steps_of(session, approval_id)
    if steps:
        return _decide_with_steps(
            session, approval, steps, decision, actor=actor, reason=reason, now=now, role=role
        )
    return _decide_single(session, approval, decision, actor=actor, reason=reason, now=now)


def _assert_not_expired(approval: Approval, now: datetime) -> None:
    expires_at = approval.expires_at if approval.expires_at.tzinfo else approval.expires_at.replace(tzinfo=UTC)
    if expires_at <= now:
        approval.status = "expired"
        raise stale_snapshot("审批已过期（默认 24h），需重新计算并重新发起")


def _decide_single(
    session: Session, approval: Approval, decision: str, *, actor: str, reason: str, now: datetime
) -> Approval:
    if approval.status != "pending":
        raise invalid_argument(f"审批单状态为 {approval.status}，不可重复决定", approval_status=approval.status)
    _assert_not_expired(approval, now)
    if decision == "approve":
        approval.status = "approved"
    elif decision == "reject":
        if len(reason.strip()) < 5:
            raise invalid_argument("驳回原因必填且不少于 5 个字")
        approval.status = "rejected"
        approval.reject_reason = reason
    else:
        raise invalid_argument("decision 只能是 approve 或 reject")
    approval.decided_by = actor
    approval.decided_at = now
    session.flush()
    return approval


def _decide_with_steps(
    session: Session,
    approval: Approval,
    steps: list[ApprovalStep],
    decision: str,
    *,
    actor: str,
    reason: str,
    now: datetime,
    role: str | None,
) -> Approval:
    """分级审批：只允许当前那一级的人批，批完不一定是终态。"""
    if approval.status not in OPEN_APPROVAL_STATUSES:
        raise invalid_argument(f"审批单状态为 {approval.status}，不可重复决定", approval_status=approval.status)
    _assert_not_expired(approval, now)
    current = current_step(steps)
    if current is None:
        # 所有级都有结论，但单据还不是终态 —— 数据被外部改坏的特征。
        # 宁可报冲突让人来看，也不要自动猜一个"通过"。
        raise invalid_argument("审批单已无待批级次，但状态不是终态，请检查审批步骤数据", status=approval.status)
    if role is not None and role not in (current.role, "admin"):
        raise forbidden(
            f"该单当前在第 {current.level} 级（{current.label}），你的角色（{role}）不在本级审批人范围内",
            level=current.level,
            required_role=current.role,
            role=role,
        )
    # 发起人不能批自己提交的单。角色分离只能保证"采购专员没有审批权"，
    # 但采购主管自己下单、自己批第一级仍然过得去——这条把那个口子堵上。
    # admin 例外：它是运维兜底账号，不是业务签字人。
    if role != "admin" and actor == approval.requested_by:
        raise forbidden("不能审批自己提交的单，请由上一级或同级其他人处理", requested_by=approval.requested_by)
    if decision == "reject":
        if len(reason.strip()) < 5:
            raise invalid_argument("驳回原因必填且不少于 5 个字")
        current.status = "rejected"
        current.decided_by = actor
        current.decided_at = now
        current.note = reason
        # 驳回即终态：后面几级标 skipped 而不是留在 pending。
        # 留着的话，`current_step()` 还会指向一个"待批"的级次，单据在列表里
        # 看起来还能批，实际整单已经驳回——两个事实互相矛盾。
        for step in steps:
            if step.status == "pending":
                step.status = "skipped"
        approval.status = "rejected"
        approval.reject_reason = reason
        approval.decided_by = actor
        approval.decided_at = now
    elif decision == "approve":
        current.status = "approved"
        current.decided_by = actor
        current.decided_at = now
        current.note = reason or None
        approval.decided_by = actor
        approval.decided_at = now
        remaining = [step for step in steps if step.status == "pending"]
        approval.status = "partially_approved" if remaining else "approved"
    else:
        raise invalid_argument("decision 只能是 approve 或 reject")
    session.flush()
    return approval


def sweep_expired(session: Session, now: datetime) -> list[Approval]:
    """把超时未批完的分级单据置为 expired，并让采购单退回 draft。

    这张卡（PO-08）自己列出的风险是「审批链配置错 → 单据永久卡住」。最典型的
    卡法是：某一级的角色在库里没有任何人持有，单据永远停在第 2 级。没有兜底时，
    它既不消失也不推进，只能靠人去翻库——这是运维最容易漏的一类问题。

    所以每次读审批列表或做决定前先扫一遍：超时 → 该单 expired，挂着的采购单
    退回 draft，采购员可以重新提交（或让人先把审批链配好）。

    只在**有步骤**的单上生效。单级审批的过期语义保持原样（在 decide 里判），
    否则「24 小时没批就作废」会突然适用于所有 Agent 动作单，改变既有行为。
    """
    rows = (
        session.execute(select(Approval).where(Approval.status.in_(OPEN_APPROVAL_STATUSES)))
        .scalars()
        .all()
    )
    expired: list[Approval] = []
    for approval in rows:
        expires_at = (
            approval.expires_at if approval.expires_at.tzinfo else approval.expires_at.replace(tzinfo=UTC)
        )
        if expires_at > now:
            continue
        steps = steps_of(session, approval.id)
        if not steps:
            continue
        for step in steps:
            if step.status == "pending":
                step.status = "skipped"
        approval.status = "expired"
        order = session.get(InboundOrder, approval.biz_id)
        if order is not None and order.status == "pending_approval":
            order.status = "draft"
            order.updated_at = now
        expired.append(approval)
    if expired:
        session.flush()
    return expired


def pending_count(session: Session) -> int:
    rows = session.execute(select(Approval).where(Approval.status.in_(OPEN_APPROVAL_STATUSES))).scalars().all()
    return len(rows)
