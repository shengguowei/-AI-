"""令牌续期：在过期之前换掉，而不是等 401 之后再补救。

三条决定：

1. **提前 5 分钟续，不在过期那一刻续。** 同步是一次多步请求，走到第三步才过期
   意味着前两步白跑，而重试又要重头来。5 分钟足够覆盖跨境线路的抖动，
   也不至于把亚马逊 1 小时的令牌续得太勤（平台对刷新频率有限制）。
2. **续期失败不删凭据。** `expired` 是一个可展示、可恢复的状态：卖家重新授权后
   同一行被覆盖即可。删掉的话，"为什么到期"这条线索也一起消失。
3. **刷新令牌以平台返回的为准。** TikTok 每刷新一次就换一个刷新令牌，
   沿用旧值能让第一次续期成功、第二次以 `invalid_grant` 失败——而那个错误
   看起来像"卖家撤销了授权"，排查方向会完全跑偏。

`rotated_at` 是"这一刻的令牌是什么时候换来的"。它不回答"续过几次"，
那是 `action_log` 里 `store_token_refreshed` 的事：计数放在凭据表上会让
"同一行反复更新"变成必然的写热点，而审计要看的是每次续期的证据。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.config import Settings
from core.db.models import Store, StoreCredential
from core.errors import ApiError
from core.stores import credentials, crypto, providers

# 提前量。写死不配置：配置错了的表现是"续期太勤被限流"或"续得太晚正好过期"，
# 两者都很难从日志里看出来，而 5 分钟对亚马逊（1h）和 TikTok（数小时）都合适。
REFRESH_MARGIN_SECONDS = 300

# 续期结论词表。`no_refresh_token` 与 `failed` 必须分开：
# 前者是"这条令牌天生不会续"（手工粘贴），后者是"该能续但没续上"。
REASON_OK = "ok"
REASON_NOT_NEEDED = "not_needed"
REASON_NO_TOKEN = "no_refresh_token"
REASON_NO_CREDENTIAL = "no_credential"
REASON_NO_APP = "app_credential_missing"
REASON_FAILED = "failed"


@dataclass
class RefreshOutcome:
    refreshed: bool
    reason: str
    detail: str = ""
    rotated_at: datetime | None = None
    expires_at: datetime | None = None

    @property
    def ok(self) -> bool:
        return self.refreshed


def _aware(value: datetime | None) -> datetime | None:
    """把库里的时间统一成带时区。

    SQLite 读回来的是 naive datetime，PG 是 aware。直接比较会抛
    `TypeError: can't compare offset-naive and offset-aware`，而这条错误只在
    SQLite 上出现——本项目的默认部署恰好就是 SQLite，所以它一定会发生。
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def is_expired(credential: StoreCredential, now: datetime | None = None) -> bool:
    expires_at = _aware(credential.expires_at)
    if expires_at is None:
        return False
    return (now or datetime.now(UTC)) >= expires_at


def needs_refresh(credential: StoreCredential, now: datetime | None = None) -> bool:
    expires_at = _aware(credential.expires_at)
    if expires_at is None:
        return False
    return (now or datetime.now(UTC)) + timedelta(seconds=REFRESH_MARGIN_SECONDS) >= expires_at


def credential_of(session: Session, store: Store) -> StoreCredential | None:
    """取凭据。单独一份而不是复用 `sync.get_credential`：`sync` 会 import 本模块，
    反向 import 会把两个模块绑成环，环上的循环导入在测试单独 import 时才暴露。"""
    return session.execute(
        select(StoreCredential).where(StoreCredential.store_id == store.id)
    ).scalar_one_or_none()


def refresh_credential(
    session: Session,
    clock: DbClock,
    settings: Settings,
    store: Store,
    *,
    force: bool = False,
) -> RefreshOutcome:
    """尝试续期一次。**不抛异常**：续期失败是"这次没续上"，调用方要按结论分派
    （过期 / 继续用旧令牌试一次 / 提示重新授权），而不是让整页变成 500。
    """
    row = credential_of(session, store)
    if row is None:
        return RefreshOutcome(False, REASON_NO_CREDENTIAL, "这家店没有凭据")

    refresh_token = ""
    if row.refresh_token_enc:
        try:
            refresh_token = crypto.decrypt(row.refresh_token_enc).strip()
        except ApiError as exc:
            # 解密失败通常是换了 STORE_TOKEN_KEY。这时能做的只有重新授权，
            # 但错误信息必须说清是"密钥变了"，否则会去反复点续期。
            return RefreshOutcome(False, REASON_FAILED, f"刷新令牌解不开：{exc.message}")

    if not refresh_token:
        return RefreshOutcome(
            False,
            REASON_NO_TOKEN,
            "这条凭据没有刷新令牌（手工粘贴或平台未发放），到期需要重新授权或重新粘贴",
        )
    if not force and not needs_refresh(row):
        return RefreshOutcome(
            False, REASON_NOT_NEEDED, "令牌还没到需要续期的时间窗口", expires_at=_aware(row.expires_at)
        )

    mode = providers.mode_for(settings.adapter_mode)
    resolved = credentials.resolve(session, store.platform, mode)
    if not resolved.usable:
        return RefreshOutcome(
            False, REASON_NO_APP, "平台应用凭证缺失或被删除，无法调用续期接口"
        )

    try:
        provider = providers.get_provider(store.platform, mode)
        token_set = provider.refresh(
            refresh_token,
            client_id=resolved.client_id,
            secret=resolved.secret,
            extra=resolved.row.extra if resolved.row else None,
        )
    except providers.PlatformError as exc:
        # 401 / invalid_grant 是最常见的一种：刷新令牌被卖家撤销或平台回收。
        # 这时的正确动作是重新授权，不是重试——所以 detail 要写成一句人话。
        return RefreshOutcome(False, REASON_FAILED, _explain(exc))
    except Exception as exc:  # noqa: BLE001 - 适配层的意外不该让同步整体 500
        return RefreshOutcome(False, REASON_FAILED, f"{type(exc).__name__}: {exc}")

    now = clock.now()
    # `expires_at` 用**墙钟**算：平台的令牌是按真实时间签发的，业务时钟却是可以
    # 时间旅行的演示时钟。用业务时钟写、再用墙钟判断（或者反过来），在演示环境里
    # 会让一枚刚换来的令牌立刻显示成"已过期"——然后每次同步都去续期一次。
    expires_at = (
        datetime.now(UTC) + timedelta(seconds=token_set.expires_in)
        if token_set.expires_in
        else None
    )
    row.access_token_enc = crypto.encrypt(token_set.access_token)
    if token_set.refresh_token:
        row.refresh_token_enc = crypto.encrypt(token_set.refresh_token)
    if token_set.token_type:
        row.token_type = token_set.token_type
    row.expires_at = expires_at
    # rotated_at 推进：它是"当前这份令牌是什么时候换来的"，页面据此回答
    # "这条还在有效期内吗、有多新"。次数不在这里数，见模块注释。
    row.rotated_at = now
    row.updated_at = now

    store.token_expires_at = expires_at
    # 续期成功意味着授权本身仍成立：之前因过期置成 expired 的店，这里要恢复。
    if store.auth_status in ("expired", "error"):
        store.auth_status = "authorized"
    store.last_error = None
    session.flush()
    return RefreshOutcome(True, REASON_OK, "已续期", rotated_at=now, expires_at=expires_at)


def mark_expired(session: Session, store: Store, detail: str) -> None:
    """续不上就把状态说清楚。**不删凭据、不删店铺**：

    卖家重新授权时同一行会被覆盖，历史单据也还按店铺名关联着。
    置成 `expired` 而不是 `error`：前者告诉人"去重新授权"，后者看起来像系统故障。
    """
    store.auth_status = "expired"
    store.last_error = detail[:200]
    session.flush()


def _explain(exc: providers.PlatformError) -> str:
    if exc.code in ("invalid_grant", "token_expired") or exc.status == 401:
        return "刷新令牌已失效（invalid_grant）：卖家可能撤销了授权，需要重新授权"
    if exc.kind == "forbidden":
        return f"平台拒绝续期（403）：{exc.message}"
    if exc.kind == "rate_limited":
        return "平台限流（429）：稍后重试即可，不影响已有令牌"
    if exc.kind == "unavailable":
        return f"平台暂时不可用（{exc.status}）：稍后重试即可"
    return f"续期失败（{exc.status}）：{exc.message}"
