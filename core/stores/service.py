"""店铺域的常量与只读查询。

这一层刻意只有"事实"、没有"动作"：平台白名单、授权状态词表、列表查询。
授权编排（P2）与同步写数（P3）各自单独成文件，因为它们出错的方式完全不同——
授权错是安全事件，同步错是数据质量问题，混在一个模块里会让前者被当成后者处理。

**平台白名单写在代码里、不写成数据库 CHECK 约束**：本项目迁移体系只做「加列」，
枚举一旦进 DDL，将来接 Temu / Shopee 就得改表结构，而改表结构是这套体系刻意回避的事。
代价是脏数据只能靠接口层拦住，所以 `assert_platform()` 是所有写入路径的必经点。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from core.db.models import FinChannelOrder, Listing, Store, StoreCredential
from core.errors import invalid_argument
from core.money import q2
from core.stores.providers import SALES_WINDOW_DAYS


@dataclass(frozen=True)
class PlatformSpec:
    """一个平台在本系统里的能力声明。

    `authable=False` 的（Walmart / Shopify）不是"暂未实现"，而是**当前没有对接通道**：
    它们以 `manual` 状态存在，页面显示灰色「人工维护」而不是红色「未授权」。
    给不可授权的平台挂红点，会让真正过期的那家被两个永远消不掉的告警淹没。
    """

    code: str
    label: str
    authable: bool
    marketplaces: tuple[str, ...]
    # 写入 fin_channel_order 时用的 `channel` 取值。必须与种子数据一致：
    # 财务按 channel 分组出报表，值不同就会多出一条"新渠道"。
    channel: str
    authorize_base: str = ""
    notes: str = ""


PLATFORMS: dict[str, PlatformSpec] = {
    "amazon": PlatformSpec(
        code="amazon",
        label="Amazon",
        authable=True,
        marketplaces=("US", "UK", "DE", "JP", "CA"),
        channel="Amazon",
        authorize_base="https://sellercentral.amazon.com/apps/authorize/consent",
        notes="LWA 授权码 + Selling Partner API。卖家在卖家中心登录并同意后带 spapi_oauth_code 回调。",
    ),
    "tiktok": PlatformSpec(
        code="tiktok",
        label="TikTok Shop",
        authable=True,
        marketplaces=("US", "UK", "ID", "TH", "VN"),
        channel="TikTok",
        authorize_base="https://auth.tiktok-shops.com/oauth/authorize",
        notes="TikTok Shop Open API。授权后返回 auth_code 与 shop_id，令牌有效期较短，刷新频率高于亚马逊。",
    ),
    "walmart": PlatformSpec(
        code="walmart",
        label="Walmart",
        authable=False,
        marketplaces=("US",),
        channel="Walmart",
        notes="存量店铺，当前以人工维护方式存在，不参与授权与同步。",
    ),
    "shopify": PlatformSpec(
        code="shopify",
        label="独立站",
        authable=False,
        marketplaces=("US",),
        channel="Shopify",
        notes="自建站，数据由人工或导入维护，不参与授权与同步。",
    ),
}

PLATFORM_LABELS: dict[str, str] = {code: spec.label for code, spec in PLATFORMS.items()}

# 授权状态词表。`label` 是页面直接显示的文案，`tone` 只表达"要不要人处理"：
# danger 需要动手、warn 快到期、ok 正常、muted 不需要人管（人工维护）。
AUTH_STATUS: dict[str, dict[str, str]] = {
    "pending": {"label": "待授权", "tone": "warn"},
    "authorized": {"label": "已授权", "tone": "ok"},
    "expired": {"label": "已过期", "tone": "danger"},
    "revoked": {"label": "已撤销", "tone": "danger"},
    "error": {"label": "授权异常", "tone": "danger"},
    "manual": {"label": "人工维护", "tone": "muted"},
}

STORES_IN_MONTH_HINT = "店铺维度按 fin_channel_order 汇总，与财务口径同一来源"

# 定时同步的默认节奏。**与 `Settings.store_sync_interval_minutes` 是同一个概念的两层**：
# 配置层给部署方一个全局默认，这里给"没传 settings 的调用点"（测试、脚本、
# 详情抽屉里算下一轮时间）一个确定的值。两处不一致的表现是同一家店在列表与详情里
# 显示两个不同的"下次同步"，所以默认值只写在这一处，config 也读它。
DEFAULT_SYNC_INTERVAL_MINUTES = 360
MIN_SYNC_INTERVAL_MINUTES = 15
MAX_SYNC_INTERVAL_MINUTES = 1440


def aware(value: datetime | None) -> datetime | None:
    """补上 UTC 偏移量。SQLite 读回来是 naive，PG 是 aware。

    naive 时间参与 `+ timedelta` 之后仍然没有偏移量，拿去和业务时钟（aware）比较
    会抛 `TypeError: can't compare offset-naive and offset-aware`——而这个异常
    出现在"算下次同步时间"这种只读路径上，表现是整页 500，很难联想到是库方言差异。
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def sync_interval_of(row: Store, settings: Any = None) -> int:
    """单店间隔（分钟）。单店覆盖优先，其次配置默认，最后常量兜底。"""
    raw = row.sync_interval_minutes
    if raw is None:
        raw = getattr(settings, "store_sync_interval_minutes", None) or DEFAULT_SYNC_INTERVAL_MINUTES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_SYNC_INTERVAL_MINUTES
    return max(MIN_SYNC_INTERVAL_MINUTES, min(MAX_SYNC_INTERVAL_MINUTES, value))


def auto_sync_on(row: Store, settings: Any = None) -> bool:
    """这家店是否参与定时同步。

    `auto_sync=None` 表示"跟随全局默认"，而不是"关闭"：迁移补列时存量行是 NULL，
    把它读成关闭会让升级后所有店铺静默停掉定时同步，而页面上的开关看起来是"没设置"。
    """
    if row.auto_sync is False:
        return False
    if not row.active:
        return False
    # 只有已授权的店才谈得上"自动同步"。人工维护的店没有令牌，排进队列也只是
    # 每一轮多一条 skipped，把真正的失败淹掉。
    if row.auth_status != "authorized":
        return False
    return bool(getattr(settings, "store_auto_sync", True))


def next_sync_at(row: Store, settings: Any = None) -> datetime | None:
    """下一轮计划时间。关闭自动同步或尚未授权时返回 None（页面显示"未启用"）。

    基准取 `last_sync_at`，没有则取 `created_at`：从未同步过的授权店应当**立刻**
    到期，而不是先等一个完整间隔——那个空窗期里页面上一行数据都没有。
    """
    if not auto_sync_on(row, settings):
        return None
    base = aware(row.last_sync_at) or aware(row.created_at)
    if base is None:
        return None
    return base + timedelta(minutes=sync_interval_of(row, settings))


def platform_spec(code: str) -> PlatformSpec | None:
    return PLATFORMS.get(code)


def assert_platform(code: str) -> PlatformSpec:
    """写入路径的唯一入口。未知平台直接 400，不落库。

    单点校验而不是各处 `PLATFORMS.get(...)` + 判空：写入路径将来会有四条
    （建店、改名、同步、导入），漏判一处的表现是库里躺着一条 `platform='temu'`
    的店，之后所有 `PLATFORMS[...]` 取 label 的地方都要写兜底。
    """
    spec = PLATFORMS.get(code)
    if spec is None:
        raise invalid_argument(f"不支持的平台：{code}", supported=sorted(PLATFORMS))
    return spec


def month_bounds(today: date) -> tuple[date, date]:
    """返回 [本月第一天, 下月第一天)。用半开区间，避免月底 23:59:59 的边界讨论。"""
    start = today.replace(day=1)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start, end


def _month_rollup(session: Session, today: date) -> dict[str, dict[str, str | int]]:
    """按店铺名汇总本月订单数与销售额。

    为什么不在 `store` 上存冗余的月度字段：那是"每天要有人刷新、一旦漏刷就悄悄变旧"的
    数据，而这里一次 group by 就够快，二十家店更不在话下。
    """
    start, end = month_bounds(today)
    rows = session.execute(
        select(
            FinChannelOrder.store_name,
            func.coalesce(func.sum(FinChannelOrder.orders), 0),
            func.coalesce(func.sum(FinChannelOrder.gross_amount), 0),
        )
        .where(FinChannelOrder.stat_date >= start, FinChannelOrder.stat_date < end)
        .group_by(FinChannelOrder.store_name)
    ).all()
    return {
        str(name): {"orders": int(orders or 0), "gmv": f"{q2(Decimal(str(amount or 0))):.2f}"}
        for name, orders, amount in rows
    }


def serialize_store(
    row: Store,
    rollup: dict[str, dict[str, Any]] | None = None,
    credential: StoreCredential | None = None,
    settings: Any = None,
) -> dict[str, Any]:
    """一行店铺的对外形状。

    刻意不回 `id`（对外用 `code`）也不回 `seller_id` 之外的任何平台内部标识：
    `id` 是内部主键，进了前端就会被拿去拼 URL，之后想换主键生成方式就得兼容旧链接。

    凭据只回**元信息**（来源、能否续期、轮换时间），凭据表里的任何密文列都不进这里。
    这不是"记得脱敏"，而是从形状上就没有可泄露的字段。
    """
    spec = PLATFORMS.get(row.platform)
    status = AUTH_STATUS.get(row.auth_status, {"label": row.auth_status, "tone": "muted"})
    month = (rollup or {}).get(row.name, {"orders": 0, "gmv": "0.00"})
    token_source = (credential.source if credential else "none") or "none"
    has_refresh = bool(credential and credential.refresh_token_enc)
    expires_at = credential.expires_at if credential else None
    return {
        "code": row.code,
        "name": row.name,
        "platform": row.platform,
        "platform_label": spec.label if spec else row.platform,
        "authable": bool(spec and spec.authable),
        "marketplace": row.marketplace,
        "seller_id": row.seller_id,
        "currency": row.currency,
        "timezone": row.timezone,
        "auth_status": row.auth_status,
        "auth_status_label": status["label"],
        "data_source": row.data_source,
        "authorized_at": _iso(row.authorized_at),
        "token_expires_at": _iso(row.token_expires_at),
        # 三个凭据元信息。`auto_refresh` 决定页面能不能承诺"到期自动续"——
        # 手工粘贴的令牌永远为 false，那一列必须如实显示，否则运营会以为
        # "已授权"等于"不用管"。
        "token_source": token_source,
        "auto_refresh": token_source == "oauth" and has_refresh,
        "credential_rotated_at": _iso(credential.rotated_at) if credential else None,
        "token_state": _token_state(
            has_token=credential is not None,
            expires_at=expires_at,
            refreshable=token_source == "oauth" and has_refresh,
        ),
        "sync_status": row.sync_status,
        "last_sync_at": _iso(row.last_sync_at),
        # 定时同步：开关、节奏、下一轮。
        # 只给 `next_sync_at` 是不够的——"为什么它一直不自动同步"要靠
        # `auto_sync` 与 `sync_interval_minutes` 一起回答。
        "auto_sync": auto_sync_on(row, settings),
        "sync_interval_minutes": sync_interval_of(row, settings),
        "next_sync_at": _iso(next_sync_at(row, settings)),
        "last_error": row.last_error,
        "note": row.note,
        "active": row.active,
        "month_orders": month["orders"],
        "month_gmv": month["gmv"],
        "created_at": _iso(row.created_at),
    }


# "即将到期"的两个门槛。**按"能不能自己续"分开**，不是一个统一的 7 天。
#
# Amazon 与 TikTok 的访问令牌都只有 1 小时，而它们能自动续期：一枚刚换来的
# 1 小时令牌用 7 天门槛去判，结果永远是"即将到期"——于是每一家正常店铺都挂着
# 一个黄色标记，真正的异常就淹在里面了。对可续期的令牌，"即将到期"应当等于
# "自动续期的窗口快到了"（5 分钟续期余量的 4 倍，覆盖几次失败重试）。
# 手工令牌续不了，7 天是真的需要人介入的时间。
EXPIRING_SOON_REFRESHABLE = timedelta(minutes=20)
EXPIRING_SOON_MANUAL = timedelta(days=7)


def _token_state(*, has_token: bool, expires_at: Any, refreshable: bool = False) -> str:
    """令牌状态，用**真实时间**判断。

    业务时钟可以时间旅行到上个月做演示，而令牌是平台按真实时间签发的：
    拿业务时钟比，会让一枚早就过期的令牌在演示里显示成"还有 23 天"。
    这是全库少数几个必须用墙钟的地方，与 `store_auth_session` 的寿命同源。
    """
    if not has_token:
        return "none"
    if expires_at is None:
        # 没有过期时间不等于永久有效，但页面能说的只有"平台没给期限"。
        return "no_expiry"
    value = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    if value <= now:
        return "expired"
    margin = EXPIRING_SOON_REFRESHABLE if refreshable else EXPIRING_SOON_MANUAL
    if value - now <= margin:
        return "expiring"
    return "valid"


def list_stores(
    session: Session, today: date, *, platform: str = "", settings: Any = None
) -> list[dict[str, Any]]:
    """店铺列表，按平台排序、再按编号排序。

    排序规则不是随便定的：同平台的店排在一起，运营看"亚马逊这几家授权怎么样"时
    不需要在十几行里跳着找；`manual` 的店自然落在各自平台段内，不会被顶到最上面
    制造"这些店出问题了"的错觉。

    凭据**一次查完**再做映射，不逐店查：列表页现在要显示令牌到期与能否续期，
    N+1 查询在二十家店时也还是二十次往返，而且会随店铺数线性变慢。
    """
    stmt = select(Store).order_by(Store.platform, Store.code)
    if platform:
        stmt = stmt.where(Store.platform == platform)
    rows = session.execute(stmt).scalars().all()
    rollup = _month_rollup(session, today)
    creds = {
        row.store_id: row for row in session.execute(select(StoreCredential)).scalars().all()
    }
    return [serialize_store(row, rollup, creds.get(row.id), settings) for row in rows]


def store_detail(session: Session, today: date, row: Store) -> dict[str, Any]:
    """单店详情里「列表上没有」的那几块：平台能力、凭据元信息、数据落位。

    为什么单独开一个接口而不是把字段都塞进列表：
    ① **作用域（scopes）与 key_version 只在详情里用**，列表按 20 家店返回就是 20 份
       用不到的数据；② 数据落位要数 `listing` 与近 30 天 `fin_channel_order`，
       这两条 count 在列表里是 20 次全表扫，而详情只需要一次。

    这里同样只回**元信息**：`access_token_enc` / `refresh_token_enc` 一个字段都不出现。
    详情页是最容易顺手把凭据带出去的地方——"反正就一个人看"——
    所以脱敏不靠调用方记得，而靠这里压根没有可返回的密文。
    """
    spec = PLATFORMS.get(row.platform)
    credential = session.execute(
        select(StoreCredential).where(StoreCredential.store_id == row.id)
    ).scalar_one_or_none()

    window_start = today - timedelta(days=SALES_WINDOW_DAYS - 1)
    listing_total, listing_live, listing_synced = session.execute(
        select(
            func.count(),
            func.coalesce(func.sum(case((Listing.status == "live", 1), else_=0)), 0),
            func.max(Listing.synced_at),
        ).where(Listing.store_name == row.name)
    ).one()
    order_rows, latest_stat = session.execute(
        select(func.count(), func.max(FinChannelOrder.stat_date)).where(
            FinChannelOrder.store_name == row.name,
            FinChannelOrder.stat_date >= window_start,
            FinChannelOrder.stat_date <= today,
        )
    ).one()
    # 逐来源计数：详情页要能回答"这 30 行里有几行是仿真写进去的"。
    # 只给总数的话，演示数据与真实数据在详情里一模一样。
    source_rows = session.execute(
        select(FinChannelOrder.source, func.count())
        .where(
            FinChannelOrder.store_name == row.name,
            FinChannelOrder.stat_date >= window_start,
            FinChannelOrder.stat_date <= today,
        )
        .group_by(FinChannelOrder.source)
    ).all()

    return {
        "platform": {
            "code": row.platform,
            "label": spec.label if spec else row.platform,
            "authable": bool(spec and spec.authable),
            "marketplaces": list(spec.marketplaces) if spec else [],
            "channel": spec.channel if spec else row.platform,
            "notes": spec.notes if spec else "",
        },
        "credential": _credential_meta(credential),
        "footprint": {
            "listings": int(listing_total or 0),
            "listings_live": int(listing_live or 0),
            "listings_synced_at": _iso(listing_synced),
            "order_rows": int(order_rows or 0),
            "latest_stat_date": latest_stat.isoformat() if latest_stat else None,
            "order_sources": {str(source or "seed"): int(count) for source, count in source_rows},
            "window_days": SALES_WINDOW_DAYS,
        },
    }


def _credential_meta(credential: StoreCredential | None) -> dict[str, Any]:
    """凭据的对外形状。**没有密文、没有指纹**——只回答"这份令牌是什么、还能用多久"。"""
    if credential is None:
        return {
            "source": "none",
            "scopes": [],
            "expires_at": None,
            "rotated_at": None,
            "created_at": None,
            "key_version": None,
            "has_refresh_token": False,
            "can_refresh": False,
            "token_state": "none",
        }
    # scopes 在库里是空格分隔的原文（平台回什么存什么），这里拆成数组给前端贴标签。
    # 逗号也当分隔符：TikTok 的 scopes 是逗号分隔的，两种都收比"猜平台"稳。
    scopes = [part for part in (credential.scopes or "").replace(",", " ").split() if part]
    has_refresh = bool(credential.refresh_token_enc)
    can_refresh = (credential.source or "none") == "oauth" and has_refresh
    return {
        "source": credential.source or "none",
        "scopes": scopes,
        "expires_at": _iso(credential.expires_at),
        "rotated_at": _iso(credential.rotated_at),
        "created_at": _iso(credential.created_at),
        "key_version": credential.key_version,
        "has_refresh_token": has_refresh,
        # 与列表的 `auto_refresh` 同一条规则：只有"授权来的 + 有刷新令牌"才谈得上自动续期。
        "can_refresh": can_refresh,
        "token_state": _token_state(
            has_token=True, expires_at=credential.expires_at, refreshable=can_refresh
        ),
    }


def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    """顶部四张 KPI 的数据源。

    「待处理」只数需要人动手的三种（过期 / 撤销 / 异常），不含 `pending`：
    `pending` 是"还没授权"，其中一部分是运营刚建的、正要走流程，把它算进告警
    会让 KPI 长期挂着一个不降的数字。
    """
    by_platform: dict[str, int] = {}
    for item in items:
        by_platform[item["platform"]] = by_platform.get(item["platform"], 0) + 1
    attention = ("expired", "revoked", "error")
    last_sync = max((item["last_sync_at"] for item in items if item["last_sync_at"]), default="")
    return {
        "total": len(items),
        "by_platform": by_platform,
        "authorized": sum(1 for item in items if item["auth_status"] == "authorized"),
        "pending": sum(1 for item in items if item["auth_status"] == "pending"),
        "attention": sum(1 for item in items if item["auth_status"] in attention),
        "manual": sum(1 for item in items if item["auth_status"] == "manual"),
        "last_sync_at": last_sync,
    }


def iso_utc(value: Any) -> str | None:
    """序列化时间，**必须带时区**。

    SQLite 读回来是 naive（PG 是 aware），直接 `isoformat()` 会得到一个没有偏移量的
    字符串。前端 `new Date("2026-11-28T06:43:00")` 会按**浏览器本地时区**解释它，
    于是 UTC 06:43 变成东八区的 06:43 —— 凭空少了 8 小时，一枚还有 1 小时的令牌
    会显示成"已过期"。库里存的一律是 UTC，这里补上偏移量即可。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


# 本模块里 `_iso(...)` 用了二十多处，保留短名：改成公开长名是为了让别的模块也能用，
# 不是为了在这里制造七十个字符宽的表达式。
_iso = iso_utc
