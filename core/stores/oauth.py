"""OAuth 跳转授权：建 state 会话 → 拼授权地址 → 回调换令牌 → 落库。

**为什么 state 存服务端而不是签个名**：签名只能证明"这张票是我发的"，
证明不了"这张票没用过"。授权码可以被重放（浏览器刷新回调地址就重放一次），
所以票据必须能作废，于是要有 `consumed_at`，也就必须有这张表。

三条硬约束，都在代码里落成具体写法：

1. **一次性消费用原子 UPDATE**，不是"先查 consumed_at 再写"。
   浏览器重试、用户双击、平台重投都可能在毫秒级打进来两次，先查后写两条都会过。
   `UPDATE ... WHERE consumed_at IS NULL` 拿 `rowcount` 才是唯一正确判据。
2. **state 的寿命按真实时间算，不跟业务时钟。** 业务时钟可以"时间旅行"到上个月演示，
   如果票据寿命跟着它走，把时钟往回拨就能让所有旧票据复活——那不是过期，
   那是把 CSRF 防护关掉。`created_at` / `expires_at` 因此用 `datetime.now(UTC)`。
3. **回调永远 302 回前端，不返回 JSON。** 它是浏览器的整页跳转，用户此刻看到的
   应该是"回到店铺列表并告诉我结果"。返回 JSON 会把人留在白屏上，而且没法收藏/后退。

回调里任何异常都必须转成 `oauth=error&reason=...` 的一次跳转：这是唯一一条
"用户正看着页面"的失败路径，抛 500 等于让人对着错误页不知所措。
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.config import Settings
from core.db.models import Store, StoreAuthSession
from core.errors import ApiError, invalid_argument, not_found, state_conflict
from core.ids import ulid
from core.stores import credentials, providers, service, sync, tokens

# 授权票据寿命。10 分钟足够卖家在平台侧登录 + 同意；再长就是给重放留窗口。
STATE_TTL_MINUTES = 10

CALLBACK_PATH = "/api/v1/stores/oauth/callback"
SANDBOX_PAGE_PATH = "/api/v1/stores/oauth/sandbox/authorize"

# 回调最终状态。与 `store_auth_session.result` 同一套取值。
RESULT_OK = "ok"
RESULT_DENIED = "denied"
RESULT_EXPIRED = "expired"
RESULT_DUPLICATE = "duplicate"
RESULT_ERROR = "error"
RESULT_PENDING = "pending"
# 同一家店重新发起授权时，把上一张没用的票作废。不新开一个枚举值会让页面无法解释
# "为什么我点了两次只有最后一个链接能打开"。
RESULT_SUPERSEDED = "superseded"


def redirect_uri_of(settings: Settings, *, origin: str) -> str:
    """回调地址。live 必须显式配置，sandbox 允许由请求源推断。

    live 不给默认值的理由：平台在应用后台登记了回跳域名，猜错就是
    `redirect_uri_mismatch`，而那个错误看起来像"凭证错了"。宁可 503 说清楚缺哪个变量。
    """
    configured = (settings.store_oauth_redirect_base or "").strip()
    if configured:
        return configured
    if sync.mode_of(settings) == "live":
        # 不用 `tool_unavailable`：它的 message 固定是"工具 X 不可用，且无降级数据"，
        # 看了不知道要改哪个变量。配置缺失必须把变量名写进 message，那才是能动手的信息。
        raise ApiError(
            503,
            "WH-503-TOOL_UNAVAILABLE",
            "live 模式缺少 STORE_OAUTH_REDIRECT_BASE：平台应用后台登记的回跳地址必须显式配置"
            "（例：https://erp.example.com/api/v1/stores/oauth/callback）",
            {"missing": ["STORE_OAUTH_REDIRECT_BASE"], "mode": "live"},
        )
    return f"{origin.rstrip('/')}{CALLBACK_PATH}"


def start(
    session: Session,
    clock: DbClock,
    settings: Settings,
    *,
    platform: str,
    store: Store,
    origin: str,
    actor: str = "",
) -> dict[str, Any]:
    """建一张授权票据并返回平台授权地址。

    前置条件按"最可能出错的那个先查"排序：平台能不能授权 → 凭证有没有 →
    凭证验没验过。三者的报错文案各不相同，因为处理方式不同（换平台 / 去填 / 去验）。
    """
    spec = service.assert_platform(platform)
    if not spec.authable:
        raise invalid_argument(
            f"{spec.label} 没有对接通道，不能走授权；该平台请用人工维护方式录数",
            platform=platform,
        )
    if store.platform != platform:
        raise invalid_argument(
            f"店铺 {store.code} 属于 {store.platform}，与请求的 {platform} 不一致",
            store=store.code,
            platform=platform,
        )

    mode = sync.mode_of(settings)
    resolved = credentials.resolve(session, platform, mode)
    if not resolved.usable:
        raise invalid_argument(
            f"{spec.label} 还没有可用的平台应用凭证，先在「平台接入凭证」里配置并验证",
            platform=platform,
        )
    if not resolved.verified:
        # 409 而不是 400：请求本身没写错，是"当前状态不允许"。前端据此给
        # "先去验证凭证"的指引，而不是让用户重填一遍已经填对的东西。
        raise state_conflict(
            f"{spec.label} 的凭证尚未验证通过，验证通过后才能发起授权",
            platform=platform,
            verify_status="pending" if resolved.row is None else resolved.row.verify_status,
        )

    redirect_uri = redirect_uri_of(settings, origin=origin)
    now = datetime.now(UTC)
    state = secrets.token_urlsafe(32)

    # 作废同一家店此前未使用的票据：卖家可能点了两次"去授权"，打开两个标签页。
    # 两个都能用会让"哪一次授权生效"变得不确定，而票据本来就是一次性的。
    session.execute(
        update(StoreAuthSession)
        .where(
            StoreAuthSession.store_id == store.id,
            StoreAuthSession.consumed_at.is_(None),
        )
        .values(consumed_at=now, result=RESULT_SUPERSEDED, error_detail="被新的授权请求替代")
    )
    session.add(
        StoreAuthSession(
            id=ulid(),
            state=state,
            platform=platform,
            store_id=store.id,
            # 名字快照：回调时店铺可能已被改名（虽然本域不允许），审计里要能对上
            # "当时的授权对象是谁"。
            store_name=store.name,
            marketplace=store.marketplace,
            redirect_uri=redirect_uri,
            created_by=actor,
            created_at=now,
            expires_at=now + timedelta(minutes=STATE_TTL_MINUTES),
            result=RESULT_PENDING,
        )
    )
    session.flush()

    provider = providers.get_provider(platform, mode)
    auth_url = provider.authorize_url(
        client_id=resolved.client_id, state=state, redirect_uri=redirect_uri
    )
    return {
        "store": store.code,
        "platform": platform,
        "mode": mode,
        "state": state,
        "auth_url": auth_url,
        "redirect_uri": redirect_uri,
        "expires_at": (now + timedelta(minutes=STATE_TTL_MINUTES)).isoformat(),
        "ttl_minutes": STATE_TTL_MINUTES,
    }


def find_session(session: Session, state: str) -> StoreAuthSession | None:
    return session.execute(
        select(StoreAuthSession).where(StoreAuthSession.state == (state or "").strip())
    ).scalar_one_or_none()


def pending_page(session: Session, state: str) -> dict[str, Any]:
    """沙箱同意页要展示的事实。票据无效时抛 404/409，页面自己决定怎么说。"""
    row = find_session(session, state)
    if row is None:
        raise not_found("授权会话", state[:8])
    if row.consumed_at is not None:
        raise state_conflict("这个授权链接已经用过了，回店铺列表重新发起", result=row.result)
    if _expired(row):
        raise state_conflict("授权链接已过期（10 分钟），回店铺列表重新发起")
    spec = service.PLATFORMS.get(row.platform)
    store = session.get(Store, row.store_id) if row.store_id else None
    return {
        "state": row.state,
        "platform": row.platform,
        "platform_label": spec.label if spec else row.platform,
        "store_name": store.name if store else (row.store_name or ""),
        "marketplace": row.marketplace or (store.marketplace if store else ""),
        "scopes": providers.SANDBOX_SCOPES,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }


def complete(
    session: Session,
    clock: DbClock,
    settings: Settings,
    *,
    state: str,
    code: str = "",
    error: str = "",
    origin: str,
    actor: str = "platform:oauth",
) -> dict[str, Any]:
    """平台回调。返回值只描述"该给用户看什么"，不抛业务异常。

    调用方（路由）负责把它翻成一次 302。这里返回 `status` / `store` / `reason`，
    是因为失败也必须有话说：`state_unknown`、`expired`、`denied`、`duplicate`、
    `store_missing`、`token_exchange_failed`，每一种对应的下一步动作都不同。
    """
    row = find_session(session, state)
    if row is None:
        # 不回显 state 内容：它是凭据。只回长度，够排查"是不是被截断了"。
        return _result(RESULT_ERROR, None, "state_unknown", f"state 长度 {len(state or '')}")

    if row.consumed_at is not None:
        store = session.get(Store, row.store_id) if row.store_id else None
        return _result(
            RESULT_DUPLICATE,
            store.code if store else None,
            "already_consumed",
            f"该 state 已在 {row.consumed_at.isoformat()} 消费，结果 {row.result}",
        )

    if _expired(row):
        _close(row, RESULT_EXPIRED, "state 已过期")
        return _result(RESULT_EXPIRED, None, "expired", "授权链接超过 10 分钟")

    if error:
        _close(row, RESULT_DENIED, f"platform_error={error}")
        return _result(RESULT_DENIED, None, "denied", f"平台回传 {error}")

    grant = (code or "").strip()
    if not grant:
        _close(row, RESULT_ERROR, "missing_code")
        return _result(RESULT_ERROR, None, "missing_code", "回调里没有授权码")

    if not _consume(session, row):
        # 抢输了：另一个请求刚把这张票用掉。按重复处理，不再换令牌。
        store = session.get(Store, row.store_id) if row.store_id else None
        return _result(RESULT_DUPLICATE, store.code if store else None, "race", "并发回调")

    store = session.get(Store, row.store_id) if row.store_id else None
    if store is None:
        _fail(row, RESULT_ERROR, "store_missing")
        return _result(RESULT_ERROR, None, "store_missing", "票据指向的店铺不存在")

    mode = sync.mode_of(settings)
    provider = providers.get_provider(row.platform, mode)
    resolved = credentials.resolve(session, row.platform, mode)
    if not resolved.usable:
        # 授权期间凭证被删了。这不是卖家的错，要说清"凭证没了，重配再授权"。
        _fail(row, RESULT_ERROR, "credential_missing")
        return _result(RESULT_ERROR, store.code, "credential_missing", "平台凭证已被删除")

    try:
        token_set = provider.exchange(
            grant,
            client_id=resolved.client_id,
            secret=resolved.secret,
            redirect_uri=row.redirect_uri,
            extra=resolved.row.extra if resolved.row else None,
        )
    except ApiError as exc:
        _fail(row, RESULT_ERROR, f"{exc.code}: {exc.message}"[:200])
        return _result(RESULT_ERROR, store.code, "token_exchange_failed", exc.message[:160])
    except Exception as exc:  # noqa: BLE001 - 适配层的意外不该让人看到 500 页面
        _fail(row, RESULT_ERROR, f"{type(exc).__name__}: {exc}"[:200])
        return _result(RESULT_ERROR, store.code, "token_exchange_failed", type(exc).__name__)

    payload = tokens.attach_oauth_token(
        session, clock, settings, store, token_set=token_set, actor=actor
    )
    row.result = RESULT_OK
    row.error_detail = None
    session.flush()
    return {
        "status": RESULT_OK,
        "store": store.code,
        "store_name": store.name,
        "reason": "",
        "detail": "授权完成，已触发一次同步",
        "credential": payload["credential"],
        "sync": payload["sync"],
    }


def _expired(row: StoreAuthSession) -> bool:
    if row.expires_at is None:
        return True
    expires_at = row.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return datetime.now(UTC) > expires_at


def _consume(session: Session, row: StoreAuthSession) -> bool:
    """原子消费。返回 False 表示"被别人抢先了"。"""
    now = datetime.now(UTC)
    result = session.execute(
        update(StoreAuthSession)
        .where(StoreAuthSession.id == row.id, StoreAuthSession.consumed_at.is_(None))
        .values(consumed_at=now)
    )
    return bool(result.rowcount)


def _close(row: StoreAuthSession, result: str, detail: str) -> None:
    row.consumed_at = row.consumed_at or datetime.now(UTC)
    row.result = result
    row.error_detail = detail[:300]


def _fail(row: StoreAuthSession, result: str, detail: str) -> None:
    _close(row, result, detail)


def _result(status: str, store: str | None, reason: str, detail: str) -> dict[str, Any]:
    return {
        "status": status,
        "store": store,
        "reason": reason,
        "detail": detail,
        "credential": None,
        "sync": None,
    }


def recent_sessions(session: Session, store: Store, *, limit: int = 5) -> list[dict[str, Any]]:
    """某店最近的授权尝试。排障时最常问的是"我点了授权，为什么还是待授权"。"""
    rows = session.execute(
        select(StoreAuthSession)
        .where(StoreAuthSession.store_id == store.id)
        .order_by(StoreAuthSession.created_at.desc(), StoreAuthSession.id.desc())
        .limit(limit)
    ).scalars().all()
    return [
        {
            "state_tail": row.state[-6:],
            "platform": row.platform,
            "result": row.result,
            # 与列表同源：naive 时间补 UTC。这三个字段是票据寿命，按真实时间算，
            # 前端拿到不带偏移量的串会当成当地时间，看起来像"刚过期的票还能用"。
            "created_at": service.iso_utc(row.created_at),
            "consumed_at": service.iso_utc(row.consumed_at),
            "expires_at": service.iso_utc(row.expires_at),
            # 内部原文只给排障看，不含令牌与码
            "error_detail": row.error_detail,
        }
        for row in rows
    ]
