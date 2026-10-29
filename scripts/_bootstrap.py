"""脚本共用引导：引擎 → 建表 → 适配器 → 模块注册。"""

from __future__ import annotations

from core.config import get_settings
from core.db.init import create_all
from core.db.session import init_engine
from mock.adapters.mock_all import register_mock_adapters


def boot(seed_if_empty: bool = False) -> None:
    settings = get_settings()
    init_engine(settings.database_url)
    create_all()
    if settings.adapter_mode == "mock":
        register_mock_adapters()
    import modules  # noqa: F401

    if seed_if_empty:
        from sqlalchemy import func, select

        from core.clock import DbClock
        from core.db.models import Warehouse
        from core.db.session import get_session
        from mock.world import loader

        with get_session() as session:
            count = session.execute(select(func.count(Warehouse.id))).scalar_one()
        if count == 0:
            with get_session() as session:
                loader.seed(session, DbClock(session))
                session.commit()
