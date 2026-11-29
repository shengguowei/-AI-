"""业务效果回流：把「人怎么用了这条建议」记下来，再回头看它有没有用。

为什么必须做（PDF 第五阶段 / 10.1 的原话）：

    生成成功不代表任务完成……这是最重要的真实反馈来源。
    没有运营结果记录，评分体系永远只能依赖模型自评。

之前的系统能证明"建议算得对"（离线评测），但证明不了"建议有用"：
结论发出来以后，运营是照做了、打折做了、还是直接忽略了，系统一无所知。
于是"AI 有没有价值"只能靠感觉，而感觉在数据面前通常站不住。

设计上的三条自我约束：
1. **区分采纳与有效**。采纳率是"人信不信"，有效率才是"建议对不对"。
   两者都记，但不能互相冒充——被采纳不等于产生了好的结果。
2. **基线必须在决策当下就抓**。事后补的基线是挑好看的数字，
   等于自己给自己打分。抓不到就诚实地记 unknown。
3. **样本不足就说不足**。三条数据算出来的"有效率 67%"是噪声不是指标，
   汇总里必须带样本量，不够就标"样本不足，仅供参考"。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import AiOutcome
from core.db.sequence import format_code, next_value
from core.errors import invalid_argument, not_found
from core.ids import ulid

# 决策取值
ADOPTED = "adopted"
MODIFIED = "modified"
REJECTED = "rejected"
EXPIRED = "expired"
DECISIONS = (ADOPTED, MODIFIED, REJECTED, EXPIRED)

# 判定取值。pending 不是"还没算"，是"还没到能算的时候"——
# 这两者的区别在于：前者可以等，后者永远等不来，得标 unknown。
VERDICT_PENDING = "pending"
VERDICT_EFFECTIVE = "effective"
VERDICT_INEFFECTIVE = "ineffective"
VERDICT_UNKNOWN = "unknown"

# 低于这个样本量，比例类指标一律标注"样本不足"
MIN_SAMPLE = 5

# 补货建议的判定口径：建议被采纳后，可供天数有没有真的改善，
# 以及有没有发生断货。两个指标都要看——只涨不断货不算成功，
# 涨了但还是断了也不算。
EFFECT_HORIZON_DAYS = 30


def _now() -> datetime:
    return datetime.now(UTC)


def capture_baseline(session, clock, settings, agent: str, entity: dict[str, Any]) -> dict[str, Any]:
    """在决策当下抓指标基线。

    只抓拿得准的：库存位置 + 销速算出来的可供天数。
    抓不到就返回空字典，调用方标 unknown——绝不拿"上一次的值"或者
    全局平均值来凑数，那叫编数据。
    """
    sku = entity.get("sku")
    if not sku:
        return {}
    try:
        from core.calc import calc_days_of_supply
        from core.tools.query import get_inbound_orders, get_inventory_position, get_sales_velocity
        from core.tools.spec import ToolContext

        ctx = ToolContext(
            session=session,
            clock=clock,
            settings=settings,
            agent=agent,
            run_id="outcome",
            snapshot_version=None,
            trace_id=None,
            parent_span_id=None,
        )
        position, _ = get_inventory_position(ctx, sku, entity.get("warehouse_code"))
        velocity, _ = get_sales_velocity(ctx, sku, entity.get("warehouse_code"))
        inbound, _ = get_inbound_orders(ctx, sku, entity.get("warehouse_code"))
        daily = float((velocity[0] if velocity else {}).get("daily_qty") or 0)
        result = calc_days_of_supply(
            int(position.get("available_qty") or 0),
            sum(int(item.get("qty_open") or 0) for item in inbound),
            daily,
        )
        if result.value is None:
            return {}
        return {
            "days_of_supply": float(result.value),
            "available_qty": int(position.get("available_qty") or 0),
            "in_transit_qty": sum(int(item.get("qty_open") or 0) for item in inbound),
            "daily_qty": round(daily, 4),
            "captured_at": clock.now().isoformat(),
        }
    except Exception:  # noqa: BLE001 - 基线抓不到不是登记失败，降级为 unknown
        return {}


def register_outcome(
    session: Session,
    clock,
    settings,
    *,
    run_id: str,
    agent: str,
    entity_type: str,
    entity_key: str,
    decision: str,
    actor: str,
    reason: str | None = None,
    changes: list[dict[str, Any]] | None = None,
    entity: dict[str, Any] | None = None,
    snapshot_version: str | None = None,
) -> AiOutcome:
    """登记一条运营结果：这条建议，人是怎么处理的。"""
    if decision not in DECISIONS:
        raise invalid_argument(f"决策必须是 {DECISIONS} 之一", decision=decision)
    # 改过就必须说改了什么、为什么改。"照做"和"打六折照做"是完全不同的反馈，
    # 混在一起会让"建议偏高/偏低"这个最有价值的信号彻底丢失。
    if decision == MODIFIED and not changes:
        raise invalid_argument("选择「修改后采纳」时必须填写改了哪些字段（改前值 / 改后值）")
    if decision in (MODIFIED, REJECTED) and not (reason or "").strip():
        raise invalid_argument("修改或拒绝时必须填写原因，否则这条反馈无法用于改进")
    if len((reason or "").strip()) < 4 and decision in (MODIFIED, REJECTED):
        raise invalid_argument("原因至少 4 个字，「不合适」这种等于没写")

    baseline = capture_baseline(session, clock, settings, agent, entity or {})
    row = AiOutcome(
        id=ulid(),
        outcome_no=format_code("FB", next_value(session, "outcome"), width=6),
        run_id=run_id,
        agent=agent,
        entity_type=entity_type,
        entity_key=entity_key,
        decision=decision,
        reason=(reason or "").strip() or None,
        changes=changes or [],
        baseline=baseline or None,
        actual=None,
        # 没有基线就注定判不出来，这里直接落 unknown，不让它在 pending 里假装在等
        verdict=VERDICT_PENDING if baseline else VERDICT_UNKNOWN,
        verdict_note=None if baseline else "决策当下没抓到可用基线指标，效果无法归因",
        decided_by=actor,
        decided_at=clock.now(),
        snapshot_version=snapshot_version,
        created_at=_now(),
    )
    session.add(row)
    session.flush()
    return row


def measure_outcome(session: Session, clock, settings, outcome_no: str, actor: str, entity: dict[str, Any] | None = None) -> AiOutcome:
    """复盘：抓当前实际指标，和基线比，给出判定。"""
    row = session.execute(select(AiOutcome).where(AiOutcome.outcome_no == outcome_no)).scalar_one_or_none()
    if row is None:
        raise not_found("效果回流记录", outcome_no)
    entity = entity or {"sku": row.entity_key} if row.entity_type == "sku" else (entity or {})
    actual = capture_baseline(session, clock, settings, row.agent, entity)
    if not actual:
        row.verdict = VERDICT_UNKNOWN
        row.verdict_note = "复盘时抓不到实际指标（数据缺失），无法判定"
        row.measured_by = actor
        row.measured_at = clock.now()
        session.flush()
        return row
    row.actual = actual
    row.measured_by = actor
    row.measured_at = clock.now()

    if row.decision in (REJECTED, EXPIRED):
        # 没采纳的建议不该背"效果不好"这口锅——它压根没被执行过。
        # 但拒绝本身是信号：拒绝率高的 Agent 值得回头看是算错了还是没说清。
        row.verdict = VERDICT_UNKNOWN
        row.verdict_note = "未采纳，不参与效果归因（但计入采纳率）"
        session.flush()
        return row

    baseline = row.baseline or {}
    base_days = baseline.get("days_of_supply")
    actual_days = actual.get("days_of_supply")
    if base_days is None or actual_days is None:
        row.verdict = VERDICT_UNKNOWN
        row.verdict_note = "基线或实际缺少可供天数，无法判定"
        session.flush()
        return row

    improved = float(actual_days) > float(base_days)
    # 断货判定：实际可售为 0 或可供天数不足 3 天，视为发生了断货风险
    stockout = int(actual.get("available_qty") or 0) <= 0 or float(actual_days) < 3
    if improved and not stockout:
        row.verdict = VERDICT_EFFECTIVE
        row.verdict_note = f"可供天数 {base_days} → {actual_days} 天，未发生断货"
    elif stockout:
        row.verdict = VERDICT_INEFFECTIVE
        row.verdict_note = f"可供天数 {base_days} → {actual_days} 天，仍出现断货（可售 {actual.get('available_qty')} 件）"
    else:
        row.verdict = VERDICT_INEFFECTIVE
        row.verdict_note = f"可供天数 {base_days} → {actual_days} 天，没有改善"
    session.flush()
    return row


def summarize(session: Session, agent: str | None = None) -> dict[str, Any]:
    """采纳率 / 有效率 / 按 Agent 分组。

    每个比例都带样本量，样本不足就标出来——三条数据算出的 67% 有效率
    会被人当结论用，这是比没有数据更糟的事。
    """
    stmt = select(AiOutcome)
    if agent:
        stmt = stmt.where(AiOutcome.agent == agent)
    rows = session.execute(stmt).scalars().all()

    total = len(rows)
    by_decision: dict[str, int] = {}
    by_verdict: dict[str, int] = {}
    by_agent: dict[str, dict[str, int]] = {}
    for row in rows:
        by_decision[row.decision] = by_decision.get(row.decision, 0) + 1
        by_verdict[row.verdict] = by_verdict.get(row.verdict, 0) + 1
        bucket = by_agent.setdefault(row.agent, {"total": 0, "adopted": 0, "effective": 0, "measured": 0})
        bucket["total"] += 1
        if row.decision in (ADOPTED, MODIFIED):
            bucket["adopted"] += 1
        if row.verdict in (VERDICT_EFFECTIVE, VERDICT_INEFFECTIVE):
            bucket["measured"] += 1
        if row.verdict == VERDICT_EFFECTIVE:
            bucket["effective"] += 1

    taken = by_decision.get(ADOPTED, 0) + by_decision.get(MODIFIED, 0)
    measured = by_verdict.get(VERDICT_EFFECTIVE, 0) + by_verdict.get(VERDICT_INEFFECTIVE, 0)
    effective = by_verdict.get(VERDICT_EFFECTIVE, 0)
    pending = by_verdict.get(VERDICT_PENDING, 0)

    return {
        "total": total,
        "adoption": {
            "taken": taken,
            "rate": round(taken / total, 4) if total else None,
            "enough_sample": total >= MIN_SAMPLE,
        },
        "effect": {
            "measured": measured,
            "effective": effective,
            "rate": round(effective / measured, 4) if measured else None,
            "enough_sample": measured >= MIN_SAMPLE,
            "pending": pending,
        },
        "by_decision": by_decision,
        "by_verdict": by_verdict,
        "by_agent": [
            {
                "agent": name,
                **bucket,
                "adoption_rate": round(bucket["adopted"] / bucket["total"], 4) if bucket["total"] else None,
                # 有效率的分母是"已复盘的"，不是"总数"——
                # 把没复盘的算进分母，等于把待判定当成没效果。
                "effective_rate": round(bucket["effective"] / bucket["measured"], 4) if bucket["measured"] else None,
            }
            for name, bucket in sorted(by_agent.items())
        ],
        "min_sample": MIN_SAMPLE,
    }


def list_outcomes(
    session: Session,
    *,
    agent: str | None = None,
    decision: str | None = None,
    verdict: str | None = None,
    limit: int = 50,
) -> list[AiOutcome]:
    stmt = select(AiOutcome)
    if agent:
        stmt = stmt.where(AiOutcome.agent == agent)
    if decision:
        stmt = stmt.where(AiOutcome.decision == decision)
    if verdict:
        stmt = stmt.where(AiOutcome.verdict == verdict)
    return list(session.execute(stmt.order_by(AiOutcome.created_at.desc(), AiOutcome.id.desc()).limit(limit)).scalars().all())


def count_outcomes(session: Session) -> int:
    return int(session.execute(select(func.count(AiOutcome.id))).scalar_one())


def view(row: AiOutcome) -> dict[str, Any]:
    return {
        "outcome_no": row.outcome_no,
        "run_id": row.run_id,
        "agent": row.agent,
        "entity_type": row.entity_type,
        "entity_key": row.entity_key,
        "decision": row.decision,
        "reason": row.reason,
        "changes": row.changes or [],
        "baseline": row.baseline,
        "actual": row.actual,
        "verdict": row.verdict,
        "verdict_note": row.verdict_note,
        "decided_by": row.decided_by,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "measured_by": row.measured_by,
        "measured_at": row.measured_at.isoformat() if row.measured_at else None,
        "snapshot_version": row.snapshot_version,
    }


__all__ = [
    "DECISIONS",
    "AiOutcome",
    "count_outcomes",
    "list_outcomes",
    "measure_outcome",
    "register_outcome",
    "summarize",
    "view",
]