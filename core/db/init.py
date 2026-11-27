"""建表与视图初始化。可重复执行（幂等）。"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

from core.db import models  # noqa: F401 - 触发模型注册
from core.db.models import VIEW_INVENTORY_POSITION_BODY
from core.db.session import Base, get_engine


def view_ddl(engine: Engine) -> str:
    """按方言挑视图 DDL。

    SQLite 认 `IF NOT EXISTS`（它没有 `OR REPLACE`），PostgreSQL 反过来。
    两句话只差几个词，但写错就是启动即失败，所以在同一处收口。
    """
    if engine.dialect.name == "postgresql":
        return "CREATE OR REPLACE VIEW v_inventory_position AS" + VIEW_INVENTORY_POSITION_BODY
    return "CREATE VIEW IF NOT EXISTS v_inventory_position AS" + VIEW_INVENTORY_POSITION_BODY


def create_all() -> None:
    engine = get_engine()
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text(view_ddl(engine)))


def drop_all() -> None:
    engine = get_engine()
    with engine.begin() as connection:
        connection.execute(text("DROP VIEW IF EXISTS v_inventory_position"))
    Base.metadata.drop_all(engine)
