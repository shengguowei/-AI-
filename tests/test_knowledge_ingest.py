"""知识库入库管线：状态机、幂等去重、软删、重建、失败路径。

覆盖方案 §11 P0 验收的口径：状态机每条边、幂等（不重复计费）、
"删除后检索不再返回"、失败是文档状态而不是 HTTP 错误。
"""

from __future__ import annotations

import hashlib

import pytest

from core.db.models import KbChunk, KbDocument
from core.knowledge import chunker, service
from core.knowledge.repo import TenantScope

DOC_TEXT = """# 跨境电商退货制度

退货时限为自签收之日起30天，超期不予受理。

## 超期处理

超期件转人工审核，由客服主管确认后转残次库。

## 例外情形

大促期间（黑五、网一）时限顺延7天。
"""

DOC_TEXT_V2 = DOC_TEXT + "\n\n## 新增条款\n\n2026年起新增：退货需附原包装。"


@pytest.fixture(autouse=True)
def _kb_clean():
    """kb 域每个用例前清库。知识库测试共用一个会话级数据库，
    不清的话"total == 1"、"insufficient_context"这类断言会被前一个
    用例的文档污染。业务表不动——mock/reset 只管业务域，kb_* 的
    清理只在这里需要。"""
    from core.db.models import KbAcl, KbIngestJob, KbQueryLog, KbTenant, KbTenantUser
    from core.db.session import get_session

    with get_session() as db:
        for model in (KbChunk, KbIngestJob, KbQueryLog, KbDocument, KbAcl, KbTenantUser, KbTenant):
            db.query(model).delete()
        db.commit()
    yield


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _upload(client, content: str = DOC_TEXT, title: str = "退货制度", **extra):
    return client.post(
        "/api/v1/knowledge/documents",
        data={"text": content, "title": title, **extra},
    )


# ---------------------------------------------------------------------------
# 上传与状态机
# ---------------------------------------------------------------------------

class TestUpload:
    def test_upload_inline_ready(self, client):
        """P0 内联执行：返回时已是终态 ready，chunk 数与内容一致。"""
        resp = _upload(client)
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        doc = data["document"]
        assert doc["status"] == "ready"
        assert doc["chunk_count"] > 0
        assert doc["source"] == "text"
        assert doc["tenant_id"] == "default"
        assert data["job"]["stage"] == "ready"
        assert data["job"]["attempts"] == 1
        # G4：响应键必须等于白名单（多余字段会被这里抓出来）
        assert set(doc.keys()) == {
            "id", "tenant_id", "title", "source", "store_key", "status", "version",
            "chunk_count", "error_code", "byte_size", "ext", "created_by",
            "created_at", "updated_at", "deleted_at",
        }
        assert "content_hash" not in doc
        assert "storage_path" not in doc

    def test_upload_file_md(self, client):
        """multipart 文件上传与 markdown 解析。"""
        resp = client.post(
            "/api/v1/knowledge/documents",
            files={"file": ("policy.md", DOC_TEXT.encode("utf-8"), "text/markdown")},
        )
        assert resp.status_code == 201, resp.text
        doc = resp.json()["data"]["document"]
        assert doc["ext"] == ".md"
        assert doc["title"] == "policy"  # 缺省取文件名（去扩展名）
        assert doc["status"] == "ready"

    def test_upload_rejects_unsupported_ext(self, client):
        resp = client.post(
            "/api/v1/knowledge/documents",
            files={"file": ("photo.png", b"\x89PNG", "image/png")},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"

    def test_upload_requires_file_or_text(self, client):
        resp = client.post("/api/v1/knowledge/documents", data={})
        assert resp.status_code == 400

    def test_upload_rejects_both(self, client):
        resp = client.post(
            "/api/v1/knowledge/documents",
            data={"text": "abc"}, files={"file": ("a.txt", b"abc", "text/plain")},
        )
        assert resp.status_code == 400

    def test_empty_text_rejected(self, client):
        resp = client.post("/api/v1/knowledge/documents", data={"text": "   "})
        assert resp.status_code == 400

    def test_heading_path_in_chunks(self, client):
        """切块按标题层级，heading_path 是从根到当前位置的路径。"""
        resp = _upload(client)
        doc_id = resp.json()["data"]["document"]["id"]
        detail = client.get(f"/api/v1/knowledge/documents/{doc_id}").json()["data"]
        paths = {c["heading_path"] for c in detail["chunk_preview"]}
        assert "跨境电商退货制度 / 超期处理" in paths
        assert "跨境电商退货制度 / 例外情形" in paths
        # 预览不含向量（向量根本不该出现在任何出参里）
        assert all("embedding" not in c for c in detail["chunk_preview"])


# ---------------------------------------------------------------------------
# 幂等与版本
# ---------------------------------------------------------------------------

class TestIdempotency:
    def test_same_content_deduplicated(self, client):
        first = _upload(client).json()["data"]
        second = _upload(client).json()["data"]
        assert second["deduplicated"] is True
        assert second["document"]["id"] == first["document"]["id"]
        assert second["job"]["stage"] == "superseded"
        # 不重复建行
        assert client.get("/api/v1/knowledge/documents").json()["data"]["total"] == 1

    def test_reupload_after_delete_restores_row(self, client):
        """软删后重传同一份内容：原位恢复（唯一键决定不能建新行）。"""
        doc = _upload(client).json()["data"]["document"]
        assert client.delete(f"/api/v1/knowledge/documents/{doc['id']}").status_code == 200
        second = _upload(client).json()["data"]
        assert second["deduplicated"] is False
        assert second["document"]["id"] == doc["id"]  # 同一行
        assert second["document"]["version"] == doc["version"] + 1
        assert second["document"]["status"] == "ready"

    def test_same_title_different_content_is_new_doc(self, client):
        _upload(client, title="退货制度")
        resp = _upload(client, content=DOC_TEXT_V2, title="退货制度")
        assert resp.json()["data"]["deduplicated"] is False
        assert client.get("/api/v1/knowledge/documents").json()["data"]["total"] == 2


# ---------------------------------------------------------------------------
# 删除与检索可见性
# ---------------------------------------------------------------------------

class TestDelete:
    def test_delete_then_query_finds_nothing(self, client):
        doc = _upload(client).json()["data"]["document"]
        resp = client.post("/api/v1/knowledge/query", json={"question": "退货时限"})
        assert len(resp.json()["data"]["citations"]) > 0

        del_resp = client.delete(f"/api/v1/knowledge/documents/{doc['id']}")
        assert del_resp.status_code == 200
        assert del_resp.json()["data"]["chunks_removed"] == doc["chunk_count"]

        after = client.post("/api/v1/knowledge/query", json={"question": "退货时限"})
        assert after.json()["data"]["insufficient_context"] is True

    def test_delete_is_soft(self, client):
        doc = _upload(client).json()["data"]["document"]
        client.delete(f"/api/v1/knowledge/documents/{doc['id']}")
        # 软删：列表默认不见，详情 404，include_deleted 可见
        assert client.get("/api/v1/knowledge/documents").json()["data"]["total"] == 0
        assert client.get(f"/api/v1/knowledge/documents/{doc['id']}").status_code == 404
        listing = client.get("/api/v1/knowledge/documents?include_deleted=true").json()["data"]
        assert listing["total"] == 1
        assert listing["items"][0]["deleted_at"] is not None
        # 审计落了
        audit = client.get("/api/v1/audit/action-logs?decision=kb_document_deleted").json()
        assert any(item["decision"] == "kb_document_deleted" for item in audit["data"])

    def test_double_delete_returns_404(self, client):
        """软删后文档不可见：二次删除是 404 而不是 409——与"跨租户/
        不存在共用 404"同一口径，不给调用方区分"曾删除过"的信息。"""
        doc = _upload(client).json()["data"]["document"]
        client.delete(f"/api/v1/knowledge/documents/{doc['id']}")
        resp = client.delete(f"/api/v1/knowledge/documents/{doc['id']}")
        assert resp.status_code == 404

    def test_missing_document_404(self, client):
        assert client.get("/api/v1/knowledge/documents/KBDO-NONE").status_code == 404


# ---------------------------------------------------------------------------
# 重建
# ---------------------------------------------------------------------------

class TestReindex:
    def test_reindex_rebuilds_chunks(self, client):
        doc = _upload(client).json()["data"]["document"]
        # 直接改库模拟"换切块参数后重建"的前置：先手工清空再重建
        resp = client.post(f"/api/v1/knowledge/documents/{doc['id']}/reindex")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["document"]["status"] == "ready"
        assert data["document"]["version"] == doc["version"] + 1
        assert data["document"]["chunk_count"] == doc["chunk_count"]
        assert data["job"]["stage"] == "ready"

    def test_reindex_deleted_conflict(self, client):
        doc = _upload(client).json()["data"]["document"]
        client.delete(f"/api/v1/knowledge/documents/{doc['id']}")
        assert client.post(f"/api/v1/knowledge/documents/{doc['id']}/reindex").status_code == 409


# ---------------------------------------------------------------------------
# 失败路径（失败是文档状态，不是 HTTP 错误）
# ---------------------------------------------------------------------------

@pytest.fixture()
def patch_settings():
    """Settings 是 frozen dataclass，覆盖配置走 override_settings。
    yield 后还原，避免污染同会话的后续用例。"""
    from core.config import Settings, get_settings, override_settings

    base = get_settings()
    applied: list[Settings] = []

    def _patch(**fields):
        patched = Settings(**{**base.__dict__, **fields})
        override_settings(patched)
        applied.append(patched)
        return patched

    yield _patch
    override_settings(base)


class TestFailurePaths:
    def test_unparsable_content_fails_document(self, client):
        """二进制冒充 .txt：解析失败 → status=failed + error_code，HTTP 202。"""
        resp = client.post(
            "/api/v1/knowledge/documents",
            files={"file": ("broken.txt", b"\x00\x01\x02\xff\xfe", "text/plain")},
        )
        assert resp.status_code == 202
        doc = resp.json()["data"]["document"]
        assert doc["status"] == "failed"
        assert doc["error_code"] == "parse_encoding"
        assert resp.json()["data"]["job"]["stage"] == "failed"
        assert resp.json()["data"]["job"]["error_message"]

    def test_failed_document_not_searchable(self, client):
        client.post(
            "/api/v1/knowledge/documents",
            files={"file": ("broken.txt", b"\x00\x01\x02\xff\xfe", "text/plain")},
        )
        resp = client.post("/api/v1/knowledge/query", json={"question": "任何问题"})
        assert resp.json()["data"]["insufficient_context"] is True

    def test_scale_limit_rejects_before_write(self, client, monkeypatch, patch_settings):
        """规模上限在写入前判定：不会留下半篇文档的 chunk。"""
        import core.knowledge.index as kb_index

        monkeypatch.setattr(kb_index, "_np", None)  # 强制纯 Python 路径，测试不依赖 numpy
        patch_settings(rag_max_chunks=1, rag_max_chunks_no_numpy=1)
        resp = _upload(client, content=DOC_TEXT + DOC_TEXT_V2)
        assert resp.status_code == 202
        doc = resp.json()["data"]["document"]
        assert doc["status"] == "failed"
        assert doc["error_code"] == "scale_exceeded"
        # 半篇都没写进去
        assert doc["chunk_count"] == 0

    def test_empty_document_fails(self, client):
        resp = client.post(
            "/api/v1/knowledge/documents",
            files={"file": ("empty.txt", b"", "text/plain")},
        )
        assert resp.status_code == 400  # 上传校验：空文件在建行之前就拒


# ---------------------------------------------------------------------------
# 单元级：切块与规范化
# ---------------------------------------------------------------------------

class TestChunker:
    def test_normalize_strips_page_headers(self):
        pdf_like = "".join(
            f"公司退货政策\n正文第{i}页内容，退货时限三十天。\n- 第{i}页 -\n" for i in range(1, 6)
        )
        norm = chunker.normalize(pdf_like)
        assert norm.count("公司退货政策") == 0
        assert norm.count("第") == 0 or "- 第" not in norm

    def test_normalize_keeps_table_rows(self):
        """连续相同的行是表格数据，不是页眉，不能删。"""
        table = "\n".join(["SKU-001 | 无"] * 10)
        assert chunker.normalize(table).count("无") == 10

    def test_normalize_keeps_heading_lines(self):
        """标题行行尾没有句读是常态，软换行合并绝不能把标题吞进正文——
        否则 heading_path 从此对不上原文位置，引用点不回去。"""
        text = "# 退货政策\n所有商品支持7天退货\n\n# 质量标准\n外观无划痕"
        segments = chunker.chunk(chunker.normalize(text))
        assert [seg.heading_path for seg in segments] == ["退货政策", "质量标准"]
        assert segments[0].text == "所有商品支持7天退货"

    def test_normalize_keeps_paragraph_breaks(self):
        """无句读结尾的段落之间双换行是段落边界，不是软换行——粘掉它
        两段就会挤进同一个 chunk，heading_path 与引用位置全错。"""
        assert "\n\n" in chunker.normalize("第一段无句读结尾\n\n第二段无句读结尾")

    def test_normalize_keeps_list_lines(self):
        """相邻列表项行尾同样没有句读，合并会把它们粘成一个词串。"""
        norm = chunker.normalize("退货流程：\n- 提交申请\n- 等待审核")
        assert "- 提交申请\n- 等待审核" in norm

    def test_chunk_overlap_bounded(self):
        text = "。" * 1 + "退货时限三十天。" * 100
        segments = chunker.chunk(chunker.normalize(text), max_chars=100, overlap=20)
        assert len(segments) >= 2
        for seg in segments:
            assert len(seg.text) <= 160  # 上限 + 少量句读残留

    def test_chunk_rejects_bad_overlap(self):
        import pytest

        with pytest.raises(ValueError):
            chunker.chunk("abc", max_chars=100, overlap=100)

    def test_seq_contiguous(self):
        segments = chunker.chunk(chunker.normalize(DOC_TEXT * 20), max_chars=200, overlap=30)
        assert [s.seq for s in segments] == list(range(len(segments)))


# ---------------------------------------------------------------------------
# 单元级：入库管线（绕过 HTTP，直接验证软删行恢复与唯一键）
# ---------------------------------------------------------------------------

class TestServiceUnit:
    def test_find_by_hash_includes_deleted(self, client):
        """幂等查找必须含软删行，否则重传撞唯一键。"""
        from core.clock import DbClock
        from core.config import get_settings
        from core.db.session import get_session
        from core.knowledge.embedding import HashingEmbedder

        with get_session() as db:
            clock = DbClock(db)
            scope = TenantScope("default")
            content = "单元测试文档内容，用于哈希查找。" * 5
            result = service.run_ingest(
                db, scope, title="单元", source="text", ext=".txt",
                content=content.encode("utf-8"),
                settings=get_settings(),
                embedder=HashingEmbedder(1024),
                clock=clock, actor="pytest",
            )
            db.commit()
            doc_id = result.document.id
            service.delete_document(db, scope, result.document, clock)
            db.commit()
            found = scope.find_by_hash(db, _hash(content))
            assert found is not None and found.id == doc_id
            # 清理：物理删，避免污染其它用例的检索
            row = db.query(KbDocument).filter(KbDocument.id == doc_id).one()
            for chunk_row in db.query(KbChunk).filter(KbChunk.document_id == doc_id).all():
                db.delete(chunk_row)
            db.delete(row)
            db.commit()
