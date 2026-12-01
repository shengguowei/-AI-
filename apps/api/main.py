"""FastAPI 应用入口。单命令启动：uvicorn apps.api.main:app。

中间件顺序（从外到内）：
  请求日志/链路 → 请求体限制 → 限流 → CORS → 业务路由

这个顺序是有讲究的：先拿 trace_id 才能给后面所有日志打标；先限流再进业务，
否则被限流的请求已经消耗了业务线程。
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import func, select

from apps.api.deps import finalize_request
from apps.api.envelope import error_payload, ok
from apps.api.routers import (
    actions,
    agents,
    aging,
    ai_feedback,
    ai_governance,
    ai_monitor,
    approvals,
    assistant,
    audit,
    auth,
    catalog,
    catalog_ops,
    chain,
    competitors,
    discrepancy,
    events,
    exports,
    fba,
    files,
    finance,
    finance_fix,
    finance_ops,
    imports,
    inbound_qc,
    integrations,
    inventory,
    inventory_ops,
    knowledge,
    logistics,
    meta,
    mock,
    observability,
    operations,
    ops_center,
    orders_ops,
    org,
    privacy,
    purchasing,
    replenishment,
    returns,
    review,
    revisions,
    service,
    stores,
    workbench,
)
from core import CORE_VERSION
from core.config import get_settings
from core.db.init import create_all
from core.db.migrate import apply_migrations
from core.db.models import SchemaMigration, Warehouse
from core.db.session import dispose_engine, get_session, init_engine
from core.errors import ApiError, internal, rate_limited
from core.ids import ulid
from core.obs import audit_chain
from core.obs.logging_setup import bind_trace_id, reset_trace_id, setup_logging
from core.obs.ratelimit import build_limiter
from mock.adapters.mock_all import register_mock_adapters

log = logging.getLogger("wh.api")

SCHEMA_TARGET = "2026.11.11-stock-writes"


def bootstrap() -> None:
    """配置校验 → 建表 → 迁移台账 → 注册适配器 → 装载模块 → 空库自动 seed。"""
    settings = get_settings()
    settings.validate()
    setup_logging(settings.log_level, settings.log_format)
    # 档位与降级项打在启动日志第一行：排障时"这是哪套规矩在跑"应该一眼可见，
    # 而不是靠回忆这次部署改过哪个环境变量。
    log.info(
        "启动档位",
        extra={
            "app_env": settings.app_env,
            "auth_mode": settings.auth_mode,
            "db": settings.database_url.split(":")[0],
            "rate_limit_backend": settings.rate_limit_backend,
            "docs": settings.docs_enabled,
            "llm_mode": settings.llm_mode,
        },
    )
    if settings.app_env == "prod" and settings.docs_enabled:
        log.warning("prod 档位显式开启了 /docs（WH_DOCS=1）：接口清单对外可读，确认这是有意为之")
    # 审计日志的哈希链靠 flush 钩子封存：挂在这里而不是各个写入口，
    # 新增写入路径才不会漏掉。install() 是幂等的。
    audit_chain.install()

    init_engine(settings.database_url)
    create_all()
    _record_migration()
    # create_all 只补表不补列，老库必须走迁移，否则升级即 500
    with get_session() as session:
        from core.db.session import get_engine

        report = apply_migrations(get_engine(), session)
    if report["applied"]:
        log.warning("schema 迁移已补列：%s", ", ".join(report["applied"]))

    if settings.adapter_mode == "mock":
        register_mock_adapters()
    import modules  # noqa: F401 - 注册 4 个 Agent 与全部工具

    with get_session() as session:
        count = session.execute(select(func.count(Warehouse.id))).scalar_one()
    if count == 0:
        from core.clock import DbClock
        from mock.world import loader

        with get_session() as session:
            clock = DbClock(session)
            loader.seed(session, clock)
            session.commit()
        log.info("空库已自动装载演示数据集 sku_a_v1 + sku_b_v1")

    _seed_identity()
    _seed_approval_rules()
    _seed_stores()
    _reap_orphan_runs()
    _reap_stuck_syncs()
    _reap_stuck_collects()


def _seed_stores() -> None:
    """回填存量店铺到注册表。

    为什么必须在启动时跑、而不是只写在 `loader.seed` 里：`loader.seed` 只在**空库**
    触发一次。对已经在跑的库（升级场景），`create_all` 会把 `store` 表建出来，
    但里面是空的——页面打开看不到任何店铺，而七张业务表里明明有五个店名。
    这种"页面说没有、数据说有"的状态比缺功能更难解释。

    每次都调（不是"表空才调"）：种子按 name 判存、幂等，一次 SELECT 的成本可以忽略；
    而"只在空表时调"会让半回填的库永远补不齐。
    """
    from core.clock import DbClock
    from mock.world import store_seed

    with get_session() as session:
        created = store_seed.seed_stores(session, DbClock(session))
        session.commit()
    if created.get("store"):
        log.info("店铺注册表已回填存量店铺 %s 家", created["store"])


def _reap_orphan_runs() -> None:
    """启动时把上次进程遗留的 running/queued 判死。

    服务被杀那一刻，正在跑的那条记录永远停在 running。不回收的话：
    前端一直转圈、成功率永远差一口气、用户以为任务还在跑。
    判死后它进入可重试集合，用户能自己点重试。
    """
    from core.agents.reaper import reap_stale_runs
    from core.clock import DbClock
    from core.db.session import get_session

    try:
        with get_session() as session:
            result = reap_stale_runs(session, DbClock(session))
            session.commit()
    except Exception as exc:  # noqa: BLE001 - 回收失败不能挡住启动
        log.warning("孤儿任务回收失败：%s", exc)
        return
    if result["reaped"]:
        log.warning("启动时回收卡死运行 %s 条：%s", result["reaped"], ", ".join(result["run_ids"][:5]))


def _reap_stuck_syncs() -> None:
    """启动时把上次进程遗留的 `store_sync_run.running` 判死。

    与 `_reap_orphan_runs` 同一个理由，但后果更隐蔽：卡在 running 的店铺会被
    定时同步永久跳过（"上一次还在跑"），于是**这家店从此再没有新数据**，
    而页面上只有一句"同步中"，没有任何报错指向它。
    """
    from core.clock import DbClock
    from core.stores import schedule

    try:
        with get_session() as session:
            result = schedule.reap_stuck(session, DbClock(session))
            session.commit()
    except Exception as exc:  # noqa: BLE001 - 回收失败不能挡住启动
        log.warning("卡死同步回收失败：%s", exc)
        return
    if result["runs"] or result["stores"]:
        log.warning(
            "启动时回收未完成的同步：流水 %s 条、店铺 %s 家（%s）",
            result["runs"],
            result["stores"],
            ", ".join(result["store_codes"][:5]),
        )


def _reap_stuck_collects() -> None:
    """启动时把上次进程遗留的 `comp_collect_run.running` 判死。

    与店铺同步同一个理由，但这里的代价是**配额**：卡在 running 的作业会被
    到期判定永久跳过（"上一次还在跑"），于是采集从此停摆，而面板上只显示
    "运行中"，没有任何报错指向它。真实场景很常见：改完代码热重启，
    正好卡在一次外部请求上。
    """
    from core.clock import DbClock
    from core.competitors.collect import jobs

    try:
        with get_session() as session:
            result = jobs.reap_stuck(session, DbClock(session))
            session.commit()
    except Exception as exc:  # noqa: BLE001 - 回收失败不能挡住启动
        log.warning("卡死采集作业回收失败：%s", exc)
        return
    if result["runs"] or result["jobs"]:
        log.warning(
            "启动时回收未完成的采集：运行 %s 条、作业 %s 个（%s）",
            result["runs"],
            result["jobs"],
            ", ".join(result["job_nos"][:5]),
        )


def _seed_approval_rules() -> None:
    """补种审批链规则（金额档位 → 审批角色）。

    与身份数据同一个理由：规则是**配置**，不是业务数据。业务数据只在空库装载，
    配置必须每次启动核对——老库升级上来时 `approval_rule` 是空的，
    此时提交采购单会走到代码里的兜底规则（也能跑），但页面上"审批链配置"
    就是一片空白，管理员既看不见也改不了。

    只补缺、不覆盖：管理员把 2 级阈值从 5,000 调到 8,000 之后，重启不能变回去。
    """
    from datetime import UTC, datetime

    from core.gate import approval as approval_gate
    from core.review import channel as review_channel

    with get_session() as session:
        added = approval_gate.seed_rules(session, now=datetime.now(UTC))
        # 审核规则同样属于配置：老库升级上来时 review_rule 是空的，
        # 此时新建的审核事项能落库，但"多久算超时、超时升给谁"没有依据，
        # 列表里所有事项的剩余时间都会显示成兜底值，看起来像功能坏了。
        review_added = review_channel.seed_rules(session, now=datetime.now(UTC))
        session.commit()
    if added:
        log.info("审批链规则已补种：+%s 级", added)
    if review_added:
        log.info("审核规则已补种：+%s 条", review_added)


def _seed_identity() -> None:
    """补种部门、角色、权限与演示账号。

    与业务 seed 分开、且**无条件执行**，原因是两者的幂等边界不同：
    业务数据只在空库时装载（有人手动改过数据就不能被覆盖），
    而身份数据必须每次启动都核对一遍——老库升级上来的场景里，库存数据是满的、
    账号表却是空的，如果挂在 `count == 0` 条件里，升级后整个系统将无法登录。
    """
    from core.auth import service as auth_service

    with get_session() as session:
        created = auth_service.seed_org(session)
        session.commit()
    if any(created.values()):
        log.info(
            "身份数据已补种：部门 +%s / 角色 +%s / 权限 +%s / 授权 +%s / 账号 +%s",
            created["dept"],
            created["role"],
            created["permission"],
            created["grant"],
            created["user"],
        )


def _record_migration() -> None:
    """记录 schema 版本：create_all 只补缺表，不会改列，漂移必须能被看见。"""
    from datetime import UTC, datetime

    with get_session() as session:
        existing = session.execute(
            select(SchemaMigration).where(SchemaMigration.version == SCHEMA_TARGET)
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                SchemaMigration(
                    id=ulid(),
                    version=SCHEMA_TARGET,
                    description="部门级登录权限：6 张身份表（dept_def / role_def / permission_def / role_permission / app_user / login_audit）",
                    applied_at=datetime.now(UTC),
                )
            )
            session.commit()


@asynccontextmanager
def _scan_prompt_changes() -> None:
    """启动时登记提示词变化，让"文件被改"变成一条可查的审计。

    放在 lifespan 而不是 `create_app`：`create_app` 在测试里被反复调用，
    每次扫都会往审计里灌 `prompt_registered`，把业务用例的断言冲掉。

    失败不能让服务起不来——审计是旁路观察者，不是业务链路的一部分。
    但必须留一条 ERROR：静默降级会让人以为"每次启动都扫过了"，
    而实际上一次都没跑成。
    """
    settings = get_settings()
    if not settings.prompt_scan_on_start:
        return
    try:
        from core.agents.prompt_audit import scan as scan_prompts

        with get_session() as session:
            report = scan_prompts(session, actor="startup")
            session.commit()
    except Exception:  # noqa: BLE001
        log.exception("启动时的提示词扫描失败：本次未登记、未审计")
        return
    if report["audited"]:
        log.warning(
            "提示词登记变更：首个版本 %s，新增版本 %s，内容变更 %s",
            len(report["registered"]),
            [f"{item['agent']}/{item['version']}" for item in report["added_version"]],
            [f"{item['agent']}/{item['version']}" for item in report["changed"]],
        )


async def lifespan(app: FastAPI):
    bootstrap()
    _scan_prompt_changes()
    # 出口探测只在 auto + 配了直连时才会真正起线程（见 LlmRoute.start_probe_loop）。
    # 放在 lifespan 而不是 create_app：create_app 会在测试里被反复调用，
    # 每次调用都起线程会让用例之间互相干扰。
    route = getattr(app.state, "llm_route", None)
    if route is not None:
        route.start_probe_loop()
    # 店铺定时同步。同样只在 lifespan 起线程，`STORE_AUTO_SYNC=0` 时完全不起，
    # 于是测试与"用外部 cron 调 POST /stores/sync-due"的部署都不会多一个后台写者。
    settings = get_settings()
    store_scheduler = None
    if settings.store_scheduler and settings.store_auto_sync:
        from apps.api.scheduler import StoreScheduler

        store_scheduler = StoreScheduler(settings)
        store_scheduler.start()
        app.state.store_scheduler = store_scheduler
        log.info(
            "店铺定时同步已启动：每 %s 秒检查一次，默认 %s 分钟同步一轮",
            settings.store_sync_tick_seconds,
            settings.store_sync_interval_minutes,
        )
    # 竞品采集作业。**默认不起**：采集打的是外部接口、花的是按积分计的额度，
    # 多 worker 部署时每个进程各跑一份会让同一只竞品被抓 N 次。
    # 想开就 `COMPETITOR_COLLECT_SCHEDULER=1`，或用外部 cron 调
    # `POST /competitors/collect-jobs/{id}/run`。
    collect_scheduler = None
    if settings.competitor_collect_scheduler:
        from apps.api.scheduler import CompetitorCollectScheduler

        collect_scheduler = CompetitorCollectScheduler(settings)
        collect_scheduler.start()
        app.state.collect_scheduler = collect_scheduler
        log.info(
            "竞品采集调度已启动：每 %s 秒检查一次，采集器 %s",
            settings.competitor_collect_tick_seconds,
            ",".join(settings.competitor_collectors),
        )
    try:
        yield
    finally:
        if store_scheduler is not None:
            store_scheduler.stop()
        if collect_scheduler is not None:
            collect_scheduler.stop()
        if route is not None:
            route.stop_probe_loop()
        dispose_engine()
        log.info("服务已优雅关闭，数据库连接已释放")


def create_app() -> FastAPI:
    settings = get_settings()
    # 文档端点：prod 默认关（接口清单会把全部写接口一次性交给扫描器），
    # staging/local 保留以便联调对照。开关落在 Settings 里而不是这里写 if，
    # 是为了让 preflight 能静态检查"这套环境变量会开出什么样的暴露面"。
    docs_url = "/docs" if settings.docs_enabled else None
    app = FastAPI(
        title="仓储模块 AI Agent API",
        version=CORE_VERSION,
        description="WH-CORE + A1~A4 四个 Agent 的接口（详见 docs/接口文档）",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url="/redoc" if settings.docs_enabled else None,
        openapi_url="/openapi.json" if settings.docs_enabled else None,
    )

    # 限流后端由配置决定：单副本用进程内，多副本用 Redis 共享计数。
    read_limiter = build_limiter(
        settings.rate_limit_per_minute,
        backend=settings.rate_limit_backend,
        url=settings.rate_limit_redis_url,
    )
    write_limiter = build_limiter(
        settings.write_rate_limit_per_minute,
        backend=settings.rate_limit_backend,
        url=settings.rate_limit_redis_url,
    )
    app.state.read_limiter = read_limiter
    app.state.write_limiter = write_limiter
    from core.agents.route import get_route

    app.state.llm_route = get_route(settings)

    @app.middleware("http")
    async def trace_middleware(request: Request, call_next):
        trace_id = request.headers.get("X-Trace-Id") or ulid()
        span_id = ulid()
        request.state.trace_id = trace_id
        request.state.span_id = span_id
        started_perf = time.perf_counter()
        request.state.span_info = {"trace_id": trace_id, "span_id": span_id, "start_perf": started_perf}
        method = request.method
        path = request.url.path

        # 请求体上限：先看 Content-Length，避免把大包读进内存
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > settings.max_body_bytes:
            elapsed = int((time.perf_counter() - started_perf) * 1000)
            return JSONResponse(
                status_code=413,
                content=error_payload(
                    ApiError(413, "WH-413-PAYLOAD_TOO_LARGE", "请求体超过上限", {"limit": settings.max_body_bytes}),
                    trace_id,
                ),
                headers={"X-Trace-Id": trace_id, "X-Elapsed-Ms": str(elapsed)},
            )

        actor = request.headers.get("X-Actor-Id") or _bearer_actor(request, settings) or "anonymous"
        is_write = method in ("POST", "PUT", "PATCH", "DELETE")
        limiter = write_limiter if is_write else read_limiter
        allowed, retry_after = limiter.allow(f"{actor}:{'w' if is_write else 'r'}")
        if not allowed:
            elapsed = int((time.perf_counter() - started_perf) * 1000)
            log.warning(
                "限流命中",
                extra={
                    "trace_id": trace_id,
                    "actor": actor,
                    "path": path,
                    "method": method,
                    "retry_after": retry_after,
                },
            )
            return JSONResponse(
                status_code=429,
                content=error_payload(rate_limited(), trace_id),
                headers={"X-Trace-Id": trace_id, "X-Elapsed-Ms": str(elapsed), "Retry-After": str(retry_after)},
            )

        # 从这里开始到请求结束，所有日志自动带 trace_id（见 core/obs/logging_setup.py）。
        # 只包住 call_next 这一段：限流/413 等提前返回的日志本来就手写了 extra，不需要上下文。
        trace_token = bind_trace_id(trace_id)
        try:
            response = await call_next(request)
        except Exception:
            elapsed = int((time.perf_counter() - started_perf) * 1000)
            log_request(method, path, elapsed, 500, trace_id, actor)
            request.state.span_info["status_code"] = 500
            request.state.span_info["status_ok"] = False
            # 回滚未提交的业务写入并记一条失败 span，别让半截数据留在库里
            try:
                finalize_request(request, 500)
            except Exception:  # noqa: BLE001 - 收尾失败不能盖住原始异常
                log.exception("请求收尾失败", extra={"trace_id": trace_id, "path": path})
            raise
        finally:
            reset_trace_id(trace_token)
        elapsed = int((time.perf_counter() - started_perf) * 1000)
        response.headers["X-Trace-Id"] = trace_id
        response.headers["X-Elapsed-Ms"] = str(elapsed)
        log_request(method, path, elapsed, response.status_code, trace_id, actor)
        # 先登记状态，再提交事务 + 落 span：保证「接口返回成功」与「数据可查」是同一时刻
        if getattr(request.state, "span_info", None) is not None:
            request.state.span_info["status_code"] = response.status_code
            request.state.span_info["status_ok"] = response.status_code < 400
            request.state.span_info["actor"] = actor
        finalize_request(request, response.status_code)
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-Role", "X-Actor-Id", "X-Trace-Id", "Idempotency-Key", "Authorization"],
        expose_headers=["X-Trace-Id", "X-Elapsed-Ms", "Retry-After"],
    )

    SECURITY_HEADERS = {
        # 禁掉 MIME 嗅探：否则一个上传的 .txt 被浏览器当 HTML 执行就是 XSS
        "X-Content-Type-Options": "nosniff",
        # 禁止被第三方站点 iframe 嵌套（点击劫持）
        "X-Frame-Options": "DENY",
        # 跨站跳转时不要泄漏完整 URL（可能含 token）
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
        # antd/echarts 大量使用行内 style，style-src 必须放开 unsafe-inline；
        # 但脚本一律只允许同源文件，避免任何注入脚本被执行。
        "Content-Security-Policy": (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        ),
    }

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        """给所有响应补安全头。

        放在最外层（最后注册）：限流 429、413 这些在 trace 中间件里提前 return 的
        响应也必须带上，否则恰恰是异常路径最容易被扫描器挑出来。
        """
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", ulid())
        return JSONResponse(status_code=exc.status_code, content=error_payload(exc, trace_id))

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", ulid())
        error = ApiError(400, "WH-400-INVALID_ARGUMENT", "参数格式错误", {"errors": exc.errors()[:5]})
        return JSONResponse(status_code=400, content=error_payload(error, trace_id))

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", ulid())
        log.exception("未处理异常", extra={"trace_id": trace_id, "path": str(request.url.path)})
        error = internal(f"{type(exc).__name__}: {exc}"[:300])
        return JSONResponse(status_code=500, content=error_payload(error, trace_id))

    for router in (
        auth.router,
        org.router,
        meta.router,
        workbench.router,
        inventory.router,
        inventory_ops.router,
        replenishment.router,
        discrepancy.router,
        aging.router,
        returns.router,
        agents.router,
        revisions.router,
        approvals.router,
        actions.router,
        audit.router,
        observability.router,
        mock.router,
        events.router,
        purchasing.router,
        logistics.router,
        fba.router,
        # 审核与决策台：跨模块的统一待办池。它的「事项」引用审批/索赔/差异，
        # 本身不产生业务单据，所以放在所有业务路由之后注册。
        review.router,
        operations.router,
        # 竞品分析：只读自家 Listing 的价格做对比，不产生业务单据；放在运营域之后
        competitors.router,
        service.router,
        finance.router,
        finance_ops.router,
        inbound_qc.router,
        assistant.router,
        chain.router,
        finance_fix.router,
        catalog.router,
        # 商品与运营域（2026-11）：对应商业 ERP 的「商品管理 / 订单 / 自发货 /
        # 运营 / 促销 / 发票」六组菜单。三块路由按"数据源"拆而不是按菜单拆——
        # 菜单是给人看的分类，路由应该跟着表走，否则同一个 channel_order
        # 会被三个文件各查一遍、各写一套筛选条件。
        catalog_ops.router,
        orders_ops.router,
        ops_center.router,
        # 店铺管理：店铺是商品与订单的上游，但接口只读注册表与渠道日汇总，
        # 不产生业务单据，所以挂在运营域之后、治理之前。
        stores.router,
        ai_governance.router,
        ai_feedback.router,
        # 中台监测：只读中台流水库 + 转发模型增删。挂在治理模块之后，
        # 因为它解释的是"治理数据从哪来"，而不是另一块业务。
        ai_monitor.router,
        # 知识库（RAG）：多租户隔离只覆盖 kb_* 七张新表，不动业务表；
        # 租户管理端点在运行期按 RAG_MULTI_TENANT 开关判定（关着就 404），
        # 而不是在 import 时决定是否注册——开关是运行时事实，
        # 注册是 import 时事实，两者对齐靠端点内判定。
        knowledge.router,
        knowledge.tenants_router,
        # 附件：横跨所有业务域的横向能力（订单面单、发票、退货照片、工单截图），
        # 它不产生业务单据，所以放在最后。
        files.router,
        # 虚拟接口清单：只读外部系统契约与健康状态，不产生业务数据
        integrations.router,
        # 批量导入 / 单据导出：补「客户上线第一天导数据」与「单据落地成文件」两个缺口
        imports.router,
        exports.router,
        # 个人信息权利：导出按主体（不是按业务单据），删除走申请/批准/执行三步
        privacy.router,
    ):
        app.include_router(router, prefix="/api/v1")

    @app.get("/api/v1/health", tags=["meta"])
    def health(request: Request) -> dict:
        with get_session() as session:
            from core.domain import snapshot as snapshot_service

            version = snapshot_service.current_version(session)
            return ok(
                {
                    # 探针要能认人。同一个端口上完全可能是另一个应用（本机就出现过
                    # 8000 被别的项目容器占用），只判断「HTTP 200 且有 JSON」会把
                    # 别人的服务当成自己启动成功。启动器和监控都靠这个字段认亲。
                    "service": "wh-agent",
                    "status": "ok",
                    "db": settings.database_url.split(":")[0],
                    "llm_mode": settings.llm_mode,
                    "mock_mode": settings.adapter_mode,
                    "auth_mode": settings.auth_mode,
                    "version": app.version,
                    "schema_version": SCHEMA_TARGET,
                    "snapshot_version": version,
                },
                {
                    "trace_id": getattr(request.state, "trace_id", "-"),
                    "snapshot_version": version,
                    "as_of": None,
                    "degraded": not settings.llm_enabled,
                    "elapsed_ms": None,
                },
            )

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics(request: Request) -> Response:
        """Prometheus 抓取端点。

        放在 SPA 兜底之前注册，否则 `/metrics` 会被当成前端路由返回 index.html，
        抓取端拿到 200 + HTML 后静默当成"没有指标"——比 404 更难发现。
        """
        if settings.metrics_token:
            supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            supplied = supplied or request.query_params.get("token", "")
            from core.obs import prometheus as _prom

            if not _prom.authorized(settings.metrics_token, supplied):
                raise ApiError(401, "WH-401-UNAUTHORIZED", "抓取指标需要令牌", {"header": "Authorization"})
        with get_session() as session:
            from core.obs import prometheus

            body = prometheus.render(session)
        return Response(content=body, media_type=prometheus.CONTENT_TYPE)

    static_dir: Path = settings.static_dir
    if static_dir.exists():
        from fastapi.staticfiles import StaticFiles

        app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

        root = static_dir.resolve()

        # index.html 必须每次回源校验。它是唯一引用带哈希资源名的入口：
        # 一旦被浏览器按启发式缓存住，重新构建后用户仍然加载旧的 JS 包，
        # 表现就是"新加的功能在菜单里根本不存在"——这种"代码明明在、页面就是没有"
        # 的现场，排查成本远高于每次多一个 304。
        # assets/ 下的文件名自带内容哈希，默认缓存即可。
        no_cache = {"Cache-Control": "no-cache, must-revalidate"}

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(root / "index.html", headers=no_cache)

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str) -> FileResponse:
            # 1) /api/** 绝不能落到 SPA 兜底：否则 /api/v1/nope 会返回 200 + HTML，
            #    前端 JSON.parse 失败、监控抓不到 404，接口契约直接被兜底吞掉。
            if full_path == "api" or full_path.startswith("api/"):
                raise ApiError(404, "WH-404-NOT_FOUND", "接口不存在", {"path": f"/{full_path}"})

            # 2) 静态文件命中前必须归一化再判归属。
            #    直接把 full_path 拼进路径，`GET /..%2f..%2f..%2fpyproject.toml`
            #    就能把服务器上任意文件读出来（含 data/wh.db 整个库）。
            candidate = (root / full_path).resolve()
            if candidate.is_file() and candidate.is_relative_to(root):
                return FileResponse(candidate)
            return FileResponse(root / "index.html", headers=no_cache)

    return app


def _bearer_actor(request: Request, settings) -> str | None:
    """只为限流取 actor；真正的鉴权在 deps.get_ctx 里做（要能返回 401）。"""
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return None
    token = header[7:].strip()
    for value, _role, actor in settings.api_tokens:
        if value == token:
            return actor
    return None


def log_request(method: str, path: str, elapsed_ms: int, status_code: int, trace_id: str, actor: str) -> None:
    log.info(
        "请求完成",
        extra={
            "trace_id": trace_id,
            "actor": actor,
            "method": method,
            "path": path,
            "status": status_code,
            "elapsed_ms": elapsed_ms,
        },
    )


app = create_app()
