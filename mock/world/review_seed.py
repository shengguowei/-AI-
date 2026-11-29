"""审核台演示基线。

审核台的"已完成"页签、采纳率、平均处理时长、原因分布，全部按已决策事项计算。
如果只靠 `ensure_items()` 从"当前待审"里生成，演示库刚重置时这些指标全是 0，
页面看起来像功能没做完。

所以这里做两件事，都不编造业务事实：

1. **回填历史**：把库里已经终结（approved / rejected）的审批单补上"当时在审核台上
   被怎么处理"这一层记录。状态、决定人、决定时间、金额都来自审批单本身。
   唯一留空的是 `reason_code`——历史审批单只存了一句话驳回理由，没有结构化原因码，
   给它安一个"金额超标"会污染"最常被驳回的原因"这张表。

2. **推演两张当前待审单**：演示库里 4 张待审单全是刚生成的，若一张都不处理，
   审核台就永远只有"待办"，看不到"处理完长什么样"。这里取两张当作昨天已经处理过
   （一张采纳、一张驳回），并同步把对应的动作单状态改成一致——审批单说通过了、
   动作单还是 pending 的话，两个页面对不上就是新的脏数据。

剩余 2 张仍留给现场演示：审核台的认领、改后重提、升级这些动作要能当场点。
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import ActionRequest, Approval, ReviewEvent, ReviewItem
from core.ids import ulid
from core.review import channel

# 现场演示要留的待审单数量。少于这个数就不做"推演"，宁可指标空着，
# 也不要把最后一张待审单也批掉——那样演示时连可点的单子都没有。
KEEP_PENDING = 2
MAX_BACKFILL = 14


def _decider_role(session: Session, approval: Approval) -> str:
    """回填时推断"当时是哪一级签的字"。

    优先找 `decided_by` 命中的那一级；找不到就取最后一个已处理的级次。
    单级审批没有步骤，退回审核事项自己的 assign_role。
    """
    steps = channel.approval_gate.steps_of(session, approval.id)
    if not steps:
        return ""
    for step in steps:
        if step.decided_by and step.decided_by == approval.decided_by:
            return step.role
    done = [step for step in steps if step.status in ("approved", "rejected")]
    return done[-1].role if done else ""


def _materialize(
    session: Session,
    approval: Approval,
    *,
    decision: str,
    decided_by: str,
    decided_at,
    note: str | None,
    backfilled: bool,
) -> ReviewItem | None:
    """把一张已终结的审批单落成一条"已决策"的审核事项。"""
    item = channel.build_approval_item(session, approval, decided_at)
    item.created_at = approval.requested_at
    item.updated_at = decided_at
    item.status = "decided"
    item.decision = decision
    item.decided_by = decided_by
    item.decided_by_role = _decider_role(session, approval) or item.assign_role
    item.decided_at = decided_at
    item.decision_note = note
    # 历史原因码留空：不是所有驳回都能归到预设的六类里，硬归就是编数据。
    item.reason_code = None
    item.assignee = None
    item.claimed_at = item.created_at
    item.claim_expires_at = None
    session.add(item)
    session.flush()

    session.add(
        ReviewEvent(
            id=ulid(),
            review_id=item.id,
            action="created",
            actor="system:review",
            from_status=None,
            to_status="pending",
            note="历史回填" if backfilled else "自动入池",
            created_at=item.created_at,
        )
    )
    session.add(
        ReviewEvent(
            id=ulid(),
            review_id=item.id,
            action="approved" if decision == "approve" else "rejected",
            actor=item.decided_by,
            role=item.decided_by_role,
            from_status="pending",
            to_status="decided",
            note=note,
            payload={"backfilled": True},
            created_at=decided_at,
        )
    )
    return item


def seed_review(session: Session, clock) -> dict[str, int]:
    """返回 {"review_items": n, "review_events": m}。幂等：已回填的审批单跳过。"""
    now = clock.now()
    channel.seed_rules(session, now=now)

    known = {
        row.source_id
        for row in session.execute(select(ReviewItem).where(ReviewItem.source_type == "approval")).scalars()
    }

    items = 0
    events = 0

    # ---- 1. 历史回填：真正已经终结的审批单 ----
    decided_approvals = (
        session.execute(
            select(Approval)
            .where(Approval.status.in_(("approved", "rejected")))
            .where(Approval.decided_at.isnot(None))
            .order_by(Approval.decided_at.desc(), Approval.id.desc())
            .limit(MAX_BACKFILL)
        )
        .scalars()
        .all()
    )
    for approval in decided_approvals:
        if approval.id in known or approval.decided_at is None:
            continue
        decided_at = channel._aware(approval.decided_at) or now
        # 超过 30 天的历史不入池：审核台是"最近在处理什么"，不是归档库。
        if decided_at < now - timedelta(days=30):
            continue
        _materialize(
            session,
            approval,
            decision="approve" if approval.status == "approved" else "reject",
            decided_by=approval.decided_by or "system:history",
            decided_at=decided_at,
            note=approval.reject_reason if approval.status == "rejected" else None,
            backfilled=True,
        )
        items += 1
        events += 2

    # ---- 2. 推演两张当前待审单，让"已决策"与指标有真实样本 ----
    pending = (
        session.execute(
            select(Approval)
            .where(Approval.status == "pending")
            .order_by(Approval.requested_at, Approval.id)
        )
        .scalars()
        .all()
    )
    promotable = [row for row in pending if row.id not in known]
    if len(promotable) > KEEP_PENDING:
        # 最后一张留成"驳回"：只有通过没有驳回，原因分布与采纳率都是失真的。
        # 三元组第三个是"这张单从提交到签完花了几个小时"，用来同时回退提交时间——
        # 只回退决定时间会造出"先批了、两小时后才提交"的记录，
        # 而平均处理时长正好按这两个时间算，结果是一个负数。
        plan = [("approve", 26, 4), ("reject", 5, 3)]
        for approval, (decision, hours_ago, handle_hours) in zip(promotable[: len(plan)], plan, strict=False):
            decided_at = now - timedelta(hours=hours_ago)
            submitted_at = decided_at - timedelta(hours=handle_hours)
            approval.status = "approved" if decision == "approve" else "rejected"
            approval.decided_by = "linna" if decision == "approve" else "zhangwei"
            approval.decided_at = decided_at
            approval.requested_at = submitted_at
            approval.reject_reason = (
                None if decision == "approve" else "MOQ 与净需求不匹配，先与供应商拼单再提"
            )
            # 动作单状态必须跟着走：审批单已通过、动作单还是 pending，
            # 两个页面对同一件事给出两种说法，比不展示更糟。
            action = session.get(ActionRequest, approval.biz_id)
            if action is not None:
                action.status = "approved" if decision == "approve" else "rejected"
            session.flush()
            _materialize(
                session,
                approval,
                decision=decision,
                decided_by=approval.decided_by,
                decided_at=decided_at,
                note=approval.reject_reason,
                backfilled=False,
            )
            items += 1
            events += 2

    if items:
        session.flush()

    # ---- 3. 留一张"已经超时"的单 ----
    # 池子里一张超时的单都没有，"已超时 / 红色倒计时 / 超时到底升级还是退回"
    # 这三件事在现场就讲不出来。挑一张超时动作是"仅告警"的单往回压时间：
    # escalate 那条路会在升级时把 due_at 往后推（升级等于重新计时），
    # 压出来的超时在第一次开页面就被消化掉，反而看不到；alert 不改 due_at，
    # 超时状态能一直挂着，正好用来演示"这单已经压了很久，但系统没有替你放行"。
    channel.ensure_items(session, clock)
    overdue = None
    for row in session.execute(select(ReviewItem).where(ReviewItem.status == "pending")).scalars():
        if row.timeout_action == "alert":
            overdue = row
            break
    if overdue is not None:
        overdue.created_at = now - timedelta(hours=60)
        overdue.sla_hours = 48
        overdue.due_at = now - timedelta(hours=12)
        overdue.updated_at = now
        session.flush()

    return {"review_items": items, "review_events": events}
