"""部门级登录权限：认证、令牌、越权与账号生命周期。

测试策略：
- **纯函数**（口令哈希、令牌编解码）直接断言，不碰数据库；
- **HTTP 层**复用 session 级 `client`，只把全局配置切到 jwt 模式。不新建
  TestClient——那会重跑一次 lifespan，把演示数据再装一遍，后续用例全被污染；
- 每个会改状态的用例自带还原，避免顺序依赖（这类污染最难排查：单跑绿、全量红）。
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from core.auth import rbac, service
from core.auth.password import (
    hash_password,
    needs_rehash,
    validate_password_strength,
    verify_password,
)
from core.auth.token import TokenError, issue_token, verify_token
from core.config import Settings, get_settings, override_settings
from core.db.session import session_scope

PASSWORD = "Demo@2026"
SECRET = "test-secret-key-for-auth-suite-0123456789"


def _login(client: TestClient, username: str, password: str = PASSWORD):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password})


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _token_of(client: TestClient, username: str, password: str = PASSWORD) -> str:
    response = _login(client, username, password)
    assert response.status_code == 200, response.text
    return response.json()["data"]["token"]


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def jwt_mode(client):
    """把全局配置切到 jwt 模式，结束后还原。

    直接调 `override_settings` 而不是重建 app：中间件在请求时才读
    `get_settings()`，所以切换对下一个请求立即生效，不用重启服务。
    """
    base = get_settings()
    override_settings(Settings(**{**base.__dict__, "auth_mode": "jwt"}))
    try:
        yield get_settings()
    finally:
        override_settings(base)


@pytest.fixture()
def unlock_all(client):
    """用例结束后把所有账号解锁、失败计数清零。"""
    yield
    from core.db.models import AppUser

    with session_scope() as session:
        for user in session.query(AppUser).all():
            user.locked_until = None
            user.failed_attempts = 0


# ---------------------------------------------------------------------------
# 口令哈希
# ---------------------------------------------------------------------------


def test_password_hash_is_salted():
    """同一口令两次哈希必须不同——否则"两个人用同一个密码"在库里一目了然。"""
    first = hash_password(PASSWORD)
    second = hash_password(PASSWORD)
    assert first != second
    assert verify_password(PASSWORD, first)
    assert verify_password(PASSWORD, second)
    assert not verify_password("wrong", first)


def test_password_hash_never_stores_plaintext():
    stored = hash_password(PASSWORD)
    assert PASSWORD not in stored
    assert stored.startswith("pbkdf2_sha256$")


def test_password_verify_tolerates_malformed_hash():
    """畸形哈希必须判失败，不能抛异常——否则一张脏数据就能把登录接口打成 500。"""
    for bad in ("", "not-a-hash", "pbkdf2_sha256$abc$x$y", "md5$1$a$b", "pbkdf2_sha256$0$aa$bb"):
        assert verify_password(PASSWORD, bad) is False


def test_needs_rehash_detects_old_cost():
    weak = hash_password(PASSWORD, iterations=1000)
    assert needs_rehash(weak) is True
    assert needs_rehash(hash_password(PASSWORD)) is False


def test_password_strength_rules():
    assert validate_password_strength("Wh@2026Demo") == []
    assert validate_password_strength("short") != []
    assert validate_password_strength("alllowercase") != []
    assert validate_password_strength("password123") != []


# ---------------------------------------------------------------------------
# 令牌
# ---------------------------------------------------------------------------


def _issue(**overrides):
    kwargs = {
        "secret": SECRET,
        "user_id": "u-test",
        "username": "tester",
        "role": "wh_manager",
        "dept": "WH",
        "token_version": 0,
    }
    kwargs.update(overrides)
    return issue_token(**kwargs)[0]


def test_token_roundtrip():
    claims = verify_token(_issue(), secret=SECRET)
    assert claims["usr"] == "tester"
    assert claims["rol"] == "wh_manager"
    assert claims["dep"] == "WH"


def test_token_rejects_wrong_secret():
    with pytest.raises(TokenError) as exc:
        verify_token(_issue(), secret="another-secret-entirely-000000")
    assert exc.value.reason == "bad_signature"


def test_token_rejects_tampered_payload():
    """把 rol 从 wh_manager 改成 admin 是最直接的越权尝试，签名必须对不上。"""
    import base64
    import json

    header, payload, signature = _issue().split(".")
    raw = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    raw["rol"] = "admin"
    forged = base64.urlsafe_b64encode(json.dumps(raw).encode()).rstrip(b"=").decode()
    with pytest.raises(TokenError):
        verify_token(f"{header}.{forged}.{signature}", secret=SECRET)


def test_token_rejects_alg_none():
    """JWT 最著名的漏洞：把 alg 改成 none 让服务端跳过验签。"""
    import base64
    import json

    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "u1", "usr": "x", "rol": "admin", "dep": "SYS", "ver": 0, "exp": 9999999999}).encode()
    ).rstrip(b"=").decode()
    with pytest.raises(TokenError) as exc:
        verify_token(f"{header}.{payload}.", secret=SECRET)
    assert exc.value.reason in ("bad_signature", "bad_alg")


def test_token_rejects_expired():
    expired = _issue(now=int(time.time()) - 7200, ttl_seconds=60)
    with pytest.raises(TokenError) as exc:
        verify_token(expired, secret=SECRET)
    assert exc.value.reason == "expired"


def test_token_rejects_missing_expiry():
    """没有 exp 的令牌等于永久后门，必须拒。"""
    import base64
    import hashlib
    import hmac
    import json

    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "u1", "usr": "x", "rol": "admin", "dep": "SYS", "ver": 0}).encode()
    ).rstrip(b"=").decode()
    signing_input = f"{header}.{payload}"
    signature = (
        base64.urlsafe_b64encode(
            hmac.new(SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
        )
        .rstrip(b"=")
        .decode()
    )
    with pytest.raises(TokenError) as exc:
        verify_token(f"{signing_input}.{signature}", secret=SECRET)
    assert exc.value.reason == "no_expiry"


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------


def test_login_returns_token_and_profile(client, jwt_mode):
    response = _login(client, "liuyang")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["token_type"] == "Bearer"
    assert data["profile"]["dept"]["code"] == "WH"
    assert data["profile"]["role"]["code"] == "wh_manager"
    assert "returns:grade" in data["profile"]["permissions"]


def test_login_wrong_password_is_401_and_audited(client, jwt_mode):
    from core.db.models import LoginAudit

    with session_scope() as session:
        before = session.query(LoginAudit).filter(LoginAudit.username == "chenhao").count()

    response = _login(client, "chenhao", "wrong-password")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WH-401-UNAUTHENTICATED"

    with session_scope() as session:
        after = session.query(LoginAudit).filter(LoginAudit.username == "chenhao").count()
    assert after == before + 1


def test_login_unknown_user_returns_same_message(client, jwt_mode):
    """账号不存在与口令错误必须给同一句话，否则可以批量枚举有效账号。"""
    missing = _login(client, "no_such_person")
    wrong = _login(client, "chenhao", "wrong-password")
    assert missing.status_code == wrong.status_code == 401
    assert missing.json()["error"]["message"] == wrong.json()["error"]["message"] == service.BAD_CREDENTIALS


def test_login_locks_after_repeated_failures(client, jwt_mode, unlock_all):
    for _ in range(service.MAX_FAILED_ATTEMPTS):
        assert _login(client, "sunli", "wrong-password").status_code == 401
    # 第 6 次即使口令正确也应被锁定拦下——这才是"5 次失败即锁"的真实含义
    response = _login(client, "sunli")
    assert response.status_code == 401
    assert response.json()["error"]["details"]["reason"] == "locked"


def test_login_rejects_disabled_account(client, jwt_mode):
    from core.db.models import AppUser

    with session_scope() as session:
        session.query(AppUser).filter(AppUser.username == "wujun").update({"status": "disabled"})
    try:
        response = _login(client, "wujun")
        assert response.status_code == 401
        assert response.json()["error"]["details"]["reason"] == "disabled"
    finally:
        with session_scope() as session:
            session.query(AppUser).filter(AppUser.username == "wujun").update({"status": "active"})


def test_login_with_matching_department_succeeds(client, jwt_mode):
    """部门与账号一致时才放行——这是"分部门登录"的正向对照。

    没有这一条，下面那条 401 可能只是"带部门就失败"的假阳性。
    """
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "liuyang", "password": PASSWORD, "dept_code": "WH"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["profile"]["dept"]["code"] == "WH"


def test_login_with_wrong_department_is_rejected(client, jwt_mode):
    """口令对、走错门：拒绝并留痕，且不累加失败次数。

    三件事一起断言，是因为它们各自都会以不同方式出错：
    - 不拒绝 → 部门选择变成纯装饰；
    - 不留痕 → 事后查不出"谁在敲哪个部门的门"；
    - 累加失败次数 → 知道口令的人用错部门连点五次就能锁死同事账号。
    """
    from core.db.models import AppUser, LoginAudit

    with session_scope() as session:
        user = session.query(AppUser).filter(AppUser.username == "liuyang").one()
        assert user.failed_attempts == 0

    response = client.post(
        "/api/v1/auth/login",
        json={"username": "liuyang", "password": PASSWORD, "dept_code": "PUR"},
    )
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["message"] == service.DEPT_MISMATCH
    assert error["details"]["reason"] == "dept_mismatch"

    with session_scope() as session:
        user = session.query(AppUser).filter(AppUser.username == "liuyang").one()
        assert user.failed_attempts == 0, "部门不符不应计入锁定次数"
        audit = (
            session.query(LoginAudit)
            .filter(LoginAudit.username == "liuyang", LoginAudit.reason == "dept_mismatch")
            .order_by(LoginAudit.at.desc(), LoginAudit.id.desc())
            .first()
        )
        assert audit is not None
        # 审计记的是"他声称的部门"，不是他的真实部门
        assert audit.dept_code == "PUR"


def test_login_without_department_stays_compatible(client, jwt_mode):
    """不传部门仍然可登录：脚本、冒烟测试与跨部门管理员不该被这条校验卡死。"""
    assert _login(client, "chenhao").status_code == 200


def test_demo_accounts_are_filtered_by_department(client, jwt_mode):
    """演示账号接口按部门过滤，登录页不需要拉全量再自己筛。"""
    response = client.get("/api/v1/auth/demo-accounts?dept_code=WH")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["enabled"] is True
    assert {item["dept_code"] for item in data["accounts"]} == {"WH"}
    assert {"liuyang", "wangfang"} == {item["username"] for item in data["accounts"]}

    # 小写也要认——URL 里的部门号是给人敲的，不该区分大小写
    lower = client.get("/api/v1/auth/demo-accounts?dept_code=wh").json()["data"]
    assert len(lower["accounts"]) == len(data["accounts"])


def test_profile_permission_groups_cover_every_permission(client, jwt_mode):
    """权限分组是"登录即告知能做什么"的载体，不能漏项也不能重复。"""
    profile = _login(client, "liuyang").json()["data"]["profile"]
    flat = [code for group in profile["permission_groups"] for code in group["codes"]]
    assert sorted(flat) == sorted(profile["permissions"])
    assert len(flat) == len(set(flat))
    for group in profile["permission_groups"]:
        assert group["count"] == len(group["codes"])


# ---------------------------------------------------------------------------
# 资源级隔离：菜单藏起来只是第一层，接口必须自己拒绝
# ---------------------------------------------------------------------------


def test_cs_agent_cannot_read_aging_matrix(client, jwt_mode):
    """客服看不到库龄。

    这条用例存在的理由：路由级 `require_any` 依赖是后来补上的，补之前
    菜单藏了、接口敞着，用 curl 就能把全公司数据拉下来。单独断言一个
    典型的跨部门越权，比"权限矩阵看着对"更有说服力。
    """
    token = _token_of(client, "sunli")
    response = client.get("/api/v1/aging/matrix", headers=_auth(token))
    assert response.status_code == 403
    assert response.json()["error"]["details"]["permission"] == ["aging:read"]


def test_cs_agent_can_still_read_her_own_scope(client, jwt_mode):
    """对照：同一个客服读退货与库存是允许的（她是靠这个干活的）。"""
    token = _token_of(client, "sunli")
    assert client.get("/api/v1/returns/cases", headers=_auth(token)).status_code == 200
    assert client.get("/api/v1/inventory/positions", headers=_auth(token)).status_code == 200


def test_purchase_buyer_cannot_read_audit_logs(client, jwt_mode):
    """采购看得到补货与交期，但看不到审计日志（那是审批与管理层的事）。"""
    token = _token_of(client, "chenhao")
    assert client.get("/api/v1/audit/action-logs", headers=_auth(token)).status_code == 403
    assert client.get("/api/v1/discrepancies", headers=_auth(token)).status_code == 403
    assert client.get("/api/v1/replenishment/risks", headers=_auth(token)).status_code == 200


def test_finance_can_read_money_view_but_not_operations_pages(client, jwt_mode):
    """财务能看金额与库龄，但差异诊断与补货看板不在她的范围内。"""
    token = _token_of(client, "zhouqiang")
    assert client.get("/api/v1/aging/matrix", headers=_auth(token)).status_code == 200
    assert client.get("/api/v1/discrepancies", headers=_auth(token)).status_code == 403


def test_cs_agent_only_sees_her_agents_runs(client, jwt_mode):
    """运行记录按 Agent 可见范围收窄。

    `/runs` 里存的是各 Agent 的诊断原文，只校 `read` 能力的话，客服可以
    绕开库龄菜单直接从这个接口读到库龄结论。
    """
    # 用 admin 的令牌跑一次库存风险 Agent：这条运行里带着库龄/补货结论。
    admin = _token_of(client, "admin")
    created = client.post(
        "/api/v1/agents/inventory_risk/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "WH-A"}, "trigger": "pytest", "options": {}},
        headers=_auth(admin),
    )
    assert created.status_code == 200, created.text

    token = _token_of(client, "sunli")
    items = client.get("/api/v1/runs?limit=50", headers=_auth(token)).json()["data"]
    assert all(item["agent"] == "returns_grading" for item in items), items[:3]


def test_admin_role_can_read_every_module(client, jwt_mode):
    token = _token_of(client, "admin")
    for path in ("/aging/matrix", "/discrepancies", "/replenishment/risks", "/audit/action-logs"):
        assert client.get(f"/api/v1{path}", headers=_auth(token)).status_code == 200, path


# ---------------------------------------------------------------------------
# 越权
# ---------------------------------------------------------------------------


def test_missing_token_is_401(client, jwt_mode):
    assert client.get("/api/v1/inventory/positions").status_code == 401


def test_role_header_cannot_bypass_jwt(client, jwt_mode):
    """带 X-Role: admin 但没有令牌，必须 401。

    这条用例守的是整个隔离方案的地基：只要这个头还能生效，
    "每个部门专门的登录权限"就等于没有实现。
    """
    response = client.get("/api/v1/org/users", headers={"X-Role": "admin", "X-Actor-Id": "attacker"})
    assert response.status_code == 401


def test_purchase_buyer_cannot_manage_users(client, jwt_mode):
    token = _token_of(client, "chenhao")
    assert client.get("/api/v1/org/users", headers=_auth(token)).status_code == 403


def test_finance_cannot_manage_roles(client, jwt_mode):
    token = _token_of(client, "zhouqiang")
    assert client.get("/api/v1/org/permissions", headers=_auth(token)).status_code == 403


def test_cs_agent_cannot_run_aging_agent(client, jwt_mode):
    """客服能发起退货定级，但库龄诊断不在他的权限范围内。"""
    token = _token_of(client, "sunli")
    response = client.post(
        "/api/v1/agents/aging_disposition/run",
        json={"input": {"sku": "SKU-A"}, "trigger": "pytest", "options": {}},
        headers=_auth(token),
    )
    assert response.status_code == 403


def test_cs_agent_can_run_returns_agent(client, jwt_mode):
    """对照用例：同一个客服跑退货定级应当通过权限闸门。

    断言"不是 403"而不是"等于 200"，是因为这条用例要验证的是**权限放行**，
    而不是退货单数据恰好存在。参数不全导致 400 恰恰说明请求已经越过了鉴权，
    进了业务层——没有这一条，上面那条 403 可能只是"所有 Agent 都跑不通"的假阳性。
    """
    token = _token_of(client, "sunli")
    response = client.post(
        "/api/v1/agents/returns_grading/run",
        json={"input": {"rma_no": "RMA-0207"}, "trigger": "pytest", "options": {}},
        headers=_auth(token),
    )
    assert response.status_code != 403, response.text


def test_exec_can_read_but_not_run(client, jwt_mode):
    """管理层看得到全局，但跑 Agent 属于执行动作，不在其能力集里。"""
    token = _token_of(client, "zhangwei")
    assert client.get("/api/v1/inventory/positions", headers=_auth(token)).status_code == 200
    response = client.post(
        "/api/v1/agents/discrepancy/run",
        json={"input": {"sku": "SKU-A", "warehouse_code": "US-WEST"}, "trigger": "pytest", "options": {}},
        headers=_auth(token),
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 令牌失效
# ---------------------------------------------------------------------------


def test_change_password_revokes_old_token(client, jwt_mode):
    token = _token_of(client, "zhaomin")
    assert client.get("/api/v1/auth/me", headers=_auth(token)).status_code == 200

    changed = client.post(
        "/api/v1/auth/password",
        json={"old_password": PASSWORD, "new_password": "Zhaomin@2026New"},
        headers=_auth(token),
    )
    assert changed.status_code == 200

    # 改密后旧令牌必须立刻失效，否则"改密码"只是个心理安慰
    assert client.get("/api/v1/auth/me", headers=_auth(token)).status_code == 401

    # 还原口令，避免污染其他用例
    fresh = _token_of(client, "zhaomin", "Zhaomin@2026New")
    restored = client.post(
        "/api/v1/auth/password",
        json={"old_password": "Zhaomin@2026New", "new_password": PASSWORD},
        headers=_auth(fresh),
    )
    assert restored.status_code == 200


def test_permission_change_revokes_tokens_and_applies(client, jwt_mode):
    original = None
    with session_scope() as session:
        original = service.permissions_of(session, "log_coordinator")

    token = _token_of(client, "wujun")
    assert client.get("/api/v1/org/users", headers=_auth(token)).status_code == 403

    admin_token = _token_of(client, "admin")
    response = client.put(
        "/api/v1/org/roles/log_coordinator/permissions",
        json={"permissions": sorted(set(original) | {"user:manage"})},
        headers=_auth(admin_token),
    )
    assert response.status_code == 200

    # 权限变了，旧令牌作废——前端菜单是登录时缓存的，不踢就会看到旧菜单
    assert client.get("/api/v1/auth/me", headers=_auth(token)).status_code == 401

    new_token = _token_of(client, "wujun")
    assert client.get("/api/v1/org/users", headers=_auth(new_token)).status_code == 200

    # 还原
    client.put(
        "/api/v1/org/roles/log_coordinator/permissions",
        json={"permissions": original},
        headers=_auth(_token_of(client, "admin")),
    )


def test_jwt_mode_rejects_static_resolution(jwt_mode):
    """`_resolve_identity` 在 jwt 模式下必须直接拒绝，不能"近似实现"一遍。"""
    from apps.api.deps import _resolve_identity
    from core.errors import ApiError

    with pytest.raises(ApiError) as exc:
        _resolve_identity(get_settings(), None, "admin", "x")
    assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# 账号与组织约束
# ---------------------------------------------------------------------------


def test_role_must_match_department(client):
    from core.errors import ApiError

    with session_scope() as session:
        with pytest.raises(ApiError) as exc:
            service.create_user(
                session,
                username="cross_dept",
                display_name="跨部门",
                password="Cross@2026User",
                dept_code="PUR",
                role_code="wh_manager",
            )
    assert exc.value.status_code == 400


def test_seed_is_idempotent(client):
    from core.db.models import AppUser

    with session_scope() as session:
        before = session.query(AppUser).count()

    with session_scope() as session:
        created = service.seed_org(session)

    with session_scope() as session:
        after = session.query(AppUser).count()

    assert after == before
    assert all(value == 0 for value in created.values())


def test_every_business_department_has_a_login_account(client):
    """8 个部门每个都必须有能登录的账号。

    这条断言拦的是"建了部门却没人能进"这种交付级缺陷——演示时点开一个部门
    发现登不进去，比功能缺失更尴尬。
    """
    from core.db.models import AppUser

    with session_scope() as session:
        depts = {
            user.dept_code
            for user in session.query(AppUser).filter(AppUser.status == "active").all()
        }
    expected = {item["code"] for item in rbac.DEPARTMENTS}
    assert expected.issubset(depts), f"缺少账号的部门：{sorted(expected - depts)}"


def test_builtin_roles_stay_in_sync():
    """config 的角色白名单必须覆盖 rbac 定义的全部角色。

    两边分开写是为了让配置层零业务依赖，代价就是要有一条断言把它们钉在一起。
    """
    from core.config import BUILTIN_ROLES

    assert set(rbac.ROLE_CODES).issubset(set(BUILTIN_ROLES))


def test_admin_role_permissions_immutable(client, jwt_mode):
    token = _token_of(client, "admin")
    response = client.put(
        "/api/v1/org/roles/admin/permissions",
        json={"permissions": ["workbench:view"]},
        headers=_auth(token),
    )
    assert response.status_code == 403


def test_builtin_admin_cannot_be_deleted(client, jwt_mode):
    token = _token_of(client, "admin")
    users = client.get("/api/v1/org/users", headers=_auth(token)).json()["data"]
    admin = next(item for item in users if item["username"] == "admin")
    # 物理删号整体停用：内置 admin 也返回 410，并给出匿名化流程的替代路径
    response = client.delete(f"/api/v1/org/users/{admin['user_id']}", headers=_auth(token))
    assert response.status_code == 410
    assert "privacy" in response.json()["error"]["details"]["request_flow"]


# ---------------------------------------------------------------------------
# 菜单权限矩阵（快照）
# ---------------------------------------------------------------------------

# 每个部门登录后应当看到的页面。这份矩阵是"专门的登录权限"的一句话答案；
# 前端 PAGES 表的 permission 字段必须与它一致，否则会出现"菜单能点开但接口 403"。
EXPECTED_MENUS: dict[str, set[str]] = {
    "admin": {
        "workbench", "company", "replenishment", "discrepancy", "aging", "returns",
        "approval", "purchase", "logistics", "promotion", "service", "finance",
        "users", "roles", "mock", "observability", "fba", "review", "stock_ops",
        "stores", "knowledge",
    },
    "zhangwei": {
        "workbench", "company", "replenishment", "discrepancy", "aging", "returns",
        "approval", "purchase", "logistics", "promotion", "service", "finance",
        "observability", "fba", "review", "stores", "knowledge",
    },
    "liuyang": {
        "workbench", "replenishment", "discrepancy", "aging", "returns", "approval",
        "logistics", "review", "stock_ops", "knowledge",
    },
    "wangfang": {
        "workbench", "replenishment", "discrepancy", "aging", "returns", "approval",
        "review", "stock_ops",
    },
    "chenhao": {"workbench", "replenishment", "approval", "purchase", "logistics", "review"},
    "zhaomin": {"workbench", "replenishment", "aging", "returns", "promotion", "fba", "review", "stores", "knowledge"},
    "sunli": {"workbench", "returns", "service", "review", "knowledge"},
    "zhouqiang": {"workbench", "aging", "approval", "purchase", "finance", "review", "knowledge"},
    "wujun": {"workbench", "replenishment", "discrepancy", "purchase", "logistics", "fba", "review", "knowledge"},
}

MENU_PERMISSION: dict[str, str] = {
    "workbench": "workbench:view",
    "company": "workbench:cross",
    "replenishment": "replenishment:read",
    "discrepancy": "discrepancy:read",
    "aging": "aging:read",
    "returns": "returns:read",
    "approval": "approval:read",
    "purchase": "purchase:read",
    "logistics": "logistics:read",
    "promotion": "promotion:read",
    "service": "service:read",
    "finance": "finance:read",
    "users": "user:manage",
    "roles": "role:manage",
    "mock": "mock:manage",
    "observability": "observability:read",
    "fba": "fba:read",
    "review": "review:read",
    # 库存作业用写权限而不是 inventory:read 兜底：read 全角色都有，
    # 挂它等于让客服/财务也看到一个按钮全禁用的页面。
    "stock_ops": "inventory:count",
    # 店铺管理与「商品页面」分开：能看 Listing 不等于能看店铺授权是否还有效。
    # 对应 App.tsx 里 p43 的 permission。
    "stores": "store:read",
    # 知识库（P44）：入口 knowledge:read，与路由级 require_any 四权限点对齐。
    "knowledge": "knowledge:read",
}


@pytest.mark.parametrize("username", sorted(EXPECTED_MENUS))
def test_menu_visibility_per_department(client, jwt_mode, username):
    token = _token_of(client, username)
    profile = client.get("/api/v1/auth/me", headers=_auth(token)).json()["data"]
    perms = set(profile["permissions"])
    visible = {menu for menu, perm in MENU_PERMISSION.items() if perm in perms}
    assert visible == EXPECTED_MENUS[username], f"{username} 的菜单应为 {EXPECTED_MENUS[username]}"
