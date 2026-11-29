"""店铺管理：清单、平台凭证、令牌绑定与同步。

P1 只开了两个只读接口，P2 补上"页面能配凭证、能验证、能同步"。分开落地不是拖延：
带只读接口时，P1 结束就能看到五家存量店铺、授权状态与店铺维度汇总；纯空页面则要等到
有写接口才知道字段缺不缺。

权限分两级：`store:read` 看，`store:manage` 改。店铺是比商品更靠上游的资产——
能改 Listing 不等于能以这家店的身份去读平台数据。凭证的每一次写入与验证都落
`action_log`，但**只记平台与指纹，不记 secret**：审计要能回答"是不是同一个应用"，
不需要能登进去。

三条容易做错的约定：

1. **secret 永不回显**，包括错误信息里。回显过一次，"不回显"就不再可信。
2. **保存即打回未验证**，于是"用没验证过的密钥换令牌"在流程上不可能发生。
3. **验证失败不删凭证**：`failed` 是一个可展示的状态，删掉等于把"平台说了什么"也删了，
   下次只能从头再猜一遍。
"""

from __future__ import annotations

import html
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from apps.api import audit, scheduler
from apps.api.deps import Ctx, PublicCtx, require_any
from apps.api.envelope import respond
from core.auth.data_scope import filter_stores, require_store
from core.db.models import Store
from core.db.sequence import next_code
from core.errors import ApiError, duplicate, invalid_argument, not_found, state_conflict
from core.ids import ulid
from core.stores import credentials, crypto, oauth, providers, refresh, service, sync, tokens

router = APIRouter(prefix="/stores", tags=["stores"])


class CredentialRequest(BaseModel):
    """平台应用凭证。`secret` 只在请求体里出现一次，之后永远只回末四位。"""

    client_id: str = Field(min_length=1, max_length=200, description="Amazon client_id / TikTok app_key")
    secret: str = Field(min_length=1, max_length=500, description="client_secret / app_secret")
    extra: dict[str, Any] | None = Field(
        default=None, description="Amazon 的 AWS IAM、TikTok 的 shop_cipher 等平台附件"
    )


class StoreCreate(BaseModel):
    name: str = Field(min_length=2, max_length=64, description="店铺名，与历史 store_name 同一取值空间")
    platform: str
    marketplace: str = Field(default="US", max_length=8)
    currency: str = Field(default="USD", max_length=3)
    timezone: str = Field(default="UTC", max_length=32)
    note: str | None = Field(default=None, max_length=200)
    # 走手工令牌时一并带上，省掉"建店 → 再粘一次"的中间态
    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: datetime | None = None


class TokenRequest(BaseModel):
    access_token: str = Field(min_length=8, max_length=2000)
    refresh_token: str | None = Field(default=None, max_length=2000)
    expires_at: datetime | None = None


class AuthorizeRequest(BaseModel):
    """发起跳转授权。店铺必须已经存在（先建 pending 店、再授权）。

    不做"授权成功再建店"：中途关掉页面时，前者在列表里留下一条"待授权"，
    运营看得见、点得动、能重试；后者什么都不留，用户只会觉得"点了没反应"。
    """

    platform: str
    store_code: str = Field(min_length=2, max_length=32)


class SyncRequest(BaseModel):
    """同步范围。默认 `all`：资料 + Listing + 近 30 天日汇总。

    允许只跑一段，是因为排障时经常需要"只重试订单这一部分"——把三段一起跑，
    前两段的副作用（改写 Listing 价格）会让人分不清是哪一步出了问题。
    """

    kind: str = Field(default="all", description="all / profile / listing / orders")


class ScheduleRequest(BaseModel):
    """单店的定时同步设置。

    字段缺省 = 不改；显式给 `null` = 回到"跟随全局默认"。
    这两种情况必须能分开，否则"我只是想改间隔"会顺手把开关重置掉。
    """

    auto_sync: bool | None = Field(default=None, description="null = 跟随全局默认")
    sync_interval_minutes: int | None = Field(
        default=None,
        ge=service.MIN_SYNC_INTERVAL_MINUTES,
        le=service.MAX_SYNC_INTERVAL_MINUTES,
        description="null = 跟随全局默认",
    )



@router.get("", dependencies=[Depends(require_any("store:read"))])
def list_stores(
    ctx: Ctx,
    platform: str = Query(default="", description="按平台过滤；留空返回全部"),
) -> dict[str, Any]:
    """店铺列表 + 顶部 KPI。

    `as_of` 用业务时钟而不是墙钟：本系统能时间旅行到上个月演示，
    如果店铺维度的"本月 GMV"跟着墙钟走，一次演示就会让数字和页面上的
    其它报表对不上——那种不一致最难解释。

    **店铺级数据范围在列表上是"过滤"而不是"拒绝"**：看不到的店就是不返回。
    报 403 等于告诉对方"这里还有几家店你看不见"，而列表本来就没有"某一家"的语义。
    单店详情与动作接口才用 403（见 `_store`）。
    """
    items = service.list_stores(
        ctx.session, ctx.clock.today(), platform=platform, settings=ctx.settings
    )
    scope = ctx.shop_scope
    if scope is not None and scope.stores is not None:
        allowed = set(filter_stores(scope, [item["code"] for item in items]))
        items = [item for item in items if item["code"] in allowed]
    return respond(
        ctx,
        {
            "items": items,
            "summary": service.summarize(items),
            "as_of_date": ctx.clock.today().isoformat(),
            "month_hint": service.STORES_IN_MONTH_HINT,
            # 页面据此说明"你看到的不是全部店铺"。只给过滤后的结果而不说这件事，
            # 用户会以为公司只剩三家店，然后去问为什么。
            "scope": scope.to_dict() if scope is not None else None,
        },
    )


@router.get("/platforms", dependencies=[Depends(require_any("store:read"))])
def list_platforms(ctx: Ctx) -> dict[str, Any]:
    """平台能力矩阵：哪些平台能授权、支持哪些站点。

    前端据此决定"添加店铺"弹窗里哪几张卡片可点：不可授权的平台仍然展示，
    但按钮禁用并说明原因——直接不显示会让人以为系统不认识 Walmart。
    """
    return respond(
        ctx,
        {
            "items": [
                {
                    "code": spec.code,
                    "label": spec.label,
                    "authable": spec.authable,
                    "marketplaces": list(spec.marketplaces),
                    "channel": spec.channel,
                    "notes": spec.notes,
                }
                for spec in service.PLATFORMS.values()
            ],
            "auth_status": [
                {"code": code, **meta} for code, meta in service.AUTH_STATUS.items()
            ],
        },
    )


@router.get("/options", dependencies=[Depends(require_any("store:read"))])
def list_store_options(ctx: Ctx) -> dict[str, Any]:
    """顶栏店铺切换器的数据源：只给编号、名字、平台。

    为什么不复用 `GET /stores`：那个接口要按店铺聚合本月订单与 GMV（扫渠道订单表），
    而顶栏这份列表每次登录都要拉一次——成本全花在一个几十像素宽的下拉框上不值。
    条数同样是**范围过滤后的**：能切到哪几家店由数据范围说了算，前端不再二次筛，
    否则两端各有一套规则，迟早出现"下拉里有、点进去 403"。

    停用的店仍然返回（带 `active=false`）：前端要能判断"上次选的那家已经停了"
    并安静退回全部店铺，而不是拿一个查不到的编号去请求。
    """
    # 按编号排（ST-0001 / 0002 / 0003 …）：按平台排会出现 0001、0002、0005、0004、0003
    # 这种跳号，下拉里看着像少了店。平台信息由每行的标签承担，不需要牺牲顺序来表达。
    rows = list(ctx.session.execute(select(Store).order_by(Store.code)).scalars())
    scope = ctx.shop_scope
    if scope is not None and scope.stores is not None:
        allowed = set(filter_stores(scope, [row.code for row in rows]))
        rows = [row for row in rows if row.code in allowed]
    items = []
    for row in rows:
        spec = service.PLATFORMS.get(row.platform)
        items.append(
            {
                "code": row.code,
                "name": row.name,
                "platform": row.platform,
                "platform_label": spec.label if spec else row.platform,
                "active": bool(row.active),
            }
        )
    return respond(ctx, {"items": items})


@router.get("/credentials", dependencies=[Depends(require_any("store:read"))])
def list_credentials(ctx: Ctx) -> dict[str, Any]:
    """各平台的凭证状态。永不返回 secret，只给末四位。

    `master_key_ready=false` 时页面要显示一条"母钥未配置"的提示而不是一堆报错：
    缺母钥与"凭证填错了"是两件事，混在一起会让人去重填一份其实没问题的 secret。
    """
    mode = sync.mode_of(ctx.settings)
    return respond(
        ctx,
        {
            "mode": mode,
            "master_key_ready": crypto.key_configured(),
            "items": credentials.describe_all(ctx.session, mode),
        },
    )


@router.put("/credentials/{platform}", dependencies=[Depends(require_any("store:manage"))])
def save_credential(platform: str, body: CredentialRequest, ctx: Ctx) -> dict[str, Any]:
    """保存或覆盖平台凭证。**保存后状态一律是"未验证"**。

    这不是保守，是流程上的保护：授权入口只认 `ok`，所以一旦覆盖了凭证，
    "发起授权"按钮就自动禁用，不存在"拿着没验证过的密钥去换令牌"这条路径。
    """
    mode = sync.mode_of(ctx.settings)
    row = credentials.save(
        ctx.session,
        ctx.clock,
        platform,
        mode,
        client_id=body.client_id,
        secret=body.secret,
        extra=body.extra,
        actor=ctx.actor,
    )
    audit.record(
        ctx,
        "store_credential_saved",
        {
            "platform": platform,
            "mode": mode,
            "client_fp": crypto.fingerprint(body.client_id),
            "extra_keys": sorted((body.extra or {}).keys()),
            "credential_id": row.id,
        },
    )
    return respond(
        ctx,
        {
            **credentials.describe(ctx.session, platform, mode),
            "hint": "已保存，但尚未验证。点「验证凭证」拿到平台的结论后才能发起授权。",
        },
    )


@router.post(
    "/credentials/{platform}/verify", dependencies=[Depends(require_any("store:manage"))]
)
def verify_credential(platform: str, ctx: Ctx) -> dict[str, Any]:
    """真打平台端点验证这对凭证。

    返回 `ok` / `invalid` / `unreachable` 三档。**不要把后两档合并**：
    合并之后用户会去重置一份其实没问题的 secret，然后发现问题依旧。
    """
    mode = sync.mode_of(ctx.settings)
    result = credentials.verify(ctx.session, ctx.clock, platform, mode, actor=ctx.actor)
    audit.record(
        ctx,
        "store_credential_verified",
        {
            "platform": platform,
            "mode": mode,
            "status": result["status"],
            "platform_code": result["platform_code"],
            "latency_ms": result["latency_ms"],
        },
    )
    return respond(
        ctx,
        {
            **result,
            "credential": credentials.describe(ctx.session, platform, mode),
        },
    )


@router.delete(
    "/credentials/{platform}", dependencies=[Depends(require_any("store:manage"))]
)
def delete_credential(platform: str, ctx: Ctx) -> dict[str, Any]:
    """删除平台凭证。该平台还有已授权店铺时拒绝——先撤销授权。"""
    mode = sync.mode_of(ctx.settings)
    credentials.remove(ctx.session, platform, mode)
    audit.record(ctx, "store_credential_deleted", {"platform": platform, "mode": mode})
    return respond(ctx, {"platform": platform, "mode": mode, "deleted": True})


@router.post("", dependencies=[Depends(require_any("store:manage"))])
def create_store(body: StoreCreate, ctx: Ctx) -> dict[str, Any]:
    """新增店铺。

    两条路径由 `access_token` 是否存在决定：

    - 带令牌：先验证、再建店，一次请求完成"添加 + 绑定"，失败什么都不留；
    - 不带令牌：建一家 `pending` 的店，等 OAuth（P2b）。当前返回里会明确写
      `available=false` 并给出原因，**不返回一个跳不通的 auth_url**。
    """
    spec = service.assert_platform(body.platform)
    name = body.name.strip()
    if len(name) < 2:
        raise invalid_argument("店铺名至少 2 个字", field="name")
    exists = ctx.session.execute(select(Store.code).where(Store.name == name)).scalar_one_or_none()
    if exists:
        raise duplicate(f"店铺名 {name} 已存在（{exists}）。历史单据按店铺名关联，重名会让两个店的数合并", name=name)

    mode = sync.mode_of(ctx.settings)
    token = (body.access_token or "").strip()
    code = _next_store_code(ctx.session)

    # 先验证再落库：令牌粘错时不该在库里留下一条只有半个身份的店铺，
    # 那条记录之后既发不出去也删不掉（删了历史报表的维度就空了）。
    prevalidated: providers.StoreProfile | None = None
    if token:
        if not spec.authable:
            raise invalid_argument(f"{spec.label} 没有对接通道，不支持令牌绑定", platform=spec.code)
        # 用**将来**的店铺编号拼上下文：沙箱据此派生卖家 ID，绑定与随后那次同步
        # 必须得出同一个身份，否则响应里两个 seller_id 会不一样。
        # 平台凭证的附加参数一并带上：live 下验证要签名材料，缺了会得到一条
        # 指名缺哪个键的 503，而不是"令牌不对"。
        pre_extra = sync.extra_for(
            code,
            body.marketplace.upper(),
            body.currency.upper(),
            name=name,
        )
        pre_extra.update(sync.platform_extra(ctx.session, spec.code, mode))
        prevalidated = providers.get_provider(spec.code, mode).profile(token, pre_extra)

    now = ctx.clock.now()
    store = Store(
        id=ulid(),
        code=code,
        name=name,
        platform=spec.code,
        marketplace=body.marketplace.upper(),
        currency=body.currency.upper(),
        timezone=body.timezone,
        auth_status="pending" if spec.authable else "manual",
        data_source="none",
        sync_status="idle",
        note=body.note,
        active=True,
        created_at=now,
        updated_at=now,
    )
    ctx.session.add(store)
    ctx.session.flush()
    audit.record(
        ctx,
        "store_created",
        {
            "store": store.code,
            "name": name,
            "platform": spec.code,
            "marketplace": store.marketplace,
            "enroll": "manual_token" if token else ("oauth" if spec.authable else "manual"),
        },
    )

    enroll: dict[str, Any] | None = None
    if token:
        enroll = tokens.attach_manual_token(
            ctx.session,
            ctx.clock,
            ctx.settings,
            store,
            access_token=token,
            refresh_token=body.refresh_token,
            expires_at=body.expires_at,
            actor=ctx.actor,
            prevalidated=prevalidated,
        )
        audit.record(
            ctx,
            "store_token_attached",
            {"store": store.code, "source": "manual", "token_fp": crypto.fingerprint(token)},
        )

    return respond(
        ctx,
        {
            "store": _item(ctx, store.code),
            "enroll": enroll,
            "authorize": _authorize_hint(ctx, spec, token),
        },
    )


@router.post("/{code}/token", dependencies=[Depends(require_any("store:manage"))])
def attach_token(code: str, body: TokenRequest, ctx: Ctx) -> dict[str, Any]:
    """给已存在的店铺粘贴令牌。验证通过才落库、才置 authorized。"""
    store = _store(ctx, code)
    payload = tokens.attach_manual_token(
        ctx.session,
        ctx.clock,
        ctx.settings,
        store,
        access_token=body.access_token,
        refresh_token=body.refresh_token,
        expires_at=body.expires_at,
        actor=ctx.actor,
    )
    audit.record(
        ctx,
        "store_token_attached",
        {"store": store.code, "source": "manual", "token_fp": crypto.fingerprint(body.access_token)},
    )
    return respond(ctx, {**payload, "store_detail": _item(ctx, store.code)})


@router.post("/{code}/sync", dependencies=[Depends(require_any("store:manage"))])
def trigger_sync(code: str, ctx: Ctx, body: SyncRequest | None = None) -> dict[str, Any]:
    """触发一次同步：资料 + Listing + 近 30 天渠道日汇总。

    失败也返回 200 + `run.status=failed`：同步失败是"这次没成"，不是"这个请求错了"。
    返回 500 会让运营以为整页坏了，连店铺列表都不敢刷。

    `steps` 里逐段给出结论：只给总数的话，"资料成功、订单被来源等级挡住"
    会显示成一个笼统的"部分成功"，看不出下一步该去哪里看。
    """
    store = _store(ctx, code)
    kind = (body.kind if body else "all") or "all"
    run = sync.sync_store(
        ctx.session, ctx.clock, ctx.settings, store, kind=kind, trigger="manual", actor=ctx.actor
    )
    audit.record(
        ctx,
        "store_sync_triggered",
        {
            "store": store.code,
            "run_no": run["run_no"],
            "kind": run["kind"],
            "status": run["status"],
            "rows_in": run["rows_in"],
            "rows_updated": run["rows_updated"],
        },
    )
    if run["token_refreshed"]:
        # 同步过程中自动续期的补记。不记的话，"令牌什么时候换的"只能从
        # `store_credential.rotated_at` 看出结果、看不出动作，也看不出是谁触发的。
        audit.record(
            ctx,
            "store_token_refreshed",
            {"store": store.code, "trigger": "sync", "run_no": run["run_no"]},
        )
    return respond(ctx, {"store": _item(ctx, store.code), "run": run})


@router.post("/{code}/refresh", dependencies=[Depends(require_any("store:manage"))])
def refresh_token(code: str, ctx: Ctx) -> dict[str, Any]:
    """手动续期。**不重新授权**，只换一份新的访问令牌。

    手工粘贴的令牌没有刷新令牌，这里返回 409 而不是静默成功：页面上的按钮
    本就不该出现，但 API 直接调用时必须说清"这条续不了，只能重新粘贴或走授权"。
    """
    store = _store(ctx, code)
    row = sync.get_credential(ctx.session, store)
    if row is None:
        raise not_found("店铺授权", store.code)
    if not row.refresh_token_enc:
        raise state_conflict(
            "这条凭据没有刷新令牌（手工粘贴或平台未发放），到期只能重新授权或重新粘贴",
            store=store.code,
            source=row.source,
        )
    outcome = refresh.refresh_credential(
        ctx.session, ctx.clock, ctx.settings, store, force=True
    )
    if not outcome.refreshed:
        # 续不上就是续不上，不返回 200 让它看起来像成功。
        raise state_conflict(
            f"续期失败：{outcome.detail}",
            store=store.code,
            reason=outcome.reason,
        )
    audit.record(
        ctx,
        "store_token_refreshed",
        {
            "store": store.code,
            "platform": store.platform,
            "rotated_at": outcome.rotated_at.isoformat() if outcome.rotated_at else None,
            "expires_at": outcome.expires_at.isoformat() if outcome.expires_at else None,
        },
    )
    return respond(
        ctx,
        {
            "store": store.code,
            "refreshed": True,
            "rotated_at": outcome.rotated_at.isoformat() if outcome.rotated_at else None,
            "expires_at": outcome.expires_at.isoformat() if outcome.expires_at else None,
            "store_detail": _item(ctx, store.code),
        },
    )


@router.post("/sync-due", dependencies=[Depends(require_any("store:manage"))])
def sync_due_now(ctx: Ctx) -> dict[str, Any]:
    """手动跑一轮"到期同步"。

    **为什么把调度逻辑也开成接口。** 调度线程是进程内的，多 worker 部署或多实例
    部署时不该让每个进程各跑一份；关掉线程、用外部 cron 调这个接口是更可控的做法
    （也是本模块给出的两条部署路径之一）。顺带它让"定时同步到底能不能跑通"
    变成一件可以当场验证的事，而不必等到某个整点。

    返回逐店结论：只给总数的话，"十家里三家的令牌过期"和"三家没令牌"
    看起来一模一样，而下一步动作完全不同。
    """
    result = scheduler.run_due(ctx)
    return respond(
        ctx,
        {
            **result,
            "note": "只跑已授权且到期的店铺；未到期的不会动，失败原因见每一条的 reason",
        },
    )


@router.patch("/{code}/schedule", dependencies=[Depends(require_any("store:manage"))])
def update_schedule(code: str, body: ScheduleRequest, ctx: Ctx) -> dict[str, Any]:
    """单店的定时同步设置。

    `null` 与缺省的区别见 `ScheduleRequest`：显式 `null` 表示回到全局默认，
    缺省表示这次不改这一项。落库值用 NULL 表达"跟随默认"，而不是把当前的全局值
    抄成具体数字——抄下来之后，改全局配置就只影响新店，老店悄悄留在旧节奏上。
    """
    store = _store(ctx, code)
    fields = body.model_fields_set
    if not fields:
        raise invalid_argument("没有要修改的字段", fields=["auto_sync", "sync_interval_minutes"])

    before = {
        "auto_sync": store.auto_sync,
        "sync_interval_minutes": store.sync_interval_minutes,
    }
    if "auto_sync" in fields:
        store.auto_sync = body.auto_sync
    if "sync_interval_minutes" in fields:
        store.sync_interval_minutes = body.sync_interval_minutes
    store.updated_at = ctx.clock.now()
    ctx.session.flush()

    audit.record(
        ctx,
        "store_schedule_updated",
        {
            "store": store.code,
            "before": before,
            "after": {
                "auto_sync": store.auto_sync,
                "sync_interval_minutes": store.sync_interval_minutes,
            },
        },
    )
    return respond(
        ctx,
        {
            "store": _item(ctx, store.code),
            "note": "auto_sync / sync_interval_minutes 为 null 表示跟随全局默认",
        },
    )


@router.get("/{code}", dependencies=[Depends(require_any("store:read"))])
def store_detail(code: str, ctx: Ctx) -> dict[str, Any]:
    """单店详情：列表字段 + 平台能力 + 凭据元信息 + 数据落位 + 最近流水。

    详情抽屉就是靠这一个请求画完的。分成"列表 + 三个子请求"（同步记录、授权尝试、
    数据落位）会让抽屉里出现三块各自 loading、各自失败的区域，而它们本来就该
    一起出现或一起不出现。

    `next_action` 由服务端算，不由前端按状态组合判断：其中一条依据是"平台应用凭证
    验证过没有"，前端拿不到；让前端猜，就会出现"「去授权」按钮亮着，点了必 409"。
    """
    store = _store(ctx, code)
    item = _item(ctx, store.code)
    detail = service.store_detail(ctx.session, ctx.clock.today(), store)
    return respond(
        ctx,
        {
            "store": item,
            **detail,
            "sync_runs": sync.list_runs(ctx.session, store, limit=5),
            "auth_sessions": oauth.recent_sessions(ctx.session, store, limit=5),
            "next_action": _next_action(ctx, store, item),
        },
    )


@router.get("/{code}/sync-runs", dependencies=[Depends(require_any("store:read"))])
def list_sync_runs(code: str, ctx: Ctx, limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    """同步流水。`partial=true` 说明有行被跳过，页面该显示"部分成功"。"""
    store = _store(ctx, code)
    return respond(ctx, {"store": store.code, "items": sync.list_runs(ctx.session, store, limit=limit)})


@router.post("/{code}/revoke", dependencies=[Depends(require_any("store:manage"))])
def revoke_store(code: str, ctx: Ctx) -> dict[str, Any]:
    """撤销授权：停同步、删令牌、**保留店铺与历史**。

    不删店的理由在七张表的 `store_name` 上：结算、发票、订单历史都按店名关联，
    删了店铺，那些报表会出现一个空维度，且无法回溯"空的是哪家"。
    """
    store = _store(ctx, code)
    payload = tokens.revoke(ctx.session, ctx.clock, store, actor=ctx.actor)
    audit.record(ctx, "store_revoked", {"store": store.code, "platform": store.platform})
    return respond(ctx, {**payload, "store_detail": _item(ctx, store.code)})


@router.post("/authorize", dependencies=[Depends(require_any("store:manage"))])
def start_authorize(body: AuthorizeRequest, ctx: Ctx, request: Request) -> dict[str, Any]:
    """发起跳转授权，返回平台授权地址。

    前端拿到 `auth_url` 后**整页跳转**（`window.location.href = ...`），不用 iframe：
    Amazon 与 TikTok 都用 `frame-ancestors` 禁掉了被嵌，塞进 iframe 只会得到一片空白。
    """
    store = _store(ctx, body.store_code)
    payload = oauth.start(
        ctx.session,
        ctx.clock,
        ctx.settings,
        platform=body.platform,
        store=store,
        origin=_origin(request, ctx.settings),
        actor=ctx.actor,
    )
    audit.record(
        ctx,
        "store_authorize_started",
        {
            "store": store.code,
            "platform": body.platform,
            "mode": payload["mode"],
            "state_tail": payload["state"][-6:],
            "expires_at": payload["expires_at"],
        },
    )
    return respond(
        ctx,
        {
            **payload,
            "hint": "整页跳转到平台完成授权；跳到平台的地址由服务端用已登记的凭证拼装，不接受前端传入",
        },
    )


@router.get("/oauth/callback", include_in_schema=True)
def oauth_callback(
    ctx: PublicCtx,
    request: Request,
    state: str = Query(default=""),
    code: str = Query(default=""),
    # Amazon 回传的是 spapi_oauth_code 而不是 code。两个都收：漏收一个的表现是
    # "卖家明明点了同意，系统说没拿到授权码"，而日志里只有一个空 code。
    spapi_oauth_code: str = Query(default=""),
    error: str = Query(default=""),
    error_description: str = Query(default=""),
) -> RedirectResponse:
    """平台回调。**无鉴权**，靠一次性 state 自证。

    永远 302 回前端，不返回 JSON：这是浏览器的整页跳转，用户此刻应该回到店铺列表
    并看到结果。抛 500 会把人留在白屏上，连"回哪去"都不知道。
    """
    origin = _origin(request, ctx.settings)
    result = oauth.complete(
        ctx.session,
        ctx.clock,
        ctx.settings,
        state=state,
        code=code or spapi_oauth_code,
        error=error or ("denied" if error_description else ""),
        origin=origin,
        actor="platform:oauth",
    )
    if result["status"] == oauth.RESULT_OK:
        store = ctx.session.execute(
            select(Store).where(Store.code == result["store"])
        ).scalar_one_or_none()
        audit.record(
            ctx,
            "store_authorized",
            {
                "store": result["store"],
                "store_name": result["store_name"],
                "platform": store.platform if store else "",
                "credential_source": (result["credential"] or {}).get("source"),
                "auto_refresh": (result["credential"] or {}).get("auto_refresh"),
                "sync_status": (result["sync"] or {}).get("status"),
            },
            actor="platform:oauth",
        )
    return _spa_redirect(
        origin,
        status=result["status"],
        store=result["store"],
        reason=result["reason"],
        detail=result["detail"],
    )


@router.get("/oauth/sandbox/authorize", response_class=HTMLResponse)
def sandbox_consent(ctx: PublicCtx, state: str = Query(default="")) -> HTMLResponse:
    """沙箱同意页。**故意做成"别人的页面"**，不是 SPA 里的一个弹窗。

    如果它长得像我们自己的界面，看的人会以为"授权"就是点一下开关，
    而真实平台上那是卖家登录后的一次明确同意。仿真的价值在于把"跳出去、再跳回来"
    这个形状保留下来——整条 state 校验、换令牌、落库、同步链路都是真跑的。
    """
    _ensure_sandbox(ctx)
    try:
        page = oauth.pending_page(ctx.session, state)
    except ApiError as exc:
        return HTMLResponse(_error_page(exc.message), status_code=exc.status_code)
    return HTMLResponse(_consent_page(page, state=state))


@router.post("/oauth/sandbox/authorize", response_class=HTMLResponse, response_model=None)
def sandbox_decide(
    ctx: PublicCtx,
    request: Request,
    state: str = Form(default=""),
    decision: str = Form(default="deny"),
) -> RedirectResponse | HTMLResponse:
    """卖家在沙箱页上点"同意"或"拒绝"。

    同意时**签发一个沙箱授权码再跳到回调**，而不是直接改库：这样回调那段代码只有
    一条路径（换令牌 → 落库），沙箱与真实平台走的是同一个函数。绕过回调直接置
    `authorized`，会让"回调写错了"这类 bug 在沙箱里永远测不出来。
    """
    _ensure_sandbox(ctx)
    origin = _origin(request, ctx.settings)
    try:
        oauth.pending_page(ctx.session, state)
    except ApiError as exc:
        return HTMLResponse(_error_page(exc.message), status_code=exc.status_code)

    row = oauth.find_session(ctx.session, state)
    assert row is not None  # pending_page 已确认存在
    if decision != "allow":
        row.consumed_at = datetime.now(UTC)
        row.result = oauth.RESULT_DENIED
        row.error_detail = "卖家在沙箱同意页点了拒绝"
        ctx.session.flush()
        return _spa_redirect(origin, status=oauth.RESULT_DENIED, store=None, reason="seller_denied")

    # 码的形状固定成 sbx_code_ 前缀：沙箱适配器据此确认"这是沙箱签发的码"，
    # 拿一个真实平台的码打进来会立刻被拒，而不是伪造出一个能用的令牌。
    code = f"sbx_code_{ulid().lower()}"
    return RedirectResponse(
        f"{row.redirect_uri}?{urlencode({'code': code, 'state': state})}",
        status_code=302,
    )


@router.get("/{code}/auth-sessions", dependencies=[Depends(require_any("store:read"))])
def list_auth_sessions(code: str, ctx: Ctx, limit: int = Query(default=5, ge=1, le=50)) -> dict[str, Any]:
    """最近的授权尝试。回答"我点了授权，为什么还是待授权"。

    `result` 的取值里 `superseded` 值得单独说：它表示"这家店又发起了一次授权，
    上一张票作废了"。页面据此提示"每次只有最新打开的那个链接有效"，
    而不是让人反复点、反复失败。
    """
    store = _store(ctx, code)
    return respond(
        ctx,
        {
            "store": store.code,
            "items": oauth.recent_sessions(ctx.session, store, limit=limit),
            "expires_hint": f"授权链接 {oauth.STATE_TTL_MINUTES} 分钟内有效，且只能用一次",
        },
    )


def _authorize_hint(ctx: Ctx, spec: service.PlatformSpec, token: str) -> dict[str, Any] | None:
    if token:
        return None
    if not spec.authable:
        return {
            "mode": "manual",
            "available": False,
            "reason": f"{spec.label} 没有对接通道，数据由人工维护；可用「同步」前先补录",
        }
    mode = sync.mode_of(ctx.settings)
    ready = credentials.resolve(ctx.session, spec.code, mode).verified
    return {
        "mode": "oauth",
        "available": True,
        "credential_ready": ready,
        "next": "POST /stores/authorize 拿授权地址，整页跳转到平台；回调会自动建令牌并触发首次同步",
        "reason": "" if ready else "平台凭证尚未验证通过，发起授权会被拒（409）；先验证凭证",
    }


def _next_action(ctx: Ctx, store: Store, item: dict[str, Any]) -> dict[str, Any]:
    """这家店现在该做什么。详情抽屉原样展示（提示条 + 按钮组）。

    为什么放在服务端：判断里有三条前端看不见的依据——平台有没有对接通道、
    平台应用凭证配了没有、验证过了没有。前端只能看到 `auth_status`，照着它给按钮
    就会出现"「去授权」亮着、点了必 409"，而 409 的正文是给开发者看的。

    `actions` 是能力清单，不是界面状态：只读用户拿到同一份清单，由页面按权限隐藏。
    把权限判断也塞进这里，会让"为什么这个按钮没有"变成两个地方都能决定的事。
    """
    spec = service.PLATFORMS.get(store.platform)
    if not (spec and spec.authable):
        label = spec.label if spec else store.platform
        return {
            "code": "manual_only",
            "tone": "muted",
            "title": "人工维护",
            "detail": f"{label} 当前没有对接通道：数据由人工录入或导入维护，"
            "没有可同步的令牌。这类店铺不计入「待处理」，也不会亮红点。",
            "actions": [],
        }

    if store.auth_status == "authorized":
        actions = ["sync", "authorize", "revoke"]
        if item["auto_refresh"]:
            actions.insert(1, "refresh")
        if item["token_state"] == "expired":
            return {
                "code": "reauthorize",
                "tone": "danger",
                "title": "访问令牌已过期",
                "detail": "平台已经不再认这份令牌，下一次同步会收到 401。"
                + ("先点「续期」用刷新令牌换一份新的；" if item["auto_refresh"] else "手工令牌续不了，")
                + "续不上就重新授权一次——店铺与历史数据都保留，不用改店名。",
                "actions": actions,
            }
        if item["token_state"] == "expiring":
            return {
                "code": "token_expiring",
                "tone": "warning",
                "title": "访问令牌即将到期",
                "detail": "7 天内到期。"
                + ("到期前会自动续期，也可以现在手动续一次。" if item["auto_refresh"] else "手工令牌不会自动续期，到期前需要重新粘贴，或改走一次授权。"),
                "actions": actions,
            }
        if store.sync_status == "failed":
            return {
                "code": "sync_failed",
                "tone": "danger",
                "title": "上次同步失败",
                "detail": "授权本身还在，失败原因见下方「最近错误」。修之前可以先只重跑失败的那一段，"
                "不必把三段一起跑。",
                "actions": actions,
            }
        return {
            "code": "ready",
            "tone": "success",
            "title": "授权正常",
            "detail": "数据可以按需同步。"
            + ("到期前会自动续期。" if item["auto_refresh"] else "手工令牌不会自动续期。"),
            "actions": actions,
        }

    # 尚未授权：先看平台凭证，再看店铺本身。
    mode = sync.mode_of(ctx.settings)
    resolved = credentials.resolve(ctx.session, store.platform, mode)
    if not resolved.usable:
        return {
            "code": "credential_missing",
            "tone": "danger",
            "title": f"缺少 {spec.label} 平台应用凭证",
            "detail": "这一步与具体店铺无关：一个平台配一次，所有店铺共用。"
            "在下方「平台接入凭证」里填入 client_id / secret 并验证，之后才能发起授权。",
            "actions": ["credential"],
        }
    if not resolved.verified:
        return {
            "code": "credential_unverified",
            "tone": "warning",
            "title": "平台凭证尚未验证",
            "detail": "凭证已保存但没验证通过，此时发起授权会被拒。"
            "先在下方「平台接入凭证」点一次验证——验证只是拿一对假授权码去打平台，"
            "不会影响任何店铺。",
            "actions": ["credential"],
        }
    pending = store.auth_status == "pending"
    return {
        "code": "authorize",
        "tone": "info" if pending else "danger",
        "title": "待授权" if pending else f"{service.AUTH_STATUS.get(store.auth_status, {}).get('label', store.auth_status)}，需要重新授权",
        "detail": "点「去授权」整页跳转到平台登录并同意，回调后自动写入令牌并触发首次同步。"
        "拿不到平台登录时，也可以粘贴一枚现成的访问令牌，但那种令牌不会自动续期。",
        "actions": ["authorize", "paste_token"],
    }


def _origin(request: Request, settings: Any | None = None) -> str:
    """请求源（scheme://host[:port]），用于拼回调地址与"回前端"的地址。

    **不接受任何请求参数覆盖它**：允许 `?redirect=...` 就等于开放重定向，
    而 OAuth 的回调地址恰恰是钓鱼最常利用的那一环。

    配了 `STORE_OAUTH_REDIRECT_BASE` 时以它为准：反向代理后面 `request.base_url`
    常常是内网地址（`http://api:8000`），把用户 302 到那里会直接打不开。
    公开域名只有部署方知道，所以从那个配置里取。
    """
    configured = ((getattr(settings, "store_oauth_redirect_base", "") or "") if settings else "").strip()
    if configured:
        parsed = urlsplit(configured)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    return str(request.base_url).rstrip("/")


def _spa_redirect(
    origin: str, *, status: str, store: str | None, reason: str = "", detail: str = ""
) -> RedirectResponse:
    """带结果回前端。**结果走 query 而不是 hash**：

    前端的 hash 路由是 `location.hash.slice(1).split("/")`，把 `#p43?oauth=ok`
    塞进去会被当成页面 key `p43?oauth=ok`，命中不了任何页面 → 静默回首页，
    结果提示也一起消失。query 由浏览器原样保留，前端读 `location.search` 即可。
    """
    params: dict[str, str] = {"oauth": status}
    if store:
        params["store"] = store
    if reason:
        params["reason"] = reason[:60]
    if detail and status != oauth.RESULT_OK:
        params["detail"] = detail[:120]
    return RedirectResponse(f"{origin}/?{urlencode(params)}#p43", status_code=302)


def _ensure_sandbox(ctx: PublicCtx) -> None:
    """沙箱同意页只在 sandbox 模式存在。

    live 模式下返回 404 而不是 503：这条路由在真实部署里"不该存在"，
    返回 503 会让人以为"功能坏了，等修"，而它本来的语义是"没有这个东西"。
    """
    if sync.mode_of(ctx.settings) == "live":
        raise not_found("沙箱授权页", "live")


def _consent_page(page: dict[str, Any], *, state: str) -> str:
    """沙箱同意页的 HTML。**不引用任何外部资源**：CSP 是 `default-src 'self'`，
    引一个 CDN 字体就会整页破相，而这页存在的意义正是"看起来像真的"。"""
    platform = html.escape(str(page["platform_label"]))
    store_name = html.escape(str(page["store_name"] or "（未命名店铺）"))
    marketplace = html.escape(str(page["marketplace"] or ""))
    scopes = [
        item.strip()
        for item in str(page["scopes"]).replace(",", " ").split()
        if item.strip()
    ]
    scope_items = "".join(f"<li><code>{html.escape(item)}</code></li>" for item in scopes)
    expires = html.escape(str(page["expires_at"] or ""))
    state_tail = html.escape(state[-6:])
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{platform} · 授权登录</title>
<style>
  :root {{ color-scheme: light; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background: #f2f4f7; color: #1f2328;
    font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
  }}
  .card {{
    width: min(560px, calc(100% - 32px)); background: #fff; border-radius: 12px;
    border: 1px solid #e3e8ef; box-shadow: 0 8px 28px rgba(16, 24, 40, .08);
    padding: 28px 28px 22px;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; font-weight: 600; font-size: 18px; }}
  .dot {{ width: 10px; height: 10px; border-radius: 50%; background: #1677ff; }}
  .lead {{ margin: 16px 0 4px; font-size: 15px; line-height: 1.6; }}
  .who {{ margin: 0 0 16px; color: #4b5563; font-size: 13px; }}
  h2 {{ font-size: 13px; text-transform: uppercase; letter-spacing: .04em; color: #6b7280; margin: 18px 0 8px; }}
  ul {{ margin: 0; padding-left: 18px; font-size: 13px; line-height: 1.9; color: #374151; }}
  code {{ background: #f3f4f6; padding: 1px 5px; border-radius: 4px; font-size: 12px; }}
  .sandbox {{
    margin-top: 18px; padding: 10px 12px; border-radius: 8px; font-size: 12px; line-height: 1.6;
    background: #fff7e6; border: 1px solid #ffe0a3; color: #7a4a00;
  }}
  .actions {{ display: flex; gap: 10px; justify-content: flex-end; margin-top: 20px; }}
  button {{
    font: inherit; font-size: 14px; padding: 9px 18px; border-radius: 8px;
    cursor: pointer; border: 1px solid #d0d7e2; background: #fff; color: #1f2328;
  }}
  button.primary {{ background: #1677ff; border-color: #1677ff; color: #fff; font-weight: 500; }}
  button:hover {{ filter: brightness(.97); }}
  .foot {{ margin-top: 16px; font-size: 11px; color: #9aa4b2; }}
</style>
</head>
<body>
  <div class="card">
    <div class="brand"><span class="dot"></span>{platform}</div>
    <p class="lead">一个第三方应用请求访问你的 {platform} 店铺数据。</p>
    <p class="who">店铺：<strong>{store_name}</strong>{f" · 站点 {marketplace}" if marketplace else ""}</p>

    <h2>它将能够</h2>
    <ul>{scope_items or "<li>读取店铺资料与商品、订单数据</li>"}</ul>

    <div class="sandbox">
      <strong>这是沙箱仿真页。</strong>真实平台上，这一步发生在 {platform} 的域名下，
      由卖家登录后明确同意。本页用来把"跳出去、再跳回来"整条链路跑通：
      state 校验、换令牌、加密落库、首次同步，全都是真跑的，只有平台那一端是模拟的。
    </div>

    <form method="post" action="/api/v1/stores/oauth/sandbox/authorize">
      <input type="hidden" name="state" value="{html.escape(state)}">
      <div class="actions">
        <button type="submit" name="decision" value="deny">拒绝</button>
        <button type="submit" name="decision" value="allow" class="primary">同意并授权</button>
      </div>
    </form>

    <div class="foot">票据尾号 {state_tail} · 有效期至 {expires} · 一次性使用</div>
  </div>
</body>
</html>"""


def _error_page(message: str) -> str:
    """票据无效时的页面。**必须给回得去的路**：这时用户已经被带离了系统。"""
    return f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>授权链接无效</title>
<style>
  body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#f2f4f7; font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  .card {{ width:min(520px, calc(100% - 32px)); background:#fff; border:1px solid #e3e8ef;
          border-radius:12px; padding:26px; text-align:center; }}
  h1 {{ font-size:17px; margin:0 0 10px; }}
  p {{ color:#4b5563; font-size:13px; line-height:1.7; margin:0 0 18px; }}
  a {{ display:inline-block; padding:9px 18px; border-radius:8px; background:#1677ff; color:#fff;
      text-decoration:none; font-size:14px; }}
</style></head>
<body><div class="card">
  <h1>这个授权链接用不了</h1>
  <p>{html.escape(message)}</p>
  <a href="/#p43">回到店铺管理</a>
</div></body></html>"""


def _next_store_code(session) -> str:  # type: ignore[no-untyped-def]
    """取一个没被占用的店铺编号。

    为什么不直接 `next_code()`：`sequence_counter` 里没有"存量店铺"这段历史。
    种子数据用固定编号 ST-0001..ST-0005 直接写库，序列却从 0001 开始数，
    于是**新库上第一次手工建店必然撞 `uk_store_code`**，报一个看起来像代码 bug 的
    500。这个坑是测试用例先发现的（`test_manual_token_enrolls_store_and_syncs`）。

    跳过已占用的编号而不是把序列推到 0006：后者需要改 sequence 的内部实现，
    而"跳过"对存量库、对种子重放、对多 worker 并发都成立（最终仍由唯一键兜底）。
    循环次数上限就是现有店铺数，二十家店量级下无所谓。
    """
    for _ in range(1000):
        code = next_code(session, "store", prefix="ST", width=4)
        taken = session.execute(select(Store.code).where(Store.code == code)).scalar_one_or_none()
        if taken is None:
            return code
    raise invalid_argument("店铺编号分配失败：连续 1000 个编号都被占用，请检查 store 表")


def _store(ctx: Ctx, code: str) -> Store:
    """取一家店，并校验它在这个账号的数据范围内。

    **先查存在、再判范围**，顺序不能反：先判范围的话，一个不存在的编号会返回 403
    而不是 404，排查时会被引向"权限"这条完全错误的路。

    范围校验放在这里而不是各个端点里：`_store` 是全部单店入口的必经点
    （详情、令牌、撤销、同步、流水、授权尝试、续期、节奏、沙箱同意九处），
    将来新增"改店铺名""看店铺报表"也会自动继承。逐个端点写一行 `require_store`，
    漏写一处就是一次静默越权，而且不会有任何报错。
    """
    row = ctx.session.execute(select(Store).where(Store.code == code)).scalar_one_or_none()
    if row is None:
        raise not_found("店铺", code)
    if ctx.shop_scope is not None:
        require_store(ctx.shop_scope, row.code, actor=ctx.actor)
    return row


def _item(ctx: Ctx, code: str) -> dict[str, Any]:
    """单店对外形状，复用列表的序列化与月度汇总。

    刻意不另写一份：同一个字段在列表和详情里出现两种口径（比如详情没带 rollup，
    本月 GMV 显示 0），是最容易被当成"数据不一致"提交问题的那类 bug。
    """
    for item in service.list_stores(ctx.session, ctx.clock.today(), settings=ctx.settings):
        if item["code"] == code:
            return item
    raise not_found("店铺", code)
