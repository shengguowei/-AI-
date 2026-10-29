"""FastAPI 应用入口。单命令启动：uvicorn apps.api.main:app。"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, select

from apps.api.envelope import error_payload, ok
from apps.api.routers import (
    actions,
    agents,
    aging,
    approvals,
    audit,
    discrepancy,
    events,
    inventory,
    meta,
    mock,
    replenishment,
    returns,
    workbench,
)
from core.config import get_settings
from core.db.init import create_all
from core.db.models import Warehouse
from core.db.session import get_session, init_engine
from core.errors import ApiError, internal
from core.ids import ulid
from mock.adapters.mock_all import register_mock_adapters

log = logging.getLogger("wh.api")


def bootstrap() -> None:
    """建表 + 注册适配器 + 装载模块 + 空库时自动 seed（保证 clone 后一条命令能跑）。"""
    settings = get_settings()
    init_engine(settings.database_url)
    create_all()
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    bootstrap()
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="仓储模块 AI Agent API",
        version="1.0.0",
        description="WH-CORE + A1~A4 四个 Agent 的 MVP 接口（详见 04_接口文档_v1.md）",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def trace_middleware(request: Request, call_next):
        trace_id = request.headers.get("X-Trace-Id") or ulid()
        request.state.trace_id = trace_id
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Trace-Id"] = trace_id
        response.headers["X-Elapsed-Ms"] = str(int((time.perf_counter() - started) * 1000))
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
        log.exception("未处理异常 trace=%s", trace_id)
        error = internal(f"{type(exc).__name__}: {exc}"[:300])
        return JSONResponse(status_code=500, content=error_payload(error, trace_id))

    for router in (
        meta.router,
        workbench.router,
        inventory.router,
        replenishment.router,
        discrepancy.router,
        aging.router,
        returns.router,
        agents.router,
        approvals.router,
        actions.router,
        audit.router,
        mock.router,
        events.router,
    ):
        app.include_router(router, prefix="/api/v1")

    @app.get("/api/v1/health", tags=["meta"])
    def health(request: Request) -> dict:
        with get_session() as session:
            from core.domain import snapshot as snapshot_service

            version = snapshot_service.current_version(session)
            return ok(
                {
                    "status": "ok",
                    "db": settings.database_url.split(":")[0],
                    "llm_mode": settings.llm_mode,
                    "mock_mode": settings.adapter_mode,
                    "version": app.version,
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

    static_dir: Path = settings.static_dir
    if static_dir.exists():
        from fastapi.staticfiles import StaticFiles

        app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(static_dir / "index.html")

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str) -> FileResponse:
            candidate = static_dir / full_path
            if candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(static_dir / "index.html")

    return app


app = create_app()
