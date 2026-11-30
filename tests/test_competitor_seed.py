"""CA-09：演示基线装得进库，面板要用的接口一打开就有数据。

这组用例守的不是"数据长得对"，而是三件会在演示现场立刻穿帮的事：

1. `--dataset all` 装不进竞品 → 新环境首屏没有竞品可看；
2. 报告算出来是空的（自家 listing 还没上架就跑 `price_gap`）→ 界面上"算不出来"；
3. 重置两次得到不同的曲线 → 截图与复述对不上。

接口断言全部走 HTTP：`/competitors/*` 的 403、422 与封套只有经过路由层才成立。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from mock.world import loader

# 刻意不用测试里常见的 B0COMP00xx：`test_competitor_flow.py` 与
# `test_competitor_report.py` 各自用那个编码造数据，种子撞上会在唯一键上互相打脸。
CONFIRMED_A = "B0K7T2Q9M1"
CONFIRMED_B = "B0L3W8N5R2"
PENDING = "B0M9C4X6T3"


@pytest.fixture(scope="module")
def seeded(client):
    """整份演示基线装一次。模块内只读，测试之间不会互相污染。"""
    response = client.post("/api/v1/mock/reset", json={"dataset": "all"})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _targets(client, **params) -> list[dict]:
    response = client.get("/api/v1/competitors/targets", params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def _target(client, code: str) -> dict:
    for item in _targets(client):
        if item["target_code"] == code:
            return item
    raise AssertionError(f"种子数据里没有 {code}")


def _window(target: dict, days: int) -> tuple[str, str]:
    end = date.fromisoformat(target["latest_capture"])
    return (end - timedelta(days=days - 1)).isoformat(), end.isoformat()


def _metrics(client, target: dict, days: int) -> dict:
    start, end = _window(target, days)
    response = client.get(
        f"/api/v1/competitors/targets/{target['id']}/metrics",
        params={"period_start": start, "period_end": end},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_available_datasets_cover_competitor_and_skip_policies():
    """`--dataset all` 必须带上竞品，且不能把 policies 当成数据集。"""
    names = loader.available_datasets()
    assert "competitor_v1" in names
    assert "policies" not in names


def test_seed_all_puts_competitor_last(seeded):
    """竞品排在装载队尾：它的报告要读自家 listing，而 listing 由 SKU 世界的种子建。"""
    loaded = seeded["datasets"]
    assert loaded[-1]["dataset"] == "competitor_v1"
    assert loaded[-1]["competitor_targets"] == 3
    # 60 + 60 + 59：第一只刻意缺一天
    assert loaded[-1]["competitor_snapshots"] == 179


def test_targets_have_data_and_match_status(seeded, client):
    items = {item["target_code"]: item for item in _targets(client)}
    assert set(items) == {CONFIRMED_A, CONFIRMED_B, PENDING}
    assert items[CONFIRMED_A]["match_status"] == "confirmed"
    assert items[CONFIRMED_B]["own_sku"] == "SKU-B"
    assert items[PENDING]["match_status"] == "pending"
    assert items[PENDING]["own_sku"] is None
    assert items[CONFIRMED_A]["snapshot_days"] == 59
    assert items[CONFIRMED_B]["snapshot_days"] == 60
    # 三只都录到同一天，面板的窗口终点才有可比性
    assert len({item["latest_capture"] for item in items.values()}) == 1


def test_panel_default_window_is_computed(seeded, client):
    """面板默认 30 天窗口一打开就有五个指标——不是 5 条 not-computed。"""
    target = _target(client, CONFIRMED_A)
    data = _metrics(client, target, 30)
    assert data["data_quality"] == "clean"
    assert [item["status"] for item in data["metrics"]] == ["ok"] * 5
    keys = {item["key"]: item for item in data["metrics"]}
    # 自家价必须取到：取不到说明报告是在 listing 建好之前生成的
    assert keys["price_gap"]["value"]["own_price"] == 48.1
    assert keys["price_gap"]["value"]["gap"] > 0


def test_missing_day_is_not_interpolated(seeded, client):
    """缺的那天就是缺：60 天窗口只有 59 个有效样本，没有补出第 60 个。"""
    target = _target(client, CONFIRMED_A)
    data = _metrics(client, target, 60)
    band = {item["key"]: item for item in data["metrics"]}["price_band"]
    assert band["value"]["sample_days"] == 59


def test_review_reset_is_reported_not_negative(seeded, client):
    """评论数被重置时是 `ok` + 原因，delta 归零，不是一个负数。"""
    target = _target(client, CONFIRMED_B)
    data = _metrics(client, target, 60)
    velocity = {item["key"]: item for item in data["metrics"]}["review_velocity"]
    assert velocity["status"] == "ok"
    assert velocity["reason"] == "review-count-decreased"
    assert velocity["value"]["delta"] == 0


def test_pending_target_surfaces_price_jump(seeded, client):
    """未确认的竞品不能出指标，但录入疑点要能看见——否则没人知道该不该确认它。"""
    target = _target(client, PENDING)
    data = _metrics(client, target, 60)
    assert data["data_quality"] == "suspect"
    assert [item["code"] for item in data["data_warnings"]] == ["price-jump"]


def test_pending_target_cannot_be_reported(seeded, client):
    target = _target(client, PENDING)
    start, end = _window(target, 30)
    response = client.post(
        f"/api/v1/competitors/targets/{target['id']}/metrics",
        json={"period_start": start, "period_end": end},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"]["rule"] == "COMP-TARGET-UNCONFIRMED"


def test_seeded_reports_are_ready_to_read(seeded, client):
    """每个已确认竞品两版报告（60 天 + 面板默认的 30 天），且全部通过门禁。"""
    target = _target(client, CONFIRMED_A)
    listing = client.get(
        "/api/v1/competitors/reports", params={"target_id": target["id"], "limit": 100}
    )
    assert listing.status_code == 200, listing.text
    data = listing.json()["data"]
    assert data["total"] == 2
    # 最新一版是 30 天窗口（种子按"先长后短"生成）
    latest = data["items"][0]
    period = (
        date.fromisoformat(latest["period"]["end"]) - date.fromisoformat(latest["period"]["start"])
    ).days + 1
    assert period == 30

    detail = client.get(f"/api/v1/competitors/reports/{latest['report_id']}")
    assert detail.status_code == 200, detail.text
    payload = detail.json()["data"]
    assert payload["degraded"] is False
    assert payload["coverage"] == {"ok": 5, "insufficient": 0, "total": 5}
    assert {claim["confidence"] for claim in payload["claims"]} == {"verified"}


def test_report_evidence_can_be_traced_back(seeded, client):
    """报告里的每个数字都能点回快照：证据 id 必须仍能取到，且条数对得上。"""
    target = _target(client, CONFIRMED_A)
    reports = client.get("/api/v1/competitors/reports", params={"target_id": target["id"]}).json()["data"]
    payload = client.get(f"/api/v1/competitors/reports/{reports['items'][0]['report_id']}").json()["data"]
    evidence = payload["claims"][1]["evidence_ids"]
    raw = [item.split(":", 1)[1] for item in evidence]
    response = client.get(
        "/api/v1/competitors/snapshots",
        params={"target_id": target["id"], "ids": ",".join(raw)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["total"] == len(raw)


def test_reset_is_reproducible(client, reset):
    """同一个数据集重置两次，快照序列逐条相同（固定 seed 的意义就在这里）。

    放在文件最后：它会清掉模块夹具装好的状态。**收尾必须复位回 `all`**——
    只清不复位的话，共享的 session 级 `client` 库就停在"只有竞品、没有在售
    Listing"的世界里；`test_catalog_ops.py` 里那几个"取第一条在售 Listing"的
    用例会拿空列表取 `[0]` 报 IndexError。默认字母序下 catalog_ops 排在
    competitor 前面，所以这个问题只有单独指定顺序跑才会露出来。

    为什么不能复位成 `sku_a_v1`：单数据集重置**只装数据集、不跑演示基线**，
    `chain_seed`（建 Listing 的那一步）只在 `all` 分支里，复位成单个数据集
    照样没有在售 Listing。`all` 大约 2 秒，且与启动时的种子状态完全一致。
    """

    def series() -> list[tuple]:
        response = client.post("/api/v1/mock/reset", json={"dataset": "competitor_v1"})
        assert response.status_code == 200, response.text
        target = _target(client, CONFIRMED_A)
        rows = client.get(
            "/api/v1/competitors/snapshots",
            params={"target_id": target["id"], "limit": 365},
        ).json()["data"]["items"]
        return [(row["capture_date"], row["price"], row["review_count"]) for row in rows]

    assert series() == series()

    # 复原演示基线（含 Listing / 财务 / FBA 各块），后续用例照常跑
    reset("all")
