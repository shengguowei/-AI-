"""建表与视图初始化。可重复执行（幂等）。"""

from __future__ import annotations

from sqlalchemy import text

from core.db import models  # noqa: F401 - 触发模型注册
from core.db.models import VIEW_INVENTORY_POSITION
from core.db.session import Base, get_engine


def create_all() -> None:
    engine = get_engine()
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text(VIEW_INVENTORY_POSITION))


def drop_all() -> None:
    engine = get_engine()
    with engine.begin() as connection:
        connection.execute(text("DROP VIEW IF EXISTS v_inventory_position"))
    Base.metadata.drop_all(engine)
