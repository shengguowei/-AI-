"""竞品域端到端：CSV 导入 → 人工确认 → 指标。

这里刻意走 HTTP 而不是直接调 service：CA-02 的关键断言（撞键整批回滚、401/403
不留痕、错误封套里的 rule）只有经过路由层才成立。纯函数层的行为在
`test_competitor_metrics.py` 里单独验证。
"""

from __future__ import annotations

from datetime import date, timedelta

HEADER = (
    "target_code,marketplace,capture_date,price,currency,review_count,"
    "rating,bsr,image_count,has_video,has_aplus,title_len,note"
)

LISTING_CSV = (
    "sku,store_name,marketplace,msku,asin,title_en,price,currency,status\n"
    "SKU-A,US-Store-01,US,,,Demo listing,21.99,USD,live\n"
)

TARGET = "B0COMP0001"
START = date(2026, 1, 10)


def _snapshot_csv(
    days: int = 10,
    target: str = TARGET,
    start: date = START,
    price: str = "19.99",
    currency: str = "USD",
    jump: tuple[int, str] | None = None,
) -> bytes:
    lines = [HEADER]
    for index in range(days):
        day = (start + timedelta(days=index)).isoformat()
        # jump=(5, "39.99")：第 6 天价格翻倍，用来验证录入疑点能否被端点吐出来
        day_price = jump[1] if jump and index == jump[0] else price
        lines.append(
            f"{target},US,{day},{day_price},{currency},{100 + index},4.3,1200,7,yes,no,132,csv"
        )
    return ("\n".join(lines) + "\n").encode("utf-8-sig")


def _upload(client, kind: str, content: bytes, path: str = "commit"):
    return client.post(
        f"/api/v1/imports/{path}",
        params={"kind": kind},
        files={"file": (f"{kind}.csv", content, "text/csv")},
    )


def _targets(client) -> dict:
    response = client.get("/api/v1/competitors/targets")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _target_id(client, code: str = TARGET) -> str:
    for item in _targets(client)["items"]:
        if item["target_code"] == code:
            return item["id"]
    raise AssertionError(f"竞品 {code} 未出现")


def _confirm(client, target_id: str, sku: str = "SKU-A"):
    return client.patch(
        f"/api/v1/competitors/targets/{target_id}/match",
        json={"status": "confirmed", "own_sku": sku, "reason": "同款核对无误"},
    )


def _metrics(client, target_id: str, days: int = 10):
    return client.post(
        f"/api/v1/competitors/targets/{target_id}/metrics",
        json={
            "period_start": START.isoformat(),
            "period_end": (START + timedelta(days=days - 1)).isoformat(),
        },
    )


def test_import_pending_target_blocks_metrics_until_confirmed(client, reset):
    reset()
    assert _upload(client, "listings", LISTING_CSV.encode("utf-8-sig")).status_code == 200

    imported = _upload(client, "competitor_snapshots", _snapshot_csv())
    assert imported.status_code == 200, imported.text
    assert imported.json()["data"]["created"] == 10

    # 导入不自动绑定：文件里有这个 ASIN 不等于"它是我们的对手"
    data = _targets(client)
    assert data["summary"]["pending"] == 1
    assert data["items"][0]["match_status"] == "pending"
    assert data["items"][0]["snapshot_days"] == 10

    target_id = _target_id(client)
    blocked = _metrics(client, target_id)
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["error"]["details"]["rule"] == "COMP-TARGET-UNCONFIRMED"

    assert _confirm(client, target_id).status_code == 200

    computed = _metrics(client, target_id)
    assert computed.status_code == 200, computed.text
    payload = computed.json()["data"]
    metrics = {item["key"]: item for item in payload["metrics"]}
    assert len(metrics) == 5, "恒为 5 条：算不出来的也要在列表里"
    assert payload["coverage"]["ok"] == 5
    assert metrics["price_band"]["value"]["p50"] == 19.99
    # 自家 21.99 vs 竞品 19.99 → 三个数都要返回，供结论引用
    gap = metrics["price_gap"]["value"]
    assert gap["own_price"] == 21.99
    assert gap["competitor_p50"] == 19.99
    assert gap["gap"] == round((21.99 - 19.99) / 19.99, 6)
    assert metrics["price_band"]["evidence_ids"][0].startswith("snapshot:")

    # 重算覆盖同一周期的行，不是新增一份
    again = _metrics(client, target_id)
    assert again.status_code == 200
    assert len(again.json()["data"]["metrics"]) == 5


def test_duplicate_day_is_rejected_atomically(client, reset):
    reset()
    first = _upload(client, "competitor_snapshots", _snapshot_csv())
    assert first.status_code == 200

    second = _upload(client, "competitor_snapshots", _snapshot_csv(price="17.99"))
    assert second.status_code == 409, second.text
    error = second.json()["error"]
    assert error["details"]["rule"] == "COMP-SNAPSHOT-EXISTS"
    assert error["details"]["conflicts"], "冲突要逐条给出来，否则无从修正"

    # 一条都没写进去：价格仍是首次导入的 19.99
    target_id = _target_id(client)
    snapshots = client.get("/api/v1/competitors/snapshots", params={"target_id": target_id}).json()["data"]
    assert snapshots["total"] == 10
    # JSON 里金额是字符串（与项目金额口径一致），比较用 float 避免 19.99/19.9900 的格式差异
    assert {float(item["price"]) for item in snapshots["items"]} == {19.99}


def test_non_usd_and_future_date_are_rejected_with_rule(client, reset):
    reset()
    cny = _upload(client, "competitor_snapshots", _snapshot_csv(currency="CNY"))
    assert cny.status_code == 422, cny.text
    assert cny.json()["error"]["details"]["rule"] == "COMP-CURRENCY"
    assert _targets(client)["summary"]["total"] == 0, "校验失败不应留下目标"

    future = _upload(client, "competitor_snapshots", _snapshot_csv(start=date(2099, 1, 1)))
    assert future.status_code == 422
    assert future.json()["error"]["details"]["rule"] == "COMP-FUTURE-SNAPSHOT"


def test_supersede_then_reimport_same_day(client, reset):
    reset()
    assert _upload(client, "competitor_snapshots", _snapshot_csv()).status_code == 200
    target_id = _target_id(client)
    snapshots = client.get("/api/v1/competitors/snapshots", params={"target_id": target_id}).json()["data"]
    first_id = snapshots["items"][-1]["id"]

    too_short = client.post(
        f"/api/v1/competitors/snapshots/{first_id}/supersede", json={"reason": "抄错"}
    )
    assert too_short.status_code == 422
    assert too_short.json()["error"]["details"]["rule"] == "COMP-REASON-TOO-SHORT"

    superseded = client.post(
        f"/api/v1/competitors/snapshots/{first_id}/supersede", json={"reason": "抄错了行，重录"}
    )
    assert superseded.status_code == 200, superseded.text
    assert superseded.json()["data"]["superseded_at"]

    # 作废的那一天可以重导，作废行仍在库里（证据链不能断）
    reimported = _upload(
        client, "competitor_snapshots", _snapshot_csv(days=1, price="18.50")
    )
    assert reimported.status_code == 200, reimported.text
    rows = client.get("/api/v1/competitors/snapshots", params={"target_id": target_id}).json()["data"]["items"]
    assert len(rows) == 11
    assert len([row for row in rows if row["superseded_at"]]) == 1
    assert _targets(client)["items"][0]["snapshot_days"] == 10, "作废行不计入有效样本"


def test_confirm_requires_selling_sku_and_reject_requires_reason(client, reset):
    reset()
    assert _upload(client, "competitor_snapshots", _snapshot_csv()).status_code == 200
    target_id = _target_id(client)

    missing = _confirm(client, target_id, sku="SKU-NOT-EXIST")
    assert missing.status_code == 422
    assert missing.json()["error"]["details"]["rule"] == "COMP-OWN-SKU-NOT-SELLING"

    no_reason = client.patch(
        f"/api/v1/competitors/targets/{target_id}/match",
        json={"status": "rejected", "reason": ""},
    )
    assert no_reason.status_code == 422
    assert no_reason.json()["error"]["details"]["rule"] == "COMP-REASON-TOO-SHORT"

    rejected = client.patch(
        f"/api/v1/competitors/targets/{target_id}/match",
        json={"status": "rejected", "reason": "是升级款，不是同款"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["data"]["match_status"] == "rejected"


def test_recompute_overwrites_rows_instead_of_appending(client, reset):
    """同一周期重算必须原地覆盖：指标是算法输出，算法变了旧行就该被替换。

    与快照相反——快照是历史观测，多一行就是多一天的历史，不能覆盖。
    """
    from sqlalchemy import func, select

    from core.db.models import CompetitorMetric
    from core.db.session import get_session

    reset()
    assert _upload(client, "listings", LISTING_CSV.encode("utf-8-sig")).status_code == 200
    assert _upload(client, "competitor_snapshots", _snapshot_csv()).status_code == 200
    target_id = _target_id(client)
    assert _confirm(client, target_id).status_code == 200
    assert _metrics(client, target_id).status_code == 200
    assert _metrics(client, target_id).status_code == 200

    with get_session() as session:
        count = session.scalar(
            select(func.count())
            .select_from(CompetitorMetric)
            .where(
                CompetitorMetric.target_id == target_id,
                CompetitorMetric.period_start == START,
            )
        )
    assert count == 5, "两次重算应覆盖同 5 行，而不是留下 10 行"


def test_data_quality_surfaces_price_jump(client, reset):
    """抄错的价格必须被看见：指标照算，但响应要标 suspect 并指出是哪两天。"""
    reset()
    assert _upload(client, "listings", LISTING_CSV.encode("utf-8-sig")).status_code == 200
    assert (
        _upload(client, "competitor_snapshots", _snapshot_csv(jump=(5, "49.99"))).status_code == 200
    )
    target_id = _target_id(client)
    assert _confirm(client, target_id).status_code == 200

    posted = _metrics(client, target_id).json()["data"]
    assert posted["data_quality"] == "suspect"
    # 涨上去、跌回来各算一次跳变：两头都是异常，不能只报一次
    warnings = posted["data_warnings"]
    assert [item["code"] for item in warnings] == ["price-jump", "price-jump"]
    # 两头都要指出来，否则人无法判断是哪一头抄错
    assert all(len(item["evidence_ids"]) == 2 for item in warnings)
    assert "49.99" in warnings[0]["message"]

    read_back = client.get(
        f"/api/v1/competitors/targets/{target_id}/metrics",
        params={"period_start": START.isoformat(), "period_end": (START + timedelta(days=9)).isoformat()},
    ).json()["data"]
    assert read_back["data_quality"] == "suspect"
