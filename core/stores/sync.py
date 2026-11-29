"""店铺同步：只写事实，不动判断；失败分档，不把"这次没成"变成"整页坏了"。

同步分三步，各写各的表，各记各的账：

| 步骤 | 写什么 | 幂等键 |
|---|---|---|
| `profile` | `store` 上的卖家 ID / 币种 / 时基 | 店铺本身 |
| `listing` | `listing` 的价格、在售状态、同步时间 | SKU + 店铺名 |
| `orders` | `fin_channel_order` 最近 30 天的日汇总 | 渠道 + 店铺名 + 日期 |

三条刻意的设计：

1. **先校验再建流水。** 没有令牌的店直接 409，不写一条注定失败的 `store_sync_run`。
   否则运营点十次同步，流水里就有十条 failed，真正需要看的平台错误被淹没。
2. **失败不抛异常。** 返回 `run.status=failed` 加一句原因。抛 500 会让运营以为
   整页坏了，连店铺列表都不敢刷新——而实际情况只是"平台这一次没给数据"。
3. **重试按档，不按次数硬怼。** 401 先续期再试一次（续不上就置 expired）；
   403 不重试（换几次都是 403，只会让人以为"再点一次就好了"）；429 退避重试；
   5xx 限次重试。这套分档写在 `providers.PlatformError.kind` 里，
   这里只负责按档动作——两处分开放，才不会出现"某平台新增一个错误码，
   重试逻辑顺手把所有失败都重试一遍"。

`rows_in` 与 `rows_updated` 不相等就是"部分成功"。这个判据比任何文案都可靠：
平台给了 30 天数据，只有 8 天写进去（其余被来源等级挡住），页面必须说"部分"，
否则看的人会以为这一个月的数都是齐的。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.config import Settings
from core.db.models import Store, StoreCredential, StoreSyncRun
from core.db.sequence import next_code
from core.errors import ApiError, invalid_argument, state_conflict
from core.ids import ulid
from core.stores import credentials, crypto, normalize, providers, refresh, service

# 同步种类。`all` 是默认值：授权后与手动同步都该把三段跑全，
# 只跑 profile 的结果是"已授权、有卖家 ID、但页面上一个 SKU 都没有"，
# 那个状态没人知道该不该管。
KINDS = ("all", "profile", "listing", "orders")

# 单步最多打几次平台。3 次是"够覆盖一次网络抖动与一次限流"的量；
# 再多就是在对方已经明确说不的时候继续敲门。
MAX_ATTEMPTS = 3

# live 模式的退避（秒）。沙箱不退避：那里没有真实对端要保护，
# 而测试与演示不该为了"像真的"白等 3 秒。
LIVE_BACKOFF_SECONDS = (1.0, 2.0)


@dataclass
class _Ctx:
    session: Session
    clock: DbClock
    settings: Settings
    store: Store
    credential: StoreCredential
    mode: str
    provider: providers.Provider
    extra: dict[str, Any]
    refreshed: bool = False
    # 续期这类"过程事件"不占数据步骤的位次，但必须留在流水里：
    # 401 → 续期 → 重试成功 与 "一次就成功"是两种不同的运行，排障时要能分开。
    notes: list[dict[str, Any]] = field(default_factory=list)

    def token(self) -> str:
        """每次都从库里解密当前令牌：续期之后同一个上下文里也要拿到新的那份。"""
        return crypto.decrypt(self.credential.access_token_enc)


def mode_of(settings: Settings) -> str:
    return providers.mode_for(settings.adapter_mode)


def get_credential(session: Session, store: Store) -> StoreCredential | None:
    return session.execute(
        select(StoreCredential).where(StoreCredential.store_id == store.id)
    ).scalar_one_or_none()


def extra_for(
    code: str,
    marketplace: str = "US",
    currency: str = "USD",
    *,
    name: str = "",
    seller_id: str = "",
) -> dict[str, str]:
    """按店铺编号拼上下文。建店前的预验证也要用同一份（那时还没有 Store 行）。

    `store_name` / `seller_id` 也放进来了：live 下 Amazon 的 Listings 接口必须带
    卖家 ID，而"店铺名"是平台接口不返回、只能由本地提供的信息。
    沙箱不读这两个键，所以加它们不会改变仿真数据。
    """
    return {
        "store_code": code,
        "marketplace": marketplace,
        "currency": currency,
        "store_name": name,
        "seller_id": seller_id,
    }


def store_extra(store: Store) -> dict[str, str]:
    """传给适配器的店铺上下文。

    所有调用点都必须用同一份：沙箱拿它派生稳定的卖家 ID 与仿真数据，
    绑定令牌时用令牌派生、同步时用店铺编号派生的话，同一个卖家 ID 会在
    两次操作之间变一个值——那看起来像"平台把店铺换掉了"。
    """
    return extra_for(
        store.code,
        store.marketplace,
        store.currency,
        name=store.name,
        seller_id=store.seller_id or "",
    )


def platform_extra(session: Session, platform: str, mode: str) -> dict[str, str]:
    """平台凭证的附加参数 + 签名材料。

    **这个字典里有明文 secret**（TikTok 的 app_secret 要参与签名），所以它只能
    在进程内传给适配器，绝不能进日志、进响应、进 `store_sync_run.steps`。
    单独开一个函数而不是塞进 `store_extra`：后者是"店铺上下文"，
    被多处调用且语义清楚；把 secret 混进去，迟早有人顺手把它打出来排查。

    凭证缺失或母钥损坏时返回空字典而不是抛异常：那样 live 下会得到适配器给出的
    "缺 aws_access_key_id" 的具体提示，比在这里抛一个 500 更有用。
    """
    try:
        resolved = credentials.resolve(session, platform, mode)
    except Exception:  # noqa: BLE001 - 母钥缺失/密文损坏不该让同步直接 500
        return {}
    if not resolved.usable:
        return {}
    extra: dict[str, str] = {"app_key": resolved.client_id, "app_secret": resolved.secret}
    row = resolved.row
    if row is not None and isinstance(row.extra, dict):
        for key, value in row.extra.items():
            if value is None or isinstance(value, dict | list):
                continue
            text = str(value).strip()
            if text:
                extra[str(key)] = text
    return extra


def call_extra(session: Session, store: Store, mode: str) -> dict[str, str]:
    """适配器调用用的完整上下文 = 店铺上下文 + 平台凭证材料。"""
    extra = store_extra(store)
    # 店铺自己的 seller_id 优先于凭证里的：同一平台不同店铺可能挂了不同的卖家账号，
    # 凭证是应用级的，不该覆盖单店身份。
    for key, value in platform_extra(session, store.platform, mode).items():
        extra.setdefault(key, value)
    return extra


def sync_store(
    session: Session,
    clock: DbClock,
    settings: Settings,
    store: Store,
    *,
    kind: str = "all",
    trigger: str = "manual",
    actor: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    """跑一次同步，返回运行记录（失败也返回记录，不抛业务异常）。"""
    if kind not in KINDS:
        raise invalid_argument(f"不支持的同步种类：{kind}", supported=list(KINDS))

    credential = get_credential(session, store)
    if credential is None:
        raise state_conflict(
            f"{store.name} 还没有授权令牌，先完成授权或粘贴令牌",
            store=store.code,
        )

    mode = mode_of(settings)
    now = clock.now()
    run = StoreSyncRun(
        id=ulid(),
        run_no=next_code(session, "store.sync", prefix="SYN", middle=now.strftime("%Y%m%d"), width=4),
        store_id=store.id,
        kind=kind,
        trigger=trigger,
        status="running",
        started_at=now,
        rows_in=0,
        rows_updated=0,
        steps=[],
        request_id=request_id,
    )
    session.add(run)
    store.sync_status = "running"
    session.flush()

    # 临近过期就先续期（提前 5 分钟），而不是等第一步 401 再补救：
    # 多步同步走到一半过期会让已经写进去的行与没写的行混在一起，
    # 重试又要把前一步再做一遍。续不上但仍未过期时继续用旧令牌试一次。
    if refresh.needs_refresh(credential):
        outcome = refresh.refresh_credential(session, clock, settings, store)
        if outcome.refreshed:
            run.steps = [_step("token", "ok", 1, 1, detail="到期前已续期")]
            session.flush()
        elif refresh.is_expired(credential):
            # 已过期且续不上：这一次请求注定 401，打出去只会把原因显示成
            # "平台拒绝"，掩盖真正的问题（令牌过期 / 刷新令牌被撤销）。
            step = _step("token", "failed", 0, 0, error=outcome.detail)
            _finish(session, clock, store, run, [step], error=f"token: {outcome.detail}")
            refresh.mark_expired(session, store, outcome.detail)
            return serialize_run(run)

    ctx = _Ctx(
        session=session,
        clock=clock,
        settings=settings,
        store=store,
        credential=credential,
        mode=mode,
        provider=providers.get_provider(store.platform, mode),
        extra=call_extra(session, store, mode),
        refreshed=bool(run.steps),
    )

    steps: list[dict[str, Any]] = list(run.steps or [])
    failures: list[str] = []
    for step_kind, handler in _handlers(kind):
        step, error = _run_step(ctx, step_kind, handler)
        steps.append(step)
        if error:
            failures.append(f"{step_kind}: {step['error']}")
            # 401 且续不上：继续跑后面的步骤只会再收三个 401，
            # 而每一个都会往 last_error 上写同一句话。停在这里更诚实。
            if step.get("unauthorized"):
                refresh.mark_expired(session, store, step["error"])
                break

    # 续期发生在某个数据步骤内部，但它先于那次重试，所以排在前面。
    steps = list(ctx.notes) + steps
    _finish(session, clock, store, run, steps, error=failures[0] if failures else None)
    return serialize_run(run)


def sync_profile(
    session: Session,
    clock: DbClock,
    settings: Settings,
    store: Store,
    *,
    trigger: str = "manual",
    actor: str = "",
    request_id: str | None = None,
) -> dict[str, Any]:
    """只同步资料。保留这个入口是给"授权刚完成、先确认身份对不对"的场景用的，
    默认路径（`sync_store`）已经包含它。"""
    return sync_store(
        session, clock, settings, store, kind="profile", trigger=trigger, actor=actor, request_id=request_id
    )


def _handlers(kind: str) -> list[tuple[str, Callable[[_Ctx], normalize.Tally]]]:
    table: dict[str, Callable[[_Ctx], normalize.Tally]] = {
        "profile": _sync_profile_step,
        "listing": _sync_listing_step,
        "orders": _sync_orders_step,
    }
    if kind == "all":
        return [("profile", table["profile"]), ("listing", table["listing"]), ("orders", table["orders"])]
    return [(kind, table[kind])]


def _sync_profile_step(ctx: _Ctx) -> normalize.Tally:
    profile = _call(ctx, lambda: ctx.provider.profile(ctx.token(), ctx.extra))
    ctx.store.seller_id = profile.seller_id or ctx.store.seller_id
    ctx.store.currency = profile.currency or ctx.store.currency
    ctx.store.timezone = profile.timezone or ctx.store.timezone
    # data_source 只在资料真的读回来后才敢写：同步失败却标"平台同步"，
    # 等于告诉人"这些数是刚拉回来的"。
    ctx.store.data_source = "sandbox" if ctx.mode != "live" else "live"
    return normalize.Tally(rows_in=1, updated=1)


def _sync_listing_step(ctx: _Ctx) -> normalize.Tally:
    snapshots = _call(ctx, lambda: ctx.provider.listings(ctx.token(), ctx.extra))
    return normalize.upsert_listings(ctx.session, ctx.clock, ctx.store, snapshots)


def _sync_orders_step(ctx: _Ctx) -> normalize.Tally:
    rows = _call(
        ctx,
        lambda: ctx.provider.sales(
            ctx.token(), ctx.extra, end_date=ctx.clock.today(), days=providers.SALES_WINDOW_DAYS
        ),
    )
    # 来源标记跟着模式走：沙箱产出的行标 sandbox，真实平台标 api。
    # normalize 用它挡住"仿真覆盖种子/人工数据"，这是最后一层保护。
    return normalize.upsert_channel_orders(
        ctx.session,
        ctx.clock,
        ctx.store,
        rows,
        source="sandbox" if ctx.mode != "live" else "api",
    )


def _call(ctx: _Ctx, fn: Callable[[], Any]) -> Any:
    """按错误档位决定"再试一次"还是"认了"。

    401 只有一次机会：续期后仍 401 说明刷新令牌也失效了，继续重试就是在用
    已经作废的凭据敲门。`ctx.refreshed` 保证一次同步里不会反复续期——
    真平台对刷新频率有限制，刷太勤会被短暂封禁，而封禁的表现又是 429。
    """
    attempts = 0
    while True:
        attempts += 1
        try:
            return fn()
        except providers.PlatformError as exc:
            if exc.kind == "unauthorized" and not ctx.refreshed:
                outcome = refresh.refresh_credential(
                    ctx.session, ctx.clock, ctx.settings, ctx.store, force=True
                )
                if outcome.refreshed:
                    ctx.refreshed = True
                    ctx.notes.append(
                        _step(
                            "token",
                            "ok",
                            1,
                            1,
                            detail="平台判令牌过期（401），已续期并重试",
                        )
                    )
                    continue
                exc.message = f"{exc.message}（续期失败：{outcome.detail}）"
                raise
            if exc.kind in ("rate_limited", "unavailable") and attempts < MAX_ATTEMPTS:
                _backoff(ctx.mode, attempts, exc.retry_after)
                continue
            raise


def _backoff(mode: str, attempt: int, retry_after: float | None) -> None:
    if mode != "live":
        return
    wait = LIVE_BACKOFF_SECONDS[min(attempt - 1, len(LIVE_BACKOFF_SECONDS) - 1)]
    if retry_after is not None:
        wait = min(max(retry_after, 0.0), 10.0)
    time.sleep(wait)


def _run_step(
    ctx: _Ctx, kind: str, handler: Callable[[_Ctx], normalize.Tally]
) -> tuple[dict[str, Any], str]:
    """跑一个步骤，把任何失败都收敛成一步的结论。返回 (step, 错误原文)。"""
    try:
        tally = handler(ctx)
    except providers.PlatformError as exc:
        step = _step(kind, "failed", 0, 0, error=_describe(exc), unauthorized=exc.kind == "unauthorized")
        return step, step["error"]
    except ApiError as exc:
        # 适配器在 live 下缺签名材料时抛的是 503 ApiError。这类错误重试无意义，
        # 直接把平台/系统的原话放进流水，页面据此显示"同步失败：缺 aws_access_key_id"。
        # **必须带上 `details.detail`**：`message` 是通用的一句"工具不可用"，
        # 缺哪个键、该去哪里填都在 detail 里，只取 message 等于把线索扔了。
        hint = str((exc.details or {}).get("detail") or "").strip()
        text = f"{exc.code}: {exc.message}" + (f"（{hint}）" if hint else "")
        step = _step(kind, "failed", 0, 0, error=text[:300])
        return step, step["error"]
    except Exception as exc:  # noqa: BLE001 - 适配层与写库的意外不该让整页 500
        step = _step(kind, "failed", 0, 0, error=f"{type(exc).__name__}: {exc}"[:300])
        return step, step["error"]

    summary = tally.summary()
    status = "ok" if summary["rows_updated"] >= summary["rows_in"] else "partial"
    step = _step(
        kind,
        status,
        summary["rows_in"],
        summary["rows_updated"],
        created=summary["created"],
        updated=summary["updated"],
        unchanged=summary["unchanged"],
        skipped=summary["skipped"],
        detail=summary["skip_reason"],
    )
    return step, ""


def _step(
    kind: str,
    status: str,
    rows_in: int,
    rows_updated: int,
    *,
    created: int = 0,
    updated: int = 0,
    unchanged: int = 0,
    skipped: int = 0,
    detail: str = "",
    error: str = "",
    unauthorized: bool = False,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": kind,
        "status": status,
        "rows_in": rows_in,
        "rows_updated": rows_updated,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "skipped": skipped,
        "detail": detail,
        "error": error,
    }
    if unauthorized:
        # 这个标记只用于编排（决定要不要继续跑后面的步骤），也留在流水里：
        # "三个步骤都 401"和"第一步 401、后面没跑"是两种不同的故障。
        entry["unauthorized"] = True
    return entry


def _finish(
    session: Session,
    clock: DbClock,
    store: Store,
    run: StoreSyncRun,
    steps: list[dict[str, Any]],
    *,
    error: str | None,
) -> None:
    run.steps = steps
    run.rows_in = sum(int(step.get("rows_in") or 0) for step in steps)
    run.rows_updated = sum(int(step.get("rows_updated") or 0) for step in steps)
    run.finished_at = clock.now()

    if error:
        run.status = "failed"
        run.error = error[:500]
        store.sync_status = "failed"
        # last_error 是列表页要显示的一句话，不是日志；完整原文在 run.error。
        store.last_error = error[:200]
    elif run.rows_in != run.rows_updated:
        run.status = "partial"
        store.sync_status = "partial"
        # 部分成功也算"同步过"，last_sync_at 要推进：否则页面会一直显示
        # 上一次全量成功的时间，让"刚刚同步过"这件事看不见。
        store.last_sync_at = clock.now()
        store.last_error = _partial_hint(steps)
    else:
        run.status = "ok"
        store.sync_status = "ok"
        store.last_sync_at = clock.now()
        store.last_error = None
    session.flush()


def _partial_hint(steps: list[dict[str, Any]]) -> str | None:
    for step in steps:
        if step.get("status") == "partial":
            return f"{step['kind']}：{step.get('detail') or '部分行被跳过'}"[:200]
    return None


def _describe(exc: providers.PlatformError) -> str:
    kind = exc.kind
    label = {
        "unauthorized": "令牌失效（401）",
        "forbidden": "权限不足（403）",
        "rate_limited": "平台限流（429）",
        "unavailable": "平台不可用（5xx）",
    }.get(kind, f"平台拒绝（{exc.status}）")
    return f"{label}：{exc.message}"[:300]


def list_runs(session: Session, store: Store, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = session.execute(
        select(StoreSyncRun)
        .where(StoreSyncRun.store_id == store.id)
        # 同一轮触发会连写多条（授权回写 + 定时同步可能同毫秒落库），只按时间排的话
        # PG 返回顺序不定，"最近一次同步"会随机变成另一条。id 是 ULID，按写入顺序兜底。
        .order_by(StoreSyncRun.started_at.desc(), StoreSyncRun.id.desc())
        .limit(limit)
    ).scalars().all()
    return [serialize_run(row) for row in rows]


def serialize_run(run: StoreSyncRun) -> dict[str, Any]:
    return {
        "run_no": run.run_no,
        "kind": run.kind,
        "trigger": run.trigger,
        "status": run.status,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "rows_in": run.rows_in,
        "rows_updated": run.rows_updated,
        "error": run.error,
        # 这两个数不相等就说明有行被跳过，页面要显示"部分成功"而不是"成功"
        "partial": run.status == "partial" or run.rows_in != run.rows_updated,
        "steps": run.steps or [],
        # 本次是否发生过续期。调用方（路由）据此补一条 `store_token_refreshed` 审计：
        # 自动续期是系统动作，但它改变的是"系统还能不能以这家店的身份读数据"，
        # 不记的话，"令牌什么时候换过"就查不出来了。
        "token_refreshed": any(
            step.get("kind") == "token" and step.get("status") == "ok" for step in (run.steps or [])
        ),
    }


def _iso(value: datetime | None) -> str | None:
    """流水时间。走 `service.iso_utc` 而不是 `value.isoformat()`：

    SQLite 读回来是 naive，裸 `isoformat()` 没有偏移量，浏览器按本地时区解析，
    东八区凭空少 8 小时——详情抽屉里"同步于 14:03"会显示成"06:03"。
    """
    return service.iso_utc(value)
