"""SQLAlchemy 引擎与会话。默认 SQLite(WAL)，切 PG 只改 DATABASE_URL。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal: sessionmaker[Session] | None = None


def _sqlite_path(url: str) -> Path | None:
    if not url.startswith("sqlite"):
        return None
    _, _, raw = url.partition(":///")
    if not raw or raw == ":memory:":
        return None
    return Path(raw)


def init_engine(url: str | None = None) -> Any:
    """初始化（或替换）全局引擎。测试可传临时库。"""
    global _engine, _SessionLocal, _URL
    url = url or os.getenv("DATABASE_URL", "sqlite:///./data/wh.db")
    # 替换前先释放旧池。不释放的话，旧连接会一直挂在旧文件上（SQLite 上就是
    # 一个持续的文件锁），脚本里连着切几个库时会撞上 "database is locked"，
    # 而现象看起来像是新库坏了。
    if _engine is not None:
        _engine.dispose()
    _URL = url
    path = _sqlite_path(url)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    # 连接池参数只对 PG 有意义：SQLite 是单写者，QueuePool 的并发度调上去只会
    # 把「database is locked」来得更早。PG 则相反——不设上限时每个请求都能开连接，
    # 流量一冲就把 PG 的 max_connections 打满，表现为随机 503，排查方向全错。
    pool_kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if not url.startswith("sqlite"):
        from core.config import get_settings

        settings = get_settings()
        pool_kwargs.update(
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout_seconds,
            pool_recycle=settings.db_pool_recycle_seconds,
        )
    _engine = create_engine(url, future=True, connect_args=connect_args, **pool_kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(_engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _record):  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False, future=True)
    return _engine


_URL = "sqlite:///./data/wh.db"


def _ensure() -> Any:
    global _engine
    if _engine is None:
        return init_engine()
    return _engine


def get_engine() -> Any:
    return _ensure()


def get_session() -> Session:
    """FastAPI 依赖：每请求一个 Session。"""
    _ensure()
    assert _SessionLocal is not None
    return _SessionLocal()


@contextmanager
def session_scope() -> Iterator[Session]:
    _ensure()
    assert _SessionLocal is not None
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# 兼容 `from core.db import engine` 的写法（惰性代理）
class _EngineProxy:
    def __getattr__(self, item: str) -> Any:
        return getattr(_ensure(), item)

    def __repr__(self) -> str:
        return f"<EngineProxy {_URL}>"


engine = _EngineProxy()  # type: ignore[assignment]


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def dispose_engine() -> None:
    """优雅关闭：释放连接池。SQLite 还需要 checkpoint，否则 WAL 文件会留残留。"""
    global _engine
    if _engine is None:
        return
    try:
        _engine.dispose()
    finally:
        _engine = None
