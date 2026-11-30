"""报告历史与按需取数：面板「全部历史」这条路径的接口契约。

面板要的不是"最新一份报告"，而是**这个竞品目标历来出过的所有版本**，并且能
点开任意一版、任意一条结论的证据。所以这里的断言围绕三件事：
1. 版本号与翻页稳定（同周期多版不能被折叠成一条）；
2. 回放的是当时那份原文（不重算，否则"上周给采购看的结论"会变）；
3. 证据按 id 精确取，不被"最近 N 条"截断。
"""

from __future__ import annotations

from datetime import timedelta

from tests.test_competitor_report import (
    START,
    _listing_csv,
    _prepare,
    _report,
    _snapshot_csv,
    _target_id,
    _upload,
)


def _history(client, target_id: str, **params):
    query = {"target_id": target_id, **params}
    return client.get("/api/v1/competitors/reports", params=query)


def test_history_returns_every_version_newest_first(client, reset):
    target_id = _prepare(client, reset)
    first = _report(client, target_id).json()["data"]
    second = _report(client, target_id).json()["data"]
    assert first["report_id"] != second["report_id"]

    body = _history(client, target_id).json()["data"]
    assert body["total"] == 2
    # 最新一版版本号最大，且列表第一位就是它
    assert [item["version"] for item in body["items"]] == [2, 1]
    assert body["items"][0]["report_id"] == second["report_id"]
    assert body["items"][1]["report_id"] == first["report_id"]


def test_history_version_numbers_survive_pagination(client, reset):
    target_id = _prepare(client, reset)
    for _ in range(3):
        assert _report(client, target_id).status_code == 200

    page_one = _history(client, target_id, limit=2).json()["data"]
    assert [item["version"] for item in page_one["items"]] == [3, 2]
    assert page_one["total"] == 3

    page_two = _history(client, target_id, limit=2, offset=2).json()["data"]
    # 版本号由 total - offset - index 推出来，翻页不会把第 3 版算成第 1 版
    assert [item["version"] for item in page_two["items"]] == [1]


def test_history_summary_carries_selection_fields(client, reset):
    target_id = _prepare(client, reset)
    assert _report(client, target_id).status_code == 200

    item = _history(client, target_id).json()["data"]["items"][0]
    assert item["period"]["start"] == START.isoformat()
    assert item["coverage"] == {"ok": 5, "insufficient": 0, "total": 5}
    assert item["data_quality"] == "clean"
    assert item["claims"] == 5
    assert item["verified_ratio"] == 1.0
    # 摘要里不该夹带完整指标：90 天窗口下每条指标都会带几十个证据 id
    assert "metrics" not in item


def test_replay_returns_the_original_payload(client, reset):
    target_id = _prepare(client, reset)
    created = _report(client, target_id).json()["data"]

    replayed = client.get(f"/api/v1/competitors/reports/{created['report_id']}")
    assert replayed.status_code == 200
    body = replayed.json()["data"]
    assert body["report_id"] == created["report_id"]
    assert body["claims"] == created["claims"]
    assert body["metrics"] == created["metrics"]
    assert body["period"] == created["period"]


def test_unknown_report_is_404(client, reset):
    _prepare(client, reset)
    response = client.get("/api/v1/competitors/reports/NOT-A-REPORT")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "WH-404-NOT_FOUND"


def test_history_of_unknown_target_is_404(client, reset):
    _prepare(client, reset)
    response = _history(client, "NOT-A-TARGET")
    assert response.status_code == 404


def test_targets_can_be_filtered_by_own_sku(client, reset):
    target_id = _prepare(client, reset)

    matched = client.get("/api/v1/competitors/targets", params={"own_sku": "SKU-A"}).json()["data"]
    assert [item["id"] for item in matched["items"]] == [target_id]

    # 大小写不同不算命中：own_sku 与 Listing.sku 都是精确匹配，这里擅自归一
    # 会让"确认时写小写"的目标永远查不出来
    missed = client.get("/api/v1/competitors/targets", params={"own_sku": "SKU-B"}).json()["data"]
    assert missed["items"] == []


def test_snapshot_ids_lookup_ignores_limit(client, reset):
    target_id = _prepare(client, reset, days=10)
    period = {"period_start": START.isoformat(), "period_end": (START + timedelta(days=9)).isoformat()}
    # 先算一次指标：GET 只读已算好的行，没算过时返回的是 not-computed（证据为空）
    metrics = client.post(f"/api/v1/competitors/targets/{target_id}/metrics", json=period).json()["data"]
    band = next(item for item in metrics["metrics"] if item["key"] == "price_band")
    ids = [item.split(":", 1)[1] for item in band["evidence_ids"][:3]]
    assert len(ids) == 3

    body = client.get(
        "/api/v1/competitors/snapshots",
        params={"target_id": target_id, "ids": ",".join(ids), "limit": 1},
    ).json()["data"]
    # limit=1 被忽略：证据指向哪天就是哪天，截断了抽屉会显示"没有证据"
    assert body["total"] == 3
    assert {item["id"] for item in body["items"]} == set(ids)
    assert all("capture_date" in item and "price" in item for item in body["items"])


def test_too_many_evidence_ids_is_rejected(client, reset):
    target_id = _prepare(client, reset)
    response = client.get(
        "/api/v1/competitors/snapshots",
        params={"target_id": target_id, "ids": ",".join(f"S{index}" for index in range(200))},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"


def test_history_needs_confirmed_target_only_for_reports(client, reset):
    """未确认的目标也能查历史（历史为空），但生成报告仍被拒。

    分开断言是刻意的：面板在没有 confirmed 目标时要显示引导，而不是 403/422 一片红。
    """
    reset()
    assert _upload(client, "listings", _listing_csv()).status_code == 200
    assert _upload(client, "competitor_snapshots", _snapshot_csv()).status_code == 200
    target_id = _target_id(client)

    body = _history(client, target_id).json()["data"]
    assert body["total"] == 0 and body["items"] == []

    rejected = _report(client, target_id)
    assert rejected.status_code == 422
