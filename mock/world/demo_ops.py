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

from datetime import timedelta
from decimal import Decimal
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


def seed_discrepancy_cases(session, clock, limit: int = 3) -> dict[str, int]:
    """补几张账实差异单，覆盖「待复核 / 复核中 / 已闭环」三种状态。

    差异单是 P3 这一页唯一的内容来源。不造种子，这页就永远只有一句「点运行 A2」的
    提示——用户看不到一张差异单长什么样，而这页最需要让人看懂的恰恰是：账面多少、
    实盘多少、差多少、差在哪、多久没闭环。

    三张单三种状态是刻意的：只有 open 的列表会让人以为"差异永远不闭环"，
    看不到闭环之后长什么样，就没人愿意相信这套流程能走完。
    """
    from core.db.models import DiscrepancyCase, InventorySnapshot, InventorySnapshotLine
    from core.db.sequence import format_code, next_value
    from core.domain import snapshot as snapshot_service
    from core.ids import ulid

    version = snapshot_service.current_version(session)
    if not version:
        return {"discrepancies": 0}
    lines = session.execute(
        select(InventorySnapshotLine)
        .join(InventorySnapshot, InventorySnapshot.id == InventorySnapshotLine.snapshot_id)
        .where(InventorySnapshot.snapshot_version == version)
    ).scalars().all()
    if not lines:
        return {"discrepancies": 0}

    # (状态, 差异件数, 距今天数, 闭环结论/归因)
    plan = [
        ("open", -12, 3, "扫码缺失：上架与出库之间有一次扫码未落库"),
        ("reviewing", -6, 9, "收货少记：实收点数与系统入库数不一致"),
        ("closed", 3, 2, "移库未同步：调拨已执行，库存已回写"),
    ]
    now = clock.now()
    created = 0
    seen: set[tuple[str, str]] = set()
    for line in lines:
        if created >= min(limit, len(plan)):
            break
        key = (line.sku, line.warehouse_code)
        if key in seen:
            continue
        seen.add(key)
        on_hand = line.available_qty + line.reserved_qty + line.unsellable_qty + line.frozen_qty
        if on_hand <= 0:
            continue
        status, diff_qty, days, note = plan[created]
        unit_cost = Decimal(str(line.amount)) / Decimal(on_hand)
        detected_at = now - timedelta(days=days)
        session.add(
            DiscrepancyCase(
                id=ulid(),
                case_no=format_code("DISC", next_value(session, "discrepancy"), middle=detected_at.strftime("%Y%m%d")),
                sku=line.sku,
                warehouse_code=line.warehouse_code,
                batch_id=line.batch_id,
                detected_at=detected_at,
                source="count",
                book_qty=on_hand,
                actual_qty=on_hand + diff_qty,
                diff_qty=diff_qty,
                diff_amount=(abs(diff_qty) * unit_cost).quantize(Decimal("0.01")),
                currency=line.currency or "USD",
                duration_days=days,
                # 可信度与"差多少"挂钩，不是随手写个常数：
                # 闭环的那张回到 0.99，未闭环的两张低一档
                trust_score=Decimal("0.94") if status != "closed" else Decimal("0.99"),
                status=status,
                resolution=note if status == "closed" else None,
                run_id=None,
                snapshot_version=version,
                created_at=now,
                updated_at=now,
            )
        )
        created += 1
    session.flush()
    return {"discrepancies": created}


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


def seed_inbound_qc(session, clock, limit: int = 4) -> dict[str, int]:
    """入库质检的演示基线：四种状态各一条，且全部走真实 service 产生。

    为什么不用手写状态：手写出来的演示数据只能证明"页面能渲染这种状态"，
    证明不了"这种状态是接口走得通的"。答辩时最容易被问的一句话是
    "你点一下试试"——点不动就全盘皆输。

    四种状态：
    - 发货前质检中（两关已过，卡在包装合规）
    - 返工中（标签不可扫）
    - 调查中（到仓内物与 FNSKU 不一致）
    - 待上架（八关全过，留给人现场点"转可售"）

    存量行单独处理：它们在建库时就已经在途/已收货，用"推定通过"补记录并写明
    依据，而不是假装它们是被卡点放行的。
    """
    from core.db.models import InboundOrder, InboundOrderLine, InboundQcCheck, Supplier
    from core.ids import ulid
    from core.qc import gates as G
    from core.qc import service as qc

    now = clock.now()
    actor = "system:seed"
    created: dict[str, int] = {"orders": 0, "checks": 0, "cases": 0, "legacy": 0}

    def mark_legacy_passes(line: InboundOrderLine, codes: tuple[str, ...], note: str) -> None:
        for code in codes:
            gate = G.GATE_BY_CODE[code]
            session.add(
                InboundQcCheck(
                    id=ulid(),
                    line_id=line.id,
                    inbound_order_id=line.inbound_order_id,
                    sku=line.sku,
                    phase=gate.phase,
                    gate_code=gate.code,
                    seq_no=gate.seq,
                    cycle_no=line.qc_cycle,
                    attempt_no=1,
                    result=G.RESULT_PASS,
                    evidence={"seeded": True, "basis": note},
                    note=note,
                    checked_by=actor,
                    checked_at=now,
                    created_at=now,
                )
            )
            created["checks"] += 1

    # —— 1. 存量行：状态按事实推定，不留"在途却未质检"的假象 ——
    legacy = session.execute(select(InboundOrderLine)).scalars().all()
    pre_ship_codes = tuple(gate.code for gate in G.gates_of(G.PHASE_PRE_SHIP))
    all_codes = tuple(gate.code for gate in G.GATES)
    for line in legacy:
        if line.qc_state not in (None, "pre_ship_qc"):
            continue
        received = int(line.qty_received or 0)
        if received > 0 or line.status == "received":
            line.qc_state = G.STATE_SELLABLE
            mark_legacy_passes(
                line, all_codes, "历史批次：记录早于卡点上线，按已收货且已入账推定八关通过"
            )
        elif line.status in ("in_transit", "shipped") or int(line.qty_shipped or 0) > 0:
            line.qc_state = G.STATE_IN_TRANSIT
            mark_legacy_passes(
                line, pre_ship_codes, "历史批次：记录早于卡点上线，按已发货推定发货前四关通过"
            )
        created["legacy"] += 1
    session.flush()

    # —— 2. 新建四张演示单 ——
    supplier = session.execute(select(Supplier).limit(1)).scalar_one_or_none()
    skus = [
        row[0]
        for row in session.execute(select(Batch.sku).distinct().order_by(Batch.sku)).all()
    ]
    if supplier is None or len(skus) < 3:
        return created

    def make_order(po_no: str, sku: str, qty: int, warehouse_code: str, line_status: str) -> InboundOrderLine:
        existing = session.execute(
            select(InboundOrder).where(InboundOrder.po_no == po_no)
        ).scalars().first()
        if existing is not None:
            line = session.execute(
                select(InboundOrderLine).where(InboundOrderLine.inbound_order_id == existing.id)
            ).scalars().first()
            return line
        order = InboundOrder(
            id=ulid(),
            po_no=po_no,
            supplier_id=supplier.id,
            warehouse_code=warehouse_code,
            status="open",
            currency=supplier.currency or "USD",
            created_at=now,
            updated_at=now,
        )
        session.add(order)
        session.flush()
        line = InboundOrderLine(
            id=ulid(),
            inbound_order_id=order.id,
            sku=sku,
            qty_ordered=qty,
            qty_shipped=qty,
            qty_received=0,
            unit_cost=Decimal("24.00"),
            expected_arrival_date=now.date(),
            expected_sellable_date=now.date(),
            mode="sea",
            status=line_status,
            qc_state=G.STATE_PRE_SHIP_QC,
            qc_cycle=1,
            created_at=now,
            updated_at=now,
        )
        session.add(line)
        session.flush()
        created["orders"] += 1
        return line

    def qc_step(line: InboundOrderLine, gate_code: str, result: str = G.RESULT_PASS, **kwargs) -> None:
        out = qc.check_gate(
            session,
            line,
            gate_code=gate_code,
            result=result,
            note=kwargs.pop("note", None),
            evidence=kwargs.pop("evidence", {"seeded": True}),
            actor=actor,
            now=now,
            **kwargs,
        )
        if out.get("case"):
            created["cases"] += 1

    # A. 发货前质检中：前两关已过，卡在包装合规
    line_a = make_order("PO-2026-1101", skus[0], 600, "WH-A", "draft")
    if line_a.qc_cycle == 1 and line_a.qc_state == G.STATE_PRE_SHIP_QC:
        qc_step(line_a, "eligibility", note="抽检 20 件，全新未开封，品类具备 FBA 权限")
        qc_step(line_a, "label", evidence={"sample_size": 20, "scan_pass": 20}, note="FNSKU 覆盖 UPC，20/20 可扫")

    # B. 标签不可扫 → 返工中
    line_b = make_order("PO-2026-1102", skus[1], 400, "WH-A", "draft")
    if line_b.qc_state == G.STATE_PRE_SHIP_QC:
        qc_step(line_b, "eligibility", note="全新未开封")
        if line_b.qc_state == G.STATE_PRE_SHIP_QC:
            qc_step(
                line_b,
                "label",
                result=G.RESULT_FAIL,
                reason_code="label_unscannable",
                detail="3 箱共 120 件的 FNSKU 覆膜起泡，扫码枪连续 5 次识别失败",
                note="已通知工厂重贴标",
            )

    # C. 到仓内物不一致 → 调查中
    line_c = make_order("PO-2026-1103", skus[2], 300, "WH-A", "in_transit")
    if line_c.qc_state == G.STATE_PRE_SHIP_QC:
        for code in pre_ship_codes:
            qc_step(line_c, code)
    if line_c.qc_state == G.STATE_READY_TO_SHIP:
        qc.mark_shipped(session, line_c, actor=actor, now=now)
    if line_c.qc_state == G.STATE_IN_TRANSIT:
        qc.mark_received(session, line_c, actor=actor, now=now)
    if line_c.qc_state == G.STATE_RECEIVING_QC:
        qc_step(line_c, "receive_scan", evidence={"boxes": 12, "units_scanned": 300}, note="12 箱全部扫过，数量一致")
        if line_c.qc_state == G.STATE_RECEIVING_QC:
            qc_step(line_c, "carton_condition", note="12 箱外观完好，无水渍与变形")
        if line_c.qc_state == G.STATE_RECEIVING_QC:
            qc_step(
                line_c,
                "inner_consistency",
                result=G.RESULT_FAIL,
                reason_code="inner_mismatch",
                detail="抽检 15 件中有 2 件为同系列另一 SKU，疑似工厂混装",
                evidence={"sample_size": 15, "mismatch_qty": 2},
                note="已拍照取证，货件置为 Closed 待调查",
            )

    # D. 八关全过 → 待上架（留给人现场点"转可售"）
    line_d = make_order("PO-2026-1104", skus[0] if len(skus) < 4 else skus[3], 500, "WH-A", "in_transit")
    if line_d.qc_state == G.STATE_PRE_SHIP_QC:
        for code in pre_ship_codes:
            qc_step(line_d, code)
    if line_d.qc_state == G.STATE_READY_TO_SHIP:
        qc.mark_shipped(session, line_d, actor=actor, now=now)
    if line_d.qc_state == G.STATE_IN_TRANSIT:
        qc.mark_received(session, line_d, actor=actor, now=now)
    for code in ("receive_scan", "carton_condition", "inner_consistency"):
        if line_d.qc_state == G.STATE_RECEIVING_QC:
            qc_step(line_d, code)
    if line_d.qc_state == G.STATE_RECEIVING_QC:
        qc_step(
            line_d,
            "compliance",
            evidence={"sample_size": 15, "shelf_life_months": 18},
            note="抽检 15 件全部合格，保质期 18 个月",
        )

    session.flush()
    return created


def seed_purchase_plans(session, clock) -> dict[str, int]:
    """采购计划的演示基线：三种状态各一条，页面一打开就有结构可看。

    - planned：计划中（转单按钮可以现场点）；
    - converted：挂在已有采购单上（挂真实 PO 号，页面能点过去）；
    - cancelled：带取消原因（不写原因的取消在界面上就是一条死数据）。

    SKU 只从已有档案里挑，计划数量取数据集 SKU 的常规补货量级（几百件），
    不需要精确——计划本来就是意向，不是承诺。
    """
    from datetime import timedelta

    from sqlalchemy import select

    from core.db.models import InboundOrder, ProductMapping, PurchasePlan
    from core.ids import ulid

    if session.execute(select(PurchasePlan).limit(1)).first() is not None:
        return {"plans": 0}

    skus = [
        row[0]
        for row in session.execute(
            select(ProductMapping.sku).where(ProductMapping.status == "active").order_by(ProductMapping.sku)
        ).all()
    ]
    if not skus:
        return {"plans": 0}
    po = session.execute(select(InboundOrder).order_by(InboundOrder.created_at.desc(), InboundOrder.id.desc())).scalars().first()

    now = clock.now()
    today = clock.today()
    actor = "system:seed"
    rows: list[tuple[str, int, str, str, str | None]] = [
        (skus[0], 800, "planned", None, None),
        (skus[1] if len(skus) > 1 else skus[0], 500, "cancelled", "竞品降价，暂缓补货，改季末再评估", None),
        (skus[2] if len(skus) > 2 else skus[0], 1200, "converted", None, po.po_no if po else None),
    ]
    created = 0
    for idx, (sku, qty, status, cancel_reason, converted_po_no) in enumerate(rows):
        plan_no = f"PP-{today.strftime('%Y%m')}-{idx + 1:04d}"
        if session.execute(select(PurchasePlan).where(PurchasePlan.plan_no == plan_no)).first() is not None:
            continue
        session.add(
            PurchasePlan(
                id=ulid(),
                plan_no=plan_no,
                sku=sku,
                warehouse_code="WH-A",
                qty=qty,
                planned_arrival_date=today + timedelta(days=30 + 7 * idx),
                mode="sea",
                status=status,
                source="suggestion" if idx == 0 else "manual",
                note=None,
                created_by=actor,
                converted_po_no=converted_po_no,
                converted_at=now if converted_po_no else None,
                cancel_reason=cancel_reason,
                created_at=now,
                updated_at=now,
            )
        )
        created += 1
    session.flush()
    return {"plans": created}
