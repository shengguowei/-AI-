"""数据范围（仓库/店铺级隔离）。

一层收敛，两处调用：
1. HTTP 层：`RequestCtx.shop_scope` 由身份解析时查库得到；
2. Agent 工具层：`ToolContext.shop_scope` 由 runner 透传，查询工具在取数前校验。

为什么要两层：只做 HTTP 层，Agent 内部调用工具时绕过了请求上下文；
只做工具层，治理报表、审计列表这些不经过 Agent 的端点仍然全量可见。

语义：
- `None` = 未配置范围，不限制（兼容所有已有账号与测试）；
- `frozenset(...)` = 白名单，含空集（明确配了"什么都看不到"）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from core.db.models import DataScope
from core.errors import forbidden

# "一行都不写"表示未配置、不限制；但"配置了什么都不给看"也必须能落库，
# 否则 PUT 空数组会被读成"撤销配置"，把一次收紧静默变成一次放开。
# 用一个不可能与仓库编码冲突的哨兵行表达显式空集。
DENY_ALL = "__DENY_ALL__"


@dataclass(frozen=True)
class ShopScope:
    """一个主体的可见仓库集合。None 表示不限制，与空集语义不同。"""

    warehouses: frozenset[str] | None
    source: str  # unrestricted / user / role

    def to_dict(self) -> dict[str, Any]:
        return {
            "warehouses": sorted(self.warehouses) if self.warehouses is not None else None,
            "source": self.source,
            "restricted": self.warehouses is not None,
        }

    def allows(self, warehouse_code: str | None) -> bool:
        if self.warehouses is None:
            return True
        if not warehouse_code:
            # 没指定仓库的请求（例如全局汇总）不能被当作"某个仓库"放行；
            # 由调用方决定是拒绝还是过滤后再汇总。
            return False
        return warehouse_code in self.warehouses


def _scope_of_rows(rows, source: str) -> ShopScope | None:
    """把落库行翻译成范围。返回 None 表示这个主体压根没配置。"""
    if not rows:
        return None
    codes = frozenset(code for code in rows if code != DENY_ALL)
    if not codes and DENY_ALL in rows:
        return ShopScope(frozenset(), source)
    return ShopScope(codes, source)


def resolve_scope(session, *, user_id: str = "", role: str = "", is_admin: bool = False) -> ShopScope:
    """用户级优先于角色级；都没有则不限。"""
    if is_admin:
        return ShopScope(None, "unrestricted")

    if user_id:
        rows = session.execute(
            select(DataScope.warehouse_code).where(
                DataScope.subject_type == "user", DataScope.subject_id == user_id
            )
        ).scalars().all()
        scope = _scope_of_rows(rows, "user")
        if scope is not None:
            return scope

    if role:
        rows = session.execute(
            select(DataScope.warehouse_code).where(
                DataScope.subject_type == "role", DataScope.subject_id == role
            )
        ).scalars().all()
        scope = _scope_of_rows(rows, "role")
        if scope is not None:
            return scope

    return ShopScope(None, "unrestricted")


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


def filter_warehouses(scope: ShopScope, codes: list[str]) -> list[str]:
    """列表型查询用过滤而非拒绝：看不到就是不返回，不必报 403 暴露存在性。"""
    if scope.warehouses is None:
        return codes
    return [code for code in codes if code in scope.warehouses]
