"""轻量迁移器：让「已有库」能跟上代码，而不是只能删库重来。

为什么不用 Alembic：
- 本项目的表结构由 DDL 文档 + create_all 双轨维护，引入 Alembic 需要先把
  全部 36 张表 autogenerate 成初始版本，收益小、风险大；
- 但**绝不能**只靠 create_all——它只建缺失的表，不会给已有表加列。
  真实事故：给 agent_run 加了 created_at，新库正常，老库直接 500。

所以这里做两件事：
1. 用反射对比「代码期望的表/列」与「库里实际有的」，把缺的列补上；
2. 把每一步记进 schema_migration，可审计、可重复执行。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from core.db.models import SchemaMigration
from core.ids import ulid

log = logging.getLogger("wh.migrate")

# (版本号, 说明, 需要存在的列清单) —— 列不存在就 ALTER TABLE ADD COLUMN
COLUMN_PATCHES: list[tuple[str, str, list[tuple[str, str, str]]]] = [
    (
        "2026.10.29-obs",
        "可观测性与人工修订：agent_run 增加墙钟时间",
        [
            # (表, 列, 类型)
            ("agent_run", "created_at", "TIMESTAMP"),
        ],
    ),
    (
        "2026.10.29-obs2",
        "output_revision 增加墙钟时间（指标窗口不能用业务时钟）",
        [
            ("output_revision", "recorded_at", "TIMESTAMP"),
        ],
    ),
    (
        "2026.10.31-ticket-priority",
        "客服工单优先级提列：task_ticket 增加 priority（原先只存在 payload 里，无法在 SQL 侧过滤）",
        [
            ("task_ticket", "priority", "VARCHAR(8)"),
        ],
    ),
    (
        "2026.11.02-inbound-qc",
        "入库质检卡点：inbound_order_line 增加 qc_state / qc_cycle（八道卡点的当前状态与轮次）",
        [
            ("inbound_order_line", "qc_state", "VARCHAR(24)"),
            ("inbound_order_line", "qc_cycle", "INTEGER"),
        ],
    ),
    (
        "2026.11.02-ai-governance",
        "AI 治理留痕：agent_run 增加 prompt 版本/指纹、模型与供应商、模型尝试链",
        [
            ("agent_run", "prompt_version", "VARCHAR(32)"),
            ("agent_run", "prompt_digest", "VARCHAR(32)"),
            ("agent_run", "model", "VARCHAR(64)"),
            ("agent_run", "model_provider", "VARCHAR(32)"),
            ("agent_run", "llm_attempts", "JSON"),
        ],
    ),
    (
        "2026.11.02-task-reliability",
        "任务可靠性：agent_run 增加幂等键 / 尝试次数 / 重试上限 / 超时预算 / 取消请求 / 重试来源",
        [
            ("agent_run", "idempotency_key", "VARCHAR(96)"),
            ("agent_run", "attempt_no", "INTEGER"),
            ("agent_run", "max_attempts", "INTEGER"),
            ("agent_run", "timeout_ms", "INTEGER"),
            ("agent_run", "cancel_requested", "BOOLEAN"),
            ("agent_run", "retry_of", "VARCHAR(32)"),
        ],
    ),
    (
        "2026.11.02-model-routing",
        "模型路由与成本治理：agent_run 增加策略来源 / 路由理由 / 本次成本上限",
        [
            ("agent_run", "routing_policy", "VARCHAR(16)"),
            ("agent_run", "routing_reason", "VARCHAR(240)"),
            ("agent_run", "cost_cap_usd", "NUMERIC(12, 6)"),
        ],
    ),
    (
        "2026.11.04-catalog-ops",
        "商品与运营：listing 补 A+ / 五点描述 / 库存同步状态；promotion_plan 补折扣三列",
        [
            ("listing", "a_plus_status", "VARCHAR(16)"),
            ("listing", "description_status", "VARCHAR(16)"),
            ("listing", "sync_status", "VARCHAR(16)"),
            ("listing", "synced_at", "TIMESTAMP"),
            ("promotion_plan", "discount_type", "VARCHAR(8)"),
            ("promotion_plan", "discount_value", "NUMERIC(18, 4)"),
            ("promotion_plan", "discount_price", "NUMERIC(18, 4)"),
        ],
    ),
    (
        "2026.11.11-file-scan-purge",
        "附件治理：app_file 增加扫描结论与物理清理时间（扫描结论必须可见，没扫不能显示成已扫）",
        [
            ("app_file", "scan_status", "VARCHAR(16)"),
            ("app_file", "scan_detail", "VARCHAR(200)"),
            ("app_file", "purged_at", "TIMESTAMP"),
        ],
    ),
    (
        "2026.11.11-stock-writes",
        "库存写单据与审计防篡改链：新增盘点/调拨/报损四张表（由 create_all 建），action_log 增加链列",
        [
            # 两列一起加：只加 entry_hash 而不加 prev_hash 的话，链只能校验"内容对不对"，
            # 校验不了"中间有没有被删掉一行"——而删一行恰恰是最省事的篡改方式。
            ("action_log", "prev_hash", "VARCHAR(64)"),
            ("action_log", "entry_hash", "VARCHAR(64)"),
        ],
    ),
]


# 索引单独一张清单：create_all 只给「新建的表」建索引，老库不会自动补。
# 语句里带 IF NOT EXISTS，因此可以反复执行，不需要额外的版本判断。
INDEX_PATCHES: list[tuple[str, str]] = [
    ("ix_action_status_created", "CREATE INDEX IF NOT EXISTS ix_action_status_created ON action_request (status, created_at)"),
    ("ix_return_created", "CREATE INDEX IF NOT EXISTS ix_return_created ON return_case (created_at)"),
    ("ix_disc_detected", "CREATE INDEX IF NOT EXISTS ix_disc_detected ON discrepancy_case (detected_at)"),
    ("ix_tool_run", "CREATE INDEX IF NOT EXISTS ix_tool_run ON tool_call (run_id, seq)"),
    ("ix_run_created", "CREATE INDEX IF NOT EXISTS ix_run_created ON agent_run (created_at)"),
    # 幂等查询每次提交都要命中，没有索引时它随运行记录增长线性变慢
    (
        "ix_run_idem",
        "CREATE INDEX IF NOT EXISTS ix_run_idem ON agent_run (idempotency_key, created_at)",
    ),
    # 孤儿回收与"卡住的任务"筛选都按 (status, started_at) 走
    (
        "ix_run_status_started",
        "CREATE INDEX IF NOT EXISTS ix_run_status_started ON agent_run (status, started_at)",
    ),
    ("ix_span_started", "CREATE INDEX IF NOT EXISTS ix_span_started ON trace_span (started_at)"),
    ("ix_ticket_type_priority", "CREATE INDEX IF NOT EXISTS ix_ticket_type_priority ON task_ticket (type, priority)"),
    # 物理清理每次都要筛"软删了、还没清、且超过保留期"，没有索引时随附件数线性变慢
    (
        "ix_file_purge",
        "CREATE INDEX IF NOT EXISTS ix_file_purge ON app_file (deleted_at, purged_at)",
    ),
]


def _existing_columns(engine: Engine, table: str) -> set[str]:
    inspector = inspect(engine)
    if table not in inspector.get_table_names():
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def _applied_versions(session: Session) -> set[str]:
    try:
        rows = session.execute(text("SELECT version FROM schema_migration")).all()
        return {row[0] for row in rows}
    except Exception:  # noqa: BLE001 - 表还不存在说明是全新库
        return set()


def _record(session: Session, version: str, description: str, applied: list[str]) -> None:
    existing = session.query(SchemaMigration).filter(SchemaMigration.version == version).one_or_none()
    if existing is None:
        session.add(
            SchemaMigration(
                id=ulid(),
                version=version,
                description=f"{description}（{', '.join(applied)}）"[:200] if applied else description,
                applied_at=datetime.now(UTC),
            )
        )
    session.commit()


def apply_migrations(engine: Engine, session: Session) -> dict[str, Any]:
    """返回 {applied: [...], skipped: [...]}，启动日志里会打出来。"""
    applied_versions = _applied_versions(session)
    added: list[str] = []
    skipped: list[str] = []

    for version, description, patches in COLUMN_PATCHES:
        changed: list[str] = []
        for table, column, ddl_type in patches:
            columns = _existing_columns(engine, table)
            if not columns:
                # 表都不存在：create_all 已经处理，这里不重复建
                continue
            if column in columns:
                continue
            session.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
            session.commit()
            changed.append(f"{table}.{column}")
            added.append(f"{table}.{column}")
            log.warning("迁移补列：%s.%s (%s)", table, column, version)

        if version in applied_versions and not changed:
            skipped.append(version)
        else:
            _record(session, version, description, changed)

    # 补列之后要回填，否则老数据在指标窗口里是「不存在」的：
    # created_at 为 NULL 的行会被 coalesce 到业务时钟时间，时间旅行后就落到窗口外。
    created_indexes = _ensure_indexes(session)
    if created_indexes:
        log.warning("补建索引：%s", ", ".join(created_indexes))

    backfilled = _backfill_null_wall_clock(session)
    if backfilled:
        log.warning("回填墙钟时间 %s 行", backfilled)

    backfilled_priority = _backfill_ticket_priority(session)
    if backfilled_priority:
        log.warning("回填工单优先级 %s 行", backfilled_priority)

    backfilled_qc = _backfill_inbound_qc_state(session)
    if backfilled_qc:
        log.warning("回填入库行质检状态 %s 行", backfilled_qc)

    return {
        "applied": added,
        "skipped": skipped,
        "backfilled": backfilled + backfilled_priority + backfilled_qc,
        "indexes": created_indexes,
    }


def _ensure_indexes(session: Session) -> list[str]:
    """给老库补索引。语句都是 IF NOT EXISTS，执行失败只跳过不阻断启动。"""
    created: list[str] = []
    for name, statement in INDEX_PATCHES:
        try:
            session.execute(text(statement))
            session.commit()
            created.append(name)
        except Exception:  # noqa: BLE001 - 表还不存在/方言不支持时跳过
            session.rollback()
    return created


def _backfill_inbound_qc_state(session: Session) -> int:
    """老库补列后回填：存量入库行一律视为「已可售」。

    这是刻意的保守选择：历史行没有卡点记录，若默认成 `pre_ship_qc`，
    系统一启动全部在库库存都会被判成"未过质检"，库存金额与可售量瞬间归零，
    比"少拦一道"严重得多。卡点只对新入库行生效——规则从今天起算，不追溯。
    """
    try:
        result = session.execute(
            text(
                "UPDATE inbound_order_line SET qc_state = 'sellable' WHERE qc_state IS NULL"
            )
        )
        session.commit()
        total = int(result.rowcount or 0)
    except Exception:  # noqa: BLE001 - 表/列还不存在时跳过
        session.rollback()
        total = 0
    try:
        result = session.execute(
            text("UPDATE inbound_order_line SET qc_cycle = 1 WHERE qc_cycle IS NULL")
        )
        session.commit()
        total += int(result.rowcount or 0)
    except Exception:  # noqa: BLE001
        session.rollback()
    return total


def _backfill_ticket_priority(session: Session) -> int:
    """老库加列后把 payload 里的优先级搬到列上。

    用 ORM 逐行读而不是 `UPDATE ... json_extract(payload,'$.priority')`：
    SQLite 的 JSON1 与 MySQL 的 JSON_EXTRACT 写法不同，一条 SQL 只能跑在一个库上，
    而这个项目两种库都要能启动。行数级别是工单表（个位到千位），逐行可接受。

    非法值（历史脏数据、手改过的 payload）一律落 `normal`，不把脏值搬进索引列——
    索引列里出现 "高" 这种值之后，按优先级过滤会永远筛不到它。
    """
    from core.db.models import TaskTicket

    allowed = {"urgent", "high", "normal", "low"}
    rows = session.query(TaskTicket).filter(TaskTicket.priority.is_(None)).all()
    if not rows:
        return 0
    for row in rows:
        value = (row.payload or {}).get("priority")
        row.priority = value if value in allowed else "normal"
    session.commit()
    return len(rows)


def _backfill_null_wall_clock(session: Session) -> int:
    """老库补列后回填。

    agent_run.created_at / output_revision.recorded_at 都是「墙钟」，
    老数据没有就只能拿业务时间顶着——不完美，但比让指标窗口把它们判成不存在要好。
    """
    total = 0
    for statement in (
        "UPDATE agent_run SET created_at = started_at WHERE created_at IS NULL",
        "UPDATE output_revision SET recorded_at = created_at WHERE recorded_at IS NULL",
    ):
        try:
            result = session.execute(text(statement))
            session.commit()
            total += int(result.rowcount or 0)
        except Exception:  # noqa: BLE001 - 表或列还不存在时跳过
            session.rollback()
    return total
