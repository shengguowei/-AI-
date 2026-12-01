"""竞品演示基线：3 只竞品 × 60 天人工录入快照 + 预生成报告。

为什么快照按规则生成而不是把 180 行 JSON 摊开写：同一批数据要能回答"哪一天缺"
"哪天评论被重置"，用 `missing_days_before_end` 与 `review.restart` 描述意图，
比在 180 行里找那一行更不容易改错；固定 seed 保证每次重置得到完全一样的曲线，
演示脚本、截图与用例断言才对得上。

刻意造的三处（对应 `mock/datasets/competitor_v1.json`）：

- **缺 1 天**：证明指标按有效样本算，缺口不会被均值或前值填平。
- **评论数被重置**：`review-count-decreased` 是 `ok` + 原因，不是一个负数。
- **单日跳 69% 且未确认绑定**：价格疑点只提示不剔除；未确认的竞品不能出报告。

报告为什么要单独一个入口：`price_gap` 读的是自家 listing 的当前价，而 listing 由
`chain_seed` 在"业务基线"阶段才建。快照随数据集装载，报告必须等到自家 SKU 上架
之后——否则整段指标是 `insufficient`，界面上看起来像"算法算不出来"，
实际是"这个 SKU 还没有 listing"。
"""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select

from core.competitors import daily as daily_service
from core.competitors import report as report_service
from core.db.models import CompetitorReport, CompetitorSnapshot, CompetitorTarget, MockDataset
from core.ids import ulid

ACTOR = "seed:competitor_v1"
# 与 loader.DATASET_DIR 同一个目录；不用 import 它，因为 loader 反向依赖本模块。
DATASET_DIR = Path(__file__).resolve().parent.parent / "datasets"
# 先长窗口后短窗口：长窗口是 v1，面板默认的 30 天是 v2，版本列表一打开就有两行。
PREVIEW_DAYS: tuple[int, ...] = (60, 30)


def _price_on(price_spec: dict, days_before_end: int, rng: random.Random) -> Decimal:
    """某一天的挂牌价。`steps` 描述阶梯降价，`noise` 是日内抖动（比例）。

    `days_before_end` 越小越新，所以阶梯的生效条件是"不早于这一步的生效日"
    （`days_before_end <= step.days_before_end`）。写成 `>=` 会让最早那天直接
    拿到最后一次降价后的价格，整条曲线变成一条没有故事的直线。
    """
    value = float(price_spec.get("base", 0))
    for step in sorted(price_spec.get("steps") or [], key=lambda item: item["days_before_end"], reverse=True):
        if days_before_end <= int(step["days_before_end"]):
            value = float(step["value"])
    noise = float(price_spec.get("noise", 0))
    if noise:
        value *= 1 + rng.uniform(-noise, noise)
    return Decimal(str(round(value, 2)))


def _snapshots(
    spec: dict,
    target_id: str,
    end: date,
    now: datetime,
    rng: random.Random,
) -> list[CompetitorSnapshot]:
    days = int(spec.get("days", 60))
    missing = {int(item) for item in spec.get("missing_days_before_end") or []}
    price_spec = spec.get("price") or {}
    review_spec = spec.get("review") or {}
    rating_spec = spec.get("rating") or {}
    bsr_spec = spec.get("bsr") or {}
    rating_from = Decimal(str(rating_spec.get("from", "4.5")))
    rating_to = Decimal(str(rating_spec.get("to", rating_from)))
    restart = review_spec.get("restart")
    restart_day = int(restart["days_before_end"]) if restart else None

    rows: list[CompetitorSnapshot] = []
    review: int | None = None
    for index in range(days):
        # 缺数据那天仍然推进 review 游标：现实里那天没抄，但页面的评论数照常在涨，
        # 跳过增长会把"缺口之后的第一条"写成比重置前还低，凭空造出第二个下跌。
        if review is None:
            review = int(review_spec.get("base", 0))
        else:
            review += int(review_spec.get("per_day", 0)) + rng.randint(0, 1)
        days_before_end = days - 1 - index
        if restart_day is not None and days_before_end == restart_day:
            review = int(restart["value"])
        if days_before_end in missing:
            continue

        capture = end - timedelta(days=days_before_end)
        fraction = Decimal(index) / Decimal(max(days - 1, 1))
        rating = (rating_from + (rating_to - rating_from) * fraction).quantize(Decimal("0.01"))
        bsr_base = float(bsr_spec.get("from", 0)) + (
            float(bsr_spec.get("to", bsr_spec.get("from", 0))) - float(bsr_spec.get("from", 0))
        ) * float(fraction)
        bsr = max(int(round(bsr_base)) + rng.randint(-int(bsr_spec.get("noise", 0)), int(bsr_spec.get("noise", 0))), 1)
        # 录入时间取当天 09:00；最新一天可能还没到 9 点（时钟停在 08:00），
        # 那就用当前时刻——"导入时间晚于现在"会让时间线的自洽性先破掉。
        stamp = min(datetime.combine(capture, time(9, 0), tzinfo=UTC), now)

        rows.append(
            CompetitorSnapshot(
                id=ulid(),
                target_id=target_id,
                capture_date=capture,
                price=_price_on(price_spec, days_before_end, rng),
                currency="USD",
                review_count=review,
                rating=rating,
                bsr=bsr,
                image_count=spec.get("image_count"),
                has_video=spec.get("has_video"),
                has_aplus=spec.get("has_aplus"),
                title_len=spec.get("title_len"),
                source="manual_csv",
                imported_by=ACTOR,
                imported_at=stamp,
                superseded_at=None,
                superseded_reason=None,
                note=None,
            )
        )
    return rows


def _record_dataset(session, docs: dict, start: datetime) -> None:
    """登记到 `mock_dataset`，`/mock/datasets` 页才看得到这份基线是装过的。

    口径与 `loader.load()` 末尾那段一致。没有抽成公共函数，是因为 loader 反向
    依赖本模块（它按 `kind` 分发到 `seed_competitor`），公共函数放哪边都会成环。
    """
    name = str(docs.get("name") or "competitor_v1")
    version = str(docs.get("version", "1.0"))
    row = session.execute(
        select(MockDataset).where(MockDataset.name == name, MockDataset.version == version)
    ).scalar_one_or_none()
    if row is None:
        session.add(
            MockDataset(
                id=ulid(),
                name=name,
                version=version,
                seed=int(docs.get("seed", 42)),
                path=str(DATASET_DIR / f"{name}.json"),
                active=True,
                created_at=start,
            )
        )
    else:
        row.active = True


def seed_competitor(session, clock, docs: dict) -> dict[str, int]:
    """装载竞品主体与快照。**只写快照，不生成报告**（原因见模块 docstring）。"""
    name = str(docs.get("name") or "competitor_v1")
    if session.execute(select(CompetitorTarget).limit(1)).first() is not None:
        return {"dataset": name, "competitor_targets": 0, "competitor_snapshots": 0}

    now = clock.now()
    end = now.date()
    rng = random.Random(int(docs.get("seed", 42)))
    targets = 0
    snapshots = 0
    for item in docs.get("targets") or []:
        target = CompetitorTarget(
            id=ulid(),
            target_code=item["target_code"],
            marketplace=item.get("marketplace", "US"),
            store_name=item.get("store_name", ""),
            title=item.get("title", ""),
            own_sku=item.get("own_sku"),
            match_status=item.get("match_status", "pending"),
            match_reason=item.get("match_reason"),
            created_at=now,
            updated_at=now,
        )
        session.add(target)
        # 先落 target 再插快照：comp_snapshot.target_id 是真实外键，
        # 整批 add 后一次 flush 时 SQLAlchemy 不保证父行先于子行写。
        session.flush()
        targets += 1
        for row in _snapshots(item.get("snapshot") or {}, target.id, end, now, rng):
            session.add(row)
            snapshots += 1
    session.flush()
    _record_dataset(session, docs, now)
    return {"dataset": name, "competitor_targets": targets, "competitor_snapshots": snapshots}


def seed_competitor_reports(session, clock) -> dict[str, int]:
    """给已确认的竞品各生成两版报告（60 天 + 面板默认的 30 天）。

    幂等：已生成过报告的目标整体跳过。重置时 `comp_report` 会被清空，所以这条
    跳过只在"重复调用 seed"时生效，不会让重置后的界面变成空的。
    """
    targets = session.scalars(
        select(CompetitorTarget).where(CompetitorTarget.match_status == "confirmed")
    ).all()
    generated = 0
    for target in targets:
        existing = session.scalar(
            select(func.count()).select_from(CompetitorReport).where(CompetitorReport.target_id == target.id)
        )
        if existing:
            continue
        latest = session.scalar(
            select(func.max(CompetitorSnapshot.capture_date)).where(
                CompetitorSnapshot.target_id == target.id,
                CompetitorSnapshot.superseded_at.is_(None),
            )
        )
        if latest is None:
            # 已确认但没有任何快照：多半是人工把绑定关系填了、数据还没导。
            # 这里什么都不生成，比造一份空报告更诚实。
            continue
        for days in PREVIEW_DAYS:
            start = latest - timedelta(days=days - 1)
            report_service.generate(session, clock, target, start, latest)
            generated += 1
    # 日聚合补在这里，而不是塞进 `seed_competitor`：报告读指标、看板读日表，
    # 两者必须由同一批快照算出来。若只在装载快照时顺手聚合，`seed_competitor_reports`
    # 之后任何一次作废/补采都不会反映到曲线上。放在最后一步最省事也最不容易漏。
    daily = daily_service.rebuild_all(session, clock)
    session.flush()
    return {"competitor_reports": generated, "competitor_days": daily["days"]}
