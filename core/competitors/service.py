"""竞品域的写操作：快照落库、作废、绑定确认、指标重算。

与 `core/imports/service.apply_rows` 的关键差别：**这里不是 upsert**。
供应商档案是"当前真相"，重导同一份文件应该更新；竞品快照是"某天的市场长这样"，
重导同一天会覆盖历史观测，让已经发出去的报告指向一个不存在的过去。
所以 `commit_snapshots()` 先全量查重、再整批写入，任一条撞键就整批拒绝。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.competitors import metrics
from core.competitors.metrics import METRIC_KEYS, MetricResult
from core.db.models import CompetitorMetric, CompetitorSnapshot, CompetitorTarget, Listing
from core.errors import duplicate, not_found, rule_violation
from core.ids import ulid

MIN_REJECT_REASON = 5


@dataclass(frozen=True)
class OwnListing:
    """自家对标的那一行。存 store_name 是为了报告上能写清"跟哪个店的价比"。"""

    sku: str
    store_name: str
    marketplace: str
    price: Decimal


def _yes_no(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"yes", "y", "true", "1"}


def own_listing(session: Session, own_sku: str | None, marketplace: str) -> OwnListing | None:
    """自家当前售价。

    同一 SKU 在同站点多店在售时取**最低价**：价差是拿来判断"要不要调价"的，
    取最高的自家价会系统性夸大"我们更贵"，从而系统性地把人推向降价。
    取最低是保守方向——只有在最低价都高于竞品时，才真的存在价格劣势。
    """
    if not own_sku:
        return None
    rows = session.scalars(
        select(Listing).where(
            Listing.sku == own_sku,
            Listing.marketplace == marketplace,
            Listing.price > 0,
        )
    ).all()
    if not rows:
        return None
    picked = min(rows, key=lambda row: row.price)
    return OwnListing(
        sku=picked.sku,
        store_name=picked.store_name,
        marketplace=picked.marketplace,
        price=picked.price,
    )


def preflight_rows(rows: Sequence[dict[str, Any]], today: date) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """不写库的第二轮校验：这一批在**当前口径下**能不能成立。

    格式校验（类型、必填、枚举）已由 `core.imports.parse` 做过；这里只管三件
    解析层管不了的事——币种口径、价格是否为正、日期是否跑到了未来。
    后者是人工录入最常见的错误：把 11-30 写成 12-03，指标窗口会凭空多出三天。
    """
    ok: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=2):
        # 每条问题带 `rule`：导入接口会把第一个 rule 透传到错误封套里，
        # 前端才能按规则给不同的修复提示，而不是笼统的"这一行不对"。
        problems: list[tuple[str, Any, str, str]] = []
        # 不做 `.upper()`：币种的大小写是数据问题，不是显示问题。放行 "usd" 会让库里
        # 出现两种写法，而采集端口的契约要求原样透传大写三字母（01_方案.md §4.2）——
        # 入口挡住它，下游就不必替入口纠错。
        currency = str(row.get("currency") or "USD").strip()
        if currency != "USD":
            problems.append(
                ("currency", currency, "币种只支持 USD，跨币种比价需先换算口径", "COMP-CURRENCY")
            )
        price = row.get("price")
        if price is None or price <= 0:
            problems.append(("price", price, "售价必须大于 0", "COMP-PRICE-NONPOSITIVE"))
        capture = row.get("capture_date")
        if capture is not None and capture > today:
            problems.append(
                ("capture_date", capture.isoformat(), "采样日期不能晚于今天", "COMP-FUTURE-SNAPSHOT")
            )
        rating = row.get("rating")
        if rating is not None and not (Decimal("0") <= rating <= Decimal("5")):
            problems.append(("rating", rating, "星级必须在 0–5 之间", "COMP-RATING-RANGE"))
        for field in ("review_count", "image_count", "title_len", "bsr"):
            value = row.get(field)
            if value is not None and value < 0:
                problems.append((field, value, f"{field} 不能为负数", "COMP-NEGATIVE-FIELD"))
        if problems:
            for column, value, reason, rule in problems:
                errors.append(
                    {"row": index, "column": column, "value": str(value), "reason": reason, "rule": rule}
                )
            continue
        ok.append(row)
    return ok, errors


def commit_snapshots(
    session: Session,
    clock,
    rows: Sequence[dict[str, Any]],
    actor: str = "",
    source: str = "manual_csv",
) -> dict[str, Any]:
    """整批写入快照。撞键即整批失败——"导了一半"比"一条没导"更难收拾。

    `source` 记的是采集器的 `name`（`core/competitors/collect/` 的端口约定），
    默认 `manual_csv` 与 P0 行为一致。它同时是排障入口："这行数据哪来的"。
    """
    if not rows:
        raise rule_violation("没有可导入的有效行")

    codes = {str(row["target_code"]) for row in rows}
    markets = {str(row["marketplace"]) for row in rows}
    targets = {
        (row.target_code, row.marketplace): row
        for row in session.scalars(
            select(CompetitorTarget).where(
                CompetitorTarget.target_code.in_(codes),
                CompetitorTarget.marketplace.in_(markets),
            )
        ).all()
    }

    now = clock.now()
    created_targets = 0
    for key in {(str(row["target_code"]), str(row["marketplace"])) for row in rows}:
        if key in targets:
            continue
        target = CompetitorTarget(
            id=ulid(),
            target_code=key[0],
            marketplace=key[1],
            store_name="",
            # 导入时一律 pending：文件里有这个 ASIN 不等于"它是我们的对手"。
            # 自动 confirmed 会让一批误抄的编码直接进入报告分母。
            match_status="pending",
            created_at=now,
            updated_at=now,
        )
        session.add(target)
        targets[key] = target
        created_targets += 1
    session.flush()

    # 先查重再写：SQLite 下唯一键冲突会中止当前语句，混着写会让"哪几条冲突"
    # 变得难解释；显式查一遍才能把冲突行号一起还给调用方。
    def _key(row: dict[str, Any]) -> tuple[str, date]:
        target = targets[(str(row["target_code"]), str(row["marketplace"]))]
        return target.id, row["capture_date"]

    keys = {_key(row) for row in rows}
    existing = session.scalars(
        select(CompetitorSnapshot).where(
            CompetitorSnapshot.target_id.in_({target_id for target_id, _ in keys}),
            CompetitorSnapshot.capture_date.in_({day for _, day in keys}),
            # 只把"未作废"的行算作冲突：作废过的同一天允许重录，
            # 这也是"先作废再重导"这条修正路径成立的前提。
            CompetitorSnapshot.superseded_at.is_(None),
        )
    ).all()
    taken = {(row.target_id, row.capture_date): row.id for row in existing}
    conflicts = [
        {
            "target_code": row["target_code"],
            "capture_date": row["capture_date"].isoformat(),
            "existing_snapshot_id": taken[_key(row)],
        }
        for row in rows
        if _key(row) in taken
    ]
    if conflicts:
        raise duplicate(
            f"{len(conflicts)} 条快照与已有记录同日重复，本批未写入任何数据",
            rule="COMP-SNAPSHOT-EXISTS",
            conflicts=conflicts[:10],
            hint="如需修正当日观测，先作废原快照（POST /competitors/snapshots/{id}/supersede）再重导",
        )

    for row in rows:
        target = targets[(str(row["target_code"]), str(row["marketplace"]))]
        session.add(
            CompetitorSnapshot(
                id=ulid(),
                target_id=target.id,
                capture_date=row["capture_date"],
                price=row["price"],
                currency=row["currency"],
                review_count=row.get("review_count"),
                rating=row.get("rating"),
                bsr=row.get("bsr"),
                image_count=row.get("image_count"),
                has_video=_yes_no(row.get("has_video")),
                has_aplus=_yes_no(row.get("has_aplus")),
                title_len=row.get("title_len"),
                source=source,
                imported_by=actor,
                imported_at=now,
                note=row.get("note"),
            )
        )
    session.flush()
    return {"created": len(rows), "updated": 0, "targets_created": created_targets}


def supersede_snapshot(session: Session, clock, snapshot_id: str, reason: str) -> CompetitorSnapshot:
    """作废一条快照。不删行：报告里有 `snapshot:<id>` 引用，删了证据链就断了。"""
    row = session.get(CompetitorSnapshot, snapshot_id)
    if row is None:
        raise not_found("竞品快照", snapshot_id)
    if row.superseded_at is not None:
        raise rule_violation("该快照已作废，无需重复操作", rule="COMP-SNAPSHOT-SUPERSEDED")
    if len((reason or "").strip()) < MIN_REJECT_REASON:
        raise rule_violation(
            f"作废原因至少 {MIN_REJECT_REASON} 个字，它是这条数据唯一的解释",
            rule="COMP-REASON-TOO-SHORT",
        )
    row.superseded_at = clock.now()
    row.superseded_reason = reason.strip()[:200]
    session.flush()
    return row


def confirm_match(
    session: Session,
    clock,
    target: CompetitorTarget,
    status: str,
    own_sku: str | None,
    reason: str | None,
) -> CompetitorTarget:
    """人工确认/否决竞品绑定。

    确认时要求自家 SKU 真的在卖且有价：绑一个不存在的 SKU，报告会在
    `price_gap` 处返回 insufficient，看上去像"数据不够"，实际是绑错了。
    """
    if status not in {"confirmed", "rejected"}:
        raise rule_violation("只能确认或否决，pending 由系统维护", rule="COMP-MATCH-STATUS")
    text = (reason or "").strip()
    if status == "rejected" and len(text) < MIN_REJECT_REASON:
        raise rule_violation(
            f"否决竞品必须写明原因（至少 {MIN_REJECT_REASON} 字）",
            rule="COMP-REASON-TOO-SHORT",
        )
    if status == "confirmed":
        if not own_sku:
            raise rule_violation("确认竞品必须先指定自家对标 SKU", rule="COMP-OWN-SKU-REQUIRED")
        if own_listing(session, own_sku, target.marketplace) is None:
            raise rule_violation(
                f"自家 SKU {own_sku} 在 {target.marketplace} 没有可售价格，无法对标",
                rule="COMP-OWN-SKU-NOT-SELLING",
                sku=own_sku,
                marketplace=target.marketplace,
            )
        target.own_sku = own_sku
    elif status == "rejected":
        # 否决时保留 own_sku 的旧值没有意义：它会让"这个竞品曾经绑过谁"和
        # "现在绑的是谁"混在一起。清空，把历史交给 match_reason。
        target.own_sku = None
    target.match_status = status
    target.match_reason = text or None
    target.updated_at = clock.now()
    session.flush()
    return target


def recompute_metrics(
    session: Session,
    clock,
    target: CompetitorTarget,
    period_start: date,
    period_end: date,
) -> tuple[list[MetricResult], OwnListing | None]:
    """算五个指标并落库（同周期原地覆盖）。"""
    if target.match_status != "confirmed":
        raise rule_violation(
            "未确认绑定的竞品不能出指标：先确认它对应哪个自家 SKU",
            rule="COMP-TARGET-UNCONFIRMED",
            target_id=target.id,
            match_status=target.match_status,
        )
    metrics.guard_period(period_start, period_end)
    own = own_listing(session, target.own_sku, target.marketplace)
    results = metrics.compute_for_target(
        session, target, period_start, period_end, own.price if own else None
    )

    existing = {
        row.metric_key: row
        for row in session.scalars(
            select(CompetitorMetric).where(
                CompetitorMetric.target_id == target.id,
                CompetitorMetric.period_start == period_start,
                CompetitorMetric.period_end == period_end,
            )
        ).all()
    }
    now = clock.now()
    for result in results:
        row = existing.get(result.key)
        if row is None:
            row = CompetitorMetric(
                id=ulid(),
                target_id=target.id,
                metric_key=result.key,
                period_start=period_start,
                period_end=period_end,
                computed_at=now,
            )
            session.add(row)
        row.value_json = dict(result.value)
        row.status = result.status
        row.reason = result.reason
        row.evidence_ids = list(result.evidence_ids)
        row.computed_at = now
    session.flush()
    return results, own


def data_warnings(
    session: Session,
    target: CompetitorTarget,
    period_start: date,
    period_end: date,
) -> list[metrics.DataWarning]:
    """窗口内的录入疑点。与指标分开取：它说的是"输入可能错了"，不是"算出来的值"。"""
    points = metrics.load_points(session, target.id, period_start, period_end)
    return metrics.detect_warnings(points)


def load_metrics(
    session: Session, target_id: str, period_start: date, period_end: date
) -> dict[str, CompetitorMetric]:
    rows = session.scalars(
        select(CompetitorMetric).where(
            CompetitorMetric.target_id == target_id,
            CompetitorMetric.period_start == period_start,
            CompetitorMetric.period_end == period_end,
        )
    ).all()
    return {row.metric_key: row for row in rows}


def serialize_metric(row: CompetitorMetric) -> dict[str, Any]:
    """对外形状。`metrics` 恒定 5 条由调用方保证（缺的那条会被补成 insufficient）。"""
    return {
        "key": row.metric_key,
        "status": row.status,
        "value": row.value_json or {},
        "reason": row.reason,
        "evidence_ids": row.evidence_ids or [],
        "computed_at": row.computed_at.isoformat() if row.computed_at else None,
    }


def ordered_metrics(session: Session, target_id: str, period_start: date, period_end: date) -> list[dict[str, Any]]:
    """按固定顺序返回 5 条；库里缺某个 key 时补一条 insufficient-vacant。

    不补的话，前端会少渲染一张卡，"少一张"和"这张算不出来"在界面上长得一样。
    """
    rows = load_metrics(session, target_id, period_start, period_end)
    out: list[dict[str, Any]] = []
    for key in METRIC_KEYS:
        row = rows.get(key)
        if row is None:
            out.append(
                {
                    "key": key,
                    "status": metrics.STATUS_INSUFFICIENT,
                    "value": {"reason": "尚未计算", "sample_days": 0, "required_days": metrics.MIN_SAMPLE_DAYS},
                    "reason": "not-computed",
                    "evidence_ids": [],
                    "computed_at": None,
                }
            )
            continue
        out.append(serialize_metric(row))
    return out
