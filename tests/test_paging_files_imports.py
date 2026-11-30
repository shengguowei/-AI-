"""本轮补的四块能力：真分页、附件、批量导入/导出、AI 治理闭环。

每个用例都走真实 HTTP（TestClient 就是应用本体），不直接调服务层——
这几块最容易出错的恰恰是"路由有没有真的把参数接上"。
"""

from __future__ import annotations

from datetime import UTC, datetime

from core.db.session import get_session


def _upload(client, name: str, content: bytes, biz_ref: str, biz_type: str = "invoice"):
    return client.post(
        "/api/v1/files",
        files={"file": (name, content, "application/pdf")},
        data={"biz_type": biz_type, "biz_ref": biz_ref},
    )


# ---------------------------------------------------------------------------
# 分页
# ---------------------------------------------------------------------------


def test_paging_meta_contract(client):
    """不传 page_size 时行为与改造前一致，但仍要给出真实 total。"""
    full = client.get("/api/v1/orders/channel", params={"days": 180}).json()
    paged = client.get("/api/v1/orders/channel", params={"days": 180, "page_size": 2, "page": 1}).json()

    assert paged["data"]["summary"] == full["data"]["summary"], "分页不能改变指标卡的口径"
    meta = paged["meta"]["pagination"]
    assert meta["mode"] == "paged"
    assert meta["total"] == full["data"]["summary"]["total"]
    assert meta["page_size"] == 2
    assert len(paged["data"]["items"]) <= 2


def test_paging_slices_and_flags(client, reset):
    """有数据时才验证切片与 has_next：3 条、每页 2 条 → 第一页 2 条且还有下一页。"""
    reset()
    for index in range(3):
        response = _upload(client, f"p{index}.pdf", b"%PDF-1.4 paging", biz_ref="PAGE-001")
        assert response.status_code == 200, response.text

    first = client.get("/api/v1/files", params={"biz_ref": "PAGE-001", "page_size": 2, "page": 1}).json()
    assert len(first["data"]["items"]) == 2
    assert first["meta"]["pagination"]["total"] == 3
    assert first["meta"]["pagination"]["has_next"] is True
    assert first["meta"]["pagination"]["has_prev"] is False

    second = client.get("/api/v1/files", params={"biz_ref": "PAGE-001", "page_size": 2, "page": 2}).json()
    assert len(second["data"]["items"]) == 1
    assert second["meta"]["pagination"]["has_next"] is False
    assert second["meta"]["pagination"]["has_prev"] is True


def test_paging_rejects_oversized_page_size(client):
    """单页上限 200：允许 page_size=100000 等于把分页取消掉。

    项目把 FastAPI 的参数校验错误统一映射成 400（见 main.py 的
    `validation_handler`），所以这里断言 400 而不是框架默认的 422。
    """
    response = client.get("/api/v1/files", params={"page_size": 100000})
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 附件
# ---------------------------------------------------------------------------


def test_file_roundtrip(client, reset):
    reset()
    payload = b"%PDF-1.4 invoice body"
    created = _upload(client, "invoice-001.pdf", payload, biz_ref="INV-001")
    assert created.status_code == 200, created.text
    row = created.json()["data"]
    assert row["size_bytes"] == len(payload)
    assert row["biz_type"] == "invoice"
    assert row["sha256"]

    listed = client.get("/api/v1/files", params={"biz_type": "invoice", "biz_ref": "INV-001"}).json()
    assert any(item["file_no"] == row["file_no"] for item in listed["data"]["items"])

    downloaded = client.get(row["download_url"])
    assert downloaded.status_code == 200
    assert downloaded.content == payload
    # 下载不套封套：浏览器要的是字节流，不是 JSON
    assert downloaded.headers["content-type"].startswith("application/pdf")

    removed = client.delete(f"/api/v1/files/{row['file_no']}")
    assert removed.status_code == 200
    assert client.get(row["download_url"]).status_code == 404


def test_file_rejects_executable(client, reset):
    """扩展名白名单：.exe 不进存储。前端与 API 同源托管，可执行文件是真实风险。"""
    reset()
    response = client.post(
        "/api/v1/files",
        files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
        data={"biz_type": "general"},
    )
    assert response.status_code == 400
    assert "extension" in response.json()["error"]["details"]


def test_file_rejects_unknown_biz_type(client):
    response = _upload(client, "x.pdf", b"%PDF-1.4", biz_ref="X", biz_type="not_a_type")
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 批量导入 / 导出
# ---------------------------------------------------------------------------


CSV_PARTNERS = (
    "code,name,partner_type,country,currency,settlement_days\n"
    "IMP-01,导入供应商甲,supplier,CN,USD,30\n"
    "IMP-02,导入供应商乙,supplier,CN,USD,45\n"
)


def test_import_preview_then_commit(client, reset):
    reset()
    files = {"file": ("partners.csv", CSV_PARTNERS.encode("utf-8-sig"), "text/csv")}
    preview = client.post("/api/v1/imports/preview", params={"kind": "partners"}, files=files).json()
    assert preview["data"]["valid"] == 2
    assert preview["data"]["invalid"] == 0
    assert preview["data"]["ready"] is True

    # 预览不能写库：这是它存在的全部意义
    listed = client.get("/api/v1/files", params={"biz_type": "import"}).json()
    assert listed["data"]["summary"]["total"] == 0

    files = {"file": ("partners.csv", CSV_PARTNERS.encode("utf-8-sig"), "text/csv")}
    committed = client.post("/api/v1/imports/commit", params={"kind": "partners"}, files=files).json()
    assert committed["data"]["created"] == 2
    assert committed["data"]["updated"] == 0
    assert committed["data"]["source_file"]

    # 再导一遍是更新而不是新建，也不会撞唯一键
    files = {"file": ("partners.csv", CSV_PARTNERS.encode("utf-8-sig"), "text/csv")}
    again = client.post("/api/v1/imports/commit", params={"kind": "partners"}, files=files).json()
    assert again["data"]["created"] == 0
    assert again["data"]["updated"] == 2


def test_import_bad_rows_block_commit(client, reset):
    reset()
    dirty = "code,name,settlement_days\nIMP-09,坏账期,abc\nIMP-10,,30\n"
    files = {"file": ("bad.csv", dirty.encode("utf-8"), "text/csv")}
    preview = client.post("/api/v1/imports/preview", params={"kind": "partners"}, files=files).json()
    assert preview["data"]["valid"] == 0
    assert preview["data"]["invalid"] == 2
    assert {err["column"] for err in preview["data"]["errors"]} == {"settlement_days", "name"}

    files = {"file": ("bad.csv", dirty.encode("utf-8"), "text/csv")}
    blocked = client.post("/api/v1/imports/commit", params={"kind": "partners"}, files=files)
    assert blocked.status_code == 422
    assert blocked.json()["error"]["code"] == "WH-422-RULE_VIOLATION"


def test_import_template_and_specs(client):
    specs = client.get("/api/v1/imports/specs").json()["data"]["items"]
    # 集合写死是有意的：漏挂一个 kind，前端"数据导入"页就少一种模板，
    # 而那种缺失不会报错。新增类型时在这里补一行。
    assert {item["kind"] for item in specs} == {
        "partners",
        "listings",
        "opening_stock",
        "competitor_snapshots",
    }

    template = client.get("/api/v1/imports/template/partners")
    assert template.status_code == 200
    assert template.content.startswith("\ufeff".encode()), "CSV 必须带 BOM，否则中文 Excel 全乱码"
    assert "code" in template.text


def test_export_csv_headers_and_bom(client, reset):
    reset()
    response = client.get("/api/v1/exports/partners.csv")
    assert response.status_code == 200
    assert response.content.startswith("\ufeff".encode())
    assert response.headers["content-type"].startswith("text/csv")
    assert "partner_type" in response.text


# ---------------------------------------------------------------------------
# AI 治理闭环
# ---------------------------------------------------------------------------


def test_ai_gate_and_release(client, reset):
    reset()
    gate = client.get("/api/v1/ai/gate").json()["data"]
    # 重置后没有任何评测记录，门禁必须如实回答 no_eval，而不是默认 pass
    assert gate["verdict"] == "no_eval"
    assert gate["blocked"] is False

    release = client.post(
        "/api/v1/ai/releases",
        json={"agent": "inventory_risk", "prompt_version": "v1", "model": "null"},
    )
    assert release.status_code == 200, release.text
    assert release.json()["data"]["status"] == "approved"

    listed = client.get("/api/v1/ai/releases").json()
    assert listed["data"]["summary"]["total"] >= 1


def test_ai_gate_blocks_release_on_failed_eval(client, reset):
    """门禁的核心：最近一次评测 block 时，发布必须被拒，并带回那次评测单号。"""
    reset()
    from core.db.models import AiEvalRun
    from core.ids import ulid

    with get_session() as session:
        session.add(
            AiEvalRun(
                id=ulid(),
                run_no="EV-BLOCK-0001",
                trigger="manual",
                actor="pytest",
                snapshot_version=None,
                llm_model=None,
                llm_mode="null",
                case_total=3,
                case_passed=1,
                case_failed=2,
                duration_ms=10,
                cost_usd=0,
                degraded_count=0,
                provenance={},
                verdict="block",
                summary={},
                created_at=datetime.now(UTC),
            )
        )
        session.commit()

    try:
        blocked = client.post("/api/v1/ai/releases", json={"agent": "inventory_risk"})
        assert blocked.status_code == 409
        detail = blocked.json()["error"]
        assert detail["code"] == "WH-409-EVAL_BLOCKED"
        assert detail["details"]["eval_run_no"] == "EV-BLOCK-0001"
    finally:
        with get_session() as session:
            session.query(AiEvalRun).filter(AiEvalRun.run_no == "EV-BLOCK-0001").delete()
            session.commit()


def test_ai_closure_shape(client):
    data = client.get("/api/v1/ai/closure").json()["data"]
    for key in ("runs", "outcomes", "revisions", "evaluation", "releases", "gaps", "closed"):
        assert key in data
    assert "adoption_rate" in data["outcomes"]
    assert "gate" in data["evaluation"]
