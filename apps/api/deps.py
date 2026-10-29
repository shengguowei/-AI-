"""请求上下文与权限依赖。

鉴权两种模式，宁可显式也不做隐式降级：
- `AUTH_MODE=token`：必须带 `Authorization: Bearer <token>`，token 映射到角色；
- `AUTH_MODE=dev`：信任 `X-Role` / `X-Actor-Id`，仅供本地演示与场景脚本。

生产部署必须用 token 模式——X-Role 头等于没有鉴权，任何人都能自封 admin。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from core.clock import DbClock
from core.config import Settings, get_settings
from core.db.session import get_session
from core.gate.rules import require_capability
from core.ids import ulid


@dataclass
class RequestCtx:
    session: Session
    clock: DbClock
    settings: Settings
    actor: str
    role: str
    trace_id: str
    span_id: str = ""

    def require(self, capability: str) -> None:
        require_capability(self.role, capability)


def get_db(request: Request) -> Session:
    """请求级 Session。

    提交动作**不在这里做**，而是由 `finalize_request()` 在响应发出之前完成。

    踩过的两个坑：
    1. 把 span 写进业务事务，一旦监控写入失败（属性不可序列化之类），整个业务事务跟着回滚——
       用户看到 200，库里却没有这条记录。所以监控必须单独写。
    2. FastAPI 的 yield 依赖是在**响应发出之后**才执行收尾，客户端拿到 200 立刻回查
       （典型场景：运行完 Agent 马上打开链路）会查到"不存在"——数据还压在未提交的事务里。
       所以提交必须提前到中间件里、响应返回之前。
    """
    session = get_session()
    request.state.db = session
    try:
        yield session
    finally:
        # 正常路径下中间件已经提交并释放了；这里只兜底（异常路径、静态资源等）
        finalize_request(request)


def finalize_request(request: Request, status_code: int | None = None) -> None:
    """提交/回滚业务事务并落请求 span，幂等。

    在 `call_next` 返回之后、响应真正发给客户端之前调用一次，保证"接口返回成功"
    与"数据可查"是同一时刻的事实。依赖收尾时会再调一次，此时直接返回。
    """
    if getattr(request.state, "db_finalized", False):
        return
    request.state.db_finalized = True

    session = getattr(request.state, "db", None)
    if session is None:
        return

    committed = False
    try:
        if status_code is None or status_code < 400:
            session.commit()
            committed = True
        else:
            # 4xx/5xx：业务方可能已经写了半截，不能落盘
            session.rollback()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    # 写锁已释放，用独立连接写 span；失败只落文件，绝不抛给调用方
    _record_request_span(request, committed=committed)


def _record_request_span(request: Request, *, committed: bool) -> None:
    """请求级 span。业务回滚也要记——失败的调用链往往比成功更值得看。"""
    import time
    from datetime import UTC, datetime

    from core.obs.tracer import safe_record_span

    info = getattr(request.state, "span_info", None)
    if not info:
        return
    elapsed = int((time.perf_counter() - info["start_perf"]) * 1000)
    status_code = info.get("status_code")
    if not committed:
        status = "error"
    elif status_code and status_code >= 500:
        status = "error"
    elif status_code and status_code >= 400:
        # 4xx 是业务拒绝（参数错、权限不足、规则不满足），不是系统故障
        status = "warn"
    else:
        status = "ok"
    safe_record_span(
        trace_id=info["trace_id"],
        span_id=info["span_id"],
        name=f"{request.method} {request.url.path}",
        kind="server",
        started_at=datetime.fromtimestamp((time.time() * 1000 - elapsed) / 1000, tz=UTC),
        duration_ms=elapsed,
        status=status,
        error_code=f"HTTP-{status_code}" if status != "ok" else None,
        attributes={
            "status_code": status_code,
            "actor": info.get("actor"),
            "elapsed_ms": elapsed,
            "committed": committed,
        },
    )


def get_trace(request: Request, x_trace_id: Annotated[str | None, Header()] = None) -> str:
    return x_trace_id or getattr(request.state, "trace_id", None) or ulid()


def _resolve_identity(
    settings: Settings,
    authorization: str | None,
    x_role: str | None,
    x_actor_id: str | None,
) -> tuple[str, str]:
    """返回 (actor, role)；无法认证直接 401，绝不回落到 viewer 掩盖问题。"""
    from core.errors import ApiError

    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        for value, role, actor in settings.api_tokens:
            if value == token:
                return actor, role
        raise ApiError(401, "WH-401-UNAUTHENTICATED", "凭据无效", {"reason": "token_mismatch"})

    if settings.auth_mode == "token":
        raise ApiError(
            401,
            "WH-401-UNAUTHENTICATED",
            "缺少 Bearer 凭据",
            {"hint": "生产模式必须使用 Authorization: Bearer <token>"},
        )

    role = (x_role or "viewer").strip().lower()
    if role not in settings.allowed_roles:
        raise ApiError(
            401,
            "WH-401-UNAUTHENTICATED",
            f"未知角色：{role}",
            {"allowed": list(settings.allowed_roles)},
        )
    return (x_actor_id or "web").strip(), role


def get_ctx(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    authorization: Annotated[str | None, Header()] = None,
    x_actor_id: Annotated[str | None, Header()] = None,
    x_role: Annotated[str | None, Header()] = None,
) -> RequestCtx:
    settings = get_settings()
    trace_id = getattr(request.state, "trace_id", None) or ulid()
    span_id = getattr(request.state, "span_id", None) or ""
    actor, role = _resolve_identity(settings, authorization, x_role, x_actor_id)
    info = getattr(request.state, "span_info", None)
    if info is not None:
        info["actor"] = actor
    return RequestCtx(
        session=session,
        clock=DbClock(session),
        settings=settings,
        actor=actor,
        role=role,
        trace_id=trace_id,
        span_id=span_id,
    )


Ctx = Annotated[RequestCtx, Depends(get_ctx)]
