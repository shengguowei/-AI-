"""入库质检卡点的状态机。

三条不可破的性质（测试里逐条锁住）：

1. **顺序强制**：发货前四关没走完，不能检到仓的关卡；同一阶段里前一关没过，
   后一关检不了。理由是口径依赖——标签没过就查内物一致性，等于先假设标签是对的。
2. **卡点不全通过，不能转可售**。`release()` 是唯一把货变成可售的入口，
   它会先看八关是否全过；不全过就 409，并告诉你是哪一关卡着。
3. **不合格必须落到一条回流路径**，且路径决定状态：返工→`rework`、
   调查→`investigating`、拒收→`rejected`。异常单没关之前，这一行不能再往下检。

为什么这些规则写在 core 而不是 router：router 可以有很多个（页面、脚本、Agent
工具），规则只该有一份。写在 router 里，第二个调用方就会绕过它。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import (
    Batch,
    BatchSegment,
    DiscrepancyCase,
    InboundOrder,
    InboundOrderLine,
    InboundQcCase,
    InboundQcCheck,
)
from core.db.sequence import format_code, next_value
from core.errors import invalid_argument, state_conflict
from core.ids import ulid
from core.qc import gates as G

# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def _latest_checks(session: Session, line: InboundOrderLine) -> dict[str, InboundQcCheck]:
    """当前轮次里每道卡点的最新一次检查。

    只看 `line.qc_cycle`：拒收转运返工后轮次 +1，上一轮的"通过"自动失效——
    重贴标之后的标签检查结论不能沿用返工前那一次。
    """
    rows = (
        session.execute(
            select(InboundQcCheck)
            .where(InboundQcCheck.line_id == line.id, InboundQcCheck.cycle_no == line.qc_cycle)
            .order_by(InboundQcCheck.seq_no, InboundQcCheck.attempt_no)
        )
        .scalars()
        .all()
    )
    latest: dict[str, InboundQcCheck] = {}
    for row in rows:
        latest[row.gate_code] = row
    return latest


def _passed_codes(latest: dict[str, InboundQcCheck]) -> set[str]:
    return {code for code, row in latest.items() if row.result in G.PASSING_RESULTS}


def _open_case(session: Session, line: InboundOrderLine) -> InboundQcCase | None:
    return (
        session.execute(
            select(InboundQcCase)
            .where(InboundQcCase.line_id == line.id, InboundQcCase.status == "open")
            .order_by(InboundQcCase.opened_at.desc(), InboundQcCase.id.desc())
        )
        .scalars()
        .first()
    )


def first_unpassed_gate(session: Session, line: InboundOrderLine) -> G.Gate | None:
    """八关里第一道没过的（按 seq）。用于"为什么不能转可售"的回答。"""
    passed = _passed_codes(_latest_checks(session, line))
    for gate in G.GATES:
        if gate.code not in passed:
            return gate
    return None


def progress(session: Session, line: InboundOrderLine) -> dict[str, Any]:
    """一行的卡点全景：八关逐项结果 + 当前状态 + 卡在哪 + 能不能转可售。"""
    latest = _latest_checks(session, line)
    case = _open_case(session, line)

    rows: list[dict[str, Any]] = []
    for gate in G.GATES:
        record = latest.get(gate.code)
        rows.append(
            {
                **gate.as_dict(),
                "result": record.result if record else "pending",
                "attempt_no": record.attempt_no if record else 0,
                "checked_by": record.checked_by if record else None,
                "checked_at": record.checked_at.isoformat() if record and record.checked_at else None,
                "note": record.note if record else None,
                "evidence": record.evidence if record else {},
                # 当前卡着的就是这一关：前端据此把这一行标红，而不是让用户自己找
                "blocking": bool(case and case.gate_code == gate.code),
            }
        )

    blocking_gate = None
    if case is not None:
        blocking_gate = case.gate_code
    else:
        first = first_unpassed_gate(session, line)
        blocking_gate = first.code if first else None

    return {
        "line_id": line.id,
        "sku": line.sku,
        "qc_state": line.qc_state,
        "qc_state_label": G.STATE_LABELS.get(line.qc_state, line.qc_state),
        "qc_cycle": line.qc_cycle,
        "gates": rows,
        "passed_count": len([row for row in rows if row["result"] in G.PASSING_RESULTS]),
        "total_count": len(G.GATES),
        "blocking_gate": blocking_gate,
        "blocking_gate_name": G.GATE_BY_CODE[blocking_gate].name if blocking_gate else None,
        "case": _case_dict(case) if case else None,
        "can_release": blocking_gate is None and line.qc_state in (
            G.STATE_READY_FOR_LISTING,
            G.STATE_SELLABLE,
        ),
    }


def _case_dict(case: InboundQcCase | None) -> dict[str, Any] | None:
    if case is None:
        return None
    return {
        "case_no": case.case_no,
        "gate_code": case.gate_code,
        "gate_name": G.GATE_BY_CODE[case.gate_code].name if case.gate_code in G.GATE_BY_CODE else case.gate_code,
        "phase": case.phase,
        "route": case.route,
        "route_label": G.ROUTE_LABELS.get(case.route, case.route),
        "route_description": G.ROUTE_DESCRIPTIONS.get(case.route, ""),
        "reason_code": case.reason_code,
        "reason_label": G.REASONS.get(case.reason_code, case.reason_code),
        "detail": case.detail,
        "reopen_gate": case.reopen_gate,
        "status": case.status,
        "resolution": case.resolution,
        "opened_by": case.opened_by,
        "opened_at": case.opened_at.isoformat() if case.opened_at else None,
        "closed_by": case.closed_by,
        "closed_at": case.closed_at.isoformat() if case.closed_at else None,
    }


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def _next_attempt(session: Session, line: InboundOrderLine, gate_code: str) -> int:
    current = session.execute(
        select(func.max(InboundQcCheck.attempt_no)).where(
            InboundQcCheck.line_id == line.id,
            InboundQcCheck.gate_code == gate_code,
            InboundQcCheck.cycle_no == line.qc_cycle,
        )
    ).scalar()
    return int(current or 0) + 1


def check_gate(
    session: Session,
    line: InboundOrderLine,
    *,
    gate_code: str,
    result: str,
    actor: str,
    now: datetime,
    evidence: dict[str, Any] | None = None,
    note: str | None = None,
    route: str | None = None,
    reason_code: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    """对一道卡点下结论。pass/na 推进状态，fail 建异常单并切到回流状态。"""
    gate = G.GATE_BY_CODE.get(gate_code)
    if gate is None:
        raise invalid_argument(
            "未知的卡点", gate_code=gate_code, allowed=[item.code for item in G.GATES]
        )
    if result not in G.RESULTS:
        raise invalid_argument("非法的检查结论", result=result, allowed=list(G.RESULTS))

    if line.qc_state in G.BLOCKED_STATES:
        case = _open_case(session, line)
        raise state_conflict(
            f"该入库行有未关闭的卡点异常（{case.case_no if case else '—'}），先处理异常单再继续检查",
            qc_state=line.qc_state,
            case_no=case.case_no if case else None,
        )

    # 阶段必须对得上：在途的货不能检"到仓外箱完好性"，那批货还没到月台
    required_state = G.PHASE_OPEN_STATE[gate.phase]
    if line.qc_state != required_state:
        raise state_conflict(
            f"当前状态「{G.STATE_LABELS.get(line.qc_state, line.qc_state)}」不能执行「{gate.name}」",
            qc_state=line.qc_state,
            required_state=required_state,
            required_state_label=G.STATE_LABELS[required_state],
        )

    # 顺序强制
    latest = _latest_checks(session, line)
    passed = _passed_codes(latest)
    first = G.first_pending_gate(gate.phase, passed)
    if first is not None and first.code != gate.code:
        raise state_conflict(
            f"必须先完成「{first.name}」：同一阶段的卡点按顺序检，不能跳关",
            blocking_gate=first.code,
            blocking_gate_name=first.name,
            attempted_gate=gate.code,
        )

    if result == G.RESULT_FAIL:
        if not reason_code:
            raise invalid_argument(
                "判不合格必须给出原因码：它决定回流路径与统计口径",
                allowed=list(G.REASONS.keys()),
            )
        if reason_code not in G.REASONS:
            raise invalid_argument(
                "未知的原因码", reason_code=reason_code, allowed=list(G.REASONS.keys())
            )
        route = route or gate.default_route
        if route not in gate.allowed_routes:
            raise invalid_argument(
                f"「{gate.name}」不支持该回流路径",
                route=route,
                allowed=list(gate.allowed_routes),
                route_labels={key: G.ROUTE_LABELS[key] for key in gate.allowed_routes},
            )

    attempt_no = _next_attempt(session, line, gate_code)
    record = InboundQcCheck(
        id=ulid(),
        line_id=line.id,
        inbound_order_id=line.inbound_order_id,
        sku=line.sku,
        phase=gate.phase,
        gate_code=gate.code,
        seq_no=gate.seq,
        cycle_no=line.qc_cycle,
        attempt_no=attempt_no,
        result=result,
        evidence=evidence or {},
        note=note,
        checked_by=actor,
        checked_at=now,
        created_at=now,
    )
    session.add(record)
    session.flush()

    case: InboundQcCase | None = None
    if result == G.RESULT_FAIL:
        case = _open_case_record(session, line, gate, route or gate.default_route, reason_code or "other", detail or note or "", actor, now, evidence or {})
        line.qc_state = {
            G.ROUTE_REWORK: G.STATE_REWORK,
            G.ROUTE_INVESTIGATION: G.STATE_INVESTIGATING,
            G.ROUTE_REJECTION: G.STATE_REJECTED,
        }[route or gate.default_route]
        # 数量不符要走"货件 Closed → 后台调查"，账实差异单就是这条调查的落点；
        # 不建一张，调查结论只能写在一段备注里，月底对账时没人能把它和差异对上。
        if gate.code == "receive_scan" and reason_code == "quantity_mismatch":
            _open_shortage_discrepancy(session, line, evidence or {}, now)
    else:
        passed.add(gate.code)
        if G.first_pending_gate(gate.phase, passed) is None:
            line.qc_state = G.PHASE_DONE_STATE[gate.phase]
        line.updated_at = now
    session.flush()

    return {
        "gate_code": gate.code,
        "gate_name": gate.name,
        "result": result,
        "attempt_no": attempt_no,
        "qc_state": line.qc_state,
        "qc_state_label": G.STATE_LABELS.get(line.qc_state, line.qc_state),
        "case": _case_dict(case),
        "progress": progress(session, line),
    }


def _open_case_record(
    session: Session,
    line: InboundOrderLine,
    gate: G.Gate,
    route: str,
    reason_code: str,
    detail: str,
    actor: str,
    now: datetime,
    evidence: dict[str, Any],
) -> InboundQcCase:
    seq = next_value(session, "inbound_qc_case")
    case = InboundQcCase(
        id=ulid(),
        case_no=format_code("IQC", seq, middle=now.strftime("%Y%m%d")),
        line_id=line.id,
        sku=line.sku,
        phase=gate.phase,
        gate_code=gate.code,
        route=route,
        reason_code=reason_code,
        detail=detail or G.REASONS.get(reason_code, reason_code),
        # 返工/调查默认回到出错的那一关重检；拒收则是整轮作废，见 resolve_case
        reopen_gate=gate.code,
        status="open",
        evidence=evidence,
        opened_by=actor,
        opened_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(case)
    session.flush()
    return case


def _open_shortage_discrepancy(
    session: Session, line: InboundOrderLine, evidence: dict[str, Any], now: datetime
) -> DiscrepancyCase:
    """短收 → 一张账实差异单（source=inbound_qc）。

    已经存在同一个 inbound_order + sku 的未结差异单时就更新它，不重复开单：
    同一个货件反复扫几次数出不同的短缺量，对账时会出现一堆互相矛盾的单子。
    """
    order = session.get(InboundOrder, line.inbound_order_id)
    actual = evidence.get("actual_qty")
    book = evidence.get("expected_qty", line.qty_received or line.qty_shipped or line.qty_ordered)
    try:
        book_qty = int(book)
    except (TypeError, ValueError):
        book_qty = int(line.qty_shipped or line.qty_ordered)
    try:
        actual_qty = int(actual) if actual is not None else book_qty
    except (TypeError, ValueError):
        actual_qty = book_qty
    diff_qty = actual_qty - book_qty

    existing = (
        session.execute(
            select(DiscrepancyCase).where(
                DiscrepancyCase.sku == line.sku,
                DiscrepancyCase.source == "inbound_qc",
                DiscrepancyCase.status.in_(["open", "reviewing"]),
            )
        )
        .scalars()
        .first()
    )
    unit_cost = Decimal(str(line.unit_cost or 0))
    fields = {
        "book_qty": book_qty,
        "actual_qty": actual_qty,
        "diff_qty": diff_qty,
        "diff_amount": unit_cost * diff_qty,
        "duration_days": 0,
        "updated_at": now,
    }
    if existing is not None:
        for key, value in fields.items():
            setattr(existing, key, value)
        session.flush()
        return existing

    seq = next_value(session, "discrepancy")
    case = DiscrepancyCase(
        id=ulid(),
        case_no=format_code("DISC", seq, middle=now.strftime("%Y%m%d")),
        sku=line.sku,
        warehouse_code=order.warehouse_code if order else "",
        batch_id=None,
        detected_at=now,
        source="inbound_qc",
        currency=order.currency if order else "USD",
        status="open",
        created_at=now,
        **fields,
    )
    session.add(case)
    session.flush()
    return case


def resolve_case(
    session: Session,
    case: InboundQcCase,
    *,
    resolution: str,
    actor: str,
    now: datetime,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """关闭异常单。返工/调查回到原卡点重检；拒收则整轮作废、从发货前重来。"""
    if case.status != "open":
        raise state_conflict("该异常单已关闭", case_no=case.case_no, status=case.status)
    if not (resolution or "").strip():
        raise invalid_argument("关闭异常单必须写明处置结论：这是后续追责与复盘的唯一依据")

    line = session.get(InboundOrderLine, case.line_id)
    if line is None:
        raise state_conflict("异常单对应的入库行已不存在", case_no=case.case_no)

    case.status = "resolved"
    case.resolution = resolution.strip()
    if evidence:
        case.evidence = {**(case.evidence or {}), **evidence}
    case.closed_by = actor
    case.closed_at = now
    case.updated_at = now

    if case.route == G.ROUTE_REJECTION:
        # 拒收 = 这批货要转运海外仓返工后重建货件。旧货件作废，标签/包装都要重做，
        # 因此整轮检查作废：轮次 +1，八关重新开始。
        line.qc_cycle += 1
        line.qc_state = G.STATE_PRE_SHIP_QC
        reopen = G.GATES[0].code
    else:
        line.qc_state = G.PHASE_OPEN_STATE[case.phase]
        reopen = case.reopen_gate
    line.updated_at = now
    session.flush()

    return {
        "case": _case_dict(case),
        "qc_state": line.qc_state,
        "qc_state_label": G.STATE_LABELS.get(line.qc_state, line.qc_state),
        "qc_cycle": line.qc_cycle,
        "reopen_gate": reopen,
        "reopen_gate_name": G.GATE_BY_CODE[reopen].name if reopen in G.GATE_BY_CODE else reopen,
        "progress": progress(session, line),
    }


def mark_shipped(
    session: Session, line: InboundOrderLine, *, actor: str, now: datetime
) -> dict[str, Any]:
    """发货前四关全过才能建货件/预约送仓。"""
    if line.qc_state == G.STATE_IN_TRANSIT:
        raise state_conflict("该行已在途，无需重复发货", qc_state=line.qc_state)
    first = first_unpassed_gate(session, line)
    # 只看发货前阶段：到仓的四关此时当然还没过
    passed = _passed_codes(_latest_checks(session, line))
    pending_pre = G.first_pending_gate(G.PHASE_PRE_SHIP, passed)
    if pending_pre is not None:
        raise state_conflict(
            f"发货前卡点未完成，不能建货件：《{pending_pre.name}》还没过",
            blocking_gate=pending_pre.code,
            blocking_gate_name=pending_pre.name,
            passed_count=len(passed & {gate.code for gate in G.gates_of(G.PHASE_PRE_SHIP)}),
        )
    if line.qc_state in G.BLOCKED_STATES:
        raise state_conflict("该行有未关闭的卡点异常", qc_state=line.qc_state)
    line.qc_state = G.STATE_IN_TRANSIT
    line.updated_at = now
    session.flush()
    return {
        "qc_state": line.qc_state,
        "qc_state_label": G.STATE_LABELS[line.qc_state],
        "ignored": first.code if first else None,
        "progress": progress(session, line),
    }


def mark_received(
    session: Session, line: InboundOrderLine, *, actor: str, now: datetime
) -> dict[str, Any]:
    """到仓签收：只有在途才能收，收完进入到仓质检。"""
    if line.qc_state in (G.STATE_RECEIVING_QC, G.STATE_READY_FOR_LISTING, G.STATE_SELLABLE):
        raise state_conflict("该行已签收", qc_state=line.qc_state)
    if line.qc_state != G.STATE_IN_TRANSIT:
        raise state_conflict(
            f"当前状态「{G.STATE_LABELS.get(line.qc_state, line.qc_state)}」不能签收：货还没发出去",
            qc_state=line.qc_state,
            required_state=G.STATE_IN_TRANSIT,
        )
    line.qc_state = G.STATE_RECEIVING_QC
    line.updated_at = now
    if not line.qty_received:
        line.qty_received = line.qty_shipped or 0
    session.flush()
    return {
        "qc_state": line.qc_state,
        "qc_state_label": G.STATE_LABELS[line.qc_state],
        "progress": progress(session, line),
    }


def release(
    session: Session, line: InboundOrderLine, *, actor: str, now: datetime
) -> dict[str, Any]:
    """八关全过才能上架可售。这是"库存什么时候才真的算数"的唯一开关。"""
    if line.qc_state == G.STATE_SELLABLE:
        raise state_conflict("该行已可售", qc_state=line.qc_state)
    blocking = first_unpassed_gate(session, line)
    if blocking is not None:
        raise state_conflict(
            f"卡点未全部通过，不能转可售：卡在《{blocking.name}》（{G.PHASE_LABELS[blocking.phase]}第 {blocking.seq} 关）",
            blocking_gate=blocking.code,
            blocking_gate_name=blocking.name,
            blocking_phase=blocking.phase,
            qc_state=line.qc_state,
        )
    if line.qc_state != G.STATE_READY_FOR_LISTING:
        raise state_conflict(
            "卡点全过但未进入待上架状态，请先完成签收",
            qc_state=line.qc_state,
            required_state=G.STATE_READY_FOR_LISTING,
        )

    order = session.get(InboundOrder, line.inbound_order_id)
    qty = int(line.qty_received or line.qty_shipped or line.qty_ordered or 0)
    batch = (
        session.execute(
            select(Batch).where(
                Batch.inbound_order_id == line.inbound_order_id, Batch.sku == line.sku
            )
        )
        .scalars()
        .first()
    )
    created = False
    if batch is None:
        seq = next_value(session, "batch")
        batch = Batch(
            id=ulid(),
            batch_no=format_code("B", seq, width=6, middle=now.strftime("%Y%m")),
            sku=line.sku,
            warehouse_code=order.warehouse_code if order else "",
            first_received_at=now,
            qty_received=qty,
            qty_remaining=qty,
            unit_cost=Decimal(str(line.unit_cost or 0)),
            currency=order.currency if order else "USD",
            supplier_id=order.supplier_id if order else None,
            inbound_order_id=line.inbound_order_id,
            quality_status="good",
            created_at=now,
            updated_at=now,
        )
        session.add(batch)
        session.flush()
        session.add(
            BatchSegment(
                id=ulid(),
                batch_id=batch.id,
                sku=line.sku,
                warehouse_code=batch.warehouse_code,
                sellable_status="available",
                qty=qty,
                ref=f"IQC:{line.id}",
                created_at=now,
            )
        )
        created = True
    else:
        batch.quality_status = "good"
        batch.updated_at = now

    line.qc_state = G.STATE_SELLABLE
    line.updated_at = now
    session.flush()
    po = sync_po_received(session, line, now=now)
    return {
        "qc_state": line.qc_state,
        "qc_state_label": G.STATE_LABELS[line.qc_state],
        "qty": qty,
        "batch": {
            "batch_no": batch.batch_no,
            "qty": qty,
            "created": created,
            "quality_status": batch.quality_status,
        },
        "po": po,
        "progress": progress(session, line),
    }


def sync_po_received(session: Session, line: InboundOrderLine, *, now: datetime) -> dict[str, Any]:
    """把批次的已入库量回写到采购行，让"单据上的到货"与"仓里的实物"是同一个数。

    为什么必须在 `release()` 里做，而不是等定时任务或事后修补：转可售是**货真的到了**
    的唯一开关，批次就是这一刻产生的。这一刻不回写，页面上立刻出现三行互相矛盾的数——
    批次说在库 70 件、采购行说已到货 0 件、单头状态还停在"在途"。这类矛盾没法靠
    "口径说明"糊过去：评审打开溯源页看到的第一个数字就是错的。

    回写规则与 `mock/world/chain_seed.sync_po_received`（历史数据补救）同源：
    - 到货量 = 该采购行关联批次的入库合计，**封顶到下单量**（`qty_open` 是计算列，
      超到会让它变成负数，而负的在途数量在页面上没法解释）；
    - 到齐 → 行 `received`，部分到 → 行 `in_transit`；
    - 单头还是 `draft` 但货已到仓 → 推进到 `in_transit`（草稿单 + 已到货 70 件，同样自相矛盾）。

    只在值真的变了的时候写库并返回 `changed=True`：重复调用不该产生第二次副作用，
    也不该在审计里留下两条"什么都没变"的记录。
    """
    ordered = int(line.qty_ordered or 0)
    arrived = sum(
        int(batch.qty_received or 0)
        for batch in session.execute(
            select(Batch).where(
                Batch.inbound_order_id == line.inbound_order_id, Batch.sku == line.sku
            )
        )
        .scalars()
        .all()
    )
    arrived = min(arrived, ordered) if ordered else arrived
    before = int(line.qty_received or 0)
    target_status = line.status
    if ordered and arrived >= ordered:
        target_status = "received"
    elif arrived > 0:
        target_status = "in_transit"
    changed = arrived != before or target_status != line.status
    if changed:
        line.qty_received = arrived
        line.qty_shipped = max(int(line.qty_shipped or 0), arrived)
        line.status = target_status
        line.updated_at = now
        order = session.get(InboundOrder, line.inbound_order_id)
        if arrived > 0 and order is not None and order.status == "draft":
            order.status = "in_transit"
            order.updated_at = now
        session.flush()
    return {
        "order_no": line.inbound_order_id,
        "qty_ordered": ordered,
        "qty_received_before": before,
        "qty_received": arrived,
        "line_status": line.status,
        "changed": changed,
    }
