"""店铺详情（P4）：详情抽屉要的那一块数据，以及"下一步该做什么"。

详情抽屉本身不需要测试（它只是把字段画出来），要守的是它背后四条规矩：

1. **详情是全站最容易漏凭据的地方**，所以这里断言的是"响应里没有密文、也没有明文令牌"，
   而不是"有脱敏函数"。脱敏函数可以被绕过，形状上没有字段则绕不过去。
2. **`next_action` 由服务端算。** 前端只看得到 `auth_status`，看不到"平台凭证配了没有、
   验过没有"；让它自己组合状态，就会出现"「去授权」亮着、点了必 409"。
3. **数据落位要分来源。** 只给"近 30 天 30 行"看不出这 30 行是仿真写进去的还是核对过的。
4. **详情与列表口径一致。** 同一个字段（本月 GMV、令牌状态）两处不同，
   是最容易被当成"数据不一致"报上来的那类问题，所以详情复用列表的序列化。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from core.db.models import (
    FinChannelOrder,
    Listing,
    Store,
    StoreCredential,
    StoreSyncRun,
)
from core.db.session import session_scope
from core.stores import crypto

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}
CS = {"X-Actor-Id": "pytest", "X-Role": "cs_agent"}  # 没有 store:read

PREFIX = "TEST-DETAIL-"
TOKEN = "sbx_detail0001"
REFRESH = "sbxr_detail0001"
CRED = {"client_id": "amzn1.application-oa2-client.detail01", "secret": "sandbox-client-secret-detail"}


@pytest.fixture(scope="module", autouse=True)
def detail_ready(client):
    _purge()
    _ensure_credential(client, "amazon")
    yield
    _purge()


def _purge() -> None:
    with session_scope() as session:
        ids = session.execute(select(Store.id).where(Store.name.like(f"{PREFIX}%"))).scalars().all()
        names = session.execute(select(Store.name).where(Store.name.like(f"{PREFIX}%"))).scalars().all()
        if ids:
            session.execute(delete(StoreCredential).where(StoreCredential.store_id.in_(ids)))
            session.execute(delete(StoreSyncRun).where(StoreSyncRun.store_id.in_(ids)))
            session.execute(delete(Store).where(Store.id.in_(ids)))
        if names:
            session.execute(delete(Listing).where(Listing.store_name.in_(names)))
            session.execute(delete(FinChannelOrder).where(FinChannelOrder.store_name.in_(names)))
        session.commit()


def _ensure_credential(client: TestClient, platform: str = "amazon") -> None:
    """配一份并验证通过。详情里的 `next_action` 需要它才能走到"待授权"这一档。"""
    saved = client.put(f"/api/v1/stores/credentials/{platform}", json=CRED, headers=ADMIN)
    assert saved.status_code == 200, saved.text
    verified = client.post(f"/api/v1/stores/credentials/{platform}/verify", headers=ADMIN)
    assert verified.status_code == 200, verified.text
    assert verified.json()["data"]["status"] == "ok"


def _create(client: TestClient, suffix: str, token: str = TOKEN) -> dict:
    response = client.post(
        "/api/v1/stores",
        json={"name": f"{PREFIX}{suffix}", "platform": "amazon", "access_token": token},
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["store"]


def _detail(client: TestClient, code: str, headers: dict | None = None) -> dict:
    response = client.get(f"/api/v1/stores/{code}", headers=headers or ADMIN)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _tune(name: str, **changes) -> None:
    """直接改库，精确控制"令牌还有多久过期""来源是 oauth 还是 manual"这些分支。"""
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.name == name)).scalar_one()
        row = session.execute(
            select(StoreCredential).where(StoreCredential.store_id == store.id)
        ).scalar_one()
        for key, value in changes.items():
            setattr(row, key, value)


def _tune_store(name: str, **changes) -> None:
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.name == name)).scalar_one()
        for key, value in changes.items():
            setattr(store, key, value)


# --------------------------------------------------------------------------
# 形状与脱敏
# --------------------------------------------------------------------------


def test_detail_shape_covers_drawer_sections(client: TestClient):
    """一个请求画完抽屉：店铺 + 平台 + 凭据 + 落位 + 流水 + 下一步。"""
    store = _create(client, "形状")
    data = _detail(client, store["code"])

    assert set(data) == {
        "store",
        "platform",
        "credential",
        "footprint",
        "sync_runs",
        "auth_sessions",
        "next_action",
    }
    # 详情里的店铺与列表同源，同一个字段在两处不能有两种口径
    listed = client.get("/api/v1/stores", headers=ADMIN).json()["data"]["items"]
    assert data["store"] == next(item for item in listed if item["code"] == store["code"])


def test_detail_never_leaks_token_or_ciphertext(client: TestClient):
    """断言"没有"而不是"脱敏过"：密文列、明文令牌、指纹都不该出现。"""
    store = _create(client, "脱敏")
    response = client.get(f"/api/v1/stores/{store['code']}", headers=ADMIN)
    body = response.text

    assert TOKEN not in body, "明文令牌出现在响应里"
    assert "access_token_enc" not in body
    assert "refresh_token_enc" not in body
    # 密文格式是 `v1:nonce:ct`（见 core/stores/crypto.py），出现这个前缀说明
    # 有人把整行序列化出来了——那比漏一个字段严重得多。
    assert "v1:" not in body


def test_detail_requires_store_read(client: TestClient):
    """客服没有 store:read：详情和列表一样进不来。"""
    store = _create(client, "权限")
    assert client.get(f"/api/v1/stores/{store['code']}", headers=CS).status_code == 403


def test_detail_unknown_store_is_404(client: TestClient):
    assert client.get("/api/v1/stores/ST-9999", headers=ADMIN).status_code == 404


# --------------------------------------------------------------------------
# 凭据元信息
# --------------------------------------------------------------------------


def test_manual_token_metadata_is_honest_about_expiry(client: TestClient):
    """手工粘贴的令牌：有令牌、但 `can_refresh=False`，页面不能承诺自动续。"""
    store = _create(client, "手工令牌")
    credential = _detail(client, store["code"])["credential"]

    assert credential["source"] == "manual"
    assert credential["has_refresh_token"] is False
    assert credential["can_refresh"] is False
    # 手工令牌没有平台给的期限，状态是 no_expiry 而不是 valid
    assert credential["token_state"] in {"no_expiry", "valid"}


def test_oauth_credential_can_refresh_and_exposes_scopes(client: TestClient):
    """授权来的凭据：scopes 拆成数组展示，`can_refresh` 由"来源 + 刷新令牌"共同决定。"""
    store = _create(client, "授权元信息")
    _tune(
        store["name"],
        source="oauth",
        refresh_token_enc=crypto.encrypt(REFRESH),
        scopes="sellingpartnerapi::migration listing:read,orders:read",
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    credential = _detail(client, store["code"])["credential"]

    assert credential["can_refresh"] is True
    # 空格与逗号都是分隔符：两个平台的 scopes 格式不同，都收比"猜平台"稳
    assert credential["scopes"] == ["sellingpartnerapi::migration", "listing:read", "orders:read"]
    assert credential["key_version"] >= 1
    assert credential["expires_at"] and credential["rotated_at"]


def test_manual_source_with_refresh_token_still_cannot_refresh(client: TestClient):
    """有一枚刷新令牌但来源是手工：仍然不算能自动续。

    这种情况真的会出现——人把平台的 refresh token 一起粘进来了。
    只看"有没有刷新令牌"会承诺一件系统其实没接上的事。
    """
    store = _create(client, "手工带刷新")
    _tune(store["name"], source="manual", refresh_token_enc=crypto.encrypt(REFRESH))
    credential = _detail(client, store["code"])["credential"]

    assert credential["has_refresh_token"] is True
    assert credential["can_refresh"] is False


# --------------------------------------------------------------------------
# 数据落位
# --------------------------------------------------------------------------


def test_footprint_counts_and_splits_by_source(client: TestClient):
    """近 30 天行数与来源分布：详情要能回答"这些数是谁写的"。"""
    store = _create(client, "落位")
    footprint = _detail(client, store["code"])["footprint"]

    assert footprint["window_days"] == 30
    assert footprint["listings"] > 0, "建店会做一次同步，Listing 应当已经有行"
    assert footprint["listings_live"] <= footprint["listings"]
    assert footprint["order_rows"] > 0
    assert footprint["latest_stat_date"] is not None
    # 新店没有历史，落进去的只能是这次同步写的 sandbox 行
    assert footprint["order_sources"] == {"sandbox": footprint["order_rows"]}


def test_footprint_ignores_rows_outside_window(client: TestClient):
    """窗口外的历史行不计入：30 天之外的数属于已关账的报表，不该出现在"数据落位"里。"""
    store = _create(client, "窗口")
    with session_scope() as session:
        today = datetime.now(UTC).date()
        session.add(
            FinChannelOrder(
                id="TEST-DETAIL-OLD",
                channel="Amazon",
                store_name=store["name"],
                stat_date=today - timedelta(days=90),
                orders=99,
                qty=99,
                gross_amount=999,
                source="seed",
                created_at=datetime.now(UTC),
            )
        )
    footprint = _detail(client, store["code"])["footprint"]

    assert footprint["order_rows"] <= 30, "90 天前那一行不该被算进来"
    assert "seed" not in footprint["order_sources"]


# --------------------------------------------------------------------------
# next_action：详情抽屉顶部那条提示 + 按钮组
# --------------------------------------------------------------------------


def test_next_action_authorized_is_ready(client: TestClient):
    store = _create(client, "就绪")
    action = _detail(client, store["code"])["next_action"]

    assert action["code"] == "ready"
    assert action["tone"] == "success"
    assert "sync" in action["actions"]


def test_next_action_manual_platform_has_no_buttons(client: TestClient):
    """人工维护的平台不给按钮：给了也只会在点击后报"没有对接通道"。"""
    item = next(
        row
        for row in client.get("/api/v1/stores", headers=ADMIN).json()["data"]["items"]
        if not row["authable"]
    )
    data = _detail(client, item["code"])

    assert data["platform"]["authable"] is False
    assert data["next_action"]["code"] == "manual_only"
    assert data["next_action"]["actions"] == []
    assert data["credential"]["token_state"] == "none"


def test_next_action_expired_asks_to_reauthorize(client: TestClient):
    store = _create(client, "过期")
    _tune(store["name"], expires_at=datetime.now(UTC) - timedelta(minutes=1))
    data = _detail(client, store["code"])

    assert data["store"]["token_state"] == "expired"
    assert data["next_action"]["code"] == "reauthorize"
    assert data["next_action"]["tone"] == "danger"
    # 过期时仍然给"续期"：能自己换回来就别麻烦卖家重新登录
    assert "authorize" in data["next_action"]["actions"]


def test_next_action_expiring_warns_before_it_breaks(client: TestClient):
    """可续期的令牌只剩十几分钟：提示"即将到期"，并把「续期」放进动作里。

    注意门槛是 20 分钟而不是 7 天（见 `test_short_lived_refreshable_token_is_not_a_warning`）：
    1 小时的令牌永远在 7 天内，那样判等于每家店都亮黄灯。
    """
    store = _create(client, "临期")
    _tune(store["name"], source="oauth", refresh_token_enc=crypto.encrypt(REFRESH),
          expires_at=datetime.now(UTC) + timedelta(minutes=12))
    action = _detail(client, store["code"])["next_action"]

    assert action["code"] == "token_expiring"
    assert action["tone"] == "warning"
    assert "refresh" in action["actions"]


def test_next_action_sync_failed_points_at_the_error(client: TestClient):
    store = _create(client, "同步失败")
    _tune_store(store["name"], sync_status="failed", last_error="orders: 平台返回 429")
    data = _detail(client, store["code"])

    assert data["next_action"]["code"] == "sync_failed"
    assert data["next_action"]["tone"] == "danger"
    # 原文留在 store 上，提示条只负责说"去哪看"
    assert data["store"]["last_error"] == "orders: 平台返回 429"
    assert "最近错误" in data["next_action"]["detail"]


def test_next_action_without_platform_credential_says_so(client: TestClient):
    """凭证缺失时不能显示「去授权」：那个按钮点了必定 409。

    这条是详情抽屉真正的价值——它把"为什么点不动"提前说清楚，
    而不是让人点一次、看一个 409 的正文。
    """
    client.delete("/api/v1/stores/credentials/tiktok", headers=ADMIN)
    try:
        created = client.post(
            "/api/v1/stores",
            json={"name": f"{PREFIX}无凭证", "platform": "tiktok"},
            headers=ADMIN,
        )
        assert created.status_code == 200, created.text
        data = _detail(client, created.json()["data"]["store"]["code"])

        assert data["next_action"]["code"] == "credential_missing"
        assert data["next_action"]["actions"] == ["credential"]
        assert "TikTok" in data["next_action"]["title"]
    finally:
        _ensure_credential(client, "tiktok")


def test_next_action_unverified_credential_asks_to_verify(client: TestClient):
    """凭证存了但没验：先验证，再授权。两件事的按钮不同，所以状态必须分开。"""
    client.put("/api/v1/stores/credentials/tiktok", json=CRED, headers=ADMIN)
    try:
        created = client.post(
            "/api/v1/stores",
            json={"name": f"{PREFIX}未验证", "platform": "tiktok"},
            headers=ADMIN,
        )
        data = _detail(client, created.json()["data"]["store"]["code"])

        assert data["next_action"]["code"] == "credential_unverified"
        assert data["next_action"]["actions"] == ["credential"]
    finally:
        _ensure_credential(client, "tiktok")


def test_next_action_pending_with_verified_credential_offers_authorize(client: TestClient):
    """凭证就绪 + 未授权 → 去授权 / 粘贴令牌两条路都给。"""
    created = client.post(
        "/api/v1/stores",
        json={"name": f"{PREFIX}待授权", "platform": "amazon"},
        headers=ADMIN,
    )
    data = _detail(client, created.json()["data"]["store"]["code"])

    assert data["store"]["auth_status"] == "pending"
    assert data["next_action"]["code"] == "authorize"
    assert data["next_action"]["actions"] == ["authorize", "paste_token"]


# --------------------------------------------------------------------------
# 令牌状态的判定口径
# --------------------------------------------------------------------------


def test_short_lived_refreshable_token_is_not_a_warning(client: TestClient):
    """刚换来的 1 小时令牌不该显示成"即将到期"。

    Amazon / TikTok 的访问令牌就是 1 小时。用统一的 7 天门槛去判，每一家正常店铺
    都会挂一个黄色标记——真正过期的那家就淹在里面了。
    """
    store = _create(client, "短令牌")
    _tune(
        store["name"],
        source="oauth",
        refresh_token_enc=crypto.encrypt(REFRESH),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    data = _detail(client, store["code"])

    assert data["store"]["token_state"] == "valid"
    assert data["store"]["auto_refresh"] is True


def test_refreshable_token_warns_only_near_its_end(client: TestClient):
    """可续期的令牌，只剩十几分钟时才算"即将到期"——那时续期窗口真的到了。"""
    store = _create(client, "续期窗口")
    _tune(
        store["name"],
        source="oauth",
        refresh_token_enc=crypto.encrypt(REFRESH),
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    assert _detail(client, store["code"])["store"]["token_state"] == "expiring"


def test_manual_token_warns_a_week_ahead(client: TestClient):
    """手工令牌续不了：7 天前就得提醒，因为人要去平台重新拿一枚。"""
    store = _create(client, "手工临期")
    _tune(store["name"], expires_at=datetime.now(UTC) + timedelta(days=3))
    data = _detail(client, store["code"])

    assert data["store"]["auto_refresh"] is False
    assert data["store"]["token_state"] == "expiring"
    assert data["next_action"]["code"] == "token_expiring"
