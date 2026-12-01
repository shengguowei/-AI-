"""竞品看板：一次请求给四块的数据（榜单 / 价格 / 评论评分 / 覆盖新鲜度）。

**派生视图，不落表、不写审计**。这里不做任何新算法：榜单直接调 `pool.rank_pool`，
逐日曲线直接调 `daily.load_series`，采集状态直接调 `jobs.serialize_run`。看板里另写一份
"价格怎么算"迟早会与报告/排序分叉，而分叉的表现是"同一个竞品在两页上两个数"。

为什么合成一个端点而不是四块各发一个请求：一次页面加载发四个请求，任何一个失败都会
得到一张缺一角的看板；演示站是录制物，也要多录三条。合成后前端只要一个请求，
四块要么一起到、要么一起不到。
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.competitors import daily, pool
from core.competitors.collect import jobs
from core.db.models import CompetitorCollectRun, CompetitorDaily
from core.errors import rule_violation

# 与 /pool 共用同一个默认值与同一套合法性：榜单窗口和曲线窗口必须同源，
# 两处各取一个终点会出现"榜单说最新是 11-20、曲线画到 12-01"这种没法解释的错位。
BOARD_WINDOW_DAYS = pool.POOL_WINDOW_DAYS
DEFAULT_CURVE_LIMIT = 5
MAX_CURVE_LIMIT = 10


def guard_curve_limit(curve_limit: int) -> int:
    """曲线只画榜首几只。20 条线叠在一张图上是噪声不是信息；但也不能让调用方
    传 1000 把整库日表一次性搬出去。"""
    # 不能用 `curve_limit or DEFAULT`：0 是 falsy，会被静默改成默认值（与 CA-12 的
    # `interval_hours or 24` 同一个坑）。None 才表示没传，0 是明确要 0 条曲线，必须拒。
    value = int(DEFAULT_CURVE_LIMIT if curve_limit is None else curve_limit)
    if value < 1 or value > MAX_CURVE_LIMIT:
        raise rule_violation(
            f"curve_limit 必须在 1–{MAX_CURVE_LIMIT} 之间",
            rule="COMP-BOARD-CURVE-LIMIT-INVALID",
            value=curve_limit,
            max=MAX_CURVE_LIMIT,
        )
    return value


def _last_run(session: Session) -> dict[str, Any] | None:
    """最近一轮采集。看板上"数据停在 11-20"要先分得清是采集断了还是重算没跑。"""
    run = session.scalar(
        select(CompetitorCollectRun)
        # 时间列 + 主键兜底：同一毫秒落两行时只按时间排，PG 与 SQLite 给的顺序不同。
        .order_by(CompetitorCollectRun.started_at.desc(), CompetitorCollectRun.id.desc())
        .limit(1)
    )
    return jobs.serialize_run(run) if run else None


def _last_rebuild_at(session: Session) -> str | None:
    value = session.scalar(select(func.max(CompetitorDaily.computed_at)))
    return value.isoformat() if value else None


def build_board(
    session: Session,
    *,
    window_days: int = BOARD_WINDOW_DAYS,
    marketplace: str | None = None,
    curve_limit: int = DEFAULT_CURVE_LIMIT,
) -> dict[str, Any]:
    """组装四块数据。**只读**：不重算日表、不落表、不写审计。

    `ranking` 与同参数 `GET /pool` 逐字段相等（直接复用同一个函数）；`series` 只给
    榜单前 `curve_limit` 只，缺口在库里不存在（§6.1 不写行），这里也不会补点——
    前端按日期补横轴刻度、缺口填 `null`，补的是刻度不是价格。
    """
    window_days = pool.guard_window(window_days)
    curve_limit = guard_curve_limit(curve_limit)

    ranking = pool.rank_pool(
        session,
        window_days=window_days,
        marketplace=marketplace,
        match_status="confirmed",
        limit=pool.DEFAULT_LIMIT,
    )
    window_end_raw = ranking["window"]["end"]
    window_end = date.fromisoformat(window_end_raw) if window_end_raw else None
    window_start = date.fromisoformat(ranking["window"]["start"]) if window_end else None

    series: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    if window_end and window_start:
        # 只画排得上名次的：`unranked` 是"还没看清"，把它们画进价格图会让人
        # 误以为已经能比较。它们仍出现在榜单里（单独一栏），只是不进曲线。
        chosen = ranking["items"][:curve_limit]
        for item in chosen:
            rows = daily.load_series(session, item["target_id"], window_start, window_end)
            series.append(
                {
                    "target_id": item["target_id"],
                    "target_code": item["target_code"],
                    "marketplace": item["marketplace"],
                    "currency": item["currency"],
                    "points": [daily.serialize(row) for row in rows],
                }
            )
            coverage.append(
                {
                    "target_id": item["target_id"],
                    "target_code": item["target_code"],
                    "currency": item["currency"],
                    "coverage": daily.coverage(rows, window_start, window_end),
                    "last_day": item["last_day"],
                    "stale_days": item["stale_days"],
                    "flags": list(item["flags"]),
                }
            )

    everyone = list(ranking["items"]) + list(ranking["unranked"])
    payload: dict[str, Any] = {
        "window": dict(ranking["window"]),
        "weights": ranking["weights"],
        "ranking": ranking,
        "series": series,
        "freshness": {
            "as_of_day": window_end_raw,
            "window": {"start": ranking["window"]["start"], "end": window_end_raw, "days": window_days},
            "coverage": coverage,
            "stale_count": sum(1 for item in everyone if "stale" in item["flags"]),
            "no_daily_count": sum(1 for item in everyone if "no-daily" in item["flags"]),
            "last_run": _last_run(session),
            "last_rebuild_at": _last_rebuild_at(session),
        },
    }
    if ranking.get("hint"):
        payload["hint"] = ranking["hint"]
    return payload
