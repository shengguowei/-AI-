"""顶栏店铺切换器（二期）：`/stores/options` 与各列表端点的 `store` 参数。

切换器真正难的不是那个下拉框，而是"切了之后每一页都真的跟着变"。这组用例守四件事：

1. **options 只给切换器要的字段。** 复用 `GET /stores` 也行，但那要把五家店的
   月订单与 GMV 各扫一遍，成本全花在几十像素宽的下拉框上。
2. **能切到哪几家由数据范围决定。** 前端不再二次筛——两端各有一套规则，
   早晚出现"下拉里有、点进去 403"。
3. **`store` 同时认编号与店铺名。** 前端只传编号（权限表的键），外部脚本习惯传名字；
   两种都认，调用方不需要知道区别。
4. **编号不存在 400、越权 403、不传则全量。** 最怕的是"静默不过滤"：
   用户以为在看单店，实际是全店，而且页面没有任何异样。

顺带守住一条容易回归的口径：**summary 与列表同口径**。列表按店过滤而指标卡片
还是全店数，是这类页面上最常见、也最伤信任的一种错。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from core.clock import DbClock
from core.db.models import DataScope, DataScopeStore
from core.db.session import session_scope
from core.ids import ulid

STORE_A = "ST-0001"
STORE_B = "ST-0002"
SUBJECTS = (("role", "exec"), ("role", "ops_specialist"))


@pytest.fixture(autouse=True)
def clean_scope(client: TestClient):
    """只清本文件会写的主体。范围表按主体累积，不清会污染"另一个文件莫名 403"。"""
    _purge()
    yield
    _purge()


def _purge() -> None:
    with session_scope() as session:
        for subject_type, subject_id in SUBJECTS:
            session.execute(
                delete(DataScope).where(
                    DataScope.subject_type == subject_type, DataScope.subject_id == subject_id
                )
            )
            session.execute(
                delete(DataScopeStore).where(
                    DataScopeStore.subject_type == subject_type,
                    DataScopeStore.subject_id == subject_id,
                )
            )
        session.commit()


def _grant_stores(subject_type: str, subject_id: str, codes: list[str]) -> None:
    with session_scope() as session:
        now = DbClock(session).now()
        for code in codes:
            session.add(
                DataScopeStore(
                    id=ulid(),
                    subject_type=subject_type,
                    subject_id=subject_id,
                    store_code=code,
                    created_by="pytest",
                    created_at=now,
                )
            )
        session.commit()


def _options(client: TestClient) -> list[dict]:
    response = client.get("/api/v1/stores/options")
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


# ---------------------------------------------------------------------------
# options
# ---------------------------------------------------------------------------


def test_options_only_carry_what_the_switcher_needs(client, reset):
    """切换器只需要编号、名字、平台、是否停用——不带月度汇总。"""
    reset("all")
    items = _options(client)
    assert len(items) == 5
    # 按编号排：按平台排会出现 0001、0002、0005、0004、0003 这种跳号，
    # 下拉里看着像少了店
    assert [item["code"] for item in items] == sorted(item["code"] for item in items)
    assert set(items[0]) == {"code", "name", "platform", "platform_label", "active"}
    # 曾经想直接复用 GET /stores，但那会让顶栏每次登录都扫一遍渠道订单表
    assert "month_gmv" not in items[0]
    assert items[0]["platform_label"], "前端要显示平台标签，不能只给平台代码"


def test_options_are_filtered_by_data_scope(client, reset, as_role):
    """下拉里能出现哪几家，由后端的数据范围说了算。"""
    reset("all")
    _grant_stores("role", "exec", [STORE_A])
    as_role("exec")
    items = _options(client)
    assert [item["code"] for item in items] == [STORE_A]


def test_options_require_store_read(client, reset, as_role):
    """没有 `store:read` 的角色不该看到店铺清单——连名字都不该知道。"""
    reset("all")
    as_role("fin_analyst")
    response = client.get("/api/v1/stores/options")
    assert response.status_code == 403, response.text


# ---------------------------------------------------------------------------
# store 参数
# ---------------------------------------------------------------------------


def test_store_param_accepts_code_and_name(client, reset):
    """编号与店铺名等价。前端传编号，脚本传名字，结果必须逐字段一致。"""
    reset("all")
    by_code = client.get("/api/v1/catalog-ops/listings", params={"store": STORE_A})
    assert by_code.status_code == 200, by_code.text
    items = by_code.json()["data"]["items"]
    assert items, "演示数据里 ST-0001 应该有 listing"
    name = items[0]["store_name"]
    assert all(item["store_name"] == name for item in items)

    by_name = client.get("/api/v1/catalog-ops/listings", params={"store": name})
    assert by_name.status_code == 200, by_name.text
    assert by_name.json()["data"]["items"] == items


def test_store_param_narrows_the_list_and_the_summary(client, reset):
    """列表变短，指标卡片也跟着变——两者分头过滤是这类页面最常见的错。"""
    reset("all")
    everything = client.get("/api/v1/catalog-ops/listings").json()["data"]
    names = {item["store_name"] for item in everything["items"]}
    assert len(names) >= 2, "演示数据要覆盖多家店，否则这条用例没有意义"

    only = client.get("/api/v1/catalog-ops/listings", params={"store": STORE_A}).json()["data"]
    assert len(only["items"]) < len(everything["items"])
    assert only["summary"]["total"] == len(only["items"])
    assert only["summary"]["total"] < everything["summary"]["total"]


def test_channel_orders_summary_follows_store(client, reset):
    """平台订单的 summary 走的是同一组 conds，所以一定同口径。"""
    reset("all")
    everything = client.get("/api/v1/orders/channel", params={"days": 180}).json()["data"]
    only = client.get(
        "/api/v1/orders/channel", params={"days": 180, "store": STORE_A}
    ).json()["data"]
    assert only["items"], "ST-0001 应该有订单"
    assert all(item["store_name"] == "Amazon-US-主店" for item in only["items"])
    assert only["summary"]["total"] < everything["summary"]["total"]
    assert only["summary"]["gmv"] <= everything["summary"]["gmv"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/catalog-ops/listings",
        "/api/v1/catalog-ops/price-tasks",
        "/api/v1/orders/channel",
        "/api/v1/fba/shipments",
        "/api/v1/finance/settlements",
        "/api/v1/finance/reports/performance",
        "/api/v1/finance/reports/receivable",
        "/api/v1/finance/reports/channel-orders",
    ],
)
def test_every_wired_endpoint_accepts_store(client, reset, path):
    """八个接入点都要能接受 `store`，且不改原有返回形状。

    这条是防"只接了一半"：漏接的端点收到参数也不报错（FastAPI 忽略未知查询参数），
    于是切换后毫无变化的症状会静默存在很久。
    """
    reset("all")
    baseline = client.get(path)
    assert baseline.status_code == 200, (path, baseline.text)
    scoped = client.get(path, params={"store": STORE_A})
    assert scoped.status_code == 200, (path, scoped.text)
    assert set(scoped.json()["data"]) == set(baseline.json()["data"])


def test_unknown_store_is_400_not_a_silent_full_list(client, reset):
    """静默返回全部是最坏的一种：用户以为在看单店，其实在看全店。"""
    reset("all")
    response = client.get("/api/v1/catalog-ops/listings", params={"store": "ST-9999"})
    assert response.status_code == 400, response.text
    assert "ST-9999" in response.json()["error"]["message"]


def test_store_outside_scope_is_403(client, reset, as_role):
    """列表接口不能成为绕过单店 403 的后门。"""
    reset("all")
    _grant_stores("role", "exec", [STORE_A])
    as_role("exec")
    allowed = client.get("/api/v1/orders/channel", params={"store": STORE_A})
    assert allowed.status_code == 200, allowed.text
    blocked = client.get("/api/v1/orders/channel", params={"store": STORE_B})
    assert blocked.status_code == 403, blocked.text


def test_blank_store_means_all(client, reset):
    """`?store=`（空值）等价于不传。前端清空选择时会这么发。"""
    reset("all")
    blank = client.get("/api/v1/catalog-ops/listings", params={"store": ""}).json()["data"]
    everything = client.get("/api/v1/catalog-ops/listings").json()["data"]
    assert blank == everything


def test_page_level_store_name_wins_over_global(client, reset):
    """FBA 页自己的店铺筛选优先于顶栏。

    用户在那张表上显式选了一家店，不该被顶栏的全局选择盖掉——
    两个筛选器谁赢必须有定论，否则"我选了 A，结果出来 B"永远解释不清。
    """
    reset("all")
    everything = client.get("/api/v1/fba/shipments").json()["data"]["items"]
    names = sorted({item["store_name"] for item in everything if item.get("store_name")})
    if len(names) < 2:
        pytest.skip("演示数据里 FBA 货件不足两家店")
    explicit = client.get(
        "/api/v1/fba/shipments",
        params={"store_name": names[0], "store": STORE_B},
    ).json()["data"]["items"]
    assert explicit
    assert all(item["store_name"] == names[0] for item in explicit)


def test_fba_legacy_store_names_follow_the_switcher(client, reset):
    """FBA 货件台账用另一套英文店名，顶栏选主店不能变成空表。

    不做别名对齐的症状是：选「Amazon-US-主店」→ FBA 页 0 行，用户分不清是
    "这家店真没货件"还是"两套名字对不上"。映射放在 `core/stores/filter.py` 一处，
    等 `store_id` 关联落地后删掉。
    """
    reset("all")
    everything = client.get("/api/v1/fba/shipments").json()["data"]["items"]
    assert {"US-Flagship", "US-Outlet"} & {item["store_name"] for item in everything}
    for code, expected in ((STORE_A, {"US-Flagship"}), (STORE_B, {"US-Outlet"})):
        items = client.get("/api/v1/fba/shipments", params={"store": code}).json()["data"]["items"]
        assert items, f"{code} 应该能查到货件"
        assert {item["store_name"] for item in items} == expected


def test_store_filter_matches_aliases_without_sql():
    """内存筛的端点与 SQL 侧口径一致：主名与历史别名都算这家店。"""
    from core.stores.filter import StoreFilter

    scoped = StoreFilter(code=STORE_A, name="Amazon-US-主店", aliases=("US-Flagship",))
    assert scoped.names == ("Amazon-US-主店", "US-Flagship")
    assert scoped.matches("Amazon-US-主店")
    assert scoped.matches("US-Flagship")
    assert not scoped.matches("US-Outlet")
    assert StoreFilter().matches("任意店铺"), "没指定店铺时不过滤"
