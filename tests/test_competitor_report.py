"""报告端到端：CSV → 确认 → 指标 → 报告（含门禁）。

这里的关键不是"能出报告"，而是三件事：
1. 报告里的每个数字都能回到某条快照；
2. 门禁拒了的时候，库里不留半份报告；
3. 同一周期多生成几次是多个版本，不是覆盖。
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select

from core.db.models import CompetitorReport
from core.db.session import get_session

HEADER = (
    "target_code,marketplace,capture_date,price,currency,review_count,"
    "rating,bsr,image_count,has_video,has_aplus,title_len,note"
)

TARGET = "B0COMP0002"
START = date(2026, 3, 1)
METRIC_ORDER = [
    "price_band",
    "price_change_rate",
    "review_velocity",
    "price_gap",
    "listing_quality",
]


def _listing_csv(price: str = "21.99") -> bytes:
    return (
        "sku,store_name,marketplace,msku,asin,title_en,price,currency,status\n"
        f"SKU-A,US-Store-01,US,,,Demo listing,{price},USD,live\n"
    ).encode("utf-8-sig")


def _snapshot_csv(
    days: int = 10,
    price: str = "19.99",
    jump: tuple[int, str] | None = None,
) -> bytes:
    lines = [HEADER]
    for index in range(days):
        day = (START + timedelta(days=index)).isoformat()
        day_price = jump[1] if jump and index == jump[0] else price
        lines.append(
            f"{TARGET},US,{day},{day_price},USD,{100 + index},4.3,1200,7,yes,no,132,csv"
        )
    return ("\n".join(lines) + "\n").encode("utf-8-sig")


def _upload(client, kind: str, content: bytes):
    return client.post(
        "/api/v1/imports/commit",
        params={"kind": kind},
        files={"file": (f"{kind}.csv", content, "text/csv")},
    )


def _target_id(client) -> str:
    items = client.get("/api/v1/competitors/targets").json()["data"]["items"]
    for item in items:
        if item["target_code"] == TARGET:
            return item["id"]
    raise AssertionError("竞品未出现")


def _confirm(client, target_id: str):
    return client.patch(
        f"/api/v1/competitors/targets/{target_id}/match",
        json={"status": "confirmed", "own_sku": "SKU-A", "reason": "同款核对无误"},
    )


def _report(client, target_id: str, days: int = 10):
    return client.post(
        "/api/v1/competitors/reports",
        json={
            "target_id": target_id,
            "period_start": START.isoformat(),
            "period_end": (START + timedelta(days=days - 1)).isoformat(),
        },
    )


def _prepare(
    client,
    reset,
    days: int = 10,
    jump: tuple[int, str] | None = None,
    own_price: str = "21.99",
) -> str:
    reset()
    assert _upload(client, "listings", _listing_csv(own_price)).status_code == 200
    assert _upload(client, "competitor_snapshots", _snapshot_csv(days, jump=jump)).status_code == 200
    target_id = _target_id(client)
    assert _confirm(client, target_id).status_code == 200
    return target_id


def _report_rows(target_id: str) -> list[CompetitorReport]:
    with get_session() as session:
        return list(
            session.scalars(
                select(CompetitorReport)
                .where(CompetitorReport.target_id == target_id)
                .order_by(CompetitorReport.generated_at)
            ).all()
        )


def test_report_has_five_metrics_and_all_claims_verified(client, reset):
    target_id = _prepare(client, reset)

    response = _report(client, target_id)
    assert response.status_code == 200, response.text
    body = response.json()["data"]

    assert [item["key"] for item in body["metrics"]] == METRIC_ORDER
    assert body["coverage"] == {"ok": 5, "insufficient": 0, "total": 5}
    assert body["period"]["sample_days"] == 10
    assert body["wording"] == "template"
    assert body["degraded"] is not True

    # 每条结论都过门禁，且每条都能点回快照
    assert body["claims"]
    assert all(item["confidence"] == "verified" for item in body["claims"])
    assert all(item["blocked_reason"] is None for item in body["claims"])
    for claim in body["claims"]:
        assert claim["metric_keys"]
        assert claim["evidence_ids"]
        for evidence in claim["evidence_ids"]:
            assert evidence.startswith("snapshot:")

    assert body["stats"]["claims"] == len(body["claims"])
    assert body["stats"]["verified_ratio"] == 1.0
    assert body["actions"]


def test_lower_price_claim_keeps_the_negative_sign(client, reset):
    """自家更便宜时，模板必须写出负价差。

    写成"低于中位 10.0%"这种正值表述会被自己的 G3 拒掉——门禁按符号比对，
    这不是门禁太严，而是"低 10%"与"高 10%"本来就是两个结论。
    """
    target_id = _prepare(client, reset, own_price="17.99")
    body = _report(client, target_id).json()["data"]

    gap_claim = next(item for item in body["claims"] if "price_gap" in item["metric_keys"])
    assert "-10.0%" in gap_claim["text"]
    assert gap_claim["confidence"] == "verified"


def test_report_is_a_new_version_not_an_overwrite(client, reset):
    target_id = _prepare(client, reset)
    first = _report(client, target_id).json()["data"]
    second = _report(client, target_id).json()["data"]

    assert first["report_id"] != second["report_id"]
    rows = _report_rows(target_id)
    assert len(rows) == 2, "同周期再生成应新增一版，而不是覆盖旧版"
    assert rows[0].payload_json["report_id"] == first["report_id"]
    # 旧版内容必须原样保留：对方手里的 PDF 不会跟着变
    assert rows[0].payload_json["claims"] == first["claims"]


def test_insufficient_metrics_still_produce_report(client, reset):
    # 6 天样本：只有 listing_quality 能算，其余四项 insufficient
    target_id = _prepare(client, reset, days=6)

    response = _report(client, target_id, days=6)
    assert response.status_code == 200, response.text
    body = response.json()["data"]

    assert body["coverage"]["insufficient"] == 4
    assert len(body["metrics"]) == 5, "算不出来的指标也要出现在列表里，不能消失"
    assert [item["key"] for item in body["metrics"]] == METRIC_ORDER
    # 只剩页面质量一条结论，且仍然 verified——不足的是别的指标，不是它的证据
    assert [item["metric_keys"] for item in body["claims"]] == [["listing_quality"]]
    assert body["claims"][0]["confidence"] == "verified"
    assert body["actions"], "没有可执行建议时也要给出一句，不能让区块空着"


def test_unconfirmed_target_cannot_generate_report(client, reset):
    reset()
    assert _upload(client, "listings", _listing_csv()).status_code == 200
    assert _upload(client, "competitor_snapshots", _snapshot_csv()).status_code == 200
    target_id = _target_id(client)

    response = _report(client, target_id)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["details"]["rule"] == "COMP-TARGET-UNCONFIRMED"
    assert _report_rows(target_id) == []


def test_ungrounded_number_blocks_report_and_leaves_no_row(client, reset, monkeypatch):
    from core.competitors import report as report_module

    target_id = _prepare(client, reset)
    monkeypatch.setattr(
        report_module,
        "build_claims",
        lambda results: [
            {"text": "高出 37%", "metric_keys": ["price_gap"], "evidence_ids": ["snapshot:none"]}
        ],
    )

    response = _report(client, target_id)
    assert response.status_code == 422
    assert response.json()["error"]["details"]["rule"] == "COMP-UNGROUNDED-NUMBER"
    assert _report_rows(target_id) == [], "门禁拒绝时不能留下半份报告"


def test_suspect_input_is_flagged_but_report_still_generated(client, reset):
    # 第 6 天价格翻倍：指标照算，报告照出，但必须带警告
    target_id = _prepare(client, reset, jump=(5, "49.99"))

    response = _report(client, target_id)
    assert response.status_code == 200, response.text
    body = response.json()["data"]

    assert body["data_quality"] == "suspect"
    assert [item["code"] for item in body["data_warnings"]] == ["price-jump", "price-jump"]


def test_actions_are_text_only(client, reset):
    """建议只有文案。改价在本项目必须走 price_change_task，本模块不给写入口。"""
    target_id = _prepare(client, reset)
    body = _report(client, target_id).json()["data"]

    assert body["actions"]
    for action in body["actions"]:
        assert set(action) == {"text", "basis"}
        assert set(action["basis"]) <= set(METRIC_ORDER)
