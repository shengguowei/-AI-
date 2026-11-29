"""店铺过滤参数的统一解析（顶栏店铺切换器的后端一半）。

为什么要单独一层，而不是每个端点写一句 `if store: stmt.where(...)`：

1. **URL 里是 code，数据表里是 name**。前端顶栏只认 `ST-0001` 这种编号
   （它是权限表的唯一键），而业务表（`listing` / `channel_order` / `fin_settlement` …）
   用店铺名关联。有人拿 code 去比 name，SQL 不报错，只是恒等于空列表——
   页面上看起来就是"这家店没数据"，最难查的一类问题。
2. **查不到要 400，不能静默返回全部**。静默的后果是"切换了但没生效"，
   用户会把全店数据当成单店数据看，这比报错危险得多。
3. **顺手做数据范围校验**。不做的话，列表接口就成了绕过单店 403 的后门：
   单店详情拒绝你，但 `/orders/channel?store=别家店` 照样给你看。

约定 `store` 参数同时接受 code 与 name：前端传 code，外部脚本和老接口传名字，
两种都认，不需要调用方区分。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.auth.data_scope import ShopScope, require_store
from core.db.models import Store
from core.errors import invalid_argument

# 历史遗留：FBA 货件台账比店铺主数据建得早，用的是另一套英文店名。
# 顶栏只认店铺编号，若不在这里对齐，选「Amazon-US-主店」会让 FBA 页返回空表，
# 而用户没法分辨是"这家店真的没货件"还是"两套名字对不上"——后者最伤信任。
# 映射只在这一处，等 `store_id` 替换 `store_name` 关联后连同本注释一起删掉。
LEGACY_STORE_NAMES: dict[str, tuple[str, ...]] = {
    "Amazon-US-主店": ("US-Flagship",),
    "Amazon-US-配件店": ("US-Outlet",),
}


@dataclass(frozen=True)
class StoreFilter:
    """解析结果。`code` 为空表示"没指定店铺"，此时各端点应跳过过滤。"""

    code: str | None = None
    name: str | None = None
    aliases: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        return self.code is not None

    @property
    def names(self) -> tuple[str, ...]:
        """业务表里可能写着的全部店铺名（店铺主数据名 + 历史别名）。"""
        if self.name is None:
            return ()
        return (self.name, *self.aliases)

    def matches(self, store_name: str | None) -> bool:
        """单行判定，给"先取数再在内存里筛"的端点用（与 SQL 侧 where 等价）。"""
        return not self.active or store_name in self.names


def resolve_store_filter(session: Session, scope: ShopScope | None, store: str | None) -> StoreFilter:
    """把请求里的 `store` 解析成可用于业务表过滤的店铺名。

    404 与 403 的分工沿用单店入口的口径：编号根本不存在 → 400（参数错），
    存在但不在数据范围内 → 403（越权）。两个都不给，就退化成"静默不过滤"。
    """
    text = (store or "").strip()
    if not text:
        return StoreFilter()

    row = session.execute(select(Store).where(Store.code == text)).scalar_one_or_none()
    if row is None:
        row = session.execute(select(Store).where(Store.name == text)).scalar_one_or_none()
    if row is None:
        raise invalid_argument(f"店铺 {text} 不存在", field="store", store=text)

    if scope is not None:
        require_store(scope, row.code)

    return StoreFilter(
        code=row.code,
        name=row.name,
        aliases=LEGACY_STORE_NAMES.get(row.name, ()),
    )
