"""竞品分析：竞品目标、人工录入的快照、五个确定性指标。

这一组接口刻意不提供"改价"或"自动跟价"：竞品价只是输入，任何调价动作必须走
既有的 `price_change_task` 申请单。给竞品模块开一个改价旁路，等于绕开审批。

指标端点用 POST 而不是 GET：它会**写** `comp_metric`（同周期原地覆盖）。
用 GET 承担写操作，会让"刷新页面"和"重算指标"变成同一件事。
"""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from apps.api import audit
from apps.api.deps import Ctx, require_any
from apps.api.envelope import respond
from core.competitors import board as board_service
from core.competitors import daily as daily_service
from core.competitors import metrics as metric_engine
from core.competitors import pool as pool_service
from core.competitors import report as report_service
from core.competitors import service as competitor_service
from core.competitors.collect import jobs, registry
from core.db.models import (
    CompetitorCollectJob,
    CompetitorCollectRun,
    CompetitorDaily,
    CompetitorReport,
    CompetitorSnapshot,
    CompetitorTarget,
)
from core.errors import invalid_argument, not_found, state_conflict
from core.ids import ulid

router = APIRouter(
    prefix="/competitors",
    tags=["competitors"],
    dependencies=[Depends(require_any("competitor:read", "listing:read"))],
)


class MatchRequest(BaseModel):
    status: str = Field(description="confirmed / rejected")
    own_sku: str | None = Field(default=None, description="确认时必填：自家对标 SKU")
    reason: str | None = Field(default=None, description="否决时必填（≥5 字）")


class SupersedeRequest(BaseModel):
    reason: str


class MetricsRequest(BaseModel):
    period_start: date
    period_end: date


class ReportRequest(BaseModel):
    target_id: str
    period_start: date
    period_end: date


# 证据抽屉一次最多取的快照数：90 天窗口的 `price_band` 会带满 90 个 id，
# 上限放到 120；再大基本说明调用方把指标的全部证据当成了结论的证据。
MAX_EVIDENCE_IDS = 120


def _target(ctx: Ctx, target_id: str) -> CompetitorTarget:
    row = ctx.session.get(CompetitorTarget, target_id)
    if row is None:
        raise not_found("竞品目标", target_id)
    return row


def _snapshot_payload(row: CompetitorSnapshot) -> dict:
    return {
        "id": row.id,
        "capture_date": row.capture_date.isoformat(),
        "price": str(row.price),
        "currency": row.currency,
        "review_count": row.review_count,
        "rating": float(row.rating) if row.rating is not None else None,
        "bsr": row.bsr,
        "image_count": row.image_count,
        "has_video": row.has_video,
        "has_aplus": row.has_aplus,
        "title_len": row.title_len,
        "source": row.source,
        "superseded_at": row.superseded_at.isoformat() if row.superseded_at else None,
        "superseded_reason": row.superseded_reason,
        "note": row.note,
    }


def _quality(ctx: Ctx, target: CompetitorTarget, period_start: date, period_end: date) -> dict:
    """数据质检结果。`clean` / `suspect` 二值，故意不做分数——"有多可信"编不出来。"""
    warnings = competitor_service.data_warnings(ctx.session, target, period_start, period_end)
    return {
        "data_quality": "suspect" if warnings else "clean",
        "data_warnings": [
            {
                "code": item.code,
                "severity": item.severity,
                "message": item.message,
                "evidence_ids": list(item.evidence_ids),
            }
            for item in warnings
        ],
    }


@router.get("/targets")
def list_targets(
    ctx: Ctx,
    status: str | None = Query(default=None, description="pending / confirmed / rejected"),
    own_sku: str | None = Query(default=None, description="按自家 SKU 过滤：面板要回答「这一行绑了谁」"),
) -> dict:
    """竞品清单。`snapshot_days` 与 `latest_capture` 是给运营的"该补数了"信号。

    `latest_capture` 同时也是面板计算窗口的基准：前端不用本地时钟，避免
    "页面按今天算窗口、数据停在两周前"这种看起来没数据、其实是窗口错了的情况。
    """
    ctx.require_perm("competitor:read")
    # 时间并列时必须带主键兜底：同一批导入的 target 往往 `created_at` 完全相同，
    # 只按时间排时 SQLite 与 PG 给的顺序可以不一致，翻页会出现"这条看了两遍、
    # 那条没出现"。id 是 ULID，本身单调，兜底同时也是稳定的展示序。
    query = ctx.session.query(CompetitorTarget).order_by(
        CompetitorTarget.created_at, CompetitorTarget.id
    )
    if status:
        query = query.filter(CompetitorTarget.match_status == status)
    if own_sku:
        # 不做大小写归一：`own_sku` 落库时沿用确认那一刻的原文，而 `own_listing()`
        # 也是精确匹配 Listing.sku。这里擅自 upper() 会让"绑的时候写小写"的
        # 目标永远查不出来，而且症状是"面板说没绑定"，很难联想到大小写。
        query = query.filter(CompetitorTarget.own_sku == own_sku.strip())
    targets = query.all()

    snapshot_counts: dict[str, int] = {}
    latest: dict[str, date] = {}
    for row in ctx.session.query(CompetitorSnapshot).all():
        if row.superseded_at is not None:
            continue
        snapshot_counts[row.target_id] = snapshot_counts.get(row.target_id, 0) + 1
        current = latest.get(row.target_id)
        if current is None or row.capture_date > current:
            latest[row.target_id] = row.capture_date

    items = [
        {
            "id": row.id,
            "target_code": row.target_code,
            "marketplace": row.marketplace,
            "store_name": row.store_name,
            "title": row.title,
            "own_sku": row.own_sku,
            "match_status": row.match_status,
            "match_reason": row.match_reason,
            "snapshot_days": snapshot_counts.get(row.id, 0),
            "latest_capture": latest[row.id].isoformat() if row.id in latest else None,
        }
        for row in targets
    ]
    return respond(
        ctx,
        {
            "items": items,
            "summary": {
                "total": len(items),
                "pending": len([item for item in items if item["match_status"] == "pending"]),
                "confirmed": len([item for item in items if item["match_status"] == "confirmed"]),
                "rejected": len([item for item in items if item["match_status"] == "rejected"]),
            },
        },
    )


@router.patch("/targets/{target_id}/match")
def match_target(ctx: Ctx, target_id: str, payload: MatchRequest) -> dict:
    """人工确认竞品绑定。

    这是整个模块唯一的"信任入口"：机器不猜竞品对应哪个自家 SKU，
    猜错一次，后面所有指标都指向错的对比对象，而且看起来完全正常。
    """
    ctx.require("draft")
    ctx.require_perm("competitor:draft")
    target = _target(ctx, target_id)
    before = {"match_status": target.match_status, "own_sku": target.own_sku}
    row = competitor_service.confirm_match(
        ctx.session, ctx.clock, target, payload.status, payload.own_sku, payload.reason
    )
    audit.record(
        ctx,
        "competitor_match_reviewed",
        {
            "target_id": row.id,
            "target_code": row.target_code,
            "before": before,
            "after": {"match_status": row.match_status, "own_sku": row.own_sku},
            "reason": row.match_reason,
        },
    )
    return respond(
        ctx,
        {
            "target_id": row.id,
            "target_code": row.target_code,
            "match_status": row.match_status,
            "own_sku": row.own_sku,
            "match_reason": row.match_reason,
        },
    )


@router.get("/snapshots")
def list_snapshots(
    ctx: Ctx,
    target_id: str = Query(description="竞品目标 id"),
    limit: int = Query(default=90, ge=1, le=365),
    ids: str | None = Query(
        default=None,
        description="逗号分隔的快照 id：证据抽屉按结论里的 evidence 精确取数，不受 limit 影响",
    ),
) -> dict:
    """快照列表：报告里的"证据抽屉"点开就是这里。作废的行默认返回（带 superseded_at）。

    带 `ids` 时按 id 精确取，且**忽略 limit**：证据是结论指向的特定几天，如果被
    "最近 90 条"截掉，抽屉会显示"没有证据"，正好把结论最有据的部分藏起来。
    """
    ctx.require_perm("competitor:read")
    _target(ctx, target_id)
    query = ctx.session.query(CompetitorSnapshot).filter(CompetitorSnapshot.target_id == target_id)
    wanted = [item.strip() for item in (ids or "").split(",") if item.strip()]
    if wanted:
        if len(wanted) > MAX_EVIDENCE_IDS:
            raise invalid_argument(f"一次最多查询 {MAX_EVIDENCE_IDS} 条证据", max_ids=MAX_EVIDENCE_IDS)
        query = query.filter(CompetitorSnapshot.id.in_(wanted))
    # 与指标引擎同一口径：时间列带主键兜底，同日两条（一条已作废）时顺序才是确定的。
    # 这里按倒序取「最近 N 天」，主键也跟着倒序，展示序与取数序一致。
    rows = (
        query.order_by(CompetitorSnapshot.capture_date.desc(), CompetitorSnapshot.id.desc())
        .limit(limit if not wanted else None)
        .all()
    )
    return respond(ctx, {"items": [_snapshot_payload(row) for row in rows], "total": len(rows)})


@router.post("/snapshots/{snapshot_id}/supersede")
def supersede(ctx: Ctx, snapshot_id: str, payload: SupersedeRequest) -> dict:
    """作废一条快照。作废后同日才允许重导——这是修正历史观测的唯一路径。"""
    ctx.require("draft")
    ctx.require_perm("competitor:draft")
    row = competitor_service.supersede_snapshot(ctx.session, ctx.clock, snapshot_id, payload.reason)
    audit.record(
        ctx,
        "competitor_snapshot_superseded",
        {
            "snapshot_id": row.id,
            "target_id": row.target_id,
            "capture_date": row.capture_date.isoformat(),
            "reason": row.superseded_reason,
        },
    )
    return respond(ctx, _snapshot_payload(row))


@router.post("/targets/{target_id}/metrics")
def recompute(ctx: Ctx, target_id: str, payload: MetricsRequest) -> dict:
    """重算并落库五个指标（同周期覆盖）。

    返回恒为 5 条：算不出来的那条返回 `insufficient` 与原因，而不是从列表里消失。
    前端少一张卡时，"没这个指标"和"这个指标算不出来"看起来一模一样。
    """
    ctx.require("draft")
    ctx.require_perm("competitor:draft")
    target = _target(ctx, target_id)
    results, own = competitor_service.recompute_metrics(
        ctx.session, ctx.clock, target, payload.period_start, payload.period_end
    )
    session = ctx.session
    items = competitor_service.ordered_metrics(
        session, target.id, payload.period_start, payload.period_end
    )
    return respond(
        ctx,
        {
            "target_id": target.id,
            "target_code": target.target_code,
            "marketplace": target.marketplace,
            "period": {
                "start": payload.period_start.isoformat(),
                "end": payload.period_end.isoformat(),
                "days": (payload.period_end - payload.period_start).days + 1,
            },
            "own": (
                {
                    "sku": own.sku,
                    "store_name": own.store_name,
                    "price": str(own.price),
                }
                if own
                else None
            ),
            "coverage": {
                "ok": len([item for item in results if item.status == metric_engine.STATUS_OK]),
                "insufficient": len(
                    [item for item in results if item.status == metric_engine.STATUS_INSUFFICIENT]
                ),
                "total": len(metric_engine.METRIC_KEYS),
            },
            **_quality(ctx, target, payload.period_start, payload.period_end),
            "metrics": items,
        },
    )


@router.get("/targets/{target_id}/metrics")
def read_metrics(
    ctx: Ctx,
    target_id: str,
    period_start: date = Query(),
    period_end: date = Query(),
) -> dict:
    """读已算好的指标，不发计算。未计算过的周期返回 5 条 `not-computed`。"""
    ctx.require_perm("competitor:read")
    target = _target(ctx, target_id)
    if (period_end - period_start).days + 1 > metric_engine.MAX_PERIOD_DAYS:
        raise invalid_argument(
            f"对比窗口不得超过 {metric_engine.MAX_PERIOD_DAYS} 天",
            max_days=metric_engine.MAX_PERIOD_DAYS,
        )
    items = competitor_service.ordered_metrics(ctx.session, target.id, period_start, period_end)
    # 自家价与覆盖度在 POST 里返回、GET 里漏了：面板默认走 GET，于是"自家价"
    # 那一栏永远是空——数字其实在 `price_gap.value.own_price` 里，但界面按
    # `own` 取值，两个形状不一致时前端只能显示 "—"，看起来像没绑上 SKU。
    own = competitor_service.own_listing(ctx.session, target.own_sku, target.marketplace)
    ok_count = len([item for item in items if item["status"] == metric_engine.STATUS_OK])
    return respond(
        ctx,
        {
            "target_id": target.id,
            "target_code": target.target_code,
            "marketplace": target.marketplace,
            "period": {"start": period_start.isoformat(), "end": period_end.isoformat()},
            "own": (
                {"sku": own.sku, "store_name": own.store_name, "price": str(own.price)} if own else None
            ),
            "coverage": {
                "ok": ok_count,
                "insufficient": len(items) - ok_count,
                "total": len(items),
            },
            **_quality(ctx, target, period_start, period_end),
            "metrics": items,
        },
    )


class DailyRebuildRequest(BaseModel):
    target_ids: list[str] | None = Field(
        default=None, description="要重算的竞品目标 id；留空表示全部"
    )


# 曲线默认看 30 天：与 `comp_collect_job.window_days` 的默认值一致，
# "采集补多长"和"面板看多长"用同一个数，少一个需要人记住的口径。
DEFAULT_SERIES_DAYS = 30


def _daily_payload(row: CompetitorDaily) -> dict:
    return daily_service.serialize(row)


@router.get("/targets/{target_id}/daily")
def read_daily(
    ctx: Ctx,
    target_id: str,
    start: date | None = Query(default=None, description="起始日（含），默认按最新数据倒推 30 天"),
    end: date | None = Query(default=None, description="结束日（含）"),
) -> dict:
    """逐日聚合曲线。**缺口不会被补点**：返回的行数少于区间天数，差额就是缺的那几天。

    区间默认取"最新有数据的那天往前 30 天"，而不是浏览器当天：演示库与 staging
    的数据常停在两周前，按今天算窗口会让整条曲线是空的，看起来像聚合坏了。
    这个口径与指标面板（`latest_capture`）一致，两处不能各取一套。
    """
    ctx.require_perm("competitor:read")
    target = _target(ctx, target_id)
    latest = ctx.session.scalar(
        select(func.max(CompetitorDaily.day)).where(CompetitorDaily.target_id == target.id)
    )
    end_day = end or latest or ctx.clock.now().date()
    start_day = start or (end_day - timedelta(days=DEFAULT_SERIES_DAYS - 1))
    rows = daily_service.load_series(ctx.session, target.id, start_day, end_day)
    return respond(
        ctx,
        {
            "target_id": target.id,
            "target_code": target.target_code,
            "marketplace": target.marketplace,
            "period": {"start": start_day.isoformat(), "end": end_day.isoformat()},
            "coverage": daily_service.coverage(rows, start_day, end_day),
            "items": [_daily_payload(row) for row in rows],
            # 没算过与算过但全空是两件事：前者要去点重算，后者要去查采集。
            "rebuilt": latest is not None,
        },
    )


@router.post("/daily/rebuild", dependencies=[Depends(require_any("competitor:draft"))])
def rebuild_daily(ctx: Ctx, payload: DailyRebuildRequest | None = None) -> dict:
    """重算日聚合（全部或指定几只）。整只覆盖，不追加。

    这是**修复入口**：采集作业写完快照会自己重算那几只，所以正常情况下不需要调它。
    它存在的理由是"算法改了口径"与"某只竞品的数据被作废后要重排"——这两件事都
    不该逼人去重跑一次会花配额的采集。
    """
    ctx.require("draft")
    ctx.require_perm("competitor:draft")
    result = daily_service.rebuild_all(
        ctx.session, ctx.clock, target_ids=(payload.target_ids if payload else None)
    )
    audit.record(
        ctx,
        "competitor_daily_rebuilt",
        {
            "target_ids": list(payload.target_ids or []) if payload else [],
            "targets": result["targets"],
            "days": result["days"],
            "deleted": result["deleted"],
            "failed": [item["target_code"] for item in result["failed"]],
        },
    )
    return respond(ctx, result)


@router.get("/pool")
def competitor_pool(
    ctx: Ctx,
    window: int = Query(default=pool_service.POOL_WINDOW_DAYS, ge=1, description="窗口天数"),
    marketplace: str | None = Query(default=None, description="站点过滤，如 US"),
    match_status: str = Query(
        default="confirmed", description="confirmed / pending / all，默认只排已确认的对手"
    ),
    limit: int = Query(default=pool_service.DEFAULT_LIMIT, ge=1, le=pool_service.MAX_LIMIT),
) -> dict:
    """竞品池排序：一次请求给出"今天先看谁"。

    只读，**不落表也不写审计**：排序是派生视图，同一份日表在同一个窗口上反复算必须
    得到同一个榜单；把它物化成一张表，就要为"日表重算后榜单过期"再造一套失效逻辑，
    而算一次的成本只是几百行内存里的加减。

    `items` 里每项都带 `parts` —— 这就是"分数可点开"：每项给原始物理量、得分、
    权重、贡献值与证据快照 id，页面点开某项能看到"价格动作 100 分 × 0.35 = 35 分，
    因为前半段中位价 28.60、后半段 25.60"。

    `unranked` 单独列，不是排在队尾：数据不足以判断的竞品被排到最后，看起来就像
    "它没什么威胁"，而事实是"还没看清"。
    """
    ctx.require_perm("competitor:read")
    return respond(
        ctx,
        pool_service.rank_pool(
            ctx.session,
            window_days=window,
            marketplace=marketplace,
            match_status=match_status,
            limit=limit,
        ),
    )


@router.get("/board")
def competitor_board(
    ctx: Ctx,
    window: int = Query(
        default=board_service.BOARD_WINDOW_DAYS, ge=1, description="榜单与曲线共用的窗口天数"
    ),
    marketplace: str | None = Query(default=None, description="站点过滤，如 US"),
    curve_limit: int = Query(
        default=board_service.DEFAULT_CURVE_LIMIT, ge=1, description="画几只榜首竞品的曲线（最多 10）"
    ),
) -> dict:
    """站内竞品看板：一次给四块的数据（§9.1）。

    只读、不落表、不写审计。`ranking` 与同参数 `/pool` 逐字段相等（复用同一个函数），
    `series` 是榜首几只的逐日点，`freshness` 回答"这张图能不能信"。
    缺口在库里没有行（§6.1），这里也不会补点——前端按日期补横轴刻度、缺口填 `null`，
    补的是刻度不是价格。
    """
    ctx.require_perm("competitor:read")
    payload = board_service.build_board(
        ctx.session, window_days=window, marketplace=marketplace, curve_limit=curve_limit
    )
    payload["generated_at"] = ctx.clock.now().isoformat()
    return respond(ctx, payload)


@router.post("/reports")
def create_report(ctx: Ctx, payload: ReportRequest) -> dict:
    """生成一份对标报告并落库。同周期重复生成是新增一版，不覆盖旧版。

    门禁不过会 422，此时报告不落库——注意指标可能已经算完，但事务整体回滚，
    所以"报告失败"不会留下半份数据。
    """
    ctx.require("draft")
    ctx.require_perm("competitor:draft")
    target = _target(ctx, payload.target_id)
    row = report_service.generate(
        ctx.session, ctx.clock, target, payload.period_start, payload.period_end
    )
    stats = row.payload_json.get("stats", {})
    audit.record(
        ctx,
        "competitor_report_generated",
        {
            "report_id": row.id,
            "target_id": target.id,
            "period_start": payload.period_start.isoformat(),
            "period_end": payload.period_end.isoformat(),
            "claims": stats.get("claims"),
            "verified_ratio": stats.get("verified_ratio"),
            "data_quality": row.payload_json.get("data_quality"),
        },
    )
    return respond(ctx, row.payload_json)


def _report_summary(row: CompetitorReport, version: int) -> dict:
    """列表里只放"够挑版本"的字段。

    整份 payload 含 5 条指标的完整证据（90 天窗口下能到几百个 id），列表页一次取
    20 版会把响应撑爆，而用户挑版本时只关心"哪一版、什么周期、几条结论有据"。
    """
    payload = row.payload_json or {}
    stats = payload.get("stats") or {}
    return {
        "report_id": row.id,
        "version": version,
        "period": payload.get("period")
        or {"start": row.period_start.isoformat(), "end": row.period_end.isoformat()},
        "generated_at": row.generated_at.isoformat(),
        "degraded": bool(row.degraded),
        "wording": payload.get("wording"),
        "coverage": payload.get("coverage") or {},
        "data_quality": payload.get("data_quality"),
        "claims": stats.get("claims"),
        "verified_ratio": stats.get("verified_ratio"),
    }


@router.get("/reports")
def list_reports(
    ctx: Ctx,
    target_id: str = Query(description="竞品目标 id"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """报告历史：某个目标的**全部版本**，最新在前。

    同周期可以有多版（换了数据、改了口径），所以这里不按周期去重。`version`
    按生成先后从 1 递增，翻页时用 `total - offset - index` 算，不会因为分页把
    版本号算重。
    """
    ctx.require_perm("competitor:read")
    target = _target(ctx, target_id)
    rows, total = report_service.history(ctx.session, target.id, limit=limit, offset=offset)
    return respond(
        ctx,
        {
            "target_id": target.id,
            "items": [
                _report_summary(row, total - offset - index) for index, row in enumerate(rows)
            ],
            "total": total,
            "limit": limit,
            "offset": offset,
        },
    )


@router.get("/reports/{report_id}")
def read_report(ctx: Ctx, report_id: str) -> dict:
    """回放某一版报告。payload 是当时算出来的原文，不重算、不按今天的口径修订。

    重算会让"上周给采购看的那份"变成另一份内容，而对面的 PDF 不会跟着变。
    """
    ctx.require_perm("competitor:read")
    row = report_service.load(ctx.session, report_id)
    if row is None:
        raise not_found("竞品报告", report_id)
    payload = dict(row.payload_json or {})
    # 早期写入的 payload 里已有 report_id（生成时就带上了），这里只兜底
    payload.setdefault("report_id", row.id)
    return respond(ctx, payload)


# ---- 采集作业（P1b-2）------------------------------------------------------
#
# 这一组接口回答两个问题：**这批数据是谁在什么时候去抓的**（作业定义），
# 以及**上一轮到底抓成了什么**（运行流水）。两件事分表、分端点，不合并成
# 一个"采集状态"——前者是人配的，后者是机器跑出来的，混淆之后
# "为什么今天没跑"会永远查不清（是没配、被停用、还是跑了但失败）。


class CollectJobRequest(BaseModel):
    name: str = Field(default="", description="作业名，面板上显示")
    target_codes: list[str] = Field(
        default_factory=list,
        description="要抓的竞品编码；留空 = 全部已确认（confirmed）的竞品",
    )
    window_days: int = Field(default=30, ge=1, le=3650, description="每次补多少天的历史")
    interval_hours: int = Field(default=24, ge=1, le=720, description="多久跑一次")
    collector: str = Field(default="", description="采集器名；留空用配置里第一个可定时的")
    active: bool = Field(default=True, description="停用后调度不再认领")


class CollectJobPatch(BaseModel):
    name: str | None = None
    target_codes: list[str] | None = None
    window_days: int | None = Field(default=None, ge=1, le=3650)
    interval_hours: int | None = Field(default=None, ge=1, le=720)
    collector: str | None = None
    active: bool | None = None


def _collect_job(ctx: Ctx, job_id: str) -> CompetitorCollectJob:
    row = ctx.session.get(CompetitorCollectJob, job_id)
    if row is None:
        raise not_found("采集作业", job_id)
    return row


@router.get("/collectors")
def list_collectors(ctx: Ctx) -> dict:
    """采集器探活。**未启用的也列出来**，"有能力但没开"与"没这个能力"是两种结论。

    不返回任何凭据内容，只返回"配好没配好"与一句人话。
    """
    ctx.require_perm("competitor:read")
    health = registry.probe_all()
    return respond(
        ctx,
        {
            "items": [
                {
                    "name": item.name,
                    "status": item.status,
                    "detail": item.detail,
                    "requires_network": item.requires_network,
                    "usable": item.usable,
                }
                for item in health
            ],
            "configured": list(registry.configured()),
        },
    )


@router.post("/collect-jobs", dependencies=[Depends(require_any("competitor:draft"))])
def create_collect_job(payload: CollectJobRequest, ctx: Ctx) -> dict:
    """新建采集作业。**不会立刻跑**：建完先看一眼到期时间，避免误建一个马上开抓的作业。"""
    now = ctx.clock.now()
    job = CompetitorCollectJob(
        id=ulid(),
        job_no=jobs.job_next_code(ctx.session, now),
        name=payload.name.strip(),
        target_codes=[code.strip() for code in payload.target_codes if code.strip()],
        window_days=payload.window_days,
        interval_hours=payload.interval_hours,
        collector=payload.collector.strip(),
        active=payload.active,
        last_status="",
        created_at=now,
        updated_at=now,
    )
    ctx.session.add(job)
    ctx.session.flush()
    audit.record(
        ctx,
        "competitor_collect_job_created",
        {
            "job_no": job.job_no,
            "name": job.name,
            "target_codes": list(job.target_codes or []),
            "window_days": job.window_days,
            "interval_hours": job.interval_hours,
            "collector": job.collector,
        },
    )
    return respond(ctx, jobs.serialize_job(job, now))


@router.get("/collect-jobs")
def list_collect_jobs(ctx: Ctx) -> dict:
    """作业列表。`due` 与 `next_run_at` 由调度用的同一个判定函数算出。"""
    ctx.require_perm("competitor:read")
    now = ctx.clock.now()
    return respond(ctx, {"items": jobs.list_jobs(ctx.session, now), "checked_at": now.isoformat()})


@router.patch("/collect-jobs/{job_id}", dependencies=[Depends(require_any("competitor:draft"))])
def update_collect_job(job_id: str, payload: CollectJobPatch, ctx: Ctx) -> dict:
    """改作业。只改传了的字段——`exclude_unset` 是必须的，否则"只改间隔"
    会把没传的 `window_days` 一起重置成默认 30。"""
    job = _collect_job(ctx, job_id)
    changes = payload.model_dump(exclude_unset=True)
    before = {
        "name": job.name,
        "target_codes": list(job.target_codes or []),
        "window_days": job.window_days,
        "interval_hours": job.interval_hours,
        "collector": job.collector,
        "active": job.active,
    }
    for field, value in changes.items():
        if field == "target_codes":
            job.target_codes = [str(code).strip() for code in (value or []) if str(code).strip()]
        elif field == "name":
            job.name = str(value).strip()
        elif field == "collector":
            job.collector = str(value).strip()
        else:
            setattr(job, field, value)
    job.updated_at = ctx.clock.now()
    ctx.session.flush()
    audit.record(
        ctx,
        "competitor_collect_job_updated",
        {
            "job_no": job.job_no,
            "before": before,
            "after": {
                "name": job.name,
                "target_codes": list(job.target_codes or []),
                "window_days": job.window_days,
                "interval_hours": job.interval_hours,
                "collector": job.collector,
                "active": job.active,
            },
        },
    )
    return respond(ctx, jobs.serialize_job(job, ctx.clock.now()))


@router.post(
    "/collect-jobs/{job_id}/run", dependencies=[Depends(require_any("competitor:draft"))]
)
def run_collect_job(job_id: str, ctx: Ctx) -> dict:
    """立刻跑一次。

    **为什么它必须存在**：调度线程默认是关的（多 worker 部署时每个进程各跑一份
    会把同一只竞品抓 N 次），关掉之后总得有个"现在就跑"的入口；
    顺带它让"这套配置到底通不通"变成当场可验的事，而不是等下一个整点。

    正在跑时返回 409 而不是再开一轮：两轮并行写同一批快照，唯一索引会让其中一轮
    整只竞品失败，而失败原因看起来像"数据源出问题"。
    """
    job = _collect_job(ctx, job_id)
    if job.id in jobs.running_job_ids(ctx.session, ctx.clock.now()):
        raise state_conflict(
            f"{job.job_no} 上一次运行还没结束，等它跑完再点",
            job_no=job.job_no,
        )
    summary = jobs.run_job(
        ctx.session,
        ctx.clock,
        ctx.settings,
        job,
        trigger="manual",
        actor=ctx.actor,
        request_id=ctx.trace_id,
        on_run=lambda target_job, run: audit.record(
            ctx,
            "competitor_collect_run",
            {
                "job_no": target_job.job_no,
                "run_no": run["run_no"],
                "trigger": run["trigger"],
                "status": run["status"],
                "targets_total": run["targets_total"],
                "snapshots_new": run["snapshots_new"],
                "snapshots_existing": run["snapshots_existing"],
                "error": run["error"],
            },
        ),
    )
    return respond(ctx, {**summary, "job": jobs.serialize_job(job, ctx.clock.now())})


@router.get("/collect-jobs/{job_id}/runs")
def list_collect_runs(
    job_id: str, ctx: Ctx, limit: int = Query(default=20, ge=1, le=100)
) -> dict:
    """运行流水。`snapshots_new` 与 `snapshots_existing` 相等说明这一轮什么都没补上——
    那是"白跑一次"，与"抓失败"是两种不同的浪费。"""
    ctx.require_perm("competitor:read")
    job = _collect_job(ctx, job_id)
    return respond(ctx, {"job_no": job.job_no, "items": jobs.list_runs(ctx.session, job, limit=limit)})


@router.get("/collect-runs/{run_no}")
def read_collect_run(run_no: str, ctx: Ctx) -> dict:
    """单次运行的逐目标明细：哪只抓成了、哪只缺几天、哪只被跳过及原因。"""
    ctx.require_perm("competitor:read")
    run = ctx.session.scalars(
        select(CompetitorCollectRun).where(CompetitorCollectRun.run_no == run_no)
    ).first()
    if run is None:
        raise not_found("采集运行", run_no)
    job = ctx.session.get(CompetitorCollectJob, run.job_id)
    return respond(
        ctx,
        {
            **jobs.serialize_run(run),
            "job_no": job.job_no if job else None,
            "items": jobs.list_items(ctx.session, run),
        },
    )
