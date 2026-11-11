"""A6 销量变化诊断：分母口径、排除表、只读约束。

这个文件最想守住的三件事：

1. **分母口径是写死的，不提供选项。** SKU 上架前的日子不计入分母（否则凭空造出跌幅），
   上架后没有销售记录的日子计入且按 0 算（否则断货期间看起来业绩更好）。
   这两条一旦被"优化"掉，所有 SKU 的跌幅都会变，而且变得更乐观。
2. **它真的不动商品。** 不是靠"我们没写"，而是跑完之后比对价格、Listing 状态、
   库存快照与销售记录行数。
3. **判不了的事必须写"判不了"。** 库存流水反推不出每日可售、全库没有曝光数据，
   这两件事是结构性空白，不是"暂时没接"。
"""

from __future__ import annotations

from datetime import date

import pytest

from core.calc.sales import (
    WindowStat,
    exclusion_table,
    promotion_uplift,
    window_compare,
)


@pytest.fixture(scope="module")
def ops(client):
    """全量重置：`reset(all)` 自带商品与运营种子（平台订单、调价队列、Listing）。

    这一步曾经要手动补 `catalog_ops_seed`——reset 的 all 分支漏了它，
    缺了的话「调价是否落地」「退款率」两整块会静默变成"没有这回事"，
    比报错更难发现。已在 reset 里补齐，这里只做重置。
    """
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200, response.text
    return client


def _window(label: str, start: str, end: str, qty: int, days: int, covered: int | None = None) -> WindowStat:
    return WindowStat(
        label=label,
        start=date.fromisoformat(start),
        end=date.fromisoformat(end),
        qty=qty,
        days=days,
        covered_days=days if covered is None else covered,
        first_record=date.fromisoformat(start),
    )


def _facts(**overrides) -> dict:
    base = {
        "near": {"avg_daily": 8.0, "days": 7, "covered_days": 7, "start": "2026-09-28"},
        "far": {"avg_daily": 10.0, "days": 7, "covered_days": 7, "start": "2026-09-21"},
        "delta_daily": -2.0,
        "change_rate": -0.2,
        "listing": {"status": "live", "store": "Amazon-US-主店"},
        "price": {"status": "pending", "task_no": "PC-1", "listing_price": 30.0},
        "promotion": {
            "near_days_covered": 0,
            "far_days_covered": 0,
            "observed_uplift": None,
            "planned_uplift": None,
            "met": None,
            "decaying": False,
        },
        "stock": {"receipts": 1, "scraps": 0, "transfers": 0, "current_qty": 120},
        "refund": {"near_rate": 0.02, "far_rate": 0.02, "delta_pp": 0.0, "near_orders": 10, "far_orders": 10},
        "data": {"near_days": 7, "far_days": 7, "first_record": "2026-09-05"},
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 计算契约
# ---------------------------------------------------------------------------


def test_window_compare_uses_elapsed_days_not_calendar():
    """分母是计入天数。SKU 中途上架时，上架前那几天不能算进分母。"""
    near = _window("近 7 天", "2026-09-28", "2026-10-04", qty=70, days=7)
    far = _window("前 7 天", "2026-09-21", "2026-09-27", qty=50, days=5)  # 上架晚，只计 5 天
    result = window_compare(near, far)
    assert result.near["avg_daily"] == 10.0
    assert result.far["avg_daily"] == 10.0
    assert result.delta_daily == 0.0
    assert result.direction == "flat"


def test_blank_days_after_first_record_still_count_as_zero():
    """上架后没有销售记录的日子要计入分母（按 0 算），不能只按有记录的天数算。

    否则断货 3 天的 SKU 会算成"日均没变"——那正是最需要被看见的情况。
    """
    near = _window("近 7 天", "2026-09-28", "2026-10-04", qty=40, days=7, covered=4)
    far = _window("前 7 天", "2026-09-21", "2026-09-27", qty=70, days=7, covered=7)
    result = window_compare(near, far)
    # 40/7 ≈ 5.71，不是 40/4 = 10
    assert result.near["avg_daily"] == pytest.approx(5.7143, abs=1e-4)
    assert result.change_rate == pytest.approx(-0.4286, abs=1e-4)


def test_tiny_baseline_gives_delta_without_rate():
    """基期日均不足 1 件时只给差额，不给比例：0.2 → 1.2 会被算成 +500%。"""
    near = _window("近 7 天", "2026-09-28", "2026-10-04", qty=8, days=7)
    far = _window("前 7 天", "2026-09-21", "2026-09-27", qty=1, days=7)
    result = window_compare(near, far)
    assert result.delta_daily is not None
    assert result.change_rate is None


def test_promotion_uplift_exposes_decay_behind_a_healthy_average():
    """均值达标但逐日衰减，必须能看出来——这是整个诊断存在的理由。

    均值 2.4 倍正好压在计划值上；逐日是 3.0 → 1.8，说明第一天的效果已经过去。
    只报均值会得出"活动符合预期"。
    """
    daily = [
        (date(2026, 10, 1), 30),
        (date(2026, 10, 2), 24),
        (date(2026, 10, 3), 20),
        (date(2026, 10, 4), 18),
    ]
    result = promotion_uplift(10.0, 7, daily, 2.4, sku="SKU-E")
    assert result.observed_uplift == pytest.approx(2.3, abs=1e-4)
    assert result.first_uplift == 3.0
    assert result.last_uplift == 1.8
    assert result.decay_ratio == pytest.approx(0.6, abs=1e-4)
    assert result.decaying is True


def test_promotion_uplift_without_baseline_is_insufficient_not_zero():
    """活动前没有样本时给 insufficient，不能默认 1 倍或 0 倍。"""
    result = promotion_uplift(None, 0, [(date(2026, 10, 1), 30)], 2.0, sku="SKU-A")
    assert result.verdict == "insufficient"
    assert result.observed_uplift is None
    assert result.met is None


def test_exclusion_table_reports_overlap_instead_of_faking_a_split():
    """能解释的量超过实际变化时，标 overlap，不把差额抹平。

    两个因素各能解释 5 件/天、实际只跌 2 件/天，说明它们重叠。
    这时候"每项解释了 50%"是错的说法，唯一正确的说法是"这是上界"。
    """
    facts = _facts(
        delta_daily=-2.0,
        near={"avg_daily": 8.0, "days": 7, "covered_days": 7, "start": "2026-09-28"},
        far={"avg_daily": 10.0, "days": 7, "covered_days": 7, "start": "2026-09-21"},
        listing={"status": "paused", "store": "Walmart-US"},
    )
    facts["promotion"] = {
        "near_days_covered": 0,
        "far_days_covered": 7,
        "observed_uplift": 2.0,
        "planned_uplift": 2.0,
        "met": True,
        "decaying": False,
    }
    result = exclusion_table(facts)
    assert result.overlap is True
    assert result.unexplained_daily is not None
    assert "超过实际变化" in result.summary


def test_exclusion_table_marks_stockout_as_unable():
    """缺货维度永远给 unable，并且说清为什么——不能悄悄给一个天数。"""
    result = exclusion_table(_facts())
    stockout = next(item for item in result.items if item.code == "STOCKOUT")
    assert stockout.verdict == "unable"
    assert stockout.explained_daily is None
    assert "批次级快照" in stockout.detail


def test_paused_listing_that_still_sells_is_a_consistency_alert():
    """状态说不在售、销量却没掉，这不是下跌的原因，是状态与事实对不上。"""
    result = exclusion_table(
        _facts(
            delta_daily=0.5,
            change_rate=0.05,
            near={"avg_daily": 11.0, "days": 7, "covered_days": 7, "start": "2026-09-28"},
            far={"avg_daily": 10.5, "days": 7, "covered_days": 7, "start": "2026-09-21"},
            listing={"status": "paused", "store": "Walmart-US"},
        )
    )
    item = next(entry for entry in result.items if entry.code == "LISTING_NOT_LIVE")
    assert item.kind == "consistency"
    assert item.verdict == "confirmed"
    assert "仍有出货" in item.label


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------


def _run(ops, sku: str = "SKU-D", window_days: int = 7):
    return ops.post(
        "/api/v1/agents/sales_diagnosis/run",
        json={"input": {"sku": sku, "window_days": window_days}},
    )


def test_agent_returns_seven_sections(ops, run_agent):
    data = run_agent("sales_diagnosis", {"sku": "SKU-D"})["data"]
    assert data["agent"] == "sales_diagnosis"
    assert data["conclusion"]
    assert data["evidence"]
    assert data["hypotheses"]
    assert data["risks_and_gaps"]
    assert data["human_confirm"]
    # 排除项要出现在 extra 里，前端据此展示"已排除"
    assert any(item["verdict"] == "ruled_out" for item in data["extra"]["items"])
    # 判不了的事必须以 unable 出现，且不是"没算"
    unable = [item for item in data["extra"]["items"] if item["verdict"] == "unable"]
    assert any(item["code"] == "STOCKOUT" for item in unable)


def test_agent_says_it_cannot_judge_demand(ops, run_agent):
    """结论里必须出现"判断不了/判不了"，并且指向缺失的数据而不是编原因。"""
    data = run_agent("sales_diagnosis", {"sku": "SKU-D"})["data"]
    text = data["conclusion"]
    assert "判断不了" in text or "判不了" in text
    assert "曝光" in text


def test_agent_does_not_touch_goods(ops, run_agent):
    """只读指纹：跑前跑后价格、Listing 状态、销售记录行数完全一致。"""
    from sqlalchemy import func, select

    from core.db.models import InventorySnapshotLine, Listing, PriceChangeTask, SalesDaily
    from core.db.session import get_session

    def fingerprint():
        with get_session() as session:
            listings = sorted(
                (row.sku, str(row.price), row.status, row.sync_status)
                for row in session.execute(select(Listing)).scalars()
            )
            tasks = sorted(
                (row.task_no, row.status, str(row.target_price))
                for row in session.execute(select(PriceChangeTask)).scalars()
            )
            daily = session.execute(select(func.count()).select_from(SalesDaily)).scalar_one()
            available = session.execute(
                select(func.coalesce(func.sum(InventorySnapshotLine.available_qty), 0))
            ).scalar_one()
        return {"listings": listings, "tasks": tasks, "daily_rows": daily, "available": int(available)}

    before = fingerprint()
    run_agent("sales_diagnosis", {"sku": "SKU-D"})
    assert fingerprint() == before


def test_agent_tools_are_all_read_only(ops):
    """白名单里不能出现 action 类工具。"""
    from core.tools.registry import TOOLS

    for name in (
        "list_sku_sales",
        "get_sales_window",
        "get_promotion_state",
        "get_listing_price_state",
        "get_stock_movement",
        "get_refund_window",
        "calc_sales_diagnosis",
    ):
        spec = TOOLS[name]
        assert spec.type in {"query", "calc"}, name
        assert spec.read_only is True, name


def test_agent_evidence_rows_are_resolvable(ops, run_agent):
    """证据要能反查到真实行，不能只写一句"见同名接口"。"""
    data = run_agent("sales_diagnosis", {"sku": "SKU-E"})["data"]
    assert any(item["source_table"] == "sales_daily" for item in data["evidence"])
    resolved = 0
    for item in data["evidence"]:
        response = ops.get(f"/api/v1/evidence/{item['id']}")
        assert response.status_code == 200, response.text
        source = response.json()["data"]["source"]
        assert source["row"], f"证据 {item['id']} 的源行查不到（{source['table']}/{source['pk']}）"
        if source["table"] in {"sales_daily", "promotion_plan", "price_change_task", "listing", "inventory_ledger"}:
            resolved += 1
    assert resolved >= 3, "运营证据至少要有三条能落到运营表"


def test_agent_requires_sales_run_permission(ops, as_role):
    """没有 sales:run 的角色不能跑（客服能看退货，但不能看销量诊断）。"""
    as_role("cs_agent")
    response = _run(ops, "SKU-D")
    assert response.status_code == 403, response.text


def test_ops_specialist_can_run_it(ops, as_role):
    as_role("ops_specialist")
    response = _run(ops, "SKU-D")
    assert response.status_code == 200, response.text
