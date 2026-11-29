"""店铺注册表与店铺管理页（P1）。

P1 的可测内容只有四类，分开写而不是揉成"一个接口一条"：

1. **回填是不是真的发生了** —— 五家存量店铺必须在注册表里，且状态分类正确；
2. **回填幂等** —— 重复执行不新增行。这条比看上去重要：`reset` 之后
   每一次启动都会跑一遍种子，不幂等的话演示库里会堆出 N 份同名店铺；
3. **接口形状与汇总口径** —— 插入已知金额的渠道日汇总，断言接口算出来的月度 GMV
   与之一致。不直接断言"大于 0"，那种断言在种子数据变化时会静默失效；
4. **权限边界** —— 谁能看、谁看不到。这一条锁住的是产品决定（财务不进这个页面），
   不是实现细节，所以用纯函数断言角色授权，再用 HTTP 断言越权被拒。
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from core.auth import rbac
from core.clock import DbClock
from core.db.models import FinChannelOrder, Store
from core.db.session import session_scope
from mock.world import store_seed

SEED_NAMES = [item["name"] for item in store_seed.SEED_STORES]


@pytest.fixture(scope="module", autouse=True)
def stores_ready(client):
    """确保注册表已回填。

    正常路径是应用启动时 `mock.world.loader.seed` 调一次；这里再兜一次是因为
    用例可能单独跑（`pytest tests/test_stores.py`），而某些用例会先 `reset` 库。
    种子本身幂等，重复调不产生副作用。
    """
    with session_scope() as session:
        store_seed.seed_stores(session, DbClock(session))
        session.commit()
    yield


# ---------------------------------------------------------------------------
# 回填
# ---------------------------------------------------------------------------


def test_seed_backfills_all_historical_stores():
    """七张表里出现过的店铺名，必须都能在注册表里找到对应行。

    断言的是"这五个名字存在"，不是"表里只有五行"：将来运营授权新店会多出几行，
    那时这条用例仍然应该通过——它守的是回填覆盖率，不是表的行数。
    """
    expected = {item["name"] for item in store_seed.SEED_STORES}
    with session_scope() as session:
        names = set(session.execute(select(Store.name)).scalars().all())
    assert expected.issubset(names), f"缺少种子店铺：{sorted(expected - names)}"

def test_seed_marks_authorizable_and_manual_stores_differently():
    """可授权平台记 pending（提示去授权），无通道平台记 manual（不挂红点）。

    这条是产品语义的守卫：把 Walmart 也写成 pending，页面上就会出现两个
    永远消不掉的红色告警，真正过期的那家会被淹没。
    """
    with session_scope() as session:
        rows = {
            row.name: row
            for row in session.execute(select(Store).where(Store.name.in_(SEED_NAMES))).scalars().all()
        }
    assert rows["Amazon-US-主店"].auth_status == "pending"
    assert rows["TikTok-Shop-US"].auth_status == "pending"
    assert rows["Walmart-US"].auth_status == "manual"
    assert rows["独立站-US"].auth_status == "manual"
    # 没有任何一家是"已授权"：种子不预置凭据，凭据表也不该有假数据
    assert all(row.auth_status != "authorized" for row in rows.values())


def test_seed_is_idempotent():
    """跑两遍行数不变。第二遍不能把已授权的店重置回 pending。"""
    with session_scope() as session:
        before = session.execute(select(func.count()).select_from(Store)).scalar()
        store_seed.seed_stores(session, DbClock(session))
        store_seed.seed_stores(session, DbClock(session))
        session.commit()
        after = session.execute(select(func.count()).select_from(Store)).scalar()
    assert before == after


def test_seed_does_not_overwrite_authorized_store():
    """幂等的更强形式：回填不能把已授权店铺改回 pending。

    `Amazon-US-主店` 授权过之后，任何一次 `seed` 都不能让运营重新走一遍授权。
    """
    with session_scope() as session:
        row = session.execute(select(Store).where(Store.name == "Amazon-US-主店")).scalar_one()
        original_status, original_at = row.auth_status, row.authorized_at
        row.auth_status = "authorized"
        row.authorized_at = DbClock(session).now()
        session.flush()

        store_seed.seed_stores(session, DbClock(session))
        session.refresh(row)
        assert row.auth_status == "authorized"

        # 还原，避免影响其它用例对状态的判断
        row.auth_status = original_status
        row.authorized_at = original_at
        session.commit()


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------


def test_list_stores_returns_shape_and_summary(client: TestClient):
    response = client.get("/api/v1/stores")
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert data["items"], "注册表为空，回填没有生效"
    first = data["items"][0]
    for field in (
        "code",
        "name",
        "platform",
        "platform_label",
        "authable",
        "auth_status",
        "auth_status_label",
        "data_source",
        "month_orders",
        "month_gmv",
    ):
        assert field in first, f"列表缺字段 {field}"

    # 内部主键不能出现在响应里：进了前端就会被拿去拼 URL
    assert "id" not in first

    summary = data["summary"]
    assert summary["total"] == len(data["items"])
    assert summary["manual"] >= 2
    # 待处理只数 expired / revoked / error，不含 pending
    assert summary["attention"] == sum(
        1 for item in data["items"] if item["auth_status"] in ("expired", "revoked", "error")
    )


def test_month_rollup_matches_channel_orders(client: TestClient):
    """月度 GMV 必须等于渠道日汇总当月合计。

    刻意自己插一行已知金额再断言，而不是"断言大于 0"：后者在种子数据变化时会
    静默通过，等于没测。
    """
    today = None
    with session_scope() as session:
        today = DbClock(session).today()
        session.add(
            Store(
                id="store_test_rollup",
                code="ST-9901",
                name="TEST-月汇总店",
                platform="shopify",
                marketplace="US",
                currency="USD",
                timezone="UTC",
                auth_status="manual",
                data_source="none",
                sync_status="idle",
                active=True,
                created_at=DbClock(session).now(),
                updated_at=DbClock(session).now(),
            )
        )
        session.add(
            FinChannelOrder(
                id="fco_test_rollup",
                channel="Shopify",
                store_name="TEST-月汇总店",
                stat_date=today,
                currency="USD",
                orders=7,
                qty=9,
                gross_amount=Decimal("1234.5678"),
                refund_amount=Decimal("0"),
                fee_amount=Decimal("0"),
                ad_amount=Decimal("0"),
                cost_amount=Decimal("0"),
                created_at=DbClock(session).now(),
            )
        )
        session.commit()

    try:
        response = client.get("/api/v1/stores")
        assert response.status_code == 200, response.text
        row = next(item for item in response.json()["data"]["items"] if item["name"] == "TEST-月汇总店")
        # 后端按 q2 四舍五入后转字符串，前端不再二次处理
        assert row["month_gmv"] == "1234.57"
        assert row["month_orders"] == 7
    finally:
        with session_scope() as session:
            session.execute(delete(FinChannelOrder).where(FinChannelOrder.store_name == "TEST-月汇总店"))
            session.execute(delete(Store).where(Store.name == "TEST-月汇总店"))
            session.commit()


def test_platform_matrix_marks_unavailable_platforms(client: TestClient):
    """Walmart / 独立站必须返回 authable=False，前端据此禁用授权按钮。"""
    response = client.get("/api/v1/stores/platforms")
    assert response.status_code == 200, response.text
    items = {item["code"]: item for item in response.json()["data"]["items"]}

    assert items["amazon"]["authable"] is True
    assert items["tiktok"]["authable"] is True
    assert items["walmart"]["authable"] is False
    assert items["shopify"]["authable"] is False
    # 渠道名要与财务的 channel 取值一致，否则报表里会多出一条"新渠道"
    assert items["amazon"]["channel"] == "Amazon"
    assert items["tiktok"]["channel"] == "TikTok"


# ---------------------------------------------------------------------------
# 权限边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "read", "manage"),
    [
        ("admin", True, True),
        ("exec", True, False),
        ("ops_specialist", True, True),
        # 财务不进这个页面：它不缺店铺维度（渠道订单已按店可查），
        # 给了只会把「店铺管理」塞进财务菜单。这条断言锁住的是这个产品决定。
        ("fin_analyst", False, False),
        ("fin_controller", False, False),
        ("cs_agent", False, False),
        ("wh_manager", False, False),
    ],
)
def test_store_permissions_per_role(role: str, read: bool, manage: bool):
    perms = rbac.perms_for_role(role)
    assert ("store:read" in perms) is read, f"{role} 的 store:read 授予面不符"
    assert ("store:manage" in perms) is manage, f"{role} 的 store:manage 授予面不符"


def test_stores_requires_store_read(client: TestClient, as_role):
    """没有 store:read 的角色必须 403，而不是拿到一张空表。

    空表会被读成"一家店都没建"，403 才会被读成"你没这个权限"——两者排障方向完全相反。
    """
    as_role("cs_agent")
    response = client.get("/api/v1/stores")
    assert response.status_code == 403, response.text

    as_role("ops_specialist")
    response = client.get("/api/v1/stores")
    assert response.status_code == 200, response.text


def test_reset_restores_store_registry(client: TestClient, reset):
    """全量重置后，店铺注册表必须补回来。

    这一条守的是一个真实会发生的坑：`loader.reset` 会清空注册表，而"重置演示数据"
    是运营常用的动作。不补的话，重置后店铺管理页是空表、财务渠道订单却有五家店的数，
    两个页面对不上，且从任何一个页面都看不出是注册表被清了。

    放在文件最后：`reset("all")` 会把别的用例依赖的业务数据一起清掉。
    """
    reset("all")
    with session_scope() as session:
        names = set(session.execute(select(Store.name)).scalars().all())
    assert set(SEED_NAMES).issubset(names), f"重置后注册表缺：{sorted(set(SEED_NAMES) - names)}"
