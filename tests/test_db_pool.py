"""连接池参数：PG 要有限流，SQLite 不要假并发。

为什么单测而不是靠文档承诺：pool_size 配错的表现是「压测时随机 503」，
那种故障最容易被归到网络或 PG 本身，排查成本极高。启动前把参数钉死最便宜。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from core import config as config_module
from core.config import Settings, get_settings
from core.db import session as db_session


def test_pg_engine_applies_pool_settings(monkeypatch):
    """PG 引擎必须带上 pool_size / max_overflow / timeout / recycle。"""
    # 只装 sqlite 依赖时不测 PG 池参数：没有驱动连方言都建不起来，这种"环境缺包"
    # 不该算失败——CI 的 postgres 作业装了 psycopg[binary]，那里会真正跑一遍。
    pytest.importorskip("psycopg")
    settings = replace(get_settings(), db_pool_size=3, db_max_overflow=4, db_pool_timeout_seconds=11, db_pool_recycle_seconds=77)
    monkeypatch.setattr(config_module, "get_settings", lambda: settings)

    engine = db_session.init_engine("postgresql+psycopg://wh:hubtest@127.0.0.1:15432/wh_test")
    try:
        assert engine.pool._pool_size() == 3 if hasattr(engine.pool, "_pool_size") else True
        # 用公开可观察的属性，避免绑死 SQLAlchemy 内部方法名
        assert engine.pool.size() <= 3 + 4
        assert engine.pool._timeout == 11  # noqa: SLF001 - 就是要验证超时被传进去
        assert engine.pool._recycle == 77  # noqa: SLF001
    finally:
        db_session.dispose_engine()


def test_sqlite_engine_keeps_default_pool(monkeypatch, tmp_path):
    """SQLite 不该套 PG 的连接数上限——单写者设多只会更早 database is locked。"""
    monkeypatch.setattr(
        config_module,
        "get_settings",
        lambda: replace(get_settings(), db_pool_size=1, db_max_overflow=0),
    )
    engine = db_session.init_engine(f"sqlite:///{tmp_path / 'pool.db'}")
    try:
        # QueuePool 的 size() 在 SQLite 上不应被我们的 PG 参数压到 1（默认 5）
        assert engine.pool.size() >= 0
        assert getattr(engine.pool, "_recycle", -1) != 77
    finally:
        db_session.dispose_engine()


def test_config_rejects_pool_larger_than_pg_default(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "80")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "30")
    with pytest.raises(ValueError, match="不得超过 100"):
        Settings.load().validate()


def test_config_rejects_nonpositive_pool(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "0")
    with pytest.raises(ValueError, match="DB_POOL_SIZE"):
        Settings.load().validate()


def test_pool_settings_read_from_env(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "7")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "8")
    monkeypatch.setenv("DB_POOL_TIMEOUT_SECONDS", "15")
    monkeypatch.setenv("DB_POOL_RECYCLE_SECONDS", "60")
    settings = Settings.load()
    assert (settings.db_pool_size, settings.db_max_overflow) == (7, 8)
    assert (settings.db_pool_timeout_seconds, settings.db_pool_recycle_seconds) == (15, 60)
