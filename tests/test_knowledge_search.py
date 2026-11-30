"""知识库检索：引用、预算、G3 断言、查询留痕与生成回落。"""

from __future__ import annotations

import pytest

from core.config import get_settings
from core.errors import ApiError
from core.knowledge import index
from core.knowledge.embedding import HashingEmbedder, deserialize_vector, serialize_vector
from core.knowledge.repo import TenantScope

DOC_A = """# 退货政策

退货时限为自签收之日起30天，超期不予受理。

## 超期处理

超期件转人工审核，由客服主管确认。
"""

DOC_B = """# 物流时效

美西头程海运为35到40天，空运为7到10天。

## 旺季附加

黑五期间海运顺延5天。
"""


@pytest.fixture(autouse=True)
def _kb_clean():
    """kb 域每个用例前清库（理由见 test_knowledge_ingest.py）。"""
    from core.db.models import KbAcl, KbChunk, KbDocument, KbIngestJob, KbQueryLog, KbTenant, KbTenantUser
    from core.db.session import get_session

    with get_session() as db:
        for model in (KbChunk, KbIngestJob, KbQueryLog, KbDocument, KbAcl, KbTenantUser, KbTenant):
            db.query(model).delete()
        db.commit()
    yield


@pytest.fixture()
def patch_settings():
    """Settings 是 frozen dataclass，覆盖配置走 override_settings。"""
    from core.config import Settings, get_settings, override_settings

    base = get_settings()

    def _patch(**fields):
        override_settings(Settings(**{**base.__dict__, **fields}))

    yield _patch
    override_settings(base)


def _seed(client):
    for title, text in (("退货政策", DOC_A), ("物流时效", DOC_B)):
        resp = client.post("/api/v1/knowledge/documents", data={"text": text, "title": title})
        assert resp.status_code == 201, resp.text


def _ask(client, question, **body):
    return client.post("/api/v1/knowledge/query", json={"question": question, **body})


class TestQuery:
    def test_query_returns_citations(self, client):
        _seed(client)
        resp = _ask(client, "退货时限是多少天")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["insufficient_context"] is False
        assert len(data["citations"]) > 0
        top = data["citations"][0]
        # G4 白名单：引用只暴露可点回原文的字段
        assert set(top.keys()) == {"document_id", "chunk_id", "title", "heading_path", "seq", "score"}
        assert top["title"] == "退货政策"
        assert top["heading_path"] == "退货政策"
        assert 0 < top["score"] <= 1.0
        assert data["latency_ms"] >= 0

    def test_query_routes_to_right_doc(self, client):
        _seed(client)
        logistics = _ask(client, "海运头程要多少天").json()["data"]
        assert logistics["citations"][0]["title"] == "物流时效"

    def test_insufficient_context_skips_generation(self, client):
        """检索为空不调用 LLM：insufficient_context + answer 为空。"""
        _seed(client)
        data = _ask(client, "量子力学的波函数坍缩").json()["data"]
        assert data["insufficient_context"] is True
        assert data["answer"] is None
        assert data["generated"] is False
        assert data["citations"] == []

    def test_generate_with_null_llm_falls_back(self, client):
        """LLM 未配置（测试环境强制 NullLLM）：generate=True 不是错误，
        回落文本可展示，模型名可见。"""
        _seed(client)
        data = _ask(client, "退货时限是多少天", generate=True).json()["data"]
        assert data["insufficient_context"] is False
        assert data["generated"] is True
        assert data["answer"]
        assert data["answer_model"] == "null"

    def test_top_k_bounds(self, client):
        _seed(client)
        data = _ask(client, "退货", top_k=1).json()["data"]
        assert len(data["citations"]) <= 1

    def test_top_k_validated(self, client):
        resp = _ask(client, "退货", top_k=0)
        assert resp.status_code in (400, 422)
        resp = _ask(client, "退货", top_k=99)
        assert resp.status_code in (400, 422)

    def test_empty_question_rejected(self, client):
        resp = client.post("/api/v1/knowledge/query", json={"question": "   "})
        assert resp.status_code == 400

    def test_query_logged(self, client):
        _seed(client)
        _ask(client, "退货时限是多少天")
        # kb_query_log 的可见出口走审计页之外——直接查库验证留痕
        from core.db.models import KbQueryLog
        from core.db.session import get_session

        with get_session() as db:
            rows = list(db.query(KbQueryLog).all())
        assert len(rows) >= 1
        row = rows[-1]
        assert row.question == "退货时限是多少天"
        assert row.blocked is False
        assert row.actor == "pytest"
        assert row.top_score is not None and float(row.top_score) > 0


class TestAdjacentMerge:
    def test_merge_adjacent_seqs(self):
        def hit(seq):
            return index.Hit(
                chunk_id=f"c{seq}", document_id="d1", tenant_id="default",
                seq=seq, title="t", heading_path=None, text=f"第{seq}段", score=0.9 - seq * 0.01,
            )

        merged = index.merge_adjacent([hit(0), hit(1), hit(3)])
        # 0+1 相邻合并，3 独立；合并组分数取组内最高（0.9）
        assert len(merged) == 2
        assert merged[0].seq == 0 and "第0段" in merged[0].text and "第1段" in merged[0].text
        assert merged[1].seq == 3

    def test_merge_keeps_score_of_best(self):
        def hit(seq, score):
            return index.Hit("c", "d", "t", seq, "t", None, f"x{seq}", score)

        merged = index.merge_adjacent([hit(0, 0.9), hit(1, 0.5)])
        assert merged[0].seq == 0
        assert merged[0].score == 0.9
        assert "x0" in merged[0].text and "x1" in merged[0].text

    def test_non_adjacent_not_merged(self):
        def hit(seq):
            return index.Hit("c", "d", "t", seq, "t", None, f"x{seq}", 0.5)

        assert len(index.merge_adjacent([hit(0), hit(2)])) == 2


class TestContextBudget:
    def test_budget_truncates(self):
        def hit(seq, chars):
            return index.Hit("c", "d", "t", seq, "t", None, "字" * chars, 0.9 - seq * 0.1)

        kept, truncated = index.context_blocks([hit(0, 100), hit(1, 100), hit(2, 100)], 150)
        assert truncated is True
        assert len(kept) == 1

    def test_budget_always_keeps_first(self):
        hit = index.Hit("c", "d", "t", 0, "t", None, "字" * 5000, 0.9)
        kept, truncated = index.context_blocks([hit], 10)
        assert kept == [hit]
        assert truncated is False


class TestG3Assertion:
    """G3 是"最后一道断言"：G2 的谓词漏了，它必须把数据拦下来。
    单租户 HTTP 路径上 G1 钉住 default、谓词与断言用同一个租户，
    断言永远打不到——所以直测 index.search：把"请求租户"与
    "查询语句的租户"刻意错开，模拟"哪里漏了一行 where"。"""

    def test_tenant_mismatch_raises_500(self, client, monkeypatch):
        _seed(client)
        real_stmt = TenantScope.ready_chunks_stmt
        rows_scope = TenantScope("default")  # 数据实际所在租户
        request_scope = TenantScope("TN-OTHER")  # 请求钉住的租户

        def broken_stmt(self, *, store_keys=None):
            # G2 已失效：语句查的是 default，请求租户却是 TN-OTHER
            return real_stmt(rows_scope, store_keys=store_keys)

        monkeypatch.setattr(TenantScope, "ready_chunks_stmt", broken_stmt)
        from core.db.session import get_session
        from core.knowledge.embedding import HashingEmbedder

        embedder = HashingEmbedder(1024)
        with get_session() as db:
            with pytest.raises(ApiError) as exc_info:
                index.search(db, request_scope, embedder.embed_query("退货时限"),
                             settings=get_settings(), k=5)
        assert exc_info.value.status_code == 500
        assert exc_info.value.code == "WH-500-TENANT_VIOLATION"

    def test_blocked_query_recorded(self, client, monkeypatch):
        """G3 拦下的查询按 blocked=True 落 kb_query_log——生产告警的数据源。

        回归口径：service 必须**自己提交**这条审计。HTTP 层上 middleware
        对 500 一律回滚 session（deps.finalize_request），审计行若不提前
        commit 就会跟 500 一起被回滚——所以这里断言"不手工 commit 也查
        得到"，修一个"service 落了库、HTTP 层却永远看不到"的暗坑。
        """
        _seed(client)
        real_stmt = TenantScope.ready_chunks_stmt
        rows_scope = TenantScope("default")
        request_scope = TenantScope("TN-OTHER")

        def broken_stmt(self, *, store_keys=None):
            return real_stmt(rows_scope, store_keys=store_keys)

        monkeypatch.setattr(TenantScope, "ready_chunks_stmt", broken_stmt)
        from core.clock import DbClock
        from core.db.session import get_session
        from core.knowledge.embedding import HashingEmbedder

        embedder = HashingEmbedder(1024)
        with get_session() as db:
            clock = DbClock(db)
            with pytest.raises(ApiError):
                from core.knowledge.search import query as run_query

                run_query(
                    db, request_scope, question="退货时限是多少天",
                    settings=get_settings(), embedder=embedder,
                    actor="pytest", clock=clock,
                )
            # 故意不 commit——审计行由 service 内部提前提交

        from core.db.models import KbQueryLog

        with get_session() as db:
            blocked = list(db.query(KbQueryLog).filter(KbQueryLog.blocked.is_(True)).all())
            normal = list(db.query(KbQueryLog).filter(KbQueryLog.blocked.is_(False)).all())
        assert len(blocked) == 1
        assert blocked[0].question == "退货时限是多少天"
        assert len(normal) == 0  # 只有被拦的这一次查询


class TestEmbeddingContract:
    def test_serialize_roundtrip_f32(self):
        vector = [0.1 * (i % 7 - 3) for i in range(1024)]
        blob = serialize_vector(vector)
        assert len(blob) == 4096
        restored = deserialize_vector(blob)
        assert len(restored) == 1024
        assert all(abs(a - b) < 1e-6 for a, b in zip(vector, restored, strict=False))

    def test_hashing_embedder_deterministic(self):
        a = HashingEmbedder(1024).embed_query("退货政策")
        b = HashingEmbedder(1024).embed_query("退货政策")
        assert a == b  # 跨进程确定性：测试可复现的前提
        assert abs(sum(x * x for x in a) - 1.0) < 1e-9  # L2 归一化

    def test_hashing_related_vs_unrelated(self):
        embedder = HashingEmbedder(1024)

        def cos(x, y):
            return sum(p * q for p, q in zip(x, y, strict=False))

        v1 = embedder.embed_query("退货时限是三十天")
        v2 = embedder.embed_query("三十天内可以退货吗")
        v3 = embedder.embed_query("物流时效四十天")
        assert cos(v1, v2) > cos(v1, v3)  # 词法相关 > 无关

    def test_dims_mismatch_rejected(self, client, monkeypatch):
        """问题向量维度与配置不符 → 400，不算检索失败。"""
        _seed(client)
        real_embed = HashingEmbedder.embed_query

        def wrong_dims(self, text):
            return real_embed(self, text)[:512]

        monkeypatch.setattr(HashingEmbedder, "embed_query", wrong_dims)
        resp = _ask(client, "退货")
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "WH-400-INVALID_ARGUMENT"


class TestQueryEndpointGuards:
    def test_viewer_without_perm_403(self, client, as_role):
        as_role("viewer")
        resp = _ask(client, "退货")
        assert resp.status_code == 403

    def test_list_requires_read(self, client, as_role):
        _seed(client)
        as_role("viewer")
        assert client.get("/api/v1/knowledge/documents").status_code == 403

    def test_static_roles_have_no_knowledge_perm(self, client, as_role):
        """operator/viewer 是旧四角色（静态读全集，不含知识库）：
        列表、问答、删除全部 403。知识库权限只发给部门角色与管理层，
        静态读全集刻意不自动扩——新域的权限不该悄悄流向所有旧角色。"""
        as_role("operator")
        assert client.get("/api/v1/knowledge/documents").status_code == 403
        assert _ask(client, "退货").status_code == 403
        assert client.delete("/api/v1/knowledge/documents/x").status_code == 403

    def test_ops_specialist_can_write(self, client, as_role):
        as_role("ops_specialist")
        resp = client.post("/api/v1/knowledge/documents", data={"text": DOC_A, "title": "t"})
        assert resp.status_code == 201
