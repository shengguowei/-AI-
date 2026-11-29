"""数据范围（仓库 + 店铺级隔离）。

一层收敛，两处调用：
1. HTTP 层：`RequestCtx.shop_scope` 由身份解析时查库得到；
2. Agent 工具层：`ToolContext.shop_scope` 由 runner 透传，查询工具在取数前校验。

为什么要两层：只做 HTTP 层，Agent 内部调用工具时绕过了请求上下文；
只做工具层，治理报表、审计列表这些不经过 Agent 的端点仍然全量可见。

语义（两个维度各自独立）：
- `None` = 未配置范围，不限制（兼容所有已有账号与测试）；
- `frozenset(...)` = 白名单，含空集（明确配了"什么都看不到"）。

为什么店铺与仓库分成两个字段而不是合并成一个 `set`：两者的编码空间不同
（`WH-A` 与 `ST-0001`），合并之后"给这个人开 WH-A"和"给这个人开 ST-0001"
会变成同一件事，而它们回答的是两个不同的问题——他管哪个仓、他管哪家店。
只配其中一个维度时，另一个维度必须保持"不限"，不能顺手一起收紧。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from core.db.models import DataScope, DataScopeStore
from core.errors import forbidden

# "一行都不写"表示未配置、不限制；但"配置了什么都不给看"也必须能落库，
# 否则 PUT 空数组会被读成"撤销配置"，把一次收紧静默变成一次放开。
# 用一个不可能与仓库/店铺编码冲突的哨兵行表达显式空集。
DENY_ALL = "__DENY_ALL__"


@dataclass(frozen=True)
class ShopScope:
    """一个主体的可见范围。两个维度都是 None 表示完全不限。"""

    warehouses: frozenset[str] | None
    source: str  # unrestricted / user / role
    # 默认 None 而不是必填：既有的构造点（测试、Agent 上下文）只关心仓库，
    # 加一个必填字段会让所有调用方为了"我没有店铺范围"写一行噪声。
    stores: frozenset[str] | None = None

    @property
    def restricted(self) -> bool:
        return self.warehouses is not None or self.stores is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "warehouses": sorted(self.warehouses) if self.warehouses is not None else None,
            "stores": sorted(self.stores) if self.stores is not None else None,
            "source": self.source,
            # 保留旧键名：已有前端/脚本按它判断"是否被限制"。
            "restricted": self.restricted,
            "restricted_warehouses": self.warehouses is not None,
            "restricted_stores": self.stores is not None,
        }

    def allows(self, warehouse_code: str | None) -> bool:
        if self.warehouses is None:
            return True
        if not warehouse_code:
            # 没指定仓库的请求（例如全局汇总）不能被当作"某个仓库"放行；
            # 由调用方决定是拒绝还是过滤后再汇总。
            return False
        return warehouse_code in self.warehouses

    def allows_store(self, store_code: str | None) -> bool:
        """店铺维度的判定。与仓库同构，理由同上。

        注意 `store_code` 用的是对外编号（`ST-0001`）：权限表里存编号，
        和 URL 里出现的是同一个值，排查"为什么他看不到这家店"时不用再做一次翻译。
        """
        if self.stores is None:
            return True
        if not store_code:
            return False
        return store_code in self.stores


def _scope_of_rows(rows, source: str) -> frozenset[str] | None:
    """把落库行翻译成一个维度的白名单。返回 None 表示这个主体压根没配置。"""
    if not rows:
        return None
    codes = frozenset(code for code in rows if code != DENY_ALL)
    if not codes and DENY_ALL in rows:
        return frozenset()
    return codes


def _codes(session, model, column, subject_type: str, subject_id: str) -> list[str]:
    return list(
        session.execute(
            select(column).where(
                model.subject_type == subject_type, model.subject_id == subject_id
            )
        ).scalars().all()
    )


def resolve_scope(session, *, user_id: str = "", role: str = "", is_admin: bool = False) -> ShopScope:
    """用户级优先于角色级；都没有则不限。**两个维度分别解析**。

    分别解析而不是"用户级一旦有记录就整体覆盖角色级"：
    常见配置是"角色给仓库范围、个人额外限定店铺"，整体覆盖会让那个人突然看到
    所有仓库。
    """
    if is_admin:
        return ShopScope(None, "unrestricted")

    warehouses: frozenset[str] | None = None
    stores: frozenset[str] | None = None
    used: set[str] = set()

    if user_id:
        warehouses = _scope_of_rows(
            _codes(session, DataScope, DataScope.warehouse_code, "user", user_id), "user"
        )
        stores = _scope_of_rows(
            _codes(session, DataScopeStore, DataScopeStore.store_code, "user", user_id), "user"
        )
        if warehouses is not None or stores is not None:
            used.add("user")

    if role and warehouses is None:
        warehouses = _scope_of_rows(
            _codes(session, DataScope, DataScope.warehouse_code, "role", role), "role"
        )
        if warehouses is not None:
            used.add("role")
    if role and stores is None:
        stores = _scope_of_rows(
            _codes(session, DataScopeStore, DataScopeStore.store_code, "role", role), "role"
        )
        if stores is not None:
            used.add("role")

    # 两个维度可能分别来自用户级与角色级，`source` 要如实说明，否则排查
    # "这条范围到底是谁给的"时会被一个单值误导。
    if not used:
        source = "unrestricted"
    elif len(used) > 1:
        source = "+".join(sorted(used))
    else:
        source = next(iter(used))
    return ShopScope(warehouses, source, stores)


def require_warehouse(scope: ShopScope, warehouse_code: str | None, *, actor: str = "") -> None:
    """越权访问直接拒绝，而不是悄悄过滤成空结果——后者会被读成"没有数据"。"""
    if scope.allows(warehouse_code):
        return
    raise forbidden(
        f"当前账号无权访问仓库 {warehouse_code or '（未指定）'} 的数据",
        actor=actor,
        warehouse=warehouse_code,
        allowed=sorted(scope.warehouses or frozenset()),
    )


def require_store(scope: ShopScope, store_code: str | None, *, actor: str = "") -> None:
    """店铺维度的同一个判断。

    这里也用 403 而不是 404：回到"看不见就当不存在"会掩盖一件运营需要知道的事——
    这家店确实存在，只是不归你管。404 会让人去反复确认编号有没有输错。
    """
    if scope.allows_store(store_code):
        return
    raise forbidden(
        f"当前账号无权访问店铺 {store_code or '（未指定）'} 的数据",
        actor=actor,
        store=store_code,
        allowed=sorted(scope.stores or frozenset()),
    )


def filter_warehouses(scope: ShopScope, codes: list[str]) -> list[str]:
    """列表型查询用过滤而非拒绝：看不到就是不返回，不必报 403 暴露存在性。"""
    if scope.warehouses is None:
        return codes
    return [code for code in codes if code in scope.warehouses]


def filter_stores(scope: ShopScope, codes: list[str]) -> list[str]:
    if scope.stores is None:
        return codes
    return [code for code in codes if code in scope.stores]
