"""店铺令牌的写入与撤销：手工粘贴、以及"不再同步"。

**先验证再落库**，不是"先存再验"。OAuth 回调有 state 保护，手工粘贴没有——
它是人手输的，错一位的概率很高。先存后验会在库里留一串无效令牌，
而页面显示"已授权"，之后每次同步 401，错误信息里只会说"未授权"。

撤销的语义是"以后不再同步"，**不删店铺**。店铺名已经进了结算、发票与订单历史
（七张表的 `store_name`），删了会让历史报表出现一个空维度。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from core.clock import DbClock
from core.config import Settings
from core.db.models import Store, StoreCredential
from core.errors import ApiError, invalid_argument, not_found
from core.ids import ulid
from core.stores import crypto, providers, service, sync


def attach_manual_token(
    session: Session,
    clock: DbClock,
    settings: Settings,
    store: Store,
    *,
    access_token: str,
    refresh_token: str | None = None,
    expires_at: datetime | None = None,
    actor: str = "",
    prevalidated: providers.StoreProfile | None = None,
) -> dict[str, Any]:
    """粘贴令牌 → 立刻验证 → 通过才落库并置 authorized。

    验证就是调一次店铺资料接口：令牌能不能读到自己这家店，是最直接的判据。
    换来的是"粘贴错一位立刻知道"，代价是失败时多一次外部请求。
    """
    spec = service.PLATFORMS.get(store.platform)
    if spec is None or not spec.authable:
        raise invalid_argument(
            f"{spec.label if spec else store.platform} 没有对接通道，不能粘贴令牌；"
            "该平台请用「人工维护」方式录数",
            platform=store.platform,
        )
    token = (access_token or "").strip()
    if len(token) < 8:
        raise invalid_argument("令牌至少 8 位，看起来没粘全", field="access_token")

    mode = sync.mode_of(settings)
    provider = providers.get_provider(store.platform, mode)
    # 验证失败会抛 400，此时不写任何东西——建店流程也停在这里。
    # `prevalidated` 是给"建店 + 绑令牌"一次请求用的：路由层刚验过一次，
    # 不必为了复用这一行代码再打一次平台。
    try:
        profile = prevalidated or provider.profile(token, sync.call_extra(session, store, mode))
    except providers.PlatformError as exc:
        # 平台用 401/403 明确说了"这个令牌不行"。转成 400 而不是让 5xx 冒出去：
        # 前端要提示的是"令牌不对，重新粘一份"，不是"系统坏了"。
        raise invalid_argument(
            f"平台不认可这个令牌（{exc.status}）：{exc.message}",
            field="access_token",
            platform_code=exc.code,
        ) from exc

    now = clock.now()
    row = sync.get_credential(session, store)
    if row is None:
        row = StoreCredential(
            id=ulid(),
            store_id=store.id,
            access_token_enc=crypto.encrypt(token),
            refresh_token_enc=crypto.encrypt(refresh_token.strip()) if refresh_token else None,
            token_type="bearer",
            source="manual",
            scopes=None,
            expires_at=expires_at,
            rotated_at=now,
            key_version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        row.access_token_enc = crypto.encrypt(token)
        row.refresh_token_enc = crypto.encrypt(refresh_token.strip()) if refresh_token else None
        row.expires_at = expires_at
        row.rotated_at = now
        row.source = "manual"
        row.updated_at = now

    store.auth_status = "authorized"
    store.authorized_at = store.authorized_at or now
    store.token_expires_at = expires_at
    store.seller_id = profile.seller_id or store.seller_id
    store.currency = profile.currency or store.currency
    store.timezone = profile.timezone or store.timezone
    store.data_source = "sandbox" if mode != "live" else "live"
    store.last_error = None
    session.flush()

    # 验证通过后立刻同步一次：运营粘贴完令牌，回到列表就该看到"最近同步 刚刚"，
    # 而不是一个"已授权但从未同步"的中间态——那个状态没人知道该不该管。
    run = sync.sync_store(
        session, clock, settings, store, kind="all", trigger="after_auth", actor=actor
    )
    return {
        "store": store.code,
        "profile": {
            "seller_id": profile.seller_id,
            "shop_name": profile.shop_name,
            "currency": profile.currency,
            "timezone": profile.timezone,
            "marketplaces": list(profile.marketplaces),
        },
        "credential": {
            "source": "manual",
            "expires_at": expires_at.isoformat() if expires_at else None,
            # 手工令牌最要紧的一句话：它不会自己续期
            "auto_refresh": False,
        },
        "sync": run,
    }


def attach_oauth_token(
    session: Session,
    clock: DbClock,
    settings: Settings,
    store: Store,
    *,
    token_set: providers.TokenSet,
    actor: str = "",
) -> dict[str, Any]:
    """OAuth 回调拿到的令牌落库。与手工令牌的差别只有两点：

    1. **不再拿令牌去"验证一次"决定是否落库**：令牌是平台刚发的，来源可信；
       而且 `profile()` 在 live 下要额外签名（SP-API 的 SigV4），拿不到签名时
       把一份合法令牌丢掉，会把"同步还没接好"变成"授权失败"——那是两件事。
       所以这里是"落库成功、同步可能失败"，各记各的。
    2. **写 `source=oauth` 与 `scopes`**：页面据此区分"能自动续期的授权"和
       "到期要重新粘贴的手工令牌"，`refresh_token` 有没有也是同一件事的判据。
    """
    mode = sync.mode_of(settings)
    provider = providers.get_provider(store.platform, mode)
    profile: providers.StoreProfile | None = None
    profile_error = ""
    try:
        profile = provider.profile(token_set.access_token, sync.call_extra(session, store, mode))
    except ApiError as exc:
        profile_error = exc.message
    except Exception as exc:  # noqa: BLE001 - 读资料失败不该让授权作废
        profile_error = f"{type(exc).__name__}: {exc}"

    now = clock.now()
    # 与 `refresh` 同源：令牌有效期属于平台的真实时间，不跟业务时钟旅行。
    expires_at = (
        datetime.now(UTC) + timedelta(seconds=token_set.expires_in)
        if token_set.expires_in
        else None
    )
    row = sync.get_credential(session, store)
    if row is None:
        row = StoreCredential(
            id=ulid(),
            store_id=store.id,
            access_token_enc=crypto.encrypt(token_set.access_token),
            refresh_token_enc=(
                crypto.encrypt(token_set.refresh_token) if token_set.refresh_token else None
            ),
            token_type=token_set.token_type or "bearer",
            source="oauth",
            scopes=token_set.scopes,
            expires_at=expires_at,
            rotated_at=now,
            key_version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        row.access_token_enc = crypto.encrypt(token_set.access_token)
        row.refresh_token_enc = (
            crypto.encrypt(token_set.refresh_token) if token_set.refresh_token else None
        )
        row.token_type = token_set.token_type or "bearer"
        row.source = "oauth"
        row.scopes = token_set.scopes
        row.expires_at = expires_at
        row.rotated_at = now
        row.updated_at = now

    store.auth_status = "authorized"
    store.authorized_at = store.authorized_at or now
    store.token_expires_at = expires_at
    if profile is not None:
        store.seller_id = profile.seller_id or store.seller_id
        store.currency = profile.currency or store.currency
        store.timezone = profile.timezone or store.timezone
        store.data_source = "sandbox" if mode != "live" else "live"
    elif profile_error:
        # 授权成立、同步没接好：把原因写在 last_error 上，页面会显示成
        # "已授权 · 同步失败：SP-API 需要签名"，而不是假装一切正常。
        store.last_error = profile_error[:200]
    session.flush()

    run = sync.sync_store(session, clock, settings, store, kind="all", trigger="after_auth", actor=actor)
    return {
        "store": store.code,
        "profile": (
            {
                "seller_id": profile.seller_id,
                "shop_name": profile.shop_name,
                "currency": profile.currency,
                "timezone": profile.timezone,
                "marketplaces": list(profile.marketplaces),
            }
            if profile is not None
            else None
        ),
        "credential": {
            "source": "oauth",
            "expires_at": expires_at.isoformat() if expires_at else None,
            # 有 refresh_token 才谈得上自动续期。Amazon LWA 一定有，
            # 部分平台可能没有——那时页面要提示"到期需重新授权"。
            "auto_refresh": bool(token_set.refresh_token),
            "scopes": token_set.scopes,
        },
        "sync": run,
    }


def revoke(session: Session, clock: DbClock, store: Store, *, actor: str = "") -> dict[str, Any]:
    """撤销授权：删凭据、置 revoked，**保留店铺与历史数据**。"""
    row = sync.get_credential(session, store)
    if row is None and store.auth_status in ("pending", "manual"):
        raise not_found("店铺授权", store.code)
    if row is not None:
        session.delete(row)
    store.auth_status = "revoked"
    store.token_expires_at = None
    # data_source 回到 none：数据还在，但已经不能声称"这是同步来的新鲜数据"。
    # 保留 live 会让库存/价格页面看起来仍在实时同步。
    store.data_source = "none"
    store.sync_status = "idle"
    store.last_error = "授权已撤销，数据不再更新"
    session.flush()
    return {
        "store": store.code,
        "auth_status": store.auth_status,
        "note": "已停止同步；店铺与历史数据保留，重新授权后恢复",
    }
