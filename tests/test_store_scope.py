"""店铺级数据范围（二期）：白名单、403 与 404 的区别、两个维度互不牵连。

这组用例守四件事：

1. **列表过滤、详情拒绝。** 列表返回"你能看的那些"，单店入口返回 403。
   两者不能统一成一种：列表里没有某家店是正常的，而点开某家店被拒是异常。
2. **403 之前先判存在。** 不存在的编号必须 404，否则排查会被引向"权限"。
3. **两个维度互不影响。** 只配店铺范围的人，仓库维度必须仍然不限；
   一次只改店铺的 PUT 不能把仓库范围清掉。
4. **空列表是显式全拒。** 不是"撤销配置"——后者会让一次收紧静默变成放开。

清理放在夹具里：范围表是按主体累积的，用例之间不清会互相污染，
而且污染的表现是"另一个文件的用例莫名 403"，很难指回这里。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from core.auth.data_scope import (
    ShopScope,
    filter_stores,
    require_store,
    resolve_scope,
)
from core.clock import DbClock
from core.db.models import DataScope, DataScopeStore
from core.db.session import session_scope
from core.errors import ApiError
from core.ids import ulid

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}
# exec 只有 store:read：正好用来验证"看得少"和"改不了"是两件事
READER = {"X-Actor-Id": "pytest", "X-Role": "exec"}

STORE_A = "ST-0001"
STORE_B = "ST-0002"

SUBJECTS = (("role", "exec"), ("role", "ops_specialist"), ("user", "u-scope-1"))


@pytest.fixture(autouse=True)
def clean_scope(client: TestClient):
    """只清本文件会写的主体，不动其它用例留下的范围配置。"""
    _purge()
    yield
    _purge()


def _purge() -> None:
    with session_scope() as session:
        for subject_type, subject_id in SUBJECTS:
            session.execute(
                delete(DataScope).where(
                    DataScope.subject_type == subject_type,
                    DataScope.subject_id == subject_id,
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


# ---------------------------------------------------------------------------
# 判定本身
# ---------------------------------------------------------------------------


def test_scope_defaults_to_unrestricted_for_both_dimensions(client, reset):
    reset("all")
    with session_scope() as session:
        scope = resolve_scope(session, user_id="nobody", role="viewer")
    assert scope.warehouses is None and scope.stores is None
    assert scope.restricted is False
    assert scope.to_dict()["restricted_stores"] is False


def test_store_scope_does_not_touch_warehouse_scope(client, reset):
    """只配店铺范围时，仓库维度必须仍然不限。

    合成一个开关的后果：管理员想让他少看两家店，结果他所有仓库也看不见了，
    而错误表现是"库存页面空了"，没人会想到是店铺范围干的。
    """
    reset("all")
    _grant_stores("role", "exec", [STORE_A])
    with session_scope() as session:
        scope = resolve_scope(session, role="exec")
    assert scope.stores == frozenset({STORE_A})
    assert scope.warehouses is None
    assert scope.allows("WH-A"), "没配仓库范围就不该限制仓库"
    assert not scope.allows_store(STORE_B)


def test_user_store_scope_overrides_role_store_scope(client, reset):
    reset("all")
    _grant_stores("role", "exec", [STORE_A])
    _grant_stores("user", "u-scope-1", [STORE_B])
    with session_scope() as session:
        scope = resolve_scope(session, user_id="u-scope-1", role="exec")
    assert scope.stores == frozenset({STORE_B})
    assert scope.source == "user"


def test_empty_store_scope_denies_everything(client, reset):
    reset("all")
    scope = ShopScope(None, "user", frozenset())
    assert filter_stores(scope, [STORE_A, STORE_B]) == []
    with pytest.raises(ApiError) as exc:
        require_store(scope, STORE_A, actor="pytest")
    assert exc.value.code == "WH-403-FORBIDDEN"


def test_admin_is_not_limited_by_store_scope(client, reset):
    reset("all")
    _grant_stores("role", "admin", [STORE_A])
    with session_scope() as session:
        scope = resolve_scope(session, user_id="u1", role="admin", is_admin=True)
    assert scope.stores is None and scope.warehouses is None


# ---------------------------------------------------------------------------
# 接口行为
# ---------------------------------------------------------------------------


def test_list_is_filtered_and_says_so(client, reset, as_role):
    """列表按范围过滤，并把范围本身回给页面。

    只给过滤后的结果而不说"这是被过滤过的"，用户会以为公司只剩一家店。
    """
    reset("all")
    _grant_stores("role", "exec", [STORE_A])
    as_role("exec")
    response = client.get("/api/v1/stores")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert [item["code"] for item in data["items"]] == [STORE_A]
    assert data["summary"]["total"] == 1, "KPI 必须跟着过滤后的清单算"
    assert data["scope"]["stores"] == [STORE_A]
    assert data["scope"]["restricted_stores"] is True


def test_detail_outside_scope_is_403_and_missing_is_404(client, reset, as_role):
    """先判存在再判范围：不存在的编号仍是 404。

    反过来的话，输错一个编号得到 403，人会去翻权限配置，而问题只是编号打错了。
    """
    reset("all")
    _grant_stores("role", "exec", [STORE_A])
    as_role("exec")
    allowed = client.get(f"/api/v1/stores/{STORE_A}")
    assert allowed.status_code == 200, allowed.text

    blocked = client.get(f"/api/v1/stores/{STORE_B}")
    assert blocked.status_code == 403, blocked.text
    assert STORE_B in blocked.json()["error"]["message"]

    missing = client.get("/api/v1/stores/ST-9999")
    assert missing.status_code == 404, missing.text


def test_actions_outside_scope_are_403(client, reset, as_role):
    """同步/续期/撤销/换令牌全部走同一个闸门。逐个端点漏写就是一次静默越权。"""
    reset("all")
    _grant_stores("role", "ops_specialist", [STORE_A])
    as_role("ops_specialist")
    for path, method in (
        (f"/api/v1/stores/{STORE_B}/sync", "post"),
        (f"/api/v1/stores/{STORE_B}/refresh", "post"),
        (f"/api/v1/stores/{STORE_B}/revoke", "post"),
        (f"/api/v1/stores/{STORE_B}/sync-runs", "get"),
        (f"/api/v1/stores/{STORE_B}/auth-sessions", "get"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 403, (path, response.status_code, response.text)


# ---------------------------------------------------------------------------
# 范围配置接口
# ---------------------------------------------------------------------------


def test_scope_api_roundtrip_for_stores(client, reset):
    reset("all")
    response = client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "exec", "stores": [STORE_A]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["stores"] == [STORE_A]
    # 只给 stores 时不能顺手把仓库维度写成空列表
    assert response.json()["data"]["warehouses"] is None

    listed = client.get("/api/v1/ai/scopes?subject_type=role&subject_id=exec")
    item = listed.json()["data"]["items"][0]
    assert item["stores"] == [STORE_A]
    assert item["warehouses"] == [], "这个主体没有仓库范围，读出来应是空列表"


def test_scope_api_rejects_unknown_store_and_keeps_previous(client, reset):
    reset("all")
    client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "exec", "stores": [STORE_A]},
    )
    bad = client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "exec", "stores": ["ST-9999"]},
    )
    assert bad.status_code == 400, bad.text
    assert "ST-9999" in bad.json()["error"]["message"]

    listed = client.get("/api/v1/ai/scopes?subject_type=role&subject_id=exec")
    assert listed.json()["data"]["items"][0]["stores"] == [STORE_A]


def test_scope_api_requires_at_least_one_dimension(client, reset):
    reset("all")
    response = client.put(
        "/api/v1/ai/scopes", json={"subject_type": "role", "subject_id": "exec"}
    )
    assert response.status_code == 400, response.text


def test_putting_one_dimension_does_not_clear_the_other(client, reset):
    """两次 PUT 分别改仓库与店铺，前一次的配置必须还在。"""
    reset("all")
    client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "exec", "warehouses": ["WH-A"]},
    )
    client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "exec", "stores": [STORE_B]},
    )
    with session_scope() as session:
        scope = resolve_scope(session, role="exec")
    assert scope.warehouses == frozenset({"WH-A"})
    assert scope.stores == frozenset({STORE_B})


def test_empty_stores_hides_everything_but_keeps_warehouses(client, reset, as_role):
    reset("all")
    client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "exec", "warehouses": ["WH-A"]},
    )
    client.put(
        "/api/v1/ai/scopes",
        json={"subject_type": "role", "subject_id": "exec", "stores": []},
    )
    as_role("exec")
    data = client.get("/api/v1/stores").json()["data"]
    assert data["items"] == []
    assert data["scope"]["restricted_stores"] is True
    assert data["scope"]["warehouses"] == ["WH-A"], "仓库范围不受影响"
