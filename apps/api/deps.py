"""请求上下文与权限依赖。

鉴权三种模式，宁可显式也不做隐式降级：
- `AUTH_MODE=jwt`（默认）：必须带 `Authorization: Bearer <登录令牌>`，令牌里只有身份，
  权限每次从库里查，改权限立即生效；
- `AUTH_MODE=token`：必须带静态服务令牌，供脚本与场景回归使用；
- `AUTH_MODE=dev`：信任 `X-Role` / `X-Actor-Id`，**仅供测试与本地调试**。

jwt / token 模式下 `X-Role` 头一律忽略。这一点必须写死：如果允许"带令牌时也能用
头覆盖角色"，那么"部门专属权限"就退化成一个装饰品——任何人加一个
`X-Role: admin` 就能绕过全部隔离。
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Header, Query, Request
from sqlalchemy.orm import Session

from core.auth import rbac
from core.auth.data_scope import ShopScope, resolve_scope
from core.auth.service import identity_from_token
from core.clock import DbClock
from core.config import Settings, get_settings
from core.db.session import get_session
from core.errors import ApiError, forbidden, invalid_argument, not_found
from core.gate.rules import require_capability
from core.ids import ulid
from core.knowledge.repo import TenantScope
from core.stores.filter import StoreFilter, resolve_store_filter


@dataclass(frozen=True)
class Identity:
    """一次请求的完整身份。`permissions` 是冻结集合，避免下游顺手往里面加。"""

    actor: str
    role: str
    dept: str = ""
    user_id: str = ""
    username: str = ""
    display_name: str = ""
    permissions: frozenset[str] = field(default_factory=frozenset)

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@dataclass
class RequestCtx:
    session: Session
    clock: DbClock
    settings: Settings
    actor: str
    role: str
    trace_id: str
    span_id: str = ""
    dept: str = ""
    user_id: str = ""
    username: str = ""
    display_name: str = ""
    permissions: frozenset[str] = field(default_factory=frozenset)
    # 数据范围（仓库/店铺白名单）。None 表示未配范围、不限制；
    # 与空集不同——空集是"明确配置了什么都看不到"。
    shop_scope: ShopScope | None = None

    def require(self, capability: str) -> None:
        """业务闸门：能否执行某类动作（run_agent / decide / execute）。"""
        require_capability(self.role, capability)

    def require_perm(self, permission: str) -> None:
        """访问控制闸门：能否看到某个资源。

        dev 模式下 admin 直接放行，是为了让既有的一百多个用例不必为了
        「先登录拿令牌」而全部重写；其余角色在 dev 模式下按真实权限判定，
        所以「用 operator 头访问用户管理会被拒」这件事仍然可测。
        """
        if self.settings.auth_mode == "dev" and self.is_admin:
            return
        if permission not in self.permissions:
            raise forbidden(
                f"当前账号（{self.role}）无 {permission} 权限",
                role=self.role,
                permission=permission,
                dept=self.dept,
            )

    def require_real_user(self) -> str:
        """要求 jwt 登录身份，返回真实 user_id。

        dev / token 静态身份没有用户主键，不能拿空串去查用户表、成员表或写外键。
        统一从这里拒绝，避免每个调用点各写一遍 `if not ctx.user_id`，把「鉴权模式
        用错」误报成「资源不存在」或空结果。
        """
        if not self.user_id:
            raise ApiError(
                400,
                "WH-400-JWT_REQUIRED",
                "该操作需要 jwt 登录身份，dev/token 静态身份没有真实 user_id",
                {
                    "hint": "请先调用 POST /api/v1/auth/login 获取令牌，并以 Bearer 方式携带",
                    "auth_mode": self.settings.auth_mode,
                },
            )
        return self.user_id

    def has_perm(self, permission: str) -> bool:
        return self.settings.auth_mode == "dev" and self.is_admin or permission in self.permissions

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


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
    except BaseException:
        # 路由抛异常时会先被 throw 进这里。**必须在这里记一笔**：收尾时拿不到
        # 响应状态码（没有 response 对象），如果只看"有没有状态码"就会把
        # 半截业务写入当成成功提交——比如审批已置为 approved、而落库那步刚拒绝。
        request.state.db_failed = True
        raise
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
        # `db_failed` 是"路由抛过异常"的记录。此时即使没有状态码（依赖收尾这条
        # 兜底路径），也只能回滚：把抛异常前的半截写入提交上去，等于让一次
        # 失败的请求留下一半生效的数据——审批已通过、数据却没改，事后没人能解释。
        if status_code is None and not getattr(request.state, "db_failed", False):
            session.commit()
            committed = True
        elif status_code is not None and status_code < 400:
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


def _split_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def _resolve_identity(
    settings: Settings,
    authorization: str | None,
    x_role: str | None,
    x_actor_id: str | None,
) -> tuple[str, str]:
    """返回 (actor, role)，只覆盖 dev / token 两种静态模式。

    jwt 模式下**故意不支持**这个函数：它拿不到会话，也就无法校验 token_version 与
    账号状态。留着它去近似实现 jwt，只会诱使后来者绕过真正的校验路径。
    """
    if settings.auth_mode == "jwt":
        raise ApiError(
            401,
            "WH-401-UNAUTHENTICATED",
            "当前为 jwt 鉴权模式，请使用登录接口获取令牌",
            {"reason": "jwt_required"},
        )

    token = _split_bearer(authorization)
    if token is not None:
        for value, role, actor in settings.api_tokens:
            if hmac.compare_digest(value, token):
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


def _resolve_identity_full(
    settings: Settings,
    authorization: str | None,
    x_role: str | None,
    x_actor_id: str | None,
    session: Session,
) -> Identity:
    """完整身份解析。jwt 走真实令牌，dev/token 沿用静态语义但补齐部门与权限。"""
    token = _split_bearer(authorization)

    if settings.auth_mode == "jwt":
        if token is None:
            raise ApiError(
                401,
                "WH-401-UNAUTHENTICATED",
                "未登录或登录状态已失效",
                {"hint": "请先调用 POST /api/v1/auth/login 获取令牌"},
            )
        user, perms = identity_from_token(session, token, secret=settings.auth_secret)
        return Identity(
            actor=user.username,
            role=user.role_code,
            dept=user.dept_code,
            user_id=user.id,
            username=user.username,
            display_name=user.display_name,
            permissions=frozenset(perms),
        )

    actor, role = _resolve_identity(settings, authorization, x_role, x_actor_id)
    # dev / token 模式没有用户会话，权限按角色内建定义推导。
    # admin 拿全集；部门角色拿 rbac 里为该角色声明的集合；旧四角色
    # （viewer/operator/approver）不在部门体系里，取一组显式读权限，
    # 它们在 dev 模式下靠 `require()` 的旧能力表工作。
    return Identity(
        actor=actor,
        role=role,
        dept=rbac.dept_of_role(role),
        permissions=frozenset(rbac.perms_for_static_role(role)),
    )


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
    identity = _resolve_identity_full(settings, authorization, x_role, x_actor_id, session)
    info = getattr(request.state, "span_info", None)
    if info is not None:
        info["actor"] = identity.actor
        info["dept"] = identity.dept
    scope = resolve_scope(
        session,
        user_id=identity.user_id,
        role=identity.role,
        is_admin=identity.is_admin,
    )
    return RequestCtx(
        session=session,
        clock=DbClock(session),
        settings=settings,
        actor=identity.actor,
        role=identity.role,
        trace_id=trace_id,
        span_id=span_id,
        dept=identity.dept,
        user_id=identity.user_id,
        username=identity.username or identity.actor,
        display_name=identity.display_name or identity.actor,
        permissions=identity.permissions,
        shop_scope=scope,
    )


Ctx = Annotated[RequestCtx, Depends(get_ctx)]


def get_store_filter(
    ctx: Ctx,
    store: Annotated[str | None, Query(description="店铺编号或店铺名；不传表示全部店铺")] = None,
) -> StoreFilter:
    """顶栏店铺切换器的落点：把 `?store=` 解析成可过滤业务表的店铺名。

    上下文依赖而不是中间件：中间件改 query 会污染日志与签名，而且拿不到
    `shop_scope`（它要查库）。放在依赖里，只有声明了 `StoreQ` 的端点才认这个参数，
    未接入的端点收到多余的 `store` 也无副作用（FastAPI 忽略未知查询参数）——
    这也正是前端只在白名单路径上前缀注入的原因。
    """
    return resolve_store_filter(ctx.session, ctx.shop_scope, store)


StoreQ = Annotated[StoreFilter, Depends(get_store_filter)]


def get_tenant_scope(ctx: Ctx, x_tenant: Annotated[str | None, Header()] = None) -> TenantScope:
    """知识库租户解析（隔离四道闸门之 G1）。

    单租户模式（RAG_MULTI_TENANT=0，默认）：所有请求固定落 `default` 租户，
    `X-Tenant` 头被**忽略**——存量部署的行为与没有这个功能时完全一致，
    攻击者伪造该头也换不到任何数据，因为谓词根本不看它。

    多租户模式：头里的租户必须存在、启用，且当前用户属于它。跨租户一律
    404 而不是 403——租户边界是硬边界，泄漏"这个租户存在"本身就是信息
    （方案 §1.1），与店铺"存在但不归你管返回 403"刻意不一致。

    dev 模式的 admin 是平台管理员，显式允许跨租户：每个请求仍只钉住一个
    租户（返回的 TenantScope 不可变），不存在"一次请求看全部租户"的路径。
    除它之外，多租户必须用 jwt：dev/token 静态身份没有真实 user_id，无法
    与 kb_tenant_user 对账。这种情况明确回 400 并指引登录，不再用 404
    把"鉴权模式用错了"伪装成"租户不存在"——后者会让人反复怀疑租户配置。
    """
    settings = ctx.settings
    if not settings.rag_multi_tenant:
        from core.knowledge.service import ensure_default_tenant

        ensure_default_tenant(ctx.session, ctx.clock, actor=ctx.actor)
        return TenantScope("default")

    code = (x_tenant or "").strip()
    if not code:
        raise invalid_argument("多租户模式需要在请求头携带 X-Tenant")
    tenant = TenantScope.tenant_by_code(ctx.session, code)
    if tenant is None or tenant.status != "active":
        # 不存在 / 停用 / 不属于你：同一个 404，不给探测者任何区分度
        raise not_found("租户", code)
    if not (ctx.settings.auth_mode == "dev" and ctx.is_admin):
        # dev/token 静态身份没有真实 user_id，membership 必然查不到。
        # 统一守卫直接回 400 并指向登录，避免把「鉴权模式用错」伪装成 404。
        user_id = ctx.require_real_user()
        if TenantScope.membership(ctx.session, code, user_id) is None:
            raise not_found("租户", code)
    return TenantScope(code)


TenantQ = Annotated["TenantScope", Depends(get_tenant_scope)]


def get_public_ctx(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> RequestCtx:
    """无身份请求的上下文（OAuth 回调、平台 webhook 这类浏览器/第三方发起的请求）。

    这类请求**不带 JWT**，因为它们由平台的浏览器跳转触发，我们无法要求对方带令牌。
    鉴权改由业务参数承担：OAuth 用一次性 `state`，webhook 用签名。所以这里的
    `permissions` 是**空集**——哪怕有人在路由里手滑写了 `require_perm`，也会被拒，
    而不是因为"没校验"而放行。默认拒绝比默认放行安全。

    `actor` 固定为 `platform:<role>` 的好处：审计页一眼能区分"人点的"和
    "平台回调触发的"，而这类动作恰恰最需要事后追溯。
    """
    settings = get_settings()
    return RequestCtx(
        session=session,
        clock=DbClock(session),
        settings=settings,
        actor="platform",
        role="public",
        trace_id=getattr(request.state, "trace_id", None) or ulid(),
        span_id=getattr(request.state, "span_id", None) or "",
        permissions=frozenset(),
    )


PublicCtx = Annotated[RequestCtx, Depends(get_public_ctx)]


def require_any(*permissions: str):
    """路由级权限依赖：命中任一权限点即放行。

    这一层是补在 `Ctx.require_perm` 之上的网：两者职责不同，缺一不可——
    `require()`（能力）回答"能对资源做什么动作"，`require_perm()`（资源）回答
    "能看哪些资源"。但要求每个处理函数都记得写一行 `require_perm`，等于把
    隔离强度押在"下次别忘了"上；一旦漏写，前端菜单藏了、接口却敞着，
    而且这种退化不会有任何报错，只有真正越权的人知道。

    挂到 `APIRouter(dependencies=[...])` 上，模块里新加的接口自动继承校验。
    dev 模式的 admin 仍然放行——一百多个既有用例靠它跑，且 dev 模式本身
    只在本机、由 `WH_ALLOW_DEV_AUTH` 显式开启。
    """

    def guard(ctx: Ctx) -> None:
        if ctx.settings.auth_mode == "dev" and ctx.is_admin:
            return
        if not any(code in ctx.permissions for code in permissions):
            raise forbidden(
                f"当前账号（{ctx.role}）无 {' / '.join(permissions)} 权限",
                role=ctx.role,
                permission=list(permissions),
                dept=ctx.dept,
            )

    return guard
