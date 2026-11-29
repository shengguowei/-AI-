"""OAuth 跳转授权（P2b）：state 会话、沙箱同意页、回调换令牌、幂等与拒绝。

这组用例守的是六条"破了不会报错、只会悄悄失效"的规矩：

1. **state 一次性** —— 回调重放（浏览器刷新就会发生）不能换出第二个身份，
   也不能重复建凭据。断言方式是比较 `store_sync_run` 行数，而不是看响应文案。
2. **state 只在服务端存** —— 签名票据无法作废，所以必须是库里的行 + `consumed_at`。
3. **同一家店重复发起，旧票作废** —— 否则两个标签页都能走完，"哪次生效"取决于谁先到。
4. **回调永远 302 回前端** —— 用户此刻在浏览器里，抛 JSON/500 等于把人留在白屏。
5. **响应体与跳转地址里没有令牌** —— 只有 `oauth=<结果>&store=<编号>`。
6. **授权失败不改店铺状态** —— 拒绝/过期之后仍是 `pending`，点得动、能重试。

沙箱整条链路（同意页 → 码 → 回调 → 换令牌 → 加密落库 → 首次同步）是真跑的，
所以这里的断言与 live 模式下的行为一致，差别只在平台那一端是模拟的。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update

from core.config import Settings
from core.db.models import (
    ActionLog,
    PlatformCredential,
    Store,
    StoreAuthSession,
    StoreCredential,
    StoreSyncRun,
)
from core.db.session import session_scope
from core.errors import ApiError
from core.stores import credentials, oauth, sync

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}
EXEC = {"X-Actor-Id": "pytest", "X-Role": "exec"}  # 只有 store:read

CLIENT_ID = "amzn1.application-oa2-client.oauth001"
SECRET = "sandbox-client-secret-oauth"

PREFIX = "TEST-OAUTH-"


@pytest.fixture(scope="module", autouse=True)
def oauth_ready(client):
    """干净起点：清掉本模块自己的店铺、票据、凭证与同步流水。

    只清带 `TEST-OAUTH-` 前缀的店铺：库里那五家存量店是别的用例与演示页的依赖，
    清掉会让"店铺管理"页在别处变空表。
    """
    with session_scope() as session:
        ids = session.execute(select(Store.id).where(Store.name.like(f"{PREFIX}%"))).scalars().all()
        if ids:
            session.execute(delete(StoreCredential).where(StoreCredential.store_id.in_(ids)))
            session.execute(delete(StoreSyncRun).where(StoreSyncRun.store_id.in_(ids)))
            session.execute(delete(StoreAuthSession).where(StoreAuthSession.store_id.in_(ids)))
            session.execute(delete(Store).where(Store.id.in_(ids)))
        session.execute(delete(PlatformCredential))
        session.execute(delete(StoreCredential))
        session.execute(delete(StoreAuthSession))
        session.commit()

    credentials.reset_verify_budget()
    # 一份已验证的亚马逊凭证：授权接口的前置条件是它，每个用例都要
    response = client.put(
        "/api/v1/stores/credentials/amazon",
        json={"client_id": CLIENT_ID, "secret": SECRET},
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    response = client.post("/api/v1/stores/credentials/amazon/verify", headers=ADMIN)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "ok", response.text
    yield
    credentials.reset_verify_budget()


def _create_store(client: TestClient, suffix: str) -> str:
    """建一家 pending 店，返回 code。OAuth 流程要求"先建店、再授权"。"""
    response = client.post(
        "/api/v1/stores",
        json={
            "name": f"{PREFIX}{suffix}",
            "platform": "amazon",
            "marketplace": "US",
            "currency": "USD",
            "timezone": "America/Los_Angeles",
        },
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["store"]["code"]


def _start(client: TestClient, store_code: str, platform: str = "amazon", headers: dict | None = None):
    return client.post(
        "/api/v1/stores/authorize",
        json={"platform": platform, "store_code": store_code},
        headers=headers or ADMIN,
    )


def _decide(client: TestClient, state: str, decision: str = "allow"):
    """在沙箱同意页上表态。不跟随跳转：要断言 302 的目标地址。"""
    return client.post(
        "/api/v1/stores/oauth/sandbox/authorize",
        data={"state": state, "decision": decision},
        follow_redirects=False,
    )


def _authorize(client: TestClient, store_code: str) -> tuple[str, str]:
    """跑完"发起 → 同意"，返回 (state, 回调 URL)。"""
    started = _start(client, store_code)
    assert started.status_code == 200, started.text
    state = started.json()["data"]["state"]
    decided = _decide(client, state)
    assert decided.status_code == 302, decided.text
    return state, decided.headers["location"]


# ---------------------------------------------------------------------------
# 发起授权：前置条件与票据
# ---------------------------------------------------------------------------


def test_authorize_requires_verified_credential(client: TestClient):
    """保存但没验证的凭证要 409 —— 请求本身没写错，是状态不允许。

    "先去验证"和"重填一遍"是两种完全不同的下一步，混成一个 400 会让用户
    去改一份本来就对的 secret。
    """
    code = _create_store(client, "unverified")
    client.put(
        "/api/v1/stores/credentials/amazon",
        json={"client_id": CLIENT_ID, "secret": SECRET},
        headers=ADMIN,
    )
    response = _start(client, code)
    assert response.status_code == 409, response.text
    assert "尚未验证" in response.text
    # 收拾干净：后面的用例还要用那份已验证凭证
    assert client.post("/api/v1/stores/credentials/amazon/verify", headers=ADMIN).status_code == 200


def test_authorize_rejects_platform_without_channel(client: TestClient):
    code = _create_store(client, "walmart")
    response = _start(client, code, platform="walmart")
    assert response.status_code == 400, response.text
    assert "没有对接通道" in response.text


def test_authorize_rejects_unknown_store(client: TestClient):
    response = _start(client, "ST-9999")
    assert response.status_code == 404, response.text


def test_authorize_returns_sandbox_consent_url(client: TestClient):
    """沙箱模式的授权地址指向**本地同意页**，不是真实平台域名。

    这条断言同时锁住"不会被误跳到生产平台"：沙箱里配的假 client_id 拿到亚马逊去，
    卖家会看到"应用不存在"，而我们会收到一条无从解释的失败。
    """
    code = _create_store(client, "url")
    response = _start(client, code)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["mode"] == "sandbox"
    assert "/api/v1/stores/oauth/sandbox/authorize?state=" in data["auth_url"]
    assert data["auth_url"].startswith("http://testserver"), data["auth_url"]
    assert data["redirect_uri"].endswith("/api/v1/stores/oauth/callback")
    assert data["ttl_minutes"] == 10
    # 授权地址里可以有 state，但**不能有 secret**
    assert SECRET not in data["auth_url"]


def test_authorize_supersedes_previous_ticket(client: TestClient):
    """同一家店点两次"去授权"：旧票作废。

    两个标签页都能走完的话，"哪次生效"就取决于谁先到——这种不确定性在授权上
    是不可接受的，因为它意味着卖家在 A 账号同意、系统记的却是 B。
    """
    code = _create_store(client, "supersede")
    first = _start(client, code)
    second = _start(client, code)
    assert first.status_code == 200 and second.status_code == 200
    old_state = first.json()["data"]["state"]
    new_state = second.json()["data"]["state"]
    assert old_state != new_state

    with session_scope() as session:
        rows = {
            row.state: row
            for row in session.execute(
                select(StoreAuthSession).where(StoreAuthSession.state.in_([old_state, new_state]))
            ).scalars()
        }
    assert rows[old_state].result == "superseded"
    assert rows[old_state].consumed_at is not None
    assert rows[new_state].result == "pending"
    assert rows[new_state].consumed_at is None

    # 旧链接打不开：同意页会明确说"已经用过"，不是白屏
    page = client.get(f"/api/v1/stores/oauth/sandbox/authorize?state={old_state}")
    assert page.status_code == 409
    assert "用过了" in page.text


def test_authorize_needs_manage_permission(client: TestClient):
    code = _create_store(client, "perm")
    response = _start(client, code, headers=EXEC)
    assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# 沙箱同意页
# ---------------------------------------------------------------------------


def test_consent_page_shows_store_and_sandbox_notice(client: TestClient):
    code = _create_store(client, "consent")
    state = _start(client, code).json()["data"]["state"]
    page = client.get(f"/api/v1/stores/oauth/sandbox/authorize?state={state}")
    assert page.status_code == 200, page.text
    assert page.headers["content-type"].startswith("text/html")
    body = page.text
    assert f"{PREFIX}consent" in body
    assert "沙箱仿真页" in body
    # 表单必须打到我们自己的回调链路上，否则这条链路就只是装饰
    assert 'action="/api/v1/stores/oauth/sandbox/authorize"' in body
    assert 'name="state"' in body


def test_consent_page_rejects_unknown_state(client: TestClient):
    page = client.get("/api/v1/stores/oauth/sandbox/authorize?state=nope")
    assert page.status_code == 404
    # 仍是 HTML：这是浏览器里的页面，回 JSON 会让人看到一坨花括号
    assert page.headers["content-type"].startswith("text/html")
    # 失败页必须给"回得去"的入口：用户此刻已经被带离了系统
    assert 'href="/#p43"' in page.text


# ---------------------------------------------------------------------------
# 回调：换令牌并落库
# ---------------------------------------------------------------------------


def test_callback_completes_authorization(client: TestClient):
    code = _create_store(client, "happy")
    state, callback_url = _authorize(client, code)
    response = client.get(callback_url, follow_redirects=False)
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert "oauth=ok" in location
    assert f"store={code}" in location
    # 结果走 query、锚点固定回 p43：前端 hash 路由是 split("/")，塞进 hash 会解析失败
    assert location.endswith("#p43")

    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == code)).scalar_one()
        assert store.auth_status == "authorized"
        assert store.authorized_at is not None
        assert store.data_source == "sandbox"
        assert store.seller_id and store.seller_id.startswith("A2SBX")
        credential = session.execute(
            select(StoreCredential).where(StoreCredential.store_id == store.id)
        ).scalar_one()
        assert credential.source == "oauth"
        # 密文落库：令牌原文不该出现在库里
        assert credential.access_token_enc.startswith("v1:")
        assert credential.refresh_token_enc is not None
        assert credential.expires_at is not None
        run = session.execute(
            select(StoreSyncRun).where(StoreSyncRun.store_id == store.id)
        ).scalars().all()
        assert len(run) == 1 and run[0].status == "ok"
        assert run[0].trigger == "after_auth"
        session_row = session.execute(
            select(StoreAuthSession).where(StoreAuthSession.state == state)
        ).scalar_one()
        assert session_row.result == "ok"
        assert session_row.consumed_at is not None


def test_callback_replay_is_idempotent(client: TestClient):
    """重放回调：返回 duplicate，且**不多建一条同步流水、不换新令牌**。

    浏览器刷新回调地址就会重放。如果第二次也换令牌，同一家店会有一条
    "看起来刚从平台同步过"的新流水，而实际什么都没发生。
    """
    code = _create_store(client, "replay")
    _, callback_url = _authorize(client, code)
    first = client.get(callback_url, follow_redirects=False)
    assert "oauth=ok" in first.headers["location"]

    with session_scope() as session:
        store_id = session.execute(select(Store.id).where(Store.code == code)).scalar_one()
        before = session.execute(
            select(func.count()).select_from(StoreSyncRun).where(StoreSyncRun.store_id == store_id)
        ).scalar_one()
        token_before = session.execute(
            select(StoreCredential.access_token_enc).where(StoreCredential.store_id == store_id)
        ).scalar_one()

    second = client.get(callback_url, follow_redirects=False)
    assert second.status_code == 302
    assert "oauth=duplicate" in second.headers["location"]

    with session_scope() as session:
        after = session.execute(
            select(func.count()).select_from(StoreSyncRun).where(StoreSyncRun.store_id == store_id)
        ).scalar_one()
        token_after = session.execute(
            select(StoreCredential.access_token_enc).where(StoreCredential.store_id == store_id)
        ).scalar_one()
    assert after == before
    assert token_after == token_before


def test_callback_with_unknown_state_is_rejected(client: TestClient):
    response = client.get(
        "/api/v1/stores/oauth/callback?code=sbx_code_whatever&state=forged",
        follow_redirects=False,
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert "oauth=error" in location and "state_unknown" in location
    # 不回显 state 内容：它是凭据
    assert "forged" not in location


def test_callback_with_expired_state(client: TestClient):
    """过期票据不能再用。判定按**真实时间**，不跟业务时钟。

    业务时钟可以被"时间旅行"回拨，跟着它走等于把 CSRF 防护变成一个可调参数。
    """
    code = _create_store(client, "expired")
    state = _start(client, code).json()["data"]["state"]
    with session_scope() as session:
        session.execute(
            update(StoreAuthSession)
            .where(StoreAuthSession.state == state)
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        session.commit()

    response = client.get(
        f"/api/v1/stores/oauth/callback?code=sbx_code_expired001&state={state}",
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert "oauth=expired" in response.headers["location"]

    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == code)).scalar_one()
        assert store.auth_status == "pending"


def test_callback_without_code(client: TestClient):
    code = _create_store(client, "nocode")
    state = _start(client, code).json()["data"]["state"]
    response = client.get(
        f"/api/v1/stores/oauth/callback?state={state}", follow_redirects=False
    )
    assert response.status_code == 302
    assert "oauth=error" in response.headers["location"]
    assert "missing_code" in response.headers["location"]


def test_seller_denied_keeps_store_pending(client: TestClient):
    """卖家拒绝授权：仍是待授权，可以再点一次。

    这条顺带守住"拒绝也要把票据消费掉"：不消费的话，用户回到列表再点授权，
    会撞上"这张票已经存在但没用过"的状态，然后两张票互相作废。
    """
    code = _create_store(client, "denied")
    state = _start(client, code).json()["data"]["state"]
    response = _decide(client, state, decision="deny")
    assert response.status_code == 302
    assert "oauth=denied" in response.headers["location"]

    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == code)).scalar_one()
        assert store.auth_status == "pending"
        row = session.execute(
            select(StoreAuthSession).where(StoreAuthSession.state == state)
        ).scalar_one()
        assert row.result == "denied"
        assert row.consumed_at is not None

    # 再发起一次授权应该还能拿到新链接
    again = _start(client, code)
    assert again.status_code == 200, again.text
    assert again.json()["data"]["state"] != state


def test_platform_error_param_is_denied(client: TestClient):
    """平台带 error 回跳（卖家拒绝/应用被停用）也算拒绝，不改店铺状态。"""
    code = _create_store(client, "errorparam")
    state = _start(client, code).json()["data"]["state"]
    response = client.get(
        f"/api/v1/stores/oauth/callback?state={state}&error=access_denied",
        follow_redirects=False,
    )
    assert "oauth=denied" in response.headers["location"]
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == code)).scalar_one()
        assert store.auth_status == "pending"


def test_amazon_callbacks_with_spapi_oauth_code(client: TestClient):
    """Amazon 回传的参数名是 `spapi_oauth_code`，不是 `code`。

    漏收这个别名，表现是"卖家明明点了同意，系统说没拿到授权码"，
    而日志里只有一个空 code，看不出是参数名不一致。
    """
    code = _create_store(client, "spapi")
    state = _start(client, code).json()["data"]["state"]
    response = client.get(
        f"/api/v1/stores/oauth/callback?state={state}&spapi_oauth_code=sbx_code_spapi0001",
        follow_redirects=False,
    )
    assert "oauth=ok" in response.headers["location"], response.headers["location"]


# ---------------------------------------------------------------------------
# 授权票据的读侧
# ---------------------------------------------------------------------------


def test_auth_sessions_list_explains_pending(client: TestClient):
    code = _create_store(client, "sessions")
    _start(client, code)
    response = client.get(f"/api/v1/stores/{code}/auth-sessions", headers=ADMIN)
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert items and items[0]["result"] == "pending"
    # 只给 state 尾号，不给全文：它是凭据
    assert len(items[0]["state_tail"]) == 6


def test_authorized_store_appears_in_list(client: TestClient):
    """授权完成后列表要能直接看到"已授权 + 仿真同步"，不需要手动刷新。"""
    code = _create_store(client, "listed")
    _, callback_url = _authorize(client, code)
    client.get(callback_url, follow_redirects=False)

    response = client.get("/api/v1/stores", headers=ADMIN)
    assert response.status_code == 200
    row = next(item for item in response.json()["data"]["items"] if item["code"] == code)
    assert row["auth_status"] == "authorized"
    assert row["data_source"] == "sandbox"
    assert row["last_sync_at"]


def test_authorize_records_audit_without_secret(client: TestClient):
    """发起与完成各留一条审计，且**不含 secret / 令牌**。"""
    code = _create_store(client, "audit")
    _, callback_url = _authorize(client, code)
    client.get(callback_url, follow_redirects=False)

    with session_scope() as session:
        rows = session.execute(
            select(ActionLog.decision, ActionLog.evidence).where(
                ActionLog.decision.in_(["store_authorize_started", "store_authorized"])
            )
        ).all()
    decisions = {row[0] for row in rows}
    assert {"store_authorize_started", "store_authorized"} <= decisions
    for _, evidence in rows:
        text = str(evidence)
        assert SECRET not in text
        assert "sbx_" not in text


# ---------------------------------------------------------------------------
# 回调地址：sandbox 可推断，live 必须显式配置
# ---------------------------------------------------------------------------


def test_redirect_uri_derives_from_origin_in_sandbox():
    """沙箱按请求源推断回调地址：换端口演示不必改配置。"""
    settings = Settings.load()
    assert sync.mode_of(settings) == "sandbox"
    uri = oauth.redirect_uri_of(settings, origin="http://127.0.0.1:8023")
    assert uri == "http://127.0.0.1:8023/api/v1/stores/oauth/callback"


def test_live_mode_requires_explicit_redirect_base():
    """live 缺回调地址时 503，并在消息里点名缺哪个变量。

    给它一个"猜出来的默认值"是最坏的做法：平台会以 redirect_uri_mismatch /
    invalid_grant 拒绝，而那条错误看起来像"凭证错了"，排查方向从第一步就歪了。
    """
    settings = replace(Settings.load(), adapter_mode="live", store_oauth_redirect_base="")
    with pytest.raises(ApiError) as caught:
        oauth.redirect_uri_of(settings, origin="http://127.0.0.1:8023")
    assert caught.value.status_code == 503
    assert "STORE_OAUTH_REDIRECT_BASE" in caught.value.message


def test_live_mode_uses_configured_redirect_base():
    settings = replace(
        Settings.load(),
        adapter_mode="live",
        store_oauth_redirect_base="https://erp.example.com/api/v1/stores/oauth/callback",
    )
    assert (
        oauth.redirect_uri_of(settings, origin="http://127.0.0.1:8023")
        == "https://erp.example.com/api/v1/stores/oauth/callback"
    )
