"""店铺同步与令牌续期（P3）：写数规则、幂等、失败分档、续期留痕。

这组用例守的是五条"错了不会报错、只会让数悄悄变样"的规矩：

1. **同步只写事实** —— 价格、在售状态从平台来；A+ 与五点描述是人维护的判断，
   一次同步不能把它们冲掉。断言方式是先手改 `a_plus_status` 再同步，看它还在不在。
2. **仿真数据不得覆盖人工/种子数据** —— 渠道日汇总的键是「渠道+店+日」，
   沙箱同步必然撞上已有行。没有来源等级，一次演示就会把核对过的 GMV 换成随机数。
3. **幂等** —— 同一家店连跑两次，`listing` 与 `fin_channel_order` 的行数不变。
   行数增长意味着每次同步都在造新行，几天后报表就再也对不上。
4. **失败分档** —— 401 续期后重试、403 不重试、429 退避；三种情况的结论不同，
   用一句话糊在一起，运营就不知道该改凭证还是该等一会儿。
5. **续期留痕** —— `rotated_at` 推进 + `action_log` 有 `store_token_refreshed`。
   只看结果看不出"什么时候换过令牌"，而令牌换错的表现是别人家的数据。

沙箱下整条链路是真跑的（除了平台那一端），故障注入靠令牌里的关键词
（`expired` / `forbidden` / `ratelimit`），刻意不用随机失败：随机失败会让
"重试到底走没走到"变成一个靠运气回答的问题。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from core.clock import DbClock
from core.db.models import (
    ActionLog,
    FinChannelOrder,
    Listing,
    Store,
    StoreCredential,
    StoreSyncRun,
)
from core.db.session import session_scope
from core.stores import crypto, normalize, providers, refresh

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}
EXEC = {"X-Actor-Id": "pytest", "X-Role": "exec"}  # 只有 store:read
CS = {"X-Actor-Id": "pytest", "X-Role": "cs_agent"}

PREFIX = "TEST-SYNC-"
SANDBOX_TOKEN = "sbx_sync0001"
VALID_REFRESH = "sbxr_syncrefresh0001"


@pytest.fixture(scope="module", autouse=True)
def sync_ready(client):
    """清掉本模块自己的店铺及其数据，其它店铺一概不动。

    同时登记一份平台应用凭证：续期要打平台的令牌端点，那里需要 client_id/secret
    （沙箱虽然不看内容，但流程上"凭证没了就续不了"这条规则必须一致，
    否则切 live 的第一天才会发现这条分支从没通）。
    """
    _purge()
    response = client.put(
        "/api/v1/stores/credentials/amazon",
        json={"client_id": "amzn1.application-oa2-client.sync001", "secret": "sandbox-client-secret-sync"},
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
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


def _create(client: TestClient, suffix: str, token: str = SANDBOX_TOKEN) -> dict:
    response = client.post(
        "/api/v1/stores",
        json={"name": f"{PREFIX}{suffix}", "platform": "amazon", "access_token": token},
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["store"]


def _credential_of(name: str) -> StoreCredential:
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.name == name)).scalar_one()
        return session.execute(
            select(StoreCredential).where(StoreCredential.store_id == store.id)
        ).scalar_one()


def _tune(name: str, **changes) -> None:
    """直接改凭据行。续期与过期的用例必须能精确控制"还有多久过期"。"""
    with session_scope() as session:
        store = session.execute(select(Store).where(Store.name == name)).scalar_one()
        row = session.execute(
            select(StoreCredential).where(StoreCredential.store_id == store.id)
        ).scalar_one()
        for key, value in changes.items():
            setattr(row, key, value)
        session.commit()


def _listing_count(name: str) -> int:
    with session_scope() as session:
        return int(
            session.execute(
                select(func.count()).select_from(Listing).where(Listing.store_name == name)
            ).scalar()
            or 0
        )


def _order_count(name: str) -> int:
    with session_scope() as session:
        return int(
            session.execute(
                select(func.count())
                .select_from(FinChannelOrder)
                .where(FinChannelOrder.store_name == name)
            ).scalar()
            or 0
        )


# ---------------------------------------------------------------------------
# 写数
# ---------------------------------------------------------------------------


def test_after_auth_sync_writes_listing_and_orders(client: TestClient):
    """授权后那次同步要把三段都跑完：资料、Listing、近 30 天日汇总。

    只跑资料的结果是"已授权、有卖家 ID、页面上一个 SKU 都没有"——
    那个中间态没人知道该不该管，所以默认 `kind=all`。
    """
    store = _create(client, "写数店")
    assert store["data_source"] == "sandbox"
    name = store["name"]

    assert _listing_count(name) >= 4, "同步必须真的建出 Listing"
    with session_scope() as session:
        rows = session.execute(select(Listing).where(Listing.store_name == name)).scalars().all()
        ledger = session.execute(
            select(FinChannelOrder).where(FinChannelOrder.store_name == name)
        ).scalars().all()
    assert all(row.sync_status == "ok" and row.synced_at for row in rows)
    # 判断类字段新建时必须是"平台没说过"，不能是"已完成"
    assert all(row.a_plus_status == "none" and row.description_status == "none" for row in rows)

    assert len(ledger) == providers.SALES_WINDOW_DAYS, "近 30 天日汇总应写满 30 行"
    assert {row.source for row in ledger} == {"sandbox"}, "仿真数据必须自带来源标记"
    assert {row.channel for row in ledger} == {"Amazon"}, "渠道取值要与财务口径一致"

    runs = client.get(f"/api/v1/stores/{store['code']}/sync-runs", headers=ADMIN).json()["data"]
    run = runs["items"][0]
    assert run["kind"] == "all" and run["status"] == "ok"
    assert [step["kind"] for step in run["steps"]] == ["profile", "listing", "orders"]


def test_second_sync_does_not_add_rows(client: TestClient):
    """幂等：同键再跑一次，行数不变。

    这条比"不报错"重要得多——每次同步都插一行的话，两天后同一家店的
    GMV 会变成真实值的两倍，而页面上看不出重复。
    """
    store = _create(client, "幂等店")
    name = store["name"]
    listings_before, orders_before = _listing_count(name), _order_count(name)

    response = client.post(f"/api/v1/stores/{store['code']}/sync", headers=ADMIN)
    assert response.status_code == 200, response.text
    run = response.json()["data"]["run"]
    assert run["status"] == "ok"
    assert _listing_count(name) == listings_before
    assert _order_count(name) == orders_before

    listing_step = next(step for step in run["steps"] if step["kind"] == "listing")
    assert listing_step["unchanged"] >= 1, "第二次同步应当命中已存在的行，而不是新建"


def test_kind_profile_leaves_data_tables_alone(client: TestClient):
    """只同步资料时不碰 Listing 与订单：排障时经常需要"只重跑资料"。"""
    store = _create(client, "只跑资料店")
    name = store["name"]
    before = (_listing_count(name), _order_count(name))

    response = client.post(
        f"/api/v1/stores/{store['code']}/sync", json={"kind": "profile"}, headers=ADMIN
    )
    assert response.status_code == 200, response.text
    run = response.json()["data"]["run"]
    assert run["kind"] == "profile"
    assert [step["kind"] for step in run["steps"]] == ["profile"]
    assert (_listing_count(name), _order_count(name)) == before


def test_sync_keeps_manual_listing_judgement(client: TestClient):
    """平台字段可以覆盖，人维护的判断不能。

    `a_plus_status` / `description_status` 是运营与内容同学的工作结论，
    平台接口里根本没有这两个字段。同步把它们写成 none，等于每天清零一次。
    """
    store = _create(client, "判断字段店")
    name = store["name"]
    with session_scope() as session:
        row = session.execute(select(Listing).where(Listing.store_name == name)).scalars().first()
        assert row is not None
        platform_price = row.price
        row.a_plus_status = "live"
        row.description_status = "live"
        row.price = Decimal("0.01")
        session.commit()
        target = row.sku

    client.post(f"/api/v1/stores/{store['code']}/sync", json={"kind": "listing"}, headers=ADMIN)

    with session_scope() as session:
        row = session.execute(
            select(Listing).where(Listing.store_name == name, Listing.sku == target)
        ).scalar_one()
    assert row.a_plus_status == "live" and row.description_status == "live"
    assert row.price == platform_price, "价格是事实，必须被平台值覆盖"
    assert row.last_price_change_at is not None, "价格真的变了才推进调价时间"


def test_sandbox_does_not_overwrite_higher_source_orders(client: TestClient):
    """仿真数据不得覆盖人工核对过的日汇总，且结论显示为"部分成功"。

    渠道日汇总的键是「渠道 + 店铺 + 日期」，沙箱同步必然会撞上已有行。
    没有这道保护，演示时点一次同步就会把主店这个月的 GMV 换成随机数，
    而页面上完全看不出来。
    """
    store = _create(client, "来源保护店")
    name = store["name"]
    with session_scope() as session:
        # 建店时已经同步过 30 天；先清掉，才能让"人工核对过的那一行"独占今天。
        session.execute(delete(FinChannelOrder).where(FinChannelOrder.store_name == name))
        today = DbClock(session).today()
        session.add(
            FinChannelOrder(
                id="01SYNCMANUALROW0000000000",
                channel="Amazon",
                store_name=name,
                stat_date=today,
                currency="USD",
                orders=1,
                qty=1,
                gross_amount=Decimal("999.00"),
                refund_amount=Decimal("0"),
                fee_amount=Decimal("0"),
                ad_amount=Decimal("0"),
                cost_amount=Decimal("0"),
                source="manual",
                created_at=datetime.now(UTC),
            )
        )
        session.commit()

    response = client.post(
        f"/api/v1/stores/{store['code']}/sync", json={"kind": "orders"}, headers=ADMIN
    )
    assert response.status_code == 200, response.text
    run = response.json()["data"]["run"]
    assert run["status"] == "partial", "有行被来源等级挡住，不能说成成功"
    step = run["steps"][0]
    assert step["skipped"] >= 1

    with session_scope() as session:
        row = session.execute(
            select(FinChannelOrder).where(
                FinChannelOrder.store_name == name, FinChannelOrder.stat_date == today
            )
        ).scalar_one()
    assert row.gross_amount == Decimal("999.00")
    assert row.source == "manual"


def test_orders_outside_window_are_skipped(client: TestClient):
    """单元级：平台给了 40 天，只写最近 30 天。

    更早的区间可能已经关账：重写一次就是改历史报表，而报表是别人签过字的东西。
    """
    # 用一家刚建、且清掉订单的店：写 40 天里只有 30 天该进去。
    fresh = _create(client, "窗口店")
    with session_scope() as session:
        session.execute(delete(FinChannelOrder).where(FinChannelOrder.store_name == fresh["name"]))
        row = session.execute(select(Store).where(Store.name == fresh["name"])).scalar_one()
        clock = DbClock(session)
        today = clock.today()
        rows = [
            providers.DailySales(
                stat_date=date.fromordinal(today.toordinal() - offset),
                orders=1,
                qty=1,
                gross_amount=Decimal("10.00"),
                refund_amount=Decimal("0"),
                fee_amount=Decimal("1.00"),
                ad_amount=Decimal("0"),
                currency="USD",
            )
            for offset in range(40)
        ]
        tally = normalize.upsert_channel_orders(
            session, clock, row, rows, source="api", window_days=30
        )
        session.commit()
    assert tally.created == 30
    assert len(tally.skipped) == 5  # 只留前 5 条原因，够人看懂就够了
    assert tally.rows_in == 40


# ---------------------------------------------------------------------------
# 令牌续期与失败分档
# ---------------------------------------------------------------------------


def test_expiring_token_is_refreshed_before_sync(client: TestClient):
    """还有 1 分钟过期时先续期，而不是等第一步 401。

    多步同步走到一半过期，会让写进去的行和没写的行混在一起，重试还得重头来。
    """
    store = _create(client, "临期店")
    name = store["name"]
    _tune(
        name,
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
        rotated_at=datetime(2026, 1, 1, tzinfo=UTC),
        refresh_token_enc=crypto.encrypt(VALID_REFRESH),
        source="oauth",
    )
    before_token = _credential_of(name).access_token_enc

    response = client.post(f"/api/v1/stores/{store['code']}/sync", headers=ADMIN)
    run = response.json()["data"]["run"]
    assert run["status"] == "ok", response.text
    assert run["token_refreshed"] is True
    assert run["steps"][0]["kind"] == "token"

    after = _credential_of(name)
    assert after.access_token_enc != before_token, "续期必须换一份新令牌"
    # SQLite 读回来是 naive，比较前补时区——这条坑在测试里先踩一次，
    # 好过上线后在默认 SQLite 部署上踩。
    assert refresh._aware(after.rotated_at) > datetime(2026, 1, 1, tzinfo=UTC)
    assert refresh._aware(after.expires_at) > datetime.now(UTC) + timedelta(minutes=30)

    with session_scope() as session:
        logged = session.execute(
            select(ActionLog).where(
                ActionLog.decision == "store_token_refreshed",
                ActionLog.decision_by == "pytest",
            )
        ).scalars().all()
    assert logged, "自动续期也要留痕：它改变的是系统能以谁的身份读平台数据"


def test_401_triggers_refresh_then_retry(client: TestClient):
    """平台判 401 时先续期再试一次，不该直接把店置成过期。"""
    store = _create(client, "四零一店")
    name = store["name"]
    _tune(
        name,
        access_token_enc=crypto.encrypt("sbx_expired_0001"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        refresh_token_enc=crypto.encrypt(VALID_REFRESH),
        source="oauth",
    )

    response = client.post(f"/api/v1/stores/{store['code']}/sync", headers=ADMIN)
    run = response.json()["data"]["run"]
    assert run["status"] == "ok", run
    assert run["token_refreshed"] is True

    with session_scope() as session:
        row = session.execute(select(Store).where(Store.name == name)).scalar_one()
    assert row.auth_status == "authorized", "续期成功就不该降级授权状态"


def test_expired_token_with_broken_refresh_marks_expired(client: TestClient):
    """已过期且续不上 → `expired` + 一句人话，**不删凭据**。

    删凭据会让"为什么到期"这条线索一起消失；置成 error 又看起来像系统故障。
    """
    store = _create(client, "过期店")
    name = store["name"]
    _tune(
        name,
        access_token_enc=crypto.encrypt("sbx_expired_0001"),
        expires_at=datetime.now(UTC) - timedelta(hours=1),
        refresh_token_enc=crypto.encrypt("not-a-refresh-token"),
        source="oauth",
    )

    response = client.post(f"/api/v1/stores/{store['code']}/sync", headers=ADMIN)
    assert response.status_code == 200, response.text
    run = response.json()["data"]["run"]
    assert run["status"] == "failed"
    assert run["steps"][0]["kind"] == "token"

    with session_scope() as session:
        row = session.execute(select(Store).where(Store.name == name)).scalar_one()
        credential = session.execute(
            select(StoreCredential).where(StoreCredential.store_id == row.id)
        ).scalar_one_or_none()
    assert row.auth_status == "expired"
    assert credential is not None, "过期不等于删凭据"
    assert "重新授权" in (row.last_error or "") or "续期" in (row.last_error or "")


def test_403_is_not_retried_and_keeps_authorization(client: TestClient):
    """403 换几次都是 403：不重试，也不把授权状态改掉（凭证没坏，是权限不够）。"""
    store = _create(client, "四零三店")
    name = store["name"]
    _tune(
        name,
        access_token_enc=crypto.encrypt("sbx_forbidden_0001"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        refresh_token_enc=crypto.encrypt(VALID_REFRESH),
        source="oauth",
    )

    response = client.post(f"/api/v1/stores/{store['code']}/sync", headers=ADMIN)
    run = response.json()["data"]["run"]
    assert run["status"] == "failed"
    assert "403" in (run["error"] or "")
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.name == name)).scalar_one()
    assert row.auth_status == "authorized", "权限不足不是令牌失效，别让人去重新授权"


def test_429_is_retried_then_reported(client: TestClient):
    """429 会重试，重试仍失败时结论要写明是限流，而不是"平台拒绝"。"""
    store = _create(client, "限流店")
    name = store["name"]
    _tune(
        name,
        access_token_enc=crypto.encrypt("sbx_ratelimit_0001"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        refresh_token_enc=crypto.encrypt(VALID_REFRESH),
        source="oauth",
    )

    response = client.post(f"/api/v1/stores/{store['code']}/sync", headers=ADMIN)
    run = response.json()["data"]["run"]
    assert run["status"] == "failed"
    assert "429" in (run["error"] or "")


# ---------------------------------------------------------------------------
# 续期接口
# ---------------------------------------------------------------------------


def test_manual_refresh_endpoint_rotates_and_audits(client: TestClient):
    store = _create(client, "续期接口店")
    name = store["name"]
    _tune(
        name,
        refresh_token_enc=crypto.encrypt(VALID_REFRESH),
        source="oauth",
        rotated_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    response = client.post(f"/api/v1/stores/{store['code']}/refresh", headers=ADMIN)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["refreshed"] is True
    assert data["expires_at"]

    with session_scope() as session:
        store_row = session.execute(select(Store).where(Store.name == name)).scalar_one()
        logged = session.execute(
            select(ActionLog).where(
                ActionLog.decision == "store_token_refreshed",
            )
        ).scalars().all()
    assert store_row.token_expires_at is not None
    assert any((entry.evidence or {}).get("store") == store_row.code for entry in logged)


def test_manual_token_cannot_be_refreshed(client: TestClient):
    """手工令牌没有刷新令牌 → 409，且说清"只能重新粘贴或走授权"。"""
    store = _create(client, "手工续期店")
    response = client.post(f"/api/v1/stores/{store['code']}/refresh", headers=ADMIN)
    assert response.status_code == 409
    assert "刷新令牌" in response.text


def test_sync_rejects_unknown_kind(client: TestClient):
    store = _create(client, "种类校验店")
    response = client.post(
        f"/api/v1/stores/{store['code']}/sync", json={"kind": "everything"}, headers=ADMIN
    )
    assert response.status_code == 400
    assert "kind" in response.text or "同步种类" in response.text


def test_sync_and_refresh_require_manage_permission(client: TestClient):
    store = _create(client, "权限店")
    assert client.post(f"/api/v1/stores/{store['code']}/sync", headers=EXEC).status_code == 403
    assert client.post(f"/api/v1/stores/{store['code']}/refresh", headers=EXEC).status_code == 403
    assert client.post(f"/api/v1/stores/{store['code']}/sync", headers=CS).status_code == 403


def test_list_exposes_token_metadata(client: TestClient):
    """列表要能回答"这条令牌会不会自己续、还有多久过期"。

    没有这三个字段时，页面只能显示"已授权"，而手工令牌到期那天
    运营会以为是平台故障。
    """
    store = _create(client, "令牌元信息店")
    _tune(
        store["name"],
        refresh_token_enc=crypto.encrypt(VALID_REFRESH),
        source="oauth",
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    response = client.get("/api/v1/stores", headers=ADMIN)
    assert response.status_code == 200
    item = next(row for row in response.json()["data"]["items"] if row["code"] == store["code"])
    assert item["token_source"] == "oauth"
    assert item["auto_refresh"] is True
    assert item["token_state"] in ("valid", "expiring")
    assert item["credential_rotated_at"]

    manual = _create(client, "令牌元信息手工店")
    items = client.get("/api/v1/stores", headers=ADMIN).json()["data"]["items"]
    row = next(entry for entry in items if entry["code"] == manual["code"])
    assert row["token_source"] == "manual"
    assert row["auto_refresh"] is False, "手工令牌永远不会自动续期"
