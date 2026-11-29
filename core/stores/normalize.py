"""平台字段 → 本系统字段。**只写事实，不动判断。**

这条边界是整个店铺域最容易失守的一条。平台说过的叫事实：价格、在售状态、
某天卖了多少。人维护的叫判断：A+ 图文过没过审、五点描述写没写、渠道成本怎么算。
同步覆盖前者、绝不碰后者——代码里体现为这里逐字段 `setattr`，**没有一处整行
`dict.update` / `for k,v in payload.items()`**。写整行是最省事也最危险的写法：
平台明天多返回一个字段，就会有一个本地判断字段被它顺手覆盖，而且没有任何报错。

第二道保护是数据来源等级（`SOURCE_RANK`）。Listing 的键是「SKU + 店铺」，
平台的 SKU 与本地种子不会撞；但渠道日汇总的键是「渠道 + 店铺 + 日期」，
一个仿真店铺写最近 30 天，必然与同店已有的种子行撞上。没有等级比较的话，
一次沙箱同步就会把主店手工核对过的 GMV 换成随机数，而页面上看不出变过。

`rows_in` 与 `rows_updated` 的差值不是装饰：它让"平台给了 30 天，只写进去 8 天"
显示成「部分成功」，而不是一个看不出问题的「成功」。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.db.models import FinChannelOrder, Listing, Store
from core.db.sequence import next_code
from core.money import q2
from core.stores.providers import SALES_WINDOW_DAYS, DailySales, ListingSnapshot
from core.stores.service import PLATFORMS

# 数据来源等级。数字大的更可信，**低等级不得覆盖高等级**：
#   sandbox 1  仿真数据（沙箱同步产出）
#   api     2  真实平台接口
#   seed    2  种子基线（等价于"有人核对过的事实"）
#   manual  3  人工录入 / 导入（人的判断，平台不该改）
# api 与 seed 同级：接上真实平台后，近 30 天的平台数应当覆盖种子基线；
# manual 高于 api：财务手工修正过的数不接受平台覆盖，要改走修正审批。
SOURCE_RANK: dict[str, int] = {"sandbox": 1, "api": 2, "seed": 2, "manual": 3, "import": 3}

# Listing 同步会改写的列。列在这里不是为了遍历，而是为了让"哪些列算事实"
# 有一个可被审阅的清单——加新列时，改动会出现在 diff 里，而不是悄悄多一处赋值。
LISTING_FACT_FIELDS = ("price", "status", "asin", "title_en", "synced_at", "sync_status")


@dataclass
class Tally:
    """一次写入的账。`skipped` 保留原因原文，页面能解释"为什么只写了一部分"。"""

    rows_in: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: list[str] = field(default_factory=list)

    @property
    def rows_updated(self) -> int:
        return self.created + self.updated + self.unchanged

    def skip(self, reason: str) -> None:
        # 只留前 5 条原因：流水是一句话的摘要，把 30 条同样的"来源更高"堆进去，
        # 真正需要看的那行会被挤掉。
        if len(self.skipped) < 5:
            self.skipped.append(reason)

    def summary(self) -> dict[str, Any]:
        return {
            "rows_in": self.rows_in,
            "rows_updated": self.rows_updated,
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "skipped": len(self.skipped),
            "skip_reason": self.skipped[0] if self.skipped else "",
        }


def upsert_listings(
    session: Session,
    clock: DbClock,
    store: Store,
    snapshots: Iterable[ListingSnapshot],
) -> Tally:
    """按「SKU + 店铺名」写入 Listing 的事实字段。

    新建行必须有 `listing_no`：它是这个系统里 Listing 的对外标识，商品页、
    溯源页都按它跳转。先在内存里判重再建，避免"同一批里出现两个相同 SKU"
    时把唯一键冲突留给数据库（那时报错的是一个 SQL 约束名，没人看得懂）。
    """
    now = clock.now()
    rows = list(snapshots)
    tally = Tally(rows_in=len(rows))
    seen: set[str] = set()

    for snap in rows:
        sku = (snap.sku or "").strip()
        if not sku:
            tally.skip("缺少 SKU")
            continue
        if sku in seen:
            tally.skip(f"同一批里 SKU 重复：{sku}")
            continue
        seen.add(sku)
        price = q2(snap.price if snap.price is not None else Decimal("0"))
        if price < 0:
            tally.skip(f"{sku} 的价格为负")
            continue

        row = session.execute(
            select(Listing).where(Listing.sku == sku, Listing.store_name == store.name)
        ).scalar_one_or_none()
        status = (snap.status or "draft").strip() or "draft"

        if row is None:
            session.add(
                Listing(
                    id=_id(),
                    listing_no=next_code(session, "listing", prefix="LS", width=5),
                    sku=sku,
                    marketplace=(snap.marketplace or store.marketplace or "US")[:8],
                    store_name=store.name,
                    msku=None,
                    asin=(snap.asin or None),
                    title_en=(snap.title or None),
                    price=price,
                    currency=(snap.currency or store.currency or "USD")[:3],
                    status=status,
                    online_at=now if status == "live" else None,
                    last_price_change_at=None,
                    created_at=now,
                    # 这四个字段是"判断"与"同步状态"，新建时按最保守的值给：
                    # A+ 与五点描述写成 none 表示"平台没说过"，不是"已完成"。
                    a_plus_status="none",
                    description_status="none",
                    sync_status="ok",
                    synced_at=now,
                )
            )
            tally.created += 1
            continue

        changed = row.price != price or row.status != status
        if changed:
            # 价格真的变了才推进 last_price_change_at：每次都写等于让它变成
            # "最后一次同步时间"，而调价任务靠它判断"这个价最近有没有动过"。
            if row.price != price:
                row.last_price_change_at = now
            tally.updated += 1
        else:
            tally.unchanged += 1
        row.price = price
        row.status = status
        if snap.asin:
            row.asin = snap.asin
        if snap.title:
            row.title_en = snap.title
        if status == "live" and row.online_at is None:
            row.online_at = now
        # 以下三列**不写**：a_plus_status、description_status 是人维护的判断；
        # msku 是内部编码，平台返回的是自己的 SKU，覆盖会让商品与仓库对不上。
        row.sync_status = "ok"
        row.synced_at = now

    session.flush()
    return tally


def upsert_channel_orders(
    session: Session,
    clock: DbClock,
    store: Store,
    rows: Iterable[DailySales],
    *,
    source: str,
    window_days: int = SALES_WINDOW_DAYS,
) -> Tally:
    """按「渠道 + 店铺名 + 日期」写入日汇总，**只动最近 N 天**。

    早于窗口的行一律跳过，不是因为"没数据"，而是因为那段时间可能已经关账：
    重写一次就等于改历史报表，而报表是别人已经签过字的东西。
    """
    now = clock.now()
    today = clock.today()
    spec = PLATFORMS.get(store.platform)
    channel = spec.channel if spec else store.platform
    window_start = date.fromordinal(today.toordinal() - (max(window_days, 1) - 1))

    items = list(rows)
    tally = Tally(rows_in=len(items))
    incoming_rank = SOURCE_RANK.get(source, 0)

    for item in items:
        if item.stat_date < window_start or item.stat_date > today:
            tally.skip(f"{item.stat_date} 不在最近 {window_days} 天窗口内")
            continue
        row = session.execute(
            select(FinChannelOrder).where(
                FinChannelOrder.channel == channel,
                FinChannelOrder.store_name == store.name,
                FinChannelOrder.stat_date == item.stat_date,
            )
        ).scalar_one_or_none()

        values = {
            "currency": (item.currency or store.currency or "USD")[:3],
            "orders": int(item.orders),
            "qty": int(item.qty),
            "gross_amount": q2(item.gross_amount),
            "refund_amount": q2(item.refund_amount),
            "fee_amount": q2(item.fee_amount),
            "ad_amount": q2(item.ad_amount),
        }

        if row is None:
            session.add(
                FinChannelOrder(
                    id=_id(),
                    channel=channel,
                    store_name=store.name,
                    stat_date=item.stat_date,
                    # 成本不在这里算：它是"当时批次均价 × 件数"，历史批次已经不在了，
                    # 平台也不会告诉我们。留 0 并在页面上按未知处理，比编一个数好。
                    cost_amount=Decimal("0"),
                    source=source,
                    created_at=now,
                    **values,
                )
            )
            tally.created += 1
            continue

        existing_rank = SOURCE_RANK.get(row.source or "seed", 2)
        if incoming_rank < existing_rank:
            tally.skip(f"{item.stat_date} 已有更高来源的数据（{row.source}），不覆盖")
            continue

        changed = (
            row.orders != values["orders"]
            or row.qty != values["qty"]
            or row.gross_amount != values["gross_amount"]
            or row.refund_amount != values["refund_amount"]
            or row.fee_amount != values["fee_amount"]
            or row.ad_amount != values["ad_amount"]
        )
        if changed:
            tally.updated += 1
        else:
            tally.unchanged += 1
        for key, value in values.items():
            setattr(row, key, value)
        row.source = source

    session.flush()
    return tally


def _id() -> str:
    # 延迟导入：normalize 会被同步与测试同时导入，放模块顶层会让
    # `core.ids` 的 ULID 生成器在每次 import 时都被拉起来（它读环境变量）。
    from core.ids import ulid

    return ulid()
