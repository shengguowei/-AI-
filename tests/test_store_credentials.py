"""平台凭证的保存、验证与令牌绑定（P2a / P2c）。

这组用例守的不是"接口能通"，而是四条一旦破了就很难查的规矩：

1. **secret 永不回显** —— 断言方式是 `assert secret not in response.text`，
   不是"检查某个字段为空"。前者能挡住"字段改名后忘了脱敏"，
   后者在字段改名时自己就先失效了。
2. **保存即打回未验证** —— 覆盖凭证后 `verify_status` 必须回到 `none`。
   破了这条，"发起授权"按钮会在用一份没验证过的密钥时依然可点。
3. **`invalid_grant` 判成功** —— 这是整个验证手法里最容易写反的一条：
   平台返回"授权码无效"恰恰说明应用身份是对的。写反的表现是"每次验证都失败"，
   然后有人去重置一份其实没问题的 secret。
4. **`unreachable` 不落 failed** —— 连不上既不证明对也不证明错。落成 failed
   会让用户去改一份没错的配置。

另有一条产品决定锁在这里：只有 `ok` 才允许发起授权，凭证删除要受"有授权店铺"的阻拦。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from core.db.models import ActionLog, PlatformCredential, Store, StoreCredential, StoreSyncRun
from core.db.session import session_scope
from core.stores import credentials, crypto

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}
EXEC = {"X-Actor-Id": "pytest", "X-Role": "exec"}  # 只有 store:read
CS = {"X-Actor-Id": "pytest", "X-Role": "cs_agent"}  # 两个权限都没有

GOOD_ID = "amzn1.application-oa2-client.good0001"
GOOD_SECRET = "sandbox-client-secret-8f3a"
SANDBOX_TOKEN = "sbx_demo1234"


@pytest.fixture(scope="module", autouse=True)
def clean_credentials(client):
    """每个用例从"没有凭证"开始。

    模块级清理而不是函数级：凭证是平台级的单行状态，函数级清会让"保存 → 验证 → 再读"
    这类跨请求用例在中途被清掉；而各用例内部自己负责写自己要的那份。
    """
    with session_scope() as session:
        session.execute(delete(PlatformCredential))
        session.execute(delete(StoreCredential))
        session.execute(delete(StoreSyncRun))
        session.commit()
    credentials.reset_verify_budget()
    yield
    with session_scope() as session:
        session.execute(delete(PlatformCredential))
        session.commit()
    credentials.reset_verify_budget()


def _put(client: TestClient, platform: str, client_id: str, secret: str, headers: dict | None = None):
    return client.put(
        f"/api/v1/stores/credentials/{platform}",
        json={"client_id": client_id, "secret": secret},
        headers=headers or ADMIN,
    )


def _verify(client: TestClient, platform: str, headers: dict | None = None):
    return client.post(f"/api/v1/stores/credentials/{platform}/verify", headers=headers or ADMIN)


def _create_store(client: TestClient, name: str, platform: str = "amazon", token: str | None = None):
    body = {"name": name, "platform": platform, "marketplace": "US", "currency": "USD", "timezone": "UTC"}
    if token:
        body["access_token"] = token
    return client.post("/api/v1/stores", json=body, headers=ADMIN)


# ---------------------------------------------------------------------------
# 读：矩阵与母钥
# ---------------------------------------------------------------------------


def test_credential_matrix_lists_only_authable_platforms(client: TestClient):
    """Walmart / 独立站不该出现在凭证矩阵里。

    它们没有对接通道，列出来只会让人以为"还有两项没配"，
    然后去找一个根本不存在的配置入口。
    """
    response = client.get("/api/v1/stores/credentials", headers=ADMIN)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    codes = {item["platform"] for item in data["items"]}
    assert codes == {"amazon", "tiktok"}
    assert data["master_key_ready"] is True
    assert data["mode"] in ("sandbox", "live")


def test_unconfigured_platform_reports_missing_env_names(client: TestClient):
    """未配置时要说清楚"缺什么"，而不是只说"未配置"。

    页面据此显示"去填 XXX / YYY"，而不是让人去翻文档。
    """
    data = client.get("/api/v1/stores/credentials", headers=ADMIN).json()["data"]
    tiktok = next(item for item in data["items"] if item["platform"] == "tiktok")
    assert tiktok["configured"] is False
    assert tiktok["verify_status"] == "none"
    assert tiktok["missing_env"] == ["TIKTOK_APP_KEY", "TIKTOK_APP_SECRET"]
    assert tiktok["editable"] is True


# ---------------------------------------------------------------------------
# 写：保存与覆盖
# ---------------------------------------------------------------------------


def test_saved_credential_never_echoes_secret(client: TestClient):
    """响应体里不能出现 secret 原文。

    对 `response.text` 做全串断言：这样即便将来给响应加了个嵌套字段、
    或者错误信息里回显了平台原文，这条也会红。
    """
    response = _put(client, "amazon", GOOD_ID, GOOD_SECRET)
    assert response.status_code == 200, response.text
    assert GOOD_SECRET not in response.text
    data = response.json()["data"]
    assert data["secret_tail"] == GOOD_SECRET[-4:]
    assert data["configured"] is True
    # 保存不验证：状态必须是 none，否则"用没验证过的密钥换令牌"就没门槛了
    assert data["verify_status"] == "none"
    assert data["verified_at"] is None


def test_saving_again_resets_verification(client: TestClient):
    """覆盖凭证必须打回未验证。

    旧凭证的 `verified_at` 属于旧值。留着它，页面会显示"已验证"，
    而实际从没验过新填的这份——这比从未验证更危险。
    """
    assert _put(client, "amazon", GOOD_ID, GOOD_SECRET).status_code == 200
    assert _verify(client, "amazon").json()["data"]["status"] == "ok"
    data = client.get("/api/v1/stores/credentials", headers=ADMIN).json()["data"]
    amazon = next(item for item in data["items"] if item["platform"] == "amazon")
    assert amazon["verify_status"] == "ok"
    assert amazon["verified_at"] is not None

    assert _put(client, "amazon", "amzn1.application-oa2-client.second02", GOOD_SECRET).status_code == 200
    data = client.get("/api/v1/stores/credentials", headers=ADMIN).json()["data"]
    amazon = next(item for item in data["items"] if item["platform"] == "amazon")
    assert amazon["verify_status"] == "none"
    assert amazon["verified_at"] is None


def test_credential_rejects_unknown_and_unauthable_platforms(client: TestClient):
    assert _put(client, "temu", GOOD_ID, GOOD_SECRET).status_code == 400
    response = _put(client, "walmart", GOOD_ID, GOOD_SECRET)
    assert response.status_code == 400
    assert "没有对接通道" in response.text


def test_credential_rejects_short_secret(client: TestClient):
    response = _put(client, "amazon", GOOD_ID, "short")
    assert response.status_code == 400
    assert response.json()["error"]["details"]["field"] == "secret"


# ---------------------------------------------------------------------------
# 验证：三档结论
# ---------------------------------------------------------------------------


def test_verify_valid_credential_returns_ok(client: TestClient):
    _put(client, "amazon", GOOD_ID, GOOD_SECRET)
    response = _verify(client, "amazon")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["status"] == "ok"
    assert data["persisted"] is True
    assert data["credential"]["verify_status"] == "ok"
    assert data["credential"]["verified_at"] is not None


def test_verify_invalid_client_returns_invalid_and_marks_failed(client: TestClient):
    """`bad` 前缀 → 平台不认。这一档要落 `failed`，因为它是一个确定的结论。"""
    _put(client, "amazon", "bad-app-0001", GOOD_SECRET)
    data = _verify(client, "amazon").json()["data"]
    assert data["status"] == "invalid"
    assert data["platform_code"] == "invalid_client"
    assert data["credential"]["verify_status"] == "failed"
    assert data["credential"]["verify_error"]


def test_verify_unreachable_does_not_mark_failed(client: TestClient):
    """连不上 ≠ 凭证错。

    落成 `failed` 的话，用户会去重置一份其实没问题的 secret，
    然后发现问题依旧——这类"修错了地方"的故障最难查。
    """
    _put(client, "amazon", "slow-app-0001", GOOD_SECRET)
    data = _verify(client, "amazon").json()["data"]
    assert data["status"] == "unreachable"
    assert data["credential"]["verify_status"] == "none"
    assert data["credential"]["verified_at"] is None
    # 但"上次连不上"这件事要留下，否则下次打开页面只看到"未验证"
    assert data["credential"]["verify_error"]


def test_verify_without_credential_is_400(client: TestClient):
    with session_scope() as session:
        session.execute(delete(PlatformCredential).where(PlatformCredential.platform == "tiktok"))
        session.commit()
    response = _verify(client, "tiktok")
    assert response.status_code == 400
    assert "尚未配置" in response.text


def test_audit_records_credential_change_without_secret(client: TestClient):
    """审计要能回答"是不是同一个应用"，但**不能记下 secret**。

    记指纹（sha256 前 8 位）而不是值：审计日志的读者不需要能登进去。
    """
    _put(client, "amazon", GOOD_ID, GOOD_SECRET)
    with session_scope() as session:
        # 必须显式排序：PostgreSQL 对没有 ORDER BY 的查询不保证任何返回顺序，
        # SQLite 恰好按插入顺序返回，于是"本地绿、CI 红"。排序键用 id 而不是
        # created_at——created_at 是业务时间（可以被时间旅行改），id 是 ULID，
        # 语义就是写入顺序，`core/obs/audit_chain.py` 的链序也用它。
        rows = session.execute(
            select(ActionLog)
            .where(ActionLog.decision == "store_credential_saved")
            .order_by(ActionLog.id)
        ).scalars().all()
    assert rows, "凭证保存必须留痕"
    latest = rows[-1]
    assert latest.evidence["client_fp"] == crypto.fingerprint(GOOD_ID)
    assert GOOD_SECRET not in str(latest.evidence)


# ---------------------------------------------------------------------------
# 删除保护
# ---------------------------------------------------------------------------


def test_delete_blocked_while_store_authorized(client: TestClient):
    """有已授权店铺时不许删凭证。

    删了之后那些店的令牌还在，但没人能刷新——下一次同步会以 401 的形式暴雷，
    而错误信息里不会提"你删了凭证"。
    """
    _put(client, "amazon", GOOD_ID, GOOD_SECRET)
    created = _create_store(client, "TEST-删凭证保护店", token=SANDBOX_TOKEN)
    assert created.status_code == 200, created.text

    response = client.delete("/api/v1/stores/credentials/amazon", headers=ADMIN)
    assert response.status_code == 409
    assert "TEST-删凭证保护店" in str(response.json()["error"]["details"].get("stores"))


def test_delete_works_when_no_authorized_store(client: TestClient):
    _put(client, "tiktok", "tik-app-key-0001", "tiktok-secret-0001")
    response = client.delete("/api/v1/stores/credentials/tiktok", headers=ADMIN)
    assert response.status_code == 200, response.text
    data = client.get("/api/v1/stores/credentials", headers=ADMIN).json()["data"]
    tiktok = next(item for item in data["items"] if item["platform"] == "tiktok")
    assert tiktok["configured"] is False


# ---------------------------------------------------------------------------
# 建店与手工令牌
# ---------------------------------------------------------------------------


def test_manual_token_rejects_bad_token_without_creating_store(client: TestClient):
    """令牌不对时连店铺都不该建。

    先建后验会在库里留下一个"有名字、没身份"的店，它既发不出去也删不掉
    （删了历史报表的维度就空了）。
    """
    response = _create_store(client, "TEST-无效令牌店", token="not-a-valid-token")
    assert response.status_code == 400
    with session_scope() as session:
        exists = session.execute(
            select(Store.code).where(Store.name == "TEST-无效令牌店")
        ).scalar_one_or_none()
    assert exists is None


def test_manual_token_enrolls_store_and_syncs(client: TestClient):
    """完整链路：建店 → 验证令牌 → 置 authorized → 自动同步一次。"""
    response = _create_store(client, "TEST-令牌店", token=SANDBOX_TOKEN)
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    store = data["store"]
    assert store["auth_status"] == "authorized"
    assert store["data_source"] == "sandbox"
    assert store["seller_id"], "同步应该回写卖家 ID"
    assert store["last_sync_at"]

    enroll = data["enroll"]
    assert enroll["credential"]["source"] == "manual"
    assert enroll["credential"]["auto_refresh"] is False, "手工令牌不会自己续期，必须如实说"
    assert enroll["sync"]["status"] == "ok"
    assert enroll["sync"]["partial"] is False
    # OAuth 本期不可用，返回里要说清楚，而不是给一个跳不通的地址
    assert data["authorize"] is None


def test_manual_store_keeps_token_encrypted(client: TestClient):
    """令牌必须密文落库。直接查库断言原文不在，比看接口更可靠。"""
    _create_store(client, "TEST-密文店", token=SANDBOX_TOKEN)
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.name == "TEST-密文店")).scalar_one()
        row = session.execute(
            select(StoreCredential).where(StoreCredential.store_id == store.id)
        ).scalar_one()
    assert row.access_token_enc.startswith("v1:")
    assert SANDBOX_TOKEN not in row.access_token_enc
    assert crypto.decrypt(row.access_token_enc) == SANDBOX_TOKEN
    assert row.source == "manual"


def test_pending_store_without_token_cannot_sync(client: TestClient):
    """没令牌就同步 → 409，且不写一条注定失败的流水。"""
    created = _create_store(client, "TEST-待授权店")
    code = created.json()["data"]["store"]["code"]
    assert created.json()["data"]["store"]["auth_status"] == "pending"

    response = client.post(f"/api/v1/stores/{code}/sync", headers=ADMIN)
    assert response.status_code == 409
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == code)).scalar_one()
        runs = session.execute(
            select(StoreSyncRun).where(StoreSyncRun.store_id == store.id)
        ).scalars().all()
    assert runs == [], "没有令牌时不该产生同步流水"


def test_duplicate_store_name_rejected(client: TestClient):
    """重名必须被挡在写入前，返回 409 而不是 500。

    历史单据按店铺名关联，两个同名店会让两家的数在报表里合并，
    而且从任何一张单据上都看不出合过。
    """
    assert _create_store(client, "TEST-重名店").status_code == 200
    response = _create_store(client, "TEST-重名店")
    assert response.status_code == 409
    assert "已存在" in response.text


def test_revoke_keeps_store_but_drops_token(client: TestClient):
    """撤销 = 停同步，不是删除。

    店铺名已经进了结算、发票与订单历史，删店会让那些报表出现一个空维度。
    """
    created = _create_store(client, "TEST-撤销店", token=SANDBOX_TOKEN)
    code = created.json()["data"]["store"]["code"]

    response = client.post(f"/api/v1/stores/{code}/revoke", headers=ADMIN)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["auth_status"] == "revoked"

    with session_scope() as session:
        store = session.execute(select(Store).where(Store.code == code)).scalar_one()
        row = session.execute(
            select(StoreCredential).where(StoreCredential.store_id == store.id)
        ).scalar_one_or_none()
        names = set(session.execute(select(Store.name)).scalars().all())
    assert row is None, "撤销必须删掉令牌"
    assert "TEST-撤销店" in names, "撤销不能删店铺"
    assert store.data_source == "none"


def test_sync_runs_expose_partial_flag(client: TestClient):
    created = _create_store(client, "TEST-流水店", token=SANDBOX_TOKEN)
    code = created.json()["data"]["store"]["code"]
    response = client.get(f"/api/v1/stores/{code}/sync-runs", headers=ADMIN)
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert len(items) >= 1
    assert items[0]["trigger"] == "after_auth"
    assert "partial" in items[0]


# ---------------------------------------------------------------------------
# 权限与母钥
# ---------------------------------------------------------------------------


def test_read_permission_allows_list_but_not_write(client: TestClient):
    assert client.get("/api/v1/stores/credentials", headers=EXEC).status_code == 200
    assert _put(client, "amazon", GOOD_ID, GOOD_SECRET, headers=EXEC).status_code == 403
    assert _verify(client, "amazon", headers=EXEC).status_code == 403


def test_no_permission_is_forbidden(client: TestClient):
    assert client.get("/api/v1/stores/credentials", headers=CS).status_code == 403


def test_missing_master_key_returns_503_with_variable_name(client: TestClient, monkeypatch):
    """母钥缺失时 503 并点名缺哪个变量，**不回落明文**。

    "列名写着 _enc、实际存明文"比"功能没开"危险得多——前者没人会去查。
    """
    monkeypatch.delenv("STORE_TOKEN_KEY", raising=False)
    response = _put(client, "amazon", GOOD_ID, GOOD_SECRET)
    assert response.status_code == 503
    assert "STORE_TOKEN_KEY" in response.text


def test_crypto_roundtrip_and_tamper_detection():
    """加密单元测试：往返、版本前缀、篡改必须失败。"""
    token = crypto.encrypt("sbx_plain_value_0001")
    assert token.startswith("v1:")
    assert crypto.decrypt(token) == "sbx_plain_value_0001"

    version, nonce, payload = token.split(":")
    tampered = f"{version}:{nonce}:{payload[:-4]}AAAA"
    with pytest.raises(Exception):  # noqa: B017 - InvalidTag 被包成 internal(ApiError)
        crypto.decrypt(tampered)
