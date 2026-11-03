"""FBA 板块：货件状态机、平台回执、索赔窗口、库存快照与权限。

这一批用例守的是"国内平台管海外 FBA"最容易出错的四件事：
① 状态不能跳级、缺字段不许推进（否则在途件数、差异、索赔三张表同时失真）；
② 接收数只能按首次回执锁定（改历史接收数会让已提交的索赔失去依据）；
③ 索赔窗口过期要自动落成"已过期"，而不是一直躺在"待提交"里假装还有机会；
④ 库存只按最新快照算（历史快照全留着做对比，但不能参与当前判断）。
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from core.db.models import FbaClaim, FbaInventory
from core.db.session import get_session

BASE = "/api/v1"


def _get(client, path: str) -> dict:
    response = client.get(f"{BASE}{path}")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _post(client, path: str, payload: dict | None = None, expect: int = 200) -> dict:
    response = client.post(f"{BASE}{path}", json=payload or {})
    assert response.status_code == expect, response.text
    return response.json()


def _put(client, path: str, payload: dict, expect: int = 200) -> dict:
    response = client.put(f"{BASE}{path}", json=payload)
    assert response.status_code == expect, response.text
    return response.json()


def _shipment_by_status(client, status: str) -> dict:
    items = _get(client, f"/fba/shipments?status={status}")["items"]
    assert items, f"基线里没有 {status} 状态的货件"
    return items[0]


# ---------------------------------------------------------------------------
# 台账
# ---------------------------------------------------------------------------


def test_baseline_covers_full_lifecycle(client, reset):
    """基线必须覆盖草稿/在途/已入仓/已完结/已取消，页面一打开就有结构。"""
    reset("all")
    data = _get(client, "/fba/shipments")
    statuses = {item["status"] for item in data["items"]}
    assert {"draft", "in_transit", "received", "closed", "cancelled"} <= statuses
    assert data["summary"]["count"] >= 7
    # 每票货都要能说清"谁建的、数据什么时候看回来的"
    for item in data["items"]:
        assert item["handlers"]["created_by"]
        assert item["source_label"]
    # 接收差异与费用是这一页存在的理由，不能全是 0
    assert data["summary"]["qty_diff"] > 0
    assert data["summary"]["cost_total_usd"] > 0


def test_overdue_in_transit_is_flagged(client, reset):
    """预计到仓已过但平台还没回传 → 必须单独标出来，否则它会一直"在途"下去。"""
    reset("all")
    items = _get(client, "/fba/shipments")["items"]
    overdue = [item for item in items if item["overdue_days"] > 0]
    assert overdue, "基线里应有一票 ETA 已过但未回传的货件"
    assert all(item["status"] in ("booked", "in_transit", "customs") for item in overdue)


def test_detail_exposes_next_actions_with_blockers(client, reset):
    """详情页要直接回答"下一步能点什么、缺什么"，而不是让前端自己猜。"""
    reset("all")
    draft = _shipment_by_status(client, "draft")
    detail = _get(client, f"/fba/shipments/{draft['shipment_id']}")
    packed = next(action for action in detail["next_actions"] if action["target"] == "packed")
    # 基线草稿还没装箱，所以「已装箱」必须是被拦住的，并且说明原因
    assert packed["allowed"] is False
    assert packed["blockers"]
    assert detail["lines"] and detail["timeline"]


# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------


def test_cannot_skip_states(client, reset):
    """草稿不能直接跳到在途：中间少了装箱与订舱，后面所有数字都会错。"""
    reset("all")
    draft = _shipment_by_status(client, "draft")
    response = client.post(
        f"{BASE}/fba/shipments/{draft['shipment_id']}/transition", json={"target": "in_transit"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "WH-409-STATE_CONFLICT"


def test_packing_then_pack_state(client, reset):
    """填完装箱数才能到「已装箱」；箱数为 0 时依旧拦住。"""
    reset("all")
    draft = _shipment_by_status(client, "draft")
    sid = draft["shipment_id"]
    sku = _get(client, f"/fba/shipments/{sid}")["lines"][0]["sku"]

    # 只填实发数、不填箱数 → 仍然拦
    _put(client, f"/fba/shipments/{sid}/lines", {"lines": [{"sku": sku, "qty_shipped": 360}]})
    blocked = client.post(f"{BASE}/fba/shipments/{sid}/transition", json={"target": "packed"})
    assert blocked.status_code == 409
    assert "箱数" in blocked.text

    _put(client, f"/fba/shipments/{sid}/lines", {"lines": [{"sku": sku, "box_count": 9}]})
    result = _post(client, f"/fba/shipments/{sid}/transition", {"target": "packed"})
    assert result["data"]["status"] == "packed"


def test_packing_quantity_cannot_exceed_plan(client, reset):
    reset("all")
    draft = _shipment_by_status(client, "draft")
    sku = _get(client, f"/fba/shipments/{draft['shipment_id']}")["lines"][0]["sku"]
    response = client.put(
        f"{BASE}/fba/shipments/{draft['shipment_id']}/lines",
        json={"lines": [{"sku": sku, "qty_shipped": 99999}]},
    )
    assert response.status_code == 400


def test_booked_requires_forwarder_and_etd(client, reset):
    reset("all")
    draft = _shipment_by_status(client, "draft")
    sid = draft["shipment_id"]
    sku = _get(client, f"/fba/shipments/{sid}")["lines"][0]["sku"]
    _put(client, f"/fba/shipments/{sid}/lines", {"lines": [{"sku": sku, "qty_shipped": 360, "box_count": 9}]})
    _post(client, f"/fba/shipments/{sid}/transition", {"target": "packed"})
    # 没货代没 ETD → 不能算已订舱
    denied = client.post(f"{BASE}/fba/shipments/{sid}/transition", json={"target": "booked"})
    assert denied.status_code == 409
    ok = _post(
        client,
        f"/fba/shipments/{sid}/transition",
        {"target": "booked", "forwarder": "深圳顺捷国际货运", "etd": "2026-11-20", "eta": "2026-12-20"},
    )
    assert ok["data"]["status"] == "booked"


# ---------------------------------------------------------------------------
# 平台回执 + 索赔
# ---------------------------------------------------------------------------


def test_sync_creates_claims_and_locks_receipt(client, reset):
    """平台回执：少 12 件就开一张索赔单，且接收数从此不可改。"""
    reset("all")
    shipment = _shipment_by_status(client, "in_transit")
    sid = shipment["shipment_id"]
    detail = _get(client, f"/fba/shipments/{sid}")
    first, second = detail["lines"][0], detail["lines"][1]

    result = _post(
        client,
        f"/fba/shipments/{sid}/sync",
        {
            "platform_shipment_id": "FBA15TEST001",
            "ata": "2026-11-02",
            "lines": [
                {"sku": first["sku"], "qty_received": first["qty_shipped"] - 12},
                {"sku": second["sku"], "qty_received": second["qty_shipped"]},
            ],
            "evidence": ["装箱单 PL-TEST.pdf", "POD-ONT8.jpg"],
        },
    )
    data = result["data"]
    assert data["status"] == "received"
    assert data["qty_diff"] == 12
    assert len(data["claims"]) == 1
    assert data["claims"][0]["claim_type"] == "shortage"
    assert data["claims"][0]["qty"] == 12

    # 二次回执被拒：改历史接收数会让已开的索赔失去依据
    again = client.post(
        f"{BASE}/fba/shipments/{sid}/sync",
        json={"lines": [{"sku": first["sku"], "qty_received": first["qty_shipped"]}]},
    )
    assert again.status_code == 409


def test_sync_rejects_received_more_than_shipped(client, reset):
    reset("all")
    shipment = _shipment_by_status(client, "in_transit")
    line = _get(client, f"/fba/shipments/{shipment['shipment_id']}")["lines"][0]
    response = client.post(
        f"{BASE}/fba/shipments/{shipment['shipment_id']}/sync",
        json={"lines": [{"sku": line["sku"], "qty_received": line["qty_shipped"] + 1}]},
    )
    assert response.status_code == 400


def test_claim_submit_requires_evidence(client, reset):
    reset("all")
    claim = _get(client, "/fba/claims?status=open")["items"][0]
    empty = client.post(f"{BASE}/fba/claims/{claim['claim_id']}/submit", json={"evidence": []})
    assert empty.status_code == 400
    ok = _post(
        client,
        f"/fba/claims/{claim['claim_id']}/submit",
        {"evidence": ["装箱单 PL-0003.pdf", "开箱照片 IMG_2311.jpg"]},
    )
    assert ok["data"]["status"] == "submitted"
    assert ok["data"]["submitted_at"]


def test_expired_claim_is_marked_and_cannot_submit(client, reset):
    """窗口一过就落成 expired：这笔钱已经丢了，不能一直显示"待提交"。"""
    reset("all")
    claim = _get(client, "/fba/claims?status=open")["items"][-1]
    with get_session() as session:
        row = session.get(FbaClaim, claim["claim_id"])
        row.window_end = row.window_end - timedelta(days=400)
        session.commit()
    data = _get(client, "/fba/claims")
    expired = next(item for item in data["items"] if item["claim_id"] == claim["claim_id"])
    assert expired["status"] == "expired"
    assert expired["days_left"] < 0
    denied = client.post(
        f"{BASE}/fba/claims/{claim['claim_id']}/submit",
        json={"evidence": ["装箱单.pdf"]},
    )
    assert denied.status_code == 409


def test_claim_resolve_records_amount(client, reset):
    reset("all")
    claim = _get(client, "/fba/claims?status=open")["items"][0]
    _post(
        client,
        f"/fba/claims/{claim['claim_id']}/submit",
        {"evidence": ["装箱单 PL-0003.pdf"]},
    )
    bad = client.post(
        f"{BASE}/fba/claims/{claim['claim_id']}/resolve",
        json={"result": "accepted", "amount_usd": 0},
    )
    assert bad.status_code == 400
    ok = _post(
        client,
        f"/fba/claims/{claim['claim_id']}/resolve",
        {"result": "accepted", "amount_usd": 156.8, "note": "平台按采购价赔付"},
    )
    assert ok["data"]["status"] == "accepted"
    assert ok["data"]["amount_usd"] == 156.8


# ---------------------------------------------------------------------------
# 库存与新鲜度
# ---------------------------------------------------------------------------


def test_inventory_uses_latest_snapshot_only(client, reset):
    """历史快照保留做对比，但当前库存只能按最新一天算，否则同一 SKU 会被算两遍。"""
    reset("all")
    with get_session() as session:
        base = session.execute(select(FbaInventory).order_by(FbaInventory.sku)).scalars().first()
        old = FbaInventory(
            id="inv-old-" + base.id[:12],
            sku=base.sku,
            marketplace=base.marketplace,
            fulfillment_center=base.fulfillment_center,
            snapshot_date=base.snapshot_date - timedelta(days=1),
            available_qty=base.available_qty + 500,
            reserved_qty=0,
            inbound_qty=0,
            unfulfillable_qty=0,
            age_0_90=base.age_0_90,
            age_91_180=0,
            age_181_270=0,
            age_271_365=0,
            age_365_plus=0,
            storage_fee_usd=base.storage_fee_usd,
            long_term_storage_fee_usd=0,
            source="import",
            synced_at=base.synced_at,
            created_at=base.created_at,
        )
        session.add(old)
        session.commit()

    data = _get(client, "/fba/inventory")
    same = [
        item
        for item in data["items"]
        if item["sku"] == base.sku and item["fulfillment_center"] == base.fulfillment_center
    ]
    assert len(same) == 1, "同一 SKU × FC 只能出现最新一条快照"
    assert same[0]["available_qty"] == base.available_qty


def test_sync_status_reports_stale_data(client, reset):
    """数据新鲜度必须自己说出来：哪些数字很久没回看了。"""
    reset("all")
    data = _get(client, "/fba/sync-status")
    keys = {item["key"] for item in data["items"]}
    assert {"shipment_status", "fba_inventory", "claim_window"} <= keys
    shipped = next(item for item in data["items"] if item["key"] == "shipment_status")
    # 基线里有一票草稿从未同步过，必须出现在过期名单里
    assert shipped["stale"] is True
    assert data["stale_shipments"]
    assert data["rules"]


# ---------------------------------------------------------------------------
# 权限
# ---------------------------------------------------------------------------


def test_fba_requires_its_own_permission(client, reset, as_role):
    """仓储作业员没有 fba:read：FBA 的索赔金额不该对所有仓储岗位开放。"""
    reset("all")
    as_role("wh_operator", "wangfang")
    response = client.get(f"{BASE}/fba/shipments")
    assert response.status_code == 403


def test_read_only_role_cannot_manage(client, reset, as_role):
    """运营能看 FBA 库存，但不能建货件改状态（写要 fba:manage）。"""
    reset("all")
    as_role("ops_specialist", "zhaomin")
    assert client.get(f"{BASE}/fba/inventory").status_code == 200
    denied = client.post(
        f"{BASE}/fba/shipments",
        json={"store_name": "US-Flagship", "fulfillment_center": "ONT8", "lines": []},
    )
    assert denied.status_code == 403


def test_unknown_sku_rejected_on_create(client, reset):
    reset("all")
    response = client.post(
        f"{BASE}/fba/shipments",
        json={
            "store_name": "US-Flagship",
            "fulfillment_center": "ONT8",
            "lines": [{"sku": "SKU-NOT-EXIST", "qty_planned": 10}],
        },
    )
    assert response.status_code == 400
