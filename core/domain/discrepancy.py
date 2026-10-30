"""差异案件持久化。放 core/domain 而不是 Agent 模块里，保证 modules 不碰 ORM。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import DiscrepancyCase, DiscrepancyHypothesis
from core.db.sequence import format_code, next_value
from core.ids import ulid


def upsert_case(
    session: Session,
    *,
    case_no_source: dict[str, Any],
    sku: str,
    warehouse_code: str,
    batch_id: str | None,
    book_qty: int,
    actual_qty: int,
    diff_qty: int,
    diff_amount: Decimal,
    currency: str,
    duration_days: int,
    trust_score: float,
    run_id: str,
    snapshot_version: str,
    detected_at: datetime,
    hypotheses: list[dict[str, Any]],
) -> DiscrepancyCase:
    existing = session.execute(
        select(DiscrepancyCase).where(
            DiscrepancyCase.sku == sku,
            DiscrepancyCase.warehouse_code == warehouse_code,
            DiscrepancyCase.batch_id == batch_id,
            DiscrepancyCase.status.in_(["open", "reviewing"]),
        )
    ).scalars().first()

    if existing is None:
        seq = next_value(session, "discrepancy")
        existing = DiscrepancyCase(
            id=ulid(),
            case_no=format_code("DISC", seq, middle=detected_at.strftime("%Y%m%d")),
            sku=sku,
            warehouse_code=warehouse_code,
            batch_id=batch_id,
            detected_at=detected_at,
            source=case_no_source.get("source", "count"),
            book_qty=book_qty,
            actual_qty=actual_qty,
            diff_qty=diff_qty,
            diff_amount=diff_amount,
            currency=currency,
            duration_days=duration_days,
            trust_score=Decimal(str(trust_score)),
            status="open",
            run_id=run_id,
            snapshot_version=snapshot_version,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        session.add(existing)
        session.flush()
    else:
        existing.book_qty = book_qty
        existing.actual_qty = actual_qty
        existing.diff_qty = diff_qty
        existing.diff_amount = diff_amount
        existing.duration_days = duration_days
        existing.trust_score = Decimal(str(trust_score))
        existing.run_id = run_id
        existing.snapshot_version = snapshot_version
        existing.updated_at = datetime.now(UTC)
        session.flush()

    # 假设整体重写（同一案子的排序会随证据变化）
    session.execute(
        DiscrepancyHypothesis.__table__.delete().where(DiscrepancyHypothesis.case_id == existing.id)
    )
    session.flush()
    for item in hypotheses:
        session.add(
            DiscrepancyHypothesis(
                id=ulid(),
                case_id=existing.id,
                code=item["code"],
                statement=item["statement"],
                score=Decimal(str(item["score"])),
                rank_no=int(item["rank"]),
                support_refs=item.get("support", []),
                falsify_if=item["falsify_if"],
                created_at=datetime.now(UTC),
            )
        )
    session.flush()
    return existing
