"""知识库多租户隔离：G1 解析、单/多租户模式切换、交叉不可见。

关键口径（方案 §1.1 / §7）：
- 单租户模式（默认）：`X-Tenant` 头被**忽略**，所有数据落 default；
- 多租户模式：不认识的租户 / 不属于你的租户 → **404**（不是 403），
  不泄漏存在性；
- 交叉矩阵：租户 A 的文档，对钉在租户 B 的请求不可读也不可枚举。
"""

from __future__ import annotations

import pytest

from core.config import get_settings

TENANT_A = "TN-0001"
TENANT_B = "TN-0002"

DOC_A = "# 租户A文档\n\n租户A的专属退货政策，时限15天。"
DOC_B = "# 租户B文档\n\n租户B的专属物流政策，时效20天。"


@pytest.fixture()
def patch_settings():
    """Settings 是 frozen dataclass，覆盖配置走 override_settings。"""
    from core.config import Settings, override_settings

    base = get_settings()

    def _patch(**fields):
        override_settings(Settings(**{**base.__dict__, **fields}))

    yield _patch
    override_settings(base)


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
def multi_tenant(client, patch_settings):
    """打开多租户开关并预置两个租户。yield 后还原配置。"""
    patch_settings(rag_multi_tenant=True)
    for name, code in (("租户甲", TENANT_A), ("租户乙", TENANT_B)):
        resp = client.post(
            "/api/v1/knowledge/tenants",
            json={"name": name, "code": code},
        )
        assert resp.status_code == 201, resp.text
    yield


@pytest.fixture()
def jwt_multi_tenant(client, patch_settings):
    """多租户 + jwt，并为刘洋（WH 部门）建租户成员关系。

    多租户要求真实 user_id，dev/token 的静态身份没有，所以这条路径只能用
    登录令牌走；成员关系按 profile.user_id 建立，与生产口径一致。
    """
    from datetime import UTC, datetime

    from core.db.models import KbTenant, KbTenantUser
    from core.db.session import get_session
    from core.ids import ulid

    patch_settings(rag_multi_tenant=True, auth_mode="jwt")
    login = client.post("/api/v1/auth/login", json={"username": "liuyang", "password": "Demo@2026"})
    assert login.status_code == 200, login.text
    data = login.json()["data"]
    headers = {"Authorization": f"Bearer {data['token']}"}
    user_id = data["profile"]["user_id"]

    # 建租户须 knowledge:admin，刘洋没有；dev admin 头在 jwt 模式下被忽略，
    # 所以直接写库——建租户的 HTTP 路径另有用例覆盖，这里只关心成员判定。
    now = datetime.now(UTC)
    with get_session() as db:
        db.add(
            KbTenant(
                id=ulid(),
                code=TENANT_A,
                name="租户甲",
                isolation="logical",
                status="active",
                created_by="pytest",
                created_at=now,
            )
        )
        db.flush()
        db.add(
            KbTenantUser(id=ulid(), tenant_id=TENANT_A, user_id=user_id, role="owner", created_at=now)
        )
        db.commit()
    yield {"headers": headers, "user_id": user_id}


@pytest.fixture()
def jwt_admin_headers(client, patch_settings):
    """多租户 + jwt 平台管理员，用于验证租户管理入口的真实 user_id 守卫。"""
    patch_settings(rag_multi_tenant=True, auth_mode="jwt")
    login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "Demo@2026"})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['data']['token']}"}


def _upload_as(client, tenant: str, content: str):
    return client.post(
        "/api/v1/knowledge/documents",
        data={"text": content, "title": content.splitlines()[0][2:]},
        headers={"X-Tenant": tenant},
    )


def _ask_as(client, tenant: str, question: str):
    return client.post(
        "/api/v1/knowledge/query", json={"question": question}, headers={"X-Tenant": tenant}
    )


class TestSingleTenantMode:
    def test_x_tenant_header_ignored(self, client):
        """单租户模式：伪造 X-Tenant 不产生任何效果，数据落 default。"""
        resp = client.post(
            "/api/v1/knowledge/documents",
            data={"text": "# 单租户\n\n内容。", "title": "单租户"},
            headers={"X-Tenant": "TN-9999"},
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["document"]["tenant_id"] == "default"

    def test_tenants_endpoint_not_registered(self, client):
        """多租户关闭时不注册租户管理端点（方案 §9 端点 7）。"""
        assert client.get("/api/v1/knowledge/tenants").status_code in (404, 405)

    def test_default_tenant_seeded_lazily(self, client):
        """第一次用到知识库时才种 default 租户行，没启用的部署不多一行。"""
        from core.db.models import KbTenant
        from core.db.session import get_session

        client.post("/api/v1/knowledge/documents", data={"text": "# t\n\nx", "title": "t"})
        with get_session() as db:
            row = db.query(KbTenant).filter(KbTenant.code == "default").one_or_none()
        assert row is not None and row.isolation == "logical"


class TestMultiTenantMode:
    def test_missing_header_rejected(self, client, multi_tenant):
        """多租户模式必须显式声明租户：没有头不给"猜默认"的路径。"""
        resp = client.post("/api/v1/knowledge/query", json={"question": "退货"})
        assert resp.status_code == 400
        assert "X-Tenant" in resp.json()["error"]["message"]

    def test_unknown_tenant_404(self, client, multi_tenant):
        """不认识的租户 → 404。跨租户与不存在共用响应，防存在性探测。"""
        resp = client.get("/api/v1/knowledge/documents", headers={"X-Tenant": "TN-9999"})
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "WH-404-NOT_FOUND"

    def test_cross_tenant_document_invisible(self, client, multi_tenant):
        """交叉矩阵：A 的文档对钉在 B 的请求不可读、不可枚举。"""
        upload = _upload_as(client, TENANT_A, DOC_A)
        assert upload.status_code == 201, upload.text
        doc_id = upload.json()["data"]["document"]["id"]

        # B 的列表里没有 A 的文档
        listing = client.get("/api/v1/knowledge/documents", headers={"X-Tenant": TENANT_B}).json()["data"]
        assert listing["total"] == 0
        # B 的详情是 404，不是 403
        assert client.get(f"/api/v1/knowledge/documents/{doc_id}", headers={"X-Tenant": TENANT_B}).status_code == 404
        # B 的检索召不回 A 的内容（同一份 embedding 口径，词法相关性成立）
        hits = _ask_as(client, TENANT_B, "退货政策 时限").json()["data"]
        assert hits["insufficient_context"] is True
        # B 也删不掉 A 的文档
        assert client.delete(f"/api/v1/knowledge/documents/{doc_id}", headers={"X-Tenant": TENANT_B}).status_code == 404

    def test_tenant_a_still_sees_own_data(self, client, multi_tenant):
        """隔离不能误伤：A 自己的数据、自己的问答都正常。"""
        _upload_as(client, TENANT_A, DOC_A)
        listing = client.get("/api/v1/knowledge/documents", headers={"X-Tenant": TENANT_A}).json()["data"]
        assert listing["total"] == 1
        hits = _ask_as(client, TENANT_A, "退货政策 时限").json()["data"]
        assert hits["insufficient_context"] is False
        assert hits["citations"][0]["title"] == "租户A文档"

    def test_tenants_endpoint_registered_and_gated(self, client, multi_tenant):
        resp = client.get("/api/v1/knowledge/tenants")
        assert resp.status_code == 200, resp.text
        codes = {item["code"] for item in resp.json()["data"]["items"]}
        # default 租户只在单租户路径上懒创建，这里只有显式建的两个
        assert {TENANT_A, TENANT_B} <= codes

    def test_tenants_endpoint_gated_when_off(self, client):
        """多租户关闭时：端点存在但运行期 404。"""
        resp = client.get("/api/v1/knowledge/tenants")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "WH-404-NOT_FOUND"

    def test_create_tenant_auto_code(self, client, multi_tenant):
        resp = client.post("/api/v1/knowledge/tenants", json={"name": "新租户"})
        assert resp.status_code == 201, resp.text
        code = resp.json()["data"]["code"]
        assert code.startswith("TN-")

    def test_create_duplicate_code_409(self, client, multi_tenant):
        resp = client.post("/api/v1/knowledge/tenants", json={"name": "重复", "code": TENANT_A})
        assert resp.status_code == 409

    def test_create_duplicate_code_normalized_409(self, client, multi_tenant):
        """查重必须用归一化后的编码：TN-0001 已存在时传小写 / 缺前缀的
        变体也要 409——否则查重漏检，落库撞唯一键变 500。"""
        for variant in ("tn-0001", "0001", "TN-0001", "tn-0001 "):
            resp = client.post("/api/v1/knowledge/tenants", json={"name": "重复", "code": variant})
            assert resp.status_code == 409, (variant, resp.text)

    def test_create_tenant_code_gets_prefix(self, client, multi_tenant):
        """缺前缀的编码自动补 TN-，与查重同一形态（normalize_tenant_code）。"""
        resp = client.post("/api/v1/knowledge/tenants", json={"name": "补前缀", "code": "9001"})
        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["code"] == "TN-9001"

    def test_disabled_tenant_404(self, client, multi_tenant):
        """停用的租户对所有人都是 404（包括 admin）——停用即关门。"""
        from core.db.models import KbTenant
        from core.db.session import get_session

        with get_session() as db:
            row = db.query(KbTenant).filter(KbTenant.code == TENANT_B).one()
            row.status = "disabled"
            db.commit()
        assert client.get("/api/v1/knowledge/documents", headers={"X-Tenant": TENANT_B}).status_code == 404

    def test_dev_non_admin_gets_explicit_jwt_required(self, client, multi_tenant):
        """dev 非 admin：明确 400 指向 jwt，不再用 404 冒充"租户不存在"。"""
        # wh_manager 有 knowledge:read，确保请求能穿过路由级权限闸门到达 G1。
        resp = client.get(
            "/api/v1/knowledge/documents",
            headers={"X-Tenant": TENANT_A, "X-Role": "wh_manager", "X-Actor-Id": "no-user-id"},
        )
        assert resp.status_code == 400, resp.text
        body = resp.json()["error"]
        assert body["code"] == "WH-400-JWT_REQUIRED"
        assert "jwt" in body["message"]
        assert "login" in body["details"]["hint"]

    def test_token_mode_non_admin_gets_explicit_jwt_required(self, client, patch_settings):
        """token 静态凭据也没有 user_id，同样直接拒绝而不是 404。"""
        # 先用 dev admin 建好租户，确保后面的 400 不是"租户不存在"造成的。
        patch_settings(rag_multi_tenant=True)
        assert client.post("/api/v1/knowledge/tenants", json={"code": TENANT_A, "name": "租户甲"}).status_code == 201

        patch_settings(
            rag_multi_tenant=True,
            auth_mode="token",
            api_tokens=(("tk-knowledge-reader", "wh_manager", "svc-reader"),),
        )
        resp = client.get(
            "/api/v1/knowledge/documents",
            headers={"X-Tenant": TENANT_A, "Authorization": "Bearer tk-knowledge-reader"},
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "WH-400-JWT_REQUIRED"

    def test_dev_admin_can_still_manage_tenants(self, client, multi_tenant):
        """dev admin 的平台管理员豁免与 G1 一致，Bootstrap 路径不能被守卫挡死。"""
        assert client.get("/api/v1/knowledge/tenants").status_code == 200
        created = client.post(
            "/api/v1/knowledge/tenants", json={"name": "租户丙", "code": "TN-0003"}
        )
        assert created.status_code == 201, created.text

    def test_token_static_admin_cannot_manage_tenants(self, client, patch_settings):
        """token 静态身份即便角色 admin 也没有 user_id，租户管理入口必须拒绝。"""
        patch_settings(
            rag_multi_tenant=True,
            auth_mode="token",
            api_tokens=(("tk-tenant-admin", "admin", "svc-admin"),),
        )
        resp = client.get(
            "/api/v1/knowledge/tenants",
            headers={"Authorization": "Bearer tk-tenant-admin"},
        )
        assert resp.status_code == 400, resp.text
        body = resp.json()["error"]
        assert body["code"] == "WH-400-JWT_REQUIRED"
        assert "jwt" in body["message"]

    def test_jwt_admin_can_manage_tenants(self, client, jwt_admin_headers):
        """jwt 平台管理员带真实 user_id：租户管理入口放行。"""
        created = client.post(
            "/api/v1/knowledge/tenants",
            json={"name": "租户丙", "code": "TN-0003"},
            headers=jwt_admin_headers,
        )
        assert created.status_code == 201, created.text

    def test_jwt_real_member_can_access(self, client, jwt_multi_tenant):
        """jwt + 真实 user_id + 成员关系：隔离不能误伤合法成员。"""
        headers = {**jwt_multi_tenant["headers"], "X-Tenant": TENANT_A}
        resp = client.get("/api/v1/knowledge/documents", headers=headers)
        assert resp.status_code == 200, resp.text

    def test_jwt_user_without_membership_404(self, client, jwt_multi_tenant, patch_settings):
        """jwt 用户不属于该租户时仍是 404，跨租户不泄漏存在性。"""
        from datetime import UTC, datetime

        from core.db.models import KbTenant
        from core.db.session import get_session
        from core.ids import ulid

        with get_session() as db:
            db.add(
                KbTenant(
                    id=ulid(),
                    code=TENANT_B,
                    name="租户乙",
                    isolation="logical",
                    status="active",
                    created_by="pytest",
                    created_at=datetime.now(UTC),
                )
            )
            db.commit()
        headers = {**jwt_multi_tenant["headers"], "X-Tenant": TENANT_B}
        resp = client.get("/api/v1/knowledge/documents", headers=headers)
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "WH-404-NOT_FOUND"


class TestRequestCtxGuard:
    """`require_real_user()` 是静态身份与真实用户身份的唯一分界线。"""

    def _ctx(self, **fields):
        from apps.api.deps import RequestCtx

        defaults = {
            "session": None,
            "clock": None,
            "settings": get_settings(),
            "actor": "svc-static",
            "role": "viewer",
            "trace_id": "TR-GUARD",
        }
        defaults.update(fields)
        return RequestCtx(**defaults)

    def test_static_identity_rejected_with_jwt_required(self):
        """dev/token 的 user_id 为空：统一 400，不给空串流进下游查询。"""
        from core.errors import ApiError

        with pytest.raises(ApiError) as exc:
            self._ctx().require_real_user()
        assert exc.value.status_code == 400
        assert exc.value.code == "WH-400-JWT_REQUIRED"
        assert "jwt" in exc.value.message
        assert "login" in exc.value.details["hint"]

    def test_jwt_identity_returns_real_user_id(self):
        """jwt 身份带真实 user_id：守卫只校验、不改写身份。"""
        assert self._ctx(user_id="USR-GUARD-1", role="wh_manager").require_real_user() == "USR-GUARD-1"


class TestTenantIsolationUnit:
    """G2 单元级：TenantScope 构造的语句逐条带租户谓词（SQLite 没有 RLS，
    应用层谓词必须显式断言——方案 §12 限制 5）。"""

    def test_documents_stmt_always_has_tenant_predicate(self, client):
        from core.knowledge.repo import TenantScope

        for kwargs in ({}, {"status": "ready"}, {"keyword": "退货"}, {"include_deleted": True}):
            stmt = TenantScope("TN-X").documents_stmt(**kwargs)
            compiled = stmt.compile()
            params = compiled.params
            assert params.get("tenant_id_1") == "TN-X", f"谓词缺失：{kwargs}"

    def test_ready_chunks_stmt_filters_store_keys(self):
        from core.knowledge.repo import TenantScope

        # 空集显全拒：语句可编译且带租户谓词；结果层行为由行为测试覆盖
        stmt = TenantScope("default").ready_chunks_stmt(store_keys=frozenset())
        assert "tenant_id" in str(stmt.compile())
        # None = 不限：语句不带 store_key 过滤
        stmt2 = TenantScope("default").ready_chunks_stmt(store_keys=None)
        assert "store_key" not in str(stmt2.compile())

    def test_scope_pinns_tenant(self):
        """TenantScope.__slots__ 只声明 tenant_id：钉住租户后没有可变的
        钩子（换租户必须重新走 G1 解析，不能在对象上改字段）。"""
        from core.knowledge.repo import TenantScope

        scope = TenantScope("default")
        assert scope.tenant_id == "default"
        with pytest.raises(AttributeError):
            scope.other = 1  # type: ignore[attr-defined]


class TestKnowledgeMeta:
    """GET /meta/knowledge：P44 前端的显隐与提示依据。

    合同就两条：multi_tenant 开关如实回传；embed_mode 解析成**实际生效值**
    （auto → llm_enabled ? hub : hashing），前端不复制判定逻辑。
    """

    def test_meta_default_mode(self, client):
        data = client.get("/api/v1/meta/knowledge").json()["data"]
        assert data["rag_multi_tenant"] is False
        # 测试环境没配 LLM：auto 必须解析为 hashing，不能把原始配置值漏出去
        assert data["rag_embed_mode"] == "hashing"

    def test_meta_multi_tenant_on(self, client, patch_settings):
        patch_settings(rag_multi_tenant=True)
        data = client.get("/api/v1/meta/knowledge").json()["data"]
        assert data["rag_multi_tenant"] is True

    def test_meta_embed_mode_explicit_hashing(self, client, patch_settings):
        patch_settings(rag_embed_mode="hashing")
        data = client.get("/api/v1/meta/knowledge").json()["data"]
        assert data["rag_embed_mode"] == "hashing"


class TestKnowledgeMeta:
    """GET /meta/knowledge：P44 前端的显隐与提示依据。

    合同就两条：multi_tenant 开关如实回传；embed_mode 解析成**实际生效值**
    （auto → llm_enabled ? hub : hashing），前端不复制判定逻辑。
    """

    def test_meta_default_mode(self, client):
        data = client.get("/api/v1/meta/knowledge").json()["data"]
        assert data["rag_multi_tenant"] is False
        # 测试环境没配 LLM：auto 必须解析为 hashing，不能把原始配置值漏出去
        assert data["rag_embed_mode"] == "hashing"

    def test_meta_multi_tenant_on(self, client, patch_settings):
        patch_settings(rag_multi_tenant=True)
        data = client.get("/api/v1/meta/knowledge").json()["data"]
        assert data["rag_multi_tenant"] is True

    def test_meta_embed_mode_explicit_hashing(self, client, patch_settings):
        patch_settings(rag_embed_mode="hashing")
        data = client.get("/api/v1/meta/knowledge").json()["data"]
        assert data["rag_embed_mode"] == "hashing"
