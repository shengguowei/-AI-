"""存量店铺回填：把散落在七张表里的 `store_name` 收成注册表的初始行。

为什么必须回填：`fin_channel_order`、`listing`、`fin_settlement` 里已经写着
`Amazon-US-主店` 这类名字。不预置对应行的话，店铺管理页打开是空表，
而财务页却有五家店的数——"页面说没有、数据说有"是比缺功能更糟的状态。

为什么用固定 id 与固定编号：`reset` 之后编号要从 `ST-0001` 重新开始，
否则每次重置演示截图里店铺编号都在变，截图和文档对不上。

为什么按 `name` 判存而不是按 id：这是唯一与现实语义对齐的键。用户授权进来的
店铺可能已经手工建过同名行，此时正确行为是"复用这一行、去补授权"，
而不是插一条重名行然后撞唯一键。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Store

# 与 mock/world/fin_seed.py 的 CHANNELS 一一对应。改这里必须同步改那边，
# 否则店铺维度汇总会出现"注册表有这家店、渠道日汇总没有它的数"。
SEED_STORES: tuple[dict[str, Any], ...] = (
    {
        "id": "store_seed_01",
        "code": "ST-0001",
        "name": "Amazon-US-主店",
        "platform": "amazon",
        "marketplace": "US",
        # 可授权但尚未授权：红点是在提示"去授权"，不是在报故障
        "auth_status": "pending",
        "note": "主推店铺，SKU 覆盖最全",
    },
    {
        "id": "store_seed_02",
        "code": "ST-0002",
        "name": "Amazon-US-配件店",
        "platform": "amazon",
        "marketplace": "US",
        "auth_status": "pending",
        "note": "配件专营，与主店共用库存",
    },
    {
        "id": "store_seed_03",
        "code": "ST-0003",
        "name": "Walmart-US",
        "platform": "walmart",
        "marketplace": "US",
        # 无可对接通道：显示「人工维护」，不挂红点
        "auth_status": "manual",
        "note": "数据由运营人工录入",
    },
    {
        "id": "store_seed_04",
        "code": "ST-0004",
        "name": "TikTok-Shop-US",
        "platform": "tiktok",
        "marketplace": "US",
        "auth_status": "pending",
        "note": "达人带货为主，低价引流",
    },
    {
        "id": "store_seed_05",
        "code": "ST-0005",
        "name": "独立站-US",
        "platform": "shopify",
        "marketplace": "US",
        "auth_status": "manual",
        "note": "自建站，无平台接口",
    },
)


def seed_stores(session: Session, clock) -> dict[str, int]:
    """幂等回填。已存在（按 name 或 id）一律跳过，**不覆盖**。

    不覆盖是硬要求：用户可能已经给 `Amazon-US-主店` 授权过，
    这时把它重置回 `pending` 等于每次重启都让运营重新授权一遍。
    """
    now = clock.now()
    existing_names = {row.name for row in session.execute(select(Store)).scalars()}
    created = 0
    for item in SEED_STORES:
        if item["name"] in existing_names or session.get(Store, item["id"]) is not None:
            continue
        session.add(
            Store(
                id=item["id"],
                code=item["code"],
                name=item["name"],
                platform=item["platform"],
                marketplace=item["marketplace"],
                seller_id=None,
                currency="USD",
                timezone="America/Los_Angeles",
                auth_status=item["auth_status"],
                # 没有任何平台同步过，所以是 none 而不是 sandbox：
                # 种子数据是演示数据，不是"沙箱同步回来的数据"
                data_source="none",
                authorized_at=None,
                token_expires_at=None,
                sync_status="idle",
                last_sync_at=None,
                last_error=None,
                note=item.get("note"),
                active=True,
                created_by="system",
                created_at=now,
                updated_at=now,
            )
        )
        created += 1
    session.flush()
    return {"store": created}
