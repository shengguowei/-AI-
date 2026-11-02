"""动作服务：草稿 → 审批 → 执行 → 回执。

所有写操作只有一条通道，闸门检查按 04_接口文档 §10 的前置条件顺序执行：
审批通过 → 审批未过期 → 快照未漂移 → 幂等键未用过 → 角色足够。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import (
    ActionLog,
    ActionRequest,
    Approval,
    Batch,
    BatchSegment,
    InboundOrder,
    InboundOrderLine,
    InventoryLedger,
    ReturnCase,
    Supplier,
    TaskTicket,
)
from core.db.sequence import format_code, next_value
from core.domain import snapshot as snapshot_service
from core.errors import duplicate, forbidden, invalid_argument, not_approved, not_found, stale_snapshot
from core.gate import approval as approval_gate
from core.gate import idempotency as idem
from core.gate.rules import assert_positive_qty, assert_qc_passed, can_decide, require_capability
from core.ids import ulid
from core.money import q4


def _now() -> datetime:
    return datetime.now(UTC)


class ActionService:
    def __init__(self, session: Session, clock) -> None:
        self.session = session
        self.clock = clock

    # ------------------------------------------------------------------
    # 草稿
    # ------------------------------------------------------------------
    def create(
        self,
        *,
        action_type: str,
        payload: dict[str, Any],
        agent: str,
        run_id: str = "",
        snapshot_version: str = "",
        risk_level: str = "medium",
        requires_approval: bool = True,
        amount: Decimal | float | None = None,
        currency: str = "USD",
        business_key: str = "",
        actor: str = "agent",
    ) -> dict[str, Any]:
        snapshot_version = snapshot_version or snapshot_service.current_version(self.session)
        key = idem.make_key(agent, action_type, business_key or payload.get("sku", ""), snapshot_version)
        existing = self.session.execute(
            select(ActionRequest).where(ActionRequest.idempotency_key == key)
        ).scalar_one_or_none()
        if existing is not None:
            approval = self.session.get(Approval, existing.approval_id) if existing.approval_id else None
            return {
                "action_id": existing.id,
                "action_no": existing.action_no,
                "status": existing.status,
                "approval_id": existing.approval_id,
                "approval_no": approval.approval_no if approval else None,
                "duplicate": True,
            }

        seq = next_value(self.session, "action")
        action = ActionRequest(
            id=ulid(),
            action_no=format_code("ACT", seq),
            action_type=action_type,
            agent=agent,
            run_id=run_id or None,
            payload=payload,
            status="pending" if requires_approval else "approved",
            risk_level=risk_level,
            requires_approval=requires_approval,
            idempotency_key=key,
            snapshot_version=snapshot_version,
            created_at=_now(),
        )
        self.session.add(action)
        self.session.flush()

        approval = None
        if requires_approval:
            approval = approval_gate.create_approval(
                self.session,
                approval_no=format_code("APR", seq, middle=self.clock.today().strftime("%Y%m%d")),
                biz_type=action_type,
                biz_id=action.id,
                requested_by=agent,
                snapshot_version=snapshot_version,
                amount=Decimal(str(amount)) if amount is not None else None,
                currency=currency,
                now=self.clock.now(),
            )
            action.approval_id = approval.id
            self.session.flush()

        self._log(
            action=action,
            approval=approval,
            agent=agent,
            run_id=run_id,
            suggestion=payload,
            snapshot_version=snapshot_version,
            decision="suggested",
        )
        return {
            "action_id": action.id,
            "action_no": action.action_no,
            "status": action.status,
            "approval_id": approval.id if approval else None,
            "approval_no": approval.approval_no if approval else None,
            "duplicate": False,
        }

    # ------------------------------------------------------------------
    # 审批
    # ------------------------------------------------------------------
    def decide(
        self,
        approval_id: str,
        decision: str,
        *,
        actor: str,
        role: str,
        reason: str = "",
    ) -> dict[str, Any]:
        approval = self.session.get(Approval, approval_id)
        if approval is None:
            raise not_found("审批单", approval_id)
        # 谁能批这一类动作，由 ACTION_TYPE_ROLES 决定，不再只看"有没有 decide 能力"。
        # 少了这一步，采购专员能批自己发起的采购单——职责分离等于没做。
        if not can_decide(role, approval.biz_type):
            raise forbidden(
                f"角色 {role} 不能审批 {approval.biz_type} 类动作",
                role=role,
                biz_type=approval.biz_type,
            )
        approval = approval_gate.decide(
            self.session, approval_id, decision, actor=actor, reason=reason, now=self.clock.now(), role=role
        )
        action = self.session.get(ActionRequest, approval.biz_id)
        if action is not None:
            action.status = "approved" if approval.status == "approved" else "rejected"
            self.session.flush()
        else:
            # 人工发起的采购单：审批单的 biz_id 直接指向入库单，没有动作单可以改状态。
            # 不在这里推进，采购单会永远停在 pending_approval——审批通过了，
            # 但采购、物流、财务三方都看不到"可以发货/可以结算"的信号。
            order = self.session.get(InboundOrder, approval.biz_id)
            # 分级审批只批完一部分时**不能**推进：`partially_approved` 意味着
            # 还有人在等上一级签字，此时把采购单置成 approved，采购就能发货了，
            # 等于用一半的审批换整单的放行。所以只认终态。
            if (
                order is not None
                and order.status == "pending_approval"
                and approval.status in ("approved", "rejected")
            ):
                order.status = "approved" if approval.status == "approved" else "rejected"
                order.updated_at = self.clock.now()
                self.session.flush()
        self._log(
            action=action,
            approval=approval,
            agent=action.agent if action else "human",
            run_id=action.run_id if action else None,
            suggestion=action.payload if action else None,
            snapshot_version=approval.snapshot_version,
            # 部分通过不是"通过"，也不是"驳回"。落成 approved 会让审计看起来像
            # 整单放行了；落成 rejected 又像是被否了。必须如实记 partially_approved。
            decision=approval.status if approval.status in ("approved", "partially_approved") else "rejected",
            actor=actor,
        )
        steps = approval_gate.steps_of(self.session, approval.id)
        current = approval_gate.current_step(steps)
        return {
            "approval_id": approval.id,
            "approval_no": approval.approval_no,
            "status": approval.status,
            "action_id": approval.biz_id,
            "decided_by": approval.decided_by,
            "current_level": current.level if current else None,
            "current_role": current.role if current else None,
            "current_label": current.label if current else None,
            "steps": [
                {"level": step.level, "role": step.role, "label": step.label, "status": step.status}
                for step in steps
            ],
        }

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def execute(self, action_id: str, *, idempotency_key: str, actor: str, role: str) -> dict[str, Any]:
        # 原来这里硬编码 `role in ("approver", "admin")`，把部门角色全挡住了：
        # 仓储主管能批、也能点"执行"，但一执行就 403——审批通过的东西落不了地，
        # 整条链路断在最后一公里。改成走能力表，"谁能执行"与"谁能审批"就一致了。
        require_capability(role, "execute")
        action = self.session.get(ActionRequest, action_id)
        if action is None:
            raise not_found("动作", action_id)
        if action.status == "executed":
            raise duplicate("该动作已执行", action_no=action.action_no, receipt=action.receipt)

        approval = self.session.get(Approval, action.approval_id) if action.approval_id else None
        if action.requires_approval:
            if approval is None or approval.status != "approved":
                raise not_approved("动作未通过审批，禁止执行", action_no=action.action_no)
            expires_at = approval.expires_at if approval.expires_at.tzinfo else approval.expires_at.replace(tzinfo=UTC)
            if expires_at <= self.clock.now():
                raise stale_snapshot("审批已过期（默认 24h），需重新计算并发起审批")
            if action.snapshot_version != snapshot_service.current_version(self.session):
                raise stale_snapshot(
                    "动作基于旧快照，需按最新快照重新计算",
                    action_snapshot=action.snapshot_version,
                    current_snapshot=snapshot_service.current_version(self.session),
                )

        record, existed = idem.reserve(
            self.session, idempotency_key, "execute", {"action_id": action_id}, now=self.clock.now()
        )
        if existed:
            # 同一个键换个动作再用，是最危险的一种误用：下面如果不比对 request_hash，
            # 就会把动作 A 的回执当成动作 B 的执行结果返回——B 根本没执行，
            # 调用方却拿到一个带 PO 号的"成功回执"。键复用必须当成错误挡回去。
            if record.request_hash != idem.request_hash({"action_id": action_id}):
                raise invalid_argument(
                    "幂等键已用于另一个动作，请为新动作换一个键",
                    idempotency_key=idempotency_key,
                )
            # 首次请求还在处理中（用户双击、客户端重试）：直接放行会真下两次单，
            # 所以这里必须等或拒，不能因为暂时还没有 response 就往下执行。
            wait = idem.in_progress_hold(record, self.clock.now())
            if wait:
                raise duplicate(
                    "同一幂等键的首次请求仍在处理中，请稍后查询回执",
                    retry_after_seconds=wait,
                )
            if record.response:
                raise duplicate(
                    "幂等命中：该请求此前已成功执行，首次回执见 details.receipt",
                    action_no=action.action_no,
                    receipt=record.response,
                )

        effects = self._apply(action)
        # 执行会真实改变库存/在途，必须立刻生成新快照，否则"当前快照"与批次对不上（不变量 I2）
        refreshed = None
        if action.action_type in ("purchase_request", "transfer_request", "disposition", "write_back_sellable"):
            refreshed = snapshot_service.create_snapshot(
                self.session, self.clock.now(), generated_by=f"action:{action.action_no}"
            )
        receipt = {
            "action_no": action.action_no,
            "status": "succeeded",
            "effects": effects,
            "snapshot_version": refreshed.snapshot_version if refreshed else action.snapshot_version,
            "executed_at": self.clock.now().isoformat(),
            "idempotency_key": idempotency_key,
        }
        action.status = "executed"
        action.receipt = receipt
        action.executed_at = self.clock.now()
        self.session.flush()
        idem.complete(self.session, idempotency_key, receipt)
        self._log(
            action=action,
            approval=approval,
            agent=action.agent or "human",
            run_id=action.run_id,
            suggestion=action.payload,
            snapshot_version=action.snapshot_version,
            decision="executed",
            actor=actor,
            receipt=receipt,
        )
        return receipt

    # ------------------------------------------------------------------
    def _apply(self, action: ActionRequest) -> dict[str, Any]:
        payload = action.payload or {}
        handler = {
            "purchase_request": self._apply_purchase,
            "transfer_request": self._apply_transfer,
            "disposition": self._apply_disposition,
            "count_task": self._apply_ticket,
            "review_ticket": self._apply_ticket,
            "write_back_sellable": self._apply_write_back,
        }.get(action.action_type)
        if handler is None:
            return {"applied": False, "reason": f"未知动作类型 {action.action_type}"}
        return handler(action, payload)

    def _apply_purchase(self, action: ActionRequest, payload: dict[str, Any]) -> dict[str, Any]:
        sku = payload["sku"]
        qty = int(payload["qty"])
        assert_positive_qty(qty)
        supplier = self.session.execute(select(Supplier).limit(1)).scalars().first()
        warehouse = payload.get("warehouse_code") or "WH-A"
        seq = next_value(self.session, "inbound_order")
        po_no = payload.get("po_no") or format_code("PO", seq, middle=self.clock.today().strftime("%Y%m"))
        order = InboundOrder(
            id=ulid(),
            po_no=po_no,
            supplier_id=supplier.id if supplier else payload.get("supplier_id", ""),
            warehouse_code=warehouse,
            status="open",
            currency=payload.get("currency", "USD"),
            created_at=_now(),
            updated_at=_now(),
        )
        self.session.add(order)
        self.session.flush()
        sellable = payload.get("expected_sellable_date")
        sellable_date = date.fromisoformat(sellable) if isinstance(sellable, str) else sellable
        if sellable_date is None:
            sellable_date = self.clock.today() + timedelta(days=int(payload.get("leadtime_days", 35)))
        self.session.add(
            InboundOrderLine(
                id=ulid(),
                inbound_order_id=order.id,
                sku=sku,
                qty_ordered=qty,
                qty_shipped=0,
                qty_received=0,
                unit_cost=Decimal(str(payload.get("unit_cost", 0))),
                expected_arrival_date=sellable_date - timedelta(days=6),
                expected_sellable_date=sellable_date,
                mode=payload.get("mode", "sea"),
                status="open",
                created_at=_now(),
                updated_at=_now(),
            )
        )
        self.session.flush()
        return {"po_no": po_no, "qty": qty, "expected_sellable_date": sellable_date.isoformat()}

    def _find_batch(self, value: str):
        """允许用 batch_id 或 batch_no 指认批次：场景脚本与前端都更愿意写 B-0910。"""
        batch = self.session.get(Batch, value)
        if batch is None:
            batch = self.session.execute(select(Batch).where(Batch.batch_no == value)).scalar_one_or_none()
        return batch

    def _apply_transfer(self, action: ActionRequest, payload: dict[str, Any]) -> dict[str, Any]:
        qty = int(payload.get("qty", 0))
        assert_positive_qty(qty)
        batch_ids = payload.get("batch_ids") or []
        target_wh = payload.get("to_warehouse", "WH-B")
        moved = 0
        for batch_id in batch_ids:
            batch = self._find_batch(batch_id)
            if batch is None:
                continue
            batch_id = batch.id
            take = min(qty - moved, int(batch.qty_remaining))
            if take <= 0:
                continue
            segment = self.session.execute(
                select(BatchSegment).where(
                    BatchSegment.batch_id == batch_id, BatchSegment.sellable_status == "available"
                )
            ).scalars().first()
            if segment is None or segment.qty < take:
                take = segment.qty if segment else 0
            if take <= 0:
                continue
            segment.qty -= take
            batch.qty_remaining -= take
            target_batch = Batch(
                id=ulid(),
                batch_no=f"{batch.batch_no}-T{self.clock.today().strftime('%m%d')}",
                sku=batch.sku,
                warehouse_code=target_wh,
                first_received_at=batch.first_received_at,  # ★ 不重置计龄
                qty_received=take,
                qty_remaining=take,
                unit_cost=batch.unit_cost,
                currency=batch.currency,
                supplier_id=batch.supplier_id,
                bin_code=None,
                quality_status=batch.quality_status,
                created_at=_now(),
                updated_at=_now(),
            )
            self.session.add(target_batch)
            self.session.flush()
            self.session.add(
                BatchSegment(
                    id=ulid(),
                    batch_id=target_batch.id,
                    sku=batch.sku,
                    warehouse_code=target_wh,
                    sellable_status="available",
                    qty=take,
                    ref=action.action_no,
                    created_at=_now(),
                )
            )
            self._ledger(batch, "transfer_out", -take, action.action_no)
            self._ledger(target_batch, "transfer_in", take, action.action_no)
            moved += take
        self.session.flush()
        return {"moved_qty": moved, "to_warehouse": target_wh}

    def _apply_disposition(self, action: ActionRequest, payload: dict[str, Any]) -> dict[str, Any]:
        qty = int(payload.get("qty", 0))
        assert_positive_qty(qty)
        option = payload.get("option", "remove")
        if option in ("discount", "bundle", "keep"):
            return {"stock_changed": False, "option": option, "note": "促销类处置不改变在库数量"}
        consumed = 0
        for batch_id in payload.get("batch_ids") or []:
            batch = self._find_batch(batch_id)
            if batch is None:
                continue
            batch_id = batch.id
            for status in ("unsellable", "available"):
                segment = self.session.execute(
                    select(BatchSegment).where(BatchSegment.batch_id == batch_id, BatchSegment.sellable_status == status)
                ).scalars().first()
                if segment is None or segment.qty <= 0:
                    continue
                take = min(qty - consumed, segment.qty)
                if take <= 0:
                    break
                segment.qty -= take
                batch.qty_remaining -= take
                self._ledger(batch, "adj_decrease", -take, action.action_no)
                consumed += take
            if consumed >= qty:
                break
        self.session.flush()
        return {"stock_changed": True, "removed_qty": consumed, "option": option}

    def _apply_ticket(self, action: ActionRequest, payload: dict[str, Any]) -> dict[str, Any]:
        seq = next_value(self.session, "ticket")
        ticket = TaskTicket(
            id=ulid(),
            ticket_no=format_code("TK", seq),
            type=payload.get("ticket_type", "count_review"),
            sku=payload.get("sku"),
            batch_id=payload.get("batch_id"),
            discrepancy_id=payload.get("case_id"),
            payload=payload,
            status="open",
            assignee=payload.get("assignee", "库存主管"),
            due_at=self.clock.now() + timedelta(days=1),
            created_at=_now(),
        )
        self.session.add(ticket)
        self.session.flush()
        return {"ticket_id": ticket.id, "ticket_no": ticket.ticket_no}

    def _apply_write_back(self, action: ActionRequest, payload: dict[str, Any]) -> dict[str, Any]:
        case_id = payload["case_id"]
        case = self.session.get(ReturnCase, case_id)
        if case is None:
            raise not_found("退货单", case_id)
        assert_qc_passed(case.qc_status)
        qty = int(payload.get("qty", case.final_qty or case.qty))
        assert_positive_qty(qty)
        batch = self.session.get(Batch, case.batch_id) if case.batch_id else None
        if batch is None:
            batch = Batch(
                id=ulid(),
                batch_no=f"{case.rma_no}-R",
                sku=case.sku,
                warehouse_code=case.warehouse_code,
                first_received_at=case.received_at or self.clock.now(),
                qty_received=qty,
                qty_remaining=qty,
                unit_cost=Decimal("0"),
                currency=case.currency,
                quality_status="good",
                created_at=_now(),
                updated_at=_now(),
            )
            self.session.add(batch)
            self.session.flush()
        else:
            batch.qty_remaining += qty
        self.session.add(
            BatchSegment(
                id=ulid(),
                batch_id=batch.id,
                sku=case.sku,
                warehouse_code=case.warehouse_code,
                sellable_status="available",
                qty=qty,
                ref=action.action_no,
                created_at=_now(),
            )
        )
        self._ledger(batch, "return_in", qty, action.action_no)
        self.session.flush()
        return {"batch_id": batch.id, "qty": qty, "available_increased": True}

    def _ledger(self, batch: Batch, event_type: str, delta: int, ref_no: str) -> None:
        self.session.add(
            InventoryLedger(
                id=ulid(),
                event_id=f"evt_{ulid()}",
                sku=batch.sku,
                warehouse_code=batch.warehouse_code,
                batch_id=batch.id,
                event_type=event_type,
                qty_delta=delta,
                qty_after=int(batch.qty_remaining),
                ref_type="action",
                ref_no=ref_no,
                occurred_at=self.clock.now(),
                source_system="wh:action",
                snapshot_version=snapshot_service.current_version(self.session),
                created_at=_now(),
            )
        )

    def _log(
        self,
        *,
        action: ActionRequest | None,
        approval: Approval | None,
        agent: str,
        run_id: str | None,
        suggestion: Any,
        snapshot_version: str,
        decision: str,
        actor: str | None = None,
        receipt: dict[str, Any] | None = None,
    ) -> None:
        seq = next_value(self.session, "action_log")
        self.session.add(
            ActionLog(
                id=ulid(),
                log_no=format_code("LOG", seq, width=6),
                run_id=run_id or None,
                agent=agent,
                action_id=action.id if action else None,
                approval_id=approval.id if approval else None,
                suggestion=suggestion,
                evidence=None,
                snapshot_version=snapshot_version,
                # 动作执行（下单/调账/回写）是确定性代码，不经过任何模型。
                # 这里刻意留 None 而不是写 "v1"：写个假版本号等于宣称"这次也用了提示词"，
                # 事后没人能区分"真的用了 v1"和"只是填了个默认值"。
                prompt_version=None,
                model=None,
                tool_trace=None,
                decision=decision,
                decision_by=actor,
                decision_at=self.clock.now() if actor else None,
                receipt=receipt,
                trace_id=None,
                created_at=_now(),
            )
        )
        self.session.flush()


# ---------------------------------------------------------------------------
# 工具处理器（只供 Agent 与 API 调用；action 类必须经 ActionService）
# ---------------------------------------------------------------------------
def draft_purchase_request(
    ctx,
    sku: str,
    qty: int,
    expected_sellable_date: str | None = None,
    supplier_id: str | None = None,
    unit_cost: float = 0,
    mode: str = "sea",
    run_id: str = "",
    warehouse_code: str = "WH-A",
) -> tuple[dict, Any]:
    from core.tools.spec import SourceMeta

    service = ActionService(ctx.session, ctx.clock)
    result = service.create(
        action_type="purchase_request",
        payload={
            "sku": sku,
            "qty": int(qty),
            "supplier_id": supplier_id,
            "expected_sellable_date": expected_sellable_date,
            "unit_cost": unit_cost,
            "mode": mode,
            "warehouse_code": warehouse_code,
        },
        agent=ctx.agent,
        run_id=run_id or ctx.run_id,
        snapshot_version=ctx.snapshot_version,
        amount=q4(Decimal(str(unit_cost)) * int(qty)),
        business_key=f"{sku}:{warehouse_code}",
    )
    return result, SourceMeta(
        source_system="wh:action",
        snapshot_version=ctx.snapshot_version,
        as_of=ctx.clock.now(),
        quality_flag="ok",
    )


def draft_transfer_request(
    ctx,
    batch_ids: list[str],
    qty: int,
    to_warehouse: str = "WH-B",
    from_warehouse: str = "WH-A",
    run_id: str = "",
) -> tuple[dict, Any]:
    from core.tools.spec import SourceMeta

    service = ActionService(ctx.session, ctx.clock)
    result = service.create(
        action_type="transfer_request",
        payload={
            "batch_ids": batch_ids,
            "qty": int(qty),
            "to_warehouse": to_warehouse,
            "from_warehouse": from_warehouse,
        },
        agent=ctx.agent,
        run_id=run_id or ctx.run_id,
        snapshot_version=ctx.snapshot_version,
        business_key=f"transfer:{to_warehouse}:{','.join(batch_ids)}",
    )
    return result, SourceMeta(
        source_system="wh:action",
        snapshot_version=ctx.snapshot_version,
        as_of=ctx.clock.now(),
        quality_flag="ok",
    )


def draft_disposition_action(
    ctx,
    batch_ids: list[str],
    option: str,
    qty: int,
    expected_recovery: float = 0,
    run_id: str = "",
) -> tuple[dict, Any]:
    from core.tools.spec import SourceMeta

    service = ActionService(ctx.session, ctx.clock)
    result = service.create(
        action_type="disposition",
        payload={
            "batch_ids": batch_ids,
            "option": option,
            "qty": int(qty),
            "expected_recovery": expected_recovery,
        },
        agent=ctx.agent,
        run_id=run_id or ctx.run_id,
        snapshot_version=ctx.snapshot_version,
        risk_level="high",
        amount=Decimal(str(expected_recovery)),
        business_key=f"disposition:{option}:{','.join(batch_ids)}",
    )
    return result, SourceMeta(
        source_system="wh:action",
        snapshot_version=ctx.snapshot_version,
        as_of=ctx.clock.now(),
        quality_flag="ok",
    )


def save_discrepancy_case(
    ctx,
    sku: str,
    warehouse_code: str,
    book_qty: int,
    actual_qty: int,
    diff_qty: int,
    diff_amount: float,
    trust_score: float,
    hypotheses: list[dict[str, Any]],
    batch_id: str | None = None,
    duration_days: int = 0,
    currency: str = "USD",
    source: str = "count",
) -> tuple[dict, Any]:
    """写差异案件与假设（不调账：只记录待复核结论）。"""
    from core.domain.discrepancy import upsert_case
    from core.tools.spec import SourceMeta

    case = upsert_case(
        ctx.session,
        case_no_source={"source": source},
        sku=sku,
        warehouse_code=warehouse_code,
        batch_id=batch_id,
        book_qty=int(book_qty),
        actual_qty=int(actual_qty),
        diff_qty=int(diff_qty),
        diff_amount=Decimal(str(diff_amount)),
        currency=currency,
        duration_days=int(duration_days),
        trust_score=float(trust_score),
        run_id=ctx.run_id,
        snapshot_version=ctx.snapshot_version,
        detected_at=ctx.clock.now(),
        hypotheses=hypotheses,
    )
    return (
        {"case_id": case.id, "case_no": case.case_no, "status": case.status},
        SourceMeta(
            source_system="wh:action",
            snapshot_version=ctx.snapshot_version,
            as_of=ctx.clock.now(),
            quality_flag="ok",
        ),
    )


def create_review_ticket(
    ctx,
    case_id: str,
    assignee: str = "库存主管",
    due_in_days: int = 1,
    ticket_type: str = "count_review",
    sku: str | None = None,
    batch_id: str | None = None,
) -> tuple[dict, Any]:
    from core.db.models import DiscrepancyCase
    from core.tools.spec import SourceMeta

    case = ctx.session.get(DiscrepancyCase, case_id)
    if case is not None:
        sku = sku or case.sku
        batch_id = batch_id or case.batch_id
    service = ActionService(ctx.session, ctx.clock)
    result = service.create(
        action_type="count_task" if ticket_type in ("count_review", "recount") else "review_ticket",
        payload={
            "case_id": case_id,
            "ticket_type": ticket_type,
            "assignee": assignee,
            "due_in_days": due_in_days,
            "sku": sku,
            "batch_id": batch_id,
        },
        agent=ctx.agent,
        run_id=ctx.run_id,
        snapshot_version=ctx.snapshot_version,
        risk_level="low",
        requires_approval=False,
        business_key=f"{case_id}:{ticket_type}",
    )
    # 工单在业务上以「单号」示人，Agent 与前端都用 ticket_no；action_id 留给幂等与追踪
    result = {**result, "ticket_id": result.get("action_id"), "ticket_no": result.get("action_no")}
    return result, SourceMeta(
        source_system="wh:action",
        snapshot_version=ctx.snapshot_version,
        as_of=ctx.clock.now(),
        quality_flag="ok",
    )


def propose_return_grading(
    ctx,
    case_id: str,
    suggestions: list[dict[str, Any]],
    image_score: float | None = None,
) -> tuple[dict, Any]:
    """只写建议，不切状态（三态分离的第一条铁律）。"""
    from core.db.models import ReturnCase
    from core.tools.spec import SourceMeta

    case = ctx.session.get(ReturnCase, case_id)
    if case is None:
        raise not_found("退货单", case_id)
    top = max(suggestions, key=lambda item: item.get("qty", 0)) if suggestions else None
    if top:
        case.proposed_grading = top.get("grading")
        case.proposed_qty = int(top.get("qty", 0))
    if image_score is not None:
        case.image_score = Decimal(str(image_score))
    case.updated_at = _now()
    ctx.session.flush()
    return (
        {
            "case_id": case_id,
            "proposal_id": f"PROP-{case_id[-6:]}",
            "status": "proposed",
            "qc_status": case.qc_status,
            "available_unchanged": True,
        },
        SourceMeta(
            source_system="wh:action",
            snapshot_version=ctx.snapshot_version,
            as_of=ctx.clock.now(),
            quality_flag="ok",
        ),
    )


def create_qc_task(
    ctx, case_id: str, assignee: str = "质检员", note: str = "", due_in_days: int = 1
) -> tuple[dict, Any]:
    from core.db.models import QcTask, ReturnCase
    from core.tools.spec import SourceMeta

    case = ctx.session.get(ReturnCase, case_id)
    if case is None:
        raise not_found("退货单", case_id)
    task = QcTask(
        id=ulid(),
        return_case_id=case_id,
        status="open",
        assignee=assignee,
        due_at=ctx.clock.now() + timedelta(days=due_in_days),
        note=note,
        created_at=_now(),
    )
    ctx.session.add(task)
    if case.qc_status == "pending":
        case.qc_status = "in_progress"
    ctx.session.flush()
    return (
        {"qc_task_id": task.id, "status": task.status},
        SourceMeta(
            source_system="wh:action",
            snapshot_version=ctx.snapshot_version,
            as_of=ctx.clock.now(),
            quality_flag="ok",
        ),
    )


def request_write_back(
    ctx, case_id: str, qty: int, qc_task_id: str | None = None
) -> tuple[dict, Any]:
    """回写可售：必须 qc_status=passed，且走审批。"""
    from core.db.models import ReturnCase
    from core.gate.rules import assert_qc_passed
    from core.tools.spec import SourceMeta

    case = ctx.session.get(ReturnCase, case_id)
    if case is None:
        raise not_found("退货单", case_id)
    assert_qc_passed(case.qc_status)
    service = ActionService(ctx.session, ctx.clock)
    result = service.create(
        action_type="write_back_sellable",
        payload={"case_id": case_id, "qty": int(qty), "qc_task_id": qc_task_id},
        agent=ctx.agent,
        run_id=ctx.run_id,
        snapshot_version=ctx.snapshot_version,
        risk_level="high",
        business_key=f"{case_id}:write_back",
    )
    return result, SourceMeta(
        source_system="wh:action",
        snapshot_version=ctx.snapshot_version,
        as_of=ctx.clock.now(),
        quality_flag="ok",
    )
