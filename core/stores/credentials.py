"""平台凭证的读写与验证。

三件事分开写，因为它们失败的方式不同：读（脱敏回显）、写（覆盖即打回未验证）、
验证（真打平台）。合成一个函数的话，"保存成功"和"验证通过"会在返回体里混成一件事，
前端就只能靠猜到底哪一步过了。

**保存即 `verify_status=none`** 是这里唯一的强约束。它让"用一份没验证过的密钥去换
令牌"在流程上不可能发生——授权入口只认 `ok`，不需要再写一条判断。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.db.models import PlatformCredential, Store
from core.errors import invalid_argument, not_found, rate_limited, state_conflict
from core.stores import crypto, providers, service

# 页面里配的优先，`.env` 只是兜底。适用于"镜像里预设、不给运营看到 secret"的部署，
# 也适用于本地开发：不想为了跑一次演示去后台建应用。
ENV_KEYS: dict[str, tuple[str, str]] = {
    "amazon": ("AMAZON_CLIENT_ID", "AMAZON_CLIENT_SECRET"),
    "tiktok": ("TIKTOK_APP_KEY", "TIKTOK_APP_SECRET"),
}

# 验证是一个会打到外部平台的探针，被脚本狂点会被平台限流甚至封应用。
# 20 次/分钟：够一个人反复改着试，不够拿它当撞库工具。
VERIFY_PER_MINUTE = 20
_verify_hits: dict[str, list[float]] = {}


@dataclass(frozen=True)
class Resolved:
    """一次解析的结果。`source` 有值才说明能用；`secret` 只允许在进程内流转。"""

    client_id: str
    secret: str
    source: str  # db / env / none
    row: PlatformCredential | None = None

    @property
    def usable(self) -> bool:
        return self.source != "none" and bool(self.client_id) and bool(self.secret)

    @property
    def verified(self) -> bool:
        """env 来源视为已验证：它由部署方写入，没有验证通道，也不该显示成"待验证"。
        但页面要标 `source=env`，因为改不了。"""
        if self.source == "env":
            return True
        return bool(self.row and self.row.verify_status == "ok")


def reset_verify_budget() -> None:
    """测试用。限流窗口是进程内状态，用例之间不清会互相影响。"""
    _verify_hits.clear()


def _budget(actor: str, platform: str) -> None:
    key = f"{actor}|{platform}"
    now = time.monotonic()
    hits = [item for item in _verify_hits.get(key, []) if now - item < 60]
    if len(hits) >= VERIFY_PER_MINUTE:
        raise rate_limited()
    hits.append(now)
    _verify_hits[key] = hits


def get_row(session: Session, platform: str, mode: str) -> PlatformCredential | None:
    return session.execute(
        select(PlatformCredential).where(
            PlatformCredential.platform == platform, PlatformCredential.mode == mode
        )
    ).scalar_one_or_none()


def resolve(session: Session, platform: str, mode: str) -> Resolved:
    """数据库优先、`.env` 兜底、都没有就是 `none`。

    不做"没配就猜到能用的默认值"：默认 client_id 会让验证在某些部署下莫名通过，
    然后授权时拿着一个不存在的应用去跳转。
    """
    row = get_row(session, platform, mode)
    if row is not None:
        return Resolved(row.client_id, crypto.decrypt(row.secret_enc), "db", row)
    names = ENV_KEYS.get(platform, ())
    cid = _env(names[0]) if names else ""
    sec = _env(names[1]) if len(names) > 1 else ""
    if cid and sec:
        return Resolved(cid, sec, "env")
    return Resolved("", "", "none")


def describe(session: Session, platform: str, mode: str) -> dict[str, Any]:
    """一个平台的凭证状态。**永不返回 secret**，只给末四位。"""
    spec = service.PLATFORMS[platform]
    names = ENV_KEYS.get(platform, ())
    try:
        item = resolve(session, platform, mode)
    except Exception:  # noqa: BLE001 - 母钥缺失/密文损坏不应该让整页 500
        item = Resolved("", "", "none")
        broken = "母钥缺失或密文损坏，凭证不可用：检查 STORE_TOKEN_KEY"
    else:
        broken = ""
    row = item.row
    return {
        "platform": platform,
        "label": spec.label,
        "mode": mode,
        "authable": spec.authable,
        "configured": item.usable,
        "verify_status": "ok" if item.verified else (row.verify_status if row else "none"),
        "client_id": item.client_id or None,
        "secret_tail": crypto.tail(item.secret) if item.usable else None,
        "verified_at": _iso(row.verified_at) if row else None,
        "verify_error": (row.verify_error if row else None) or broken or None,
        "source": item.source,
        "missing_env": [name for name in names if not _env(name)],
        "editable": item.source != "env",
    }


def describe_all(session: Session, mode: str) -> list[dict[str, Any]]:
    """只列可授权的平台。Walmart / 独立站没有凭证这一说，列出来只会让人以为少配了东西。"""
    return [describe(session, code, mode) for code, spec in service.PLATFORMS.items() if spec.authable]


def save(
    session: Session,
    clock: DbClock,
    platform: str,
    mode: str,
    *,
    client_id: str,
    secret: str,
    extra: dict[str, Any] | None = None,
    actor: str = "",
) -> PlatformCredential:
    service.assert_platform(platform)
    spec = service.PLATFORMS[platform]
    if not spec.authable:
        # 没有对接通道的平台不该有凭证。放行的话会写出一行永远不出现在列表里
        # （`describe_all` 只列可授权平台）的隐形数据，之后谁也说不清它是干什么的。
        raise invalid_argument(f"{spec.label} 没有对接通道，不接受凭证", platform=platform)
    cid = (client_id or "").strip()
    sec = (secret or "").strip()
    if len(cid) < 8:
        raise invalid_argument("client_id 至少 8 位", field="client_id")
    if len(sec) < 8:
        raise invalid_argument("secret 至少 8 位", field="secret")
    if len(cid) > 200:
        raise invalid_argument("client_id 超过 200 字，多半是粘贴错了", field="client_id")

    now = clock.now()
    row = get_row(session, platform, mode)
    if row is None:
        row = PlatformCredential(
            id=_new_id(),
            platform=platform,
            mode=mode,
            client_id=cid,
            secret_enc=crypto.encrypt(sec),
            extra=extra or None,
            verify_status="none",
            updated_by=actor,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        row.client_id = cid
        row.secret_enc = crypto.encrypt(sec)
        row.extra = extra or None
        # 覆盖即打回未验证：旧凭证的 verified_at 属于旧值，留着会让页面显示
        # "已验证"而实际从没验过这一份。
        row.verify_status = "none"
        row.verified_at = None
        row.verify_error = None
        row.updated_by = actor
        row.updated_at = now
    session.flush()
    return row


def verify(
    session: Session, clock: DbClock, platform: str, mode: str, *, actor: str = ""
) -> dict[str, Any]:
    """真打平台端点，把结论写回凭证行。

    三种结果都落库，包括 `unreachable`：页面下次打开要能看到"上次验证是连不上"，
    而不是一片"未验证"。但 `unreachable` 不改 `verified_at`——连不上不构成"验证通过"，
    也不构成"凭证错了"。
    """
    _budget(actor or "anonymous", platform)
    spec = service.PLATFORMS[platform]
    if not spec.authable:
        raise invalid_argument(f"{spec.label} 没有对接通道，没有可验证的凭证", platform=platform)
    row = get_row(session, platform, mode)
    item = resolve(session, platform, mode)
    if not item.usable:
        raise invalid_argument(f"{service.PLATFORMS[platform].label} 尚未配置凭证", platform=platform)
    if row is None:
        # env 来源没有行可写。这不影响使用，但要在返回体里说清楚"这次结论没地方存"。
        outcome = providers.get_provider(platform, mode).verify(item.client_id, item.secret, None)
        return {**_outcome(outcome), "persisted": False, "source": "env"}

    outcome = providers.get_provider(platform, mode).verify(item.client_id, item.secret, row.extra)
    row.verify_error = None if outcome.ok else outcome.detail
    if outcome.ok:
        row.verify_status = "ok"
        row.verified_at = clock.now()
    elif outcome.status == "invalid":
        row.verify_status = "failed"
    row.updated_at = clock.now()
    session.flush()
    return {**_outcome(outcome), "persisted": True, "source": "db"}


def remove(session: Session, platform: str, mode: str) -> None:
    """删凭证。该平台还有已授权店铺时拒绝：删了凭证，那些店的令牌还在，
    但没人能刷新——下一次同步会以 401 的形式暴雷，而错误信息里不会提"你删了凭证"。"""
    row = get_row(session, platform, mode)
    if row is None:
        raise not_found("平台凭证", platform)
    names = session.execute(
        select(Store.name).where(Store.platform == platform, Store.auth_status == "authorized")
    ).scalars().all()
    if names:
        raise state_conflict(
            f"该平台还有 {len(names)} 家已授权店铺，请先撤销授权再删凭证",
            stores=list(names),
        )
    session.delete(row)
    session.flush()


def _outcome(outcome: providers.VerifyOutcome) -> dict[str, Any]:
    return {
        "status": outcome.status,
        "detail": outcome.detail,
        "platform_code": outcome.platform_code,
        "latency_ms": outcome.latency_ms,
    }


def _env(name: str) -> str:
    import os

    return os.getenv(name, "").strip()


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _new_id() -> str:
    from core.ids import ulid

    return ulid()
