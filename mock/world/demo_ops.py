"""重置后的演示状态：补几张真实的待审批单。

为什么需要这个模块：`loader.reset()` 会清空 `approval` 表，而演示与答辩的
第一屏恰恰是"待我审批 N 单"、审批页的跨部门链路。原先这些单子是历次运行
Agent 慢慢攒出来的，所以"点一次重置 → 待审批归零 → 工作台与审批页全空"，
讲解的事实基础就没了。演示基线必须是**可复现**的，而不是攒出来的。

刻意走真实的 `draft_purchase_request`（业务层草稿），而不是在这里手写
ActionRequest + Approval 行：金额、风险等级、快照版本、审批单号都由业务层算，
手写一份等于复制了第二套口径，早晚和真实链路分叉。
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import select

from core.db.models import Batch, Supplier


def seed_pending_approvals(session, clock, limit: int = 4) -> dict[str, int]:
    """按现有批次生成最多 `limit` 张待审批的补货采购单。

    选第一个批次的供应商与单位成本，数量取一个"低于 MOQ 但在净需求附近"的
    整数，这样审批人看到的冲突项（MOQ / 拼单）与真实场景一致。
    """
    from core.domain import snapshot as snapshot_service
    from core.tools.action import draft_purchase_request

    rows = session.execute(select(Batch.sku, Batch.warehouse_code, Batch.unit_cost, Batch.supplier_id).distinct()).all()
    if not rows:
        return {"approvals": 0, "skipped": 1}

    supplier = session.execute(select(Supplier).limit(1)).scalar_one_or_none()
    # 草稿函数要的三个字段：谁发起的（Agent 名）、绑定的运行、基于哪个快照。
    # 重置刚建完首版快照，这里取当前版本，保证审批单与快照口径一致。
    ctx = SimpleNamespace(
        session=session,
        clock=clock,
        agent="inventory_risk",
        run_id="",
        snapshot_version=snapshot_service.current_version(session),
    )
    created = 0
    seen: set[tuple[str, str]] = set()
    for sku, warehouse_code, unit_cost, supplier_id in rows:
        key = (sku, warehouse_code)
        if key in seen:
            continue
        seen.add(key)
        qty = max(120, int(supplier.moq or 200) // 2) if supplier else 120
        draft_purchase_request(
            ctx,
            sku=sku,
            qty=qty,
            supplier_id=supplier_id or (supplier.id if supplier else None),
            unit_cost=float(unit_cost or 0),
            warehouse_code=warehouse_code,
        )
        created += 1
        if created >= limit:
            break
    session.flush()
    return {"approvals": created}


def seed_service_tickets(session, clock) -> dict[str, int]:
    """补三张客服工单，覆盖"逾期 / 处理中 / 待处理"三种状态。

    为什么必须有：客服部登录后第一屏是工单列表，空列表会让"这个部门有业务"
    变成一句空话。而且 SLA 逾期只有把时钟拨快才看得见——如果基线上就有一张
    已经逾期的工单，评审不用操作就能看到红色标记是真的会亮。

    时间刻意错开：紧急单创建于两天前（4h 承诺早就过了），高优单刚建半小时，
    普通单建于一小时前。这样"逾期"不是靠改数据库改出来的，而是按 SLA 算出来的。
    """
    from datetime import timedelta

    from sqlalchemy import select

    from core.db.models import TaskTicket
    from core.db.sequence import next_code
    from core.ids import ulid

    existing = session.execute(select(TaskTicket).where(TaskTicket.type == "service_case")).scalars().first()
    if existing is not None:
        return {"tickets": 0}

    skus = [row[0] for row in session.execute(select(Batch.sku).distinct().limit(4)).all()]
    if not skus:
        return {"tickets": 0}

    now = clock.now()
    specs = [
        (0, "urgent", "DAMAGED", "客户反馈外箱压坏、内件有划痕，要求补发并退款", 2 * 24, "open", None),
        (1, "high", "LOGISTICS", "平台显示已签收但客户未收到，申请物流调查", 0.5, "pending", "孙丽"),
        (2, "normal", "SIZE_MISMATCH", "尺码偏小，客户询问换货流程与运费承担", 1, "open", None),
    ]
    created = 0
    for index, priority, reason, summary, hours_ago, status, assignee in specs:
        sku = skus[index % len(skus)]
        created_at = now - timedelta(hours=hours_ago)
        sla_hours = {"urgent": 4, "high": 8, "normal": 24, "low": 72}[priority]
        session.add(
            TaskTicket(
                id=ulid(),
                ticket_no=next_code(
                    session, "service_ticket", prefix="SVC", width=4, middle=created_at.strftime("%Y%m%d")
                ),
                type="service_case",
                sku=sku,
                payload={
                    "summary": summary,
                    "reason_code": reason,
                    "priority": priority,
                    "channel": "平台站内信",
                    "notes": [{"at": (now - timedelta(hours=hours_ago / 2)).isoformat(), "by": assignee, "status": "pending", "note": "已联系客户确认情况"}] if status == "pending" else [],
                    "sla_hours": sla_hours,
                },
                status=status,
                priority=priority,
                assignee=assignee,
                due_at=created_at + timedelta(hours=sla_hours),
                created_at=created_at,
            )
        )
        created += 1
    session.flush()
    return {"tickets": created}


def seed_promotions(session, clock) -> dict[str, int]:
    """补两个促销方案：一个进行中、一个待启动。

    运营页的 KPI 是"进行中 / 待启动"，基线两边都是 0 的话，那一页看不出结构。
    选 SKU 时只挑还有可售库存的——促销方案挂在没货的 SKU 上，
    页面健康分与"预计出货"会立刻自相矛盾。
    """
    from datetime import timedelta
    from decimal import Decimal

    from sqlalchemy import select

    from core.db.models import Batch, PromotionPlan
    from core.ids import ulid

    # 「进行中」与「待启动」分开判断：数据集里 sku_e 自带一条还没结束的计划，
    # 但那只说明"有个未来档期"，不等于有正在跑的促销。用一条 where 同时判断
    # 两件事，基线就会停在"进行中 0 个"，看起来像运营根本没做事。
    rows = session.execute(
        select(Batch.sku).where(Batch.qty_remaining > 0).group_by(Batch.sku).order_by(Batch.sku)
    ).all()
    seen: list[str] = [row[0] for row in rows]
    if not seen:
        return {"promotions": 0}

    today = clock.today()
    has_active = session.execute(
        select(PromotionPlan).where(PromotionPlan.status == "active", PromotionPlan.end_date >= today)
    ).scalars().first()
    has_planned = session.execute(
        select(PromotionPlan).where(PromotionPlan.status == "planned", PromotionPlan.end_date >= today)
    ).scalars().first()
    plans = []
    if has_active is None:
        plans.append((seen[0], today - timedelta(days=2), today + timedelta(days=5), "1.20", "active"))
    if has_planned is None:
        plans.append(
            (seen[-1] if len(seen) > 1 else seen[0], today + timedelta(days=7), today + timedelta(days=14), "1.50", "planned")
        )
    created = 0
    for sku, start, end, uplift, status in plans:
        session.add(
            PromotionPlan(
                id=ulid(),
                sku=sku,
                marketplace="US",
                start_date=start,
                end_date=end,
                uplift_ratio=Decimal(uplift),
                status=status,
                source_system="ops:demo",
                created_at=clock.now(),
            )
        )
        created += 1
    session.flush()
    return {"promotions": created}
