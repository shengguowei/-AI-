"""附件治理与期初库存导入：本轮补的三个后端缺口。

覆盖点都是"出错时不会报错、只会静静地不对"的那类：

- 游标分页重复/漏行（只按时间排序、同一秒多行时必然发生）；
- 内容伪装的附件（`invoice.exe.pdf`）被收下；
- 清理之后下载返回 404 而不是 410（审计的人会以为单据从来没传过附件）；
- 期初库存灌进去之后不变量 I1/I2 不成立（快照与批次对不上）。
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select

from core.db.models import Batch, BatchSegment, InventoryLedger, ProductMapping, Warehouse
from core.db.session import get_session
from mock.world import invariants


def _upload(client, name: str, content: bytes, biz_ref: str, biz_type: str = "invoice"):
    return client.post(
        "/api/v1/files",
        files={"file": (name, content, "application/octet-stream")},
        data={"biz_type": biz_type, "biz_ref": biz_ref},
    )


# ---------------------------------------------------------------------------
# 游标分页
# ---------------------------------------------------------------------------


def test_keyset_paging_walks_every_row_once(client, reset):
    """游标翻页必须不重不漏：这批文件是同一次 reset 里连传的，时间戳会撞。"""
    reset()
    for index in range(5):
        assert _upload(client, f"k{index}.pdf", b"%PDF-1.4 keyset", biz_ref="KEY-001").status_code == 200

    seen: list[str] = []
    cursor = None
    for _ in range(10):
        params = {"biz_ref": "KEY-001", "page_size": 2, "mode": "keyset"}
        if cursor:
            params["after"] = cursor
        payload = client.get("/api/v1/files", params=params).json()
        page = payload["meta"]["pagination"]
        assert page["mode"] == "keyset"
        assert page["total"] is None, "游标模式不返回总数（数总数要扫全表）"
        seen.extend(item["file_no"] for item in payload["data"]["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break

    assert len(seen) == 5
    assert len(set(seen)) == 5, "游标翻页出现了重复行"
    assert client.get("/api/v1/files", params={"biz_ref": "KEY-001"}).json()["data"]["summary"]["total"] == 5


def test_keyset_rejects_garbage_cursor(client):
    """坏游标应该被当成 400，而不是悄悄从头开始——后者会让前端无限翻第一页。"""
    response = client.get("/api/v1/files", params={"after": "not-a-cursor", "page_size": 2, "mode": "keyset"})
    assert response.status_code >= 400


# ---------------------------------------------------------------------------
# 内容嗅探
# ---------------------------------------------------------------------------


def test_sniff_rejects_text_masquerading_as_pdf(client, reset):
    reset()
    response = _upload(client, "fake.pdf", "这其实是一个文本文件".encode(), biz_ref="SNIFF-001")
    assert response.status_code == 400
    assert "内容与扩展名不符" in response.json()["error"]["message"]


def test_sniff_rejects_executable_renamed_to_pdf(client, reset):
    """MZ 头 = Windows 可执行文件。改后缀是最省事的上传绕过方式，必须由内容来挡。"""
    reset()
    response = _upload(client, "invoice.pdf", b"MZ\x90\x00" + b"\x00" * 200, biz_ref="SNIFF-002")
    assert response.status_code == 400
    assert "可执行" in response.json()["error"]["message"]


def test_sniff_rejects_binary_disguised_as_csv(client, reset):
    reset()
    response = _upload(client, "data.csv", b"\x00\x01\x02binary", biz_ref="SNIFF-003")
    assert response.status_code == 400


def test_upload_records_scan_status_honestly(client, reset):
    """没配 ClamAV 时必须如实写 skipped，不能写成 passed。"""
    reset()
    response = _upload(client, "ok.pdf", b"%PDF-1.4 real", biz_ref="SCAN-001")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["scan_status"] == "skipped"
    assert "ClamAV" in (data["scan_detail"] or "")


# ---------------------------------------------------------------------------
# 物理清理
# ---------------------------------------------------------------------------


def test_purge_is_dry_run_by_default(client, reset):
    """接口默认 dry_run=true：写反一次的代价是数据永久丢失。"""
    reset()
    file_no = _upload(client, "gone.pdf", b"%PDF-1.4 purge", biz_ref="PURGE-001").json()["data"]["file_no"]
    assert client.delete(f"/api/v1/files/{file_no}").status_code == 200

    report = client.post("/api/v1/files/purge", params={"retention_days": 0}).json()["data"]
    assert report["dry_run"] is True
    assert report["candidates"] >= 1
    assert report["purged"] == 0, "dry-run 不能删任何东西"

    # 还是能下载到——dry-run 之后文件必须原封不动
    assert client.get(f"/api/v1/files/{file_no}/download").status_code == 404

    applied = client.post("/api/v1/files/purge", params={"retention_days": 0, "dry_run": False}).json()["data"]
    assert applied["purged"] >= 1
    assert applied["dry_run"] is False


def test_purged_attachment_returns_410_not_404(client, reset):
    """行还在、字节已销毁 → 410。这是"传过但被清理"和"根本没有"的区别。"""
    reset()
    file_no = _upload(client, "aged.pdf", b"%PDF-1.4 aged", biz_ref="PURGE-002").json()["data"]["file_no"]
    client.delete(f"/api/v1/files/{file_no}")
    client.post("/api/v1/files/purge", params={"retention_days": 0, "dry_run": False})

    response = client.get(f"/api/v1/files/{file_no}/download")
    assert response.status_code == 410
    body = response.json()["error"]
    assert body["code"] == "WH-410-GONE"
    assert body["details"]["sha256"], "清理后仍要能证明曾经是哪份文件"


def test_orphan_files_are_reported(client, reset):
    """磁盘上有、库里没有的文件：只报告，不自动删（备份恢复顺序不对时会误杀）。

    这个用例只在**全量顺序**下才暴露过问题，值得写清楚：接口只回前 50 条
    （`orphan_count` 才是全量），而全量跑时磁盘上早已堆了几十条前序用例遗留的
    上传物。`iter_entries()` 的顺序来自文件系统遍历、不稳定，于是"ORPHAN.pdf
    在不在前 50 条里"变成掷骰子——单跑本文件绿、全量跑红。

    两处一起改才稳：`find_orphans()` 按路径排序（2026/01/01 必然早于运行当天
    生成的 `YYYY/MM/DD/ULID`），本用例再把"返回的清单有序"钉住。
    """
    reset()
    from core.config import get_settings

    root = get_settings().files_dir
    stray = root / "2026" / "01" / "01" / "ORPHAN.pdf"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"%PDF-1.4 orphan")
    try:
        data = client.get("/api/v1/files/stats/orphans").json()["data"]
        assert data["orphan_count"] >= 1
        paths = [item["path"] for item in data["orphans"]]
        assert paths == sorted(paths), "孤儿清单必须按路径有序，否则前 50 条是随机抽样"
        assert any(path.endswith("ORPHAN.pdf") for path in paths)
        assert data["orphan_count"] >= len(paths)
    finally:
        stray.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 期初库存导入
# ---------------------------------------------------------------------------


def _seed_target() -> tuple[str, str]:
    """取一个真实存在的 SKU 与仓库：期初导入要求主数据先到位。"""
    with get_session() as session:
        sku = session.execute(select(ProductMapping.sku).limit(1)).scalar_one()
        warehouse = session.execute(select(Warehouse.code).limit(1)).scalar_one()
    return sku, warehouse


def _opening_csv(batch_no: str, sku: str, warehouse: str, **overrides) -> bytes:
    rows = {
        "batch_no": batch_no,
        "sku": sku,
        "warehouse_code": warehouse,
        "first_received_at": "2026-09-01",
        "qty_available": "300",
        "qty_reserved": "20",
        "qty_frozen": "0",
        "qty_unsellable": "5",
        "unit_cost": "12.50",
        "currency": "USD",
    }
    rows.update(overrides)
    header = ",".join(rows)
    body = ",".join(str(value) for value in rows.values())
    return ("\ufeff" + header + "\n" + body + "\n").encode()


def test_opening_stock_commit_keeps_invariants(client, reset):
    """期初导入之后 I1（分段之和 = 批次剩余）与 I2（快照 = 批次）必须同时成立。"""
    reset()
    sku, warehouse = _seed_target()
    batch_no = "OP-TEST-0001"

    preview = client.post(
        "/api/v1/imports/preview",
        params={"kind": "opening_stock"},
        files={"file": ("opening.csv", _opening_csv(batch_no, sku, warehouse), "text/csv")},
    ).json()["data"]
    assert preview["valid"] == 1
    assert preview["ready"] is True
    assert preview["requires_snapshot_rebuild"] is True

    committed = client.post(
        "/api/v1/imports/commit",
        params={"kind": "opening_stock"},
        files={"file": ("opening.csv", _opening_csv(batch_no, sku, warehouse), "text/csv")},
    )
    assert committed.status_code == 200, committed.text
    data = committed.json()["data"]
    assert data["created_batches"] == 1
    assert data["qty_total"] == 325
    assert data["snapshot_version"], "期初必须重建快照，否则 I2 立刻不成立"

    with get_session() as session:
        batch = session.execute(select(Batch).where(Batch.batch_no == batch_no)).scalar_one()
        assert batch.qty_remaining == 325
        segment_total = session.execute(
            select(func.coalesce(func.sum(BatchSegment.qty), 0)).where(BatchSegment.batch_id == batch.id)
        ).scalar_one()
        assert int(segment_total) == 325, "I1：分段之和必须等于批次剩余量"
        ledger = session.execute(
            select(InventoryLedger).where(InventoryLedger.event_id == f"evt_opening_{batch_no}")
        ).scalar_one()
        assert ledger.event_type == "opening"
        assert ledger.snapshot_version == data["snapshot_version"]

        results = invariants.check_all(session)
    failed = [item for item in results if not item["ok"]]
    assert not failed, f"期初导入把不变量写坏了：{failed}"


def test_opening_stock_rejects_unknown_sku(client, reset):
    reset()
    _, warehouse = _seed_target()
    payload = client.post(
        "/api/v1/imports/preview",
        params={"kind": "opening_stock"},
        files={"file": ("opening.csv", _opening_csv("OP-BAD-0001", "NO-SUCH-SKU", warehouse), "text/csv")},
    ).json()["data"]
    assert payload["ready"] is False
    assert any("SKU 不存在" in error["reason"] for error in payload["errors"])


def test_opening_stock_refuses_to_overwrite_existing_batch(client, reset):
    """期初不覆盖已有批次：静默改数量会让台账里的 +500 与批次对不上。"""
    reset()
    sku, warehouse = _seed_target()
    with get_session() as session:
        existing = session.execute(select(Batch.batch_no).limit(1)).scalar_one()

    payload = client.post(
        "/api/v1/imports/preview",
        params={"kind": "opening_stock"},
        files={"file": ("opening.csv", _opening_csv(existing, sku, warehouse), "text/csv")},
    ).json()["data"]
    assert payload["ready"] is False
    assert any("批次号已存在" in error["reason"] for error in payload["errors"])


def test_opening_stock_rejects_all_zero_row(client, reset):
    reset()
    sku, warehouse = _seed_target()
    csv_bytes = _opening_csv(
        "OP-ZERO-0001",
        sku,
        warehouse,
        qty_available="0",
        qty_reserved="0",
        qty_frozen="0",
        qty_unsellable="0",
    )
    payload = client.post(
        "/api/v1/imports/preview",
        params={"kind": "opening_stock"},
        files={"file": ("opening.csv", csv_bytes, "text/csv")},
    ).json()["data"]
    assert payload["ready"] is False
    assert any("四量之和必须大于 0" in error["reason"] for error in payload["errors"])


def test_opening_stock_warns_about_zero_cost(client, reset):
    """成本为 0 不拦，但要提醒：它会让库存金额与成本报表一起失真。"""
    reset()
    sku, warehouse = _seed_target()
    payload = client.post(
        "/api/v1/imports/preview",
        params={"kind": "opening_stock"},
        files={
            "file": (
                "opening.csv",
                _opening_csv("OP-WARN-0001", sku, warehouse, unit_cost="0"),
                "text/csv",
            )
        },
    ).json()["data"]
    assert payload["ready"] is True
    assert any("成本为 0" in item["reason"] for item in payload["warnings"])


def test_opening_stock_rejects_inverted_bom_probe(client, reset):
    """未来日期一定是把年份填错了：放过去会让库龄永远算成 0 天。"""
    reset()
    sku, warehouse = _seed_target()
    future = (datetime.now(UTC).date()).replace(year=datetime.now(UTC).year + 1).isoformat()
    payload = client.post(
        "/api/v1/imports/preview",
        params={"kind": "opening_stock"},
        files={
            "file": (
                "opening.csv",
                _opening_csv("OP-FUT-0001", sku, warehouse, first_received_at=future),
                "text/csv",
            )
        },
    ).json()["data"]
    assert payload["ready"] is False
    assert any("不能晚于今天" in error["reason"] for error in payload["errors"])
