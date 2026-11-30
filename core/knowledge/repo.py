"""TenantScope：知识库所有查询的唯一入口（隔离四道闸门之 G2·构造）。

规则只有一条，但必须写死在类型系统够不着的地方：**任何针对 kb_* 表的
select 都必须从 TenantScope 出发**。直接 `select(KbChunk)` 写出来的语句
没有租户谓词，SQLite 没有 RLS，开发环境跑起来一切正常——直到生产库里有
第二个租户的那天。

检测不是靠自觉：`scripts/lint_tenant.py` 扫描本包与 knowledge 路由，
函数体内出现 `select(Kb` 而没有 `scope` / `tenant` 字样即失败；交叉矩阵
测试（tests/test_knowledge_tenant.py）从行为上再兜一层。G2 失效的表现
是这两处红，不是某天用户投诉看到了别人的文档。

`tenant_id` 全部存 `kb_tenant.code`（"default" / "TN-0001"），原因见
models.py 知识库域的段落注释。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from core.db.models import (
    KbChunk,
    KbDocument,
    KbIngestJob,
    KbQueryLog,
    KbTenant,
    KbTenantUser,
)

# 软删谓词只出现一次：检索、列表、详情三处对"删除"的理解必须完全一致。
_READY_FILTER = (
    KbDocument.status == "ready",
    KbDocument.deleted_at.is_(None),
)


class TenantScope:
    """绑定租户的查询构造器。持有的 tenant_id 不可变——中途换租户的需求
    应该重新走 G1 解析（换一次请求），而不是在对象上改字段。"""

    __slots__ = ("tenant_id",)

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id

    # ---- 文档 ----------------------------------------------------------

    def documents_stmt(
        self,
        *,
        status: str | None = None,
        keyword: str | None = None,
        include_deleted: bool = False,
    ) -> Select:
        stmt = select(KbDocument).where(KbDocument.tenant_id == self.tenant_id)
        if not include_deleted:
            stmt = stmt.where(KbDocument.deleted_at.is_(None))
        if status:
            stmt = stmt.where(KbDocument.status == status)
        if keyword:
            stmt = stmt.where(KbDocument.title.ilike(f"%{keyword}%"))
        # 主键兜底：时间并列（批量导入、同一秒重传）时翻页不重不漏（test_order_tiebreak 静态检查）
        return stmt.order_by(KbDocument.created_at.desc(), KbDocument.id.desc())

    def count_documents(self, session: Session, *, include_deleted: bool = False) -> int:
        stmt = select(func.count()).select_from(KbDocument).where(KbDocument.tenant_id == self.tenant_id)
        if not include_deleted:
            stmt = stmt.where(KbDocument.deleted_at.is_(None))
        return int(session.execute(stmt).scalar_one())

    def document(self, session: Session, document_id: str, *, include_deleted: bool = False) -> KbDocument | None:
        """单文档。返回 None（而不是抛 403）由路由统一映射 404——跨租户
        与不存在共用一个响应，防存在性探测（方案 §10）。"""
        stmt = select(KbDocument).where(
            KbDocument.tenant_id == self.tenant_id,
            KbDocument.id == document_id,
        )
        if not include_deleted:
            stmt = stmt.where(KbDocument.deleted_at.is_(None))
        return session.execute(stmt.limit(1)).scalar_one_or_none()

    def find_by_hash(self, session: Session, content_hash: str) -> KbDocument | None:
        """幂等去重的查找。**故意含软删行**：软删后重传同一份内容要原位
        恢复，而不是撞 (tenant_id, content_hash) 唯一键报 409。"""
        return session.execute(
            select(KbDocument).where(
                KbDocument.tenant_id == self.tenant_id,
                KbDocument.content_hash == content_hash,
            )
        ).scalar_one_or_none()

    # ---- 检索底料 ------------------------------------------------------

    def ready_chunks_stmt(self, *, store_keys: frozenset[str] | None = None) -> Select:
        """检索候选：ready 且未软删的文档的 chunk。

        store_keys 语义沿用 ShopScope：None 不限，空集显式全拒（返回空，
        由调用方走 insufficient_context，而不是报错——"没有可见店铺的
        人提问"是合法状态，只是答案为空）。
        """
        stmt = (
            select(KbChunk, KbDocument.title)
            .join(KbDocument, KbChunk.document_id == KbDocument.id)
            .where(
                KbChunk.tenant_id == self.tenant_id,
                *_READY_FILTER,
            )
        )
        if store_keys is not None:
            if not store_keys:
                return stmt.where(sql_false())
            stmt = stmt.where(KbDocument.store_key.in_(store_keys))
        return stmt

    def chunk_count(self, session: Session) -> int:
        """本租户 chunk 总量（含未 ready 的，用于规模上限判定：入库也会
        撞上限，不能只看 ready——超限要发生在写入前，而不是检索时）。"""
        return int(
            session.execute(
                select(func.count())
                .select_from(KbChunk)
                .where(KbChunk.tenant_id == self.tenant_id)
            ).scalar_one()
        )

    def chunks_of(self, session: Session, document_id: str) -> list[KbChunk]:
        return list(
            session.execute(
                select(KbChunk)
                .where(KbChunk.tenant_id == self.tenant_id, KbChunk.document_id == document_id)
                .order_by(KbChunk.seq)
            ).scalars()
        )

    # ---- 任务与审计 ----------------------------------------------------

    def jobs_of(self, session: Session, document_id: str) -> list[KbIngestJob]:
        return list(
            session.execute(
                select(KbIngestJob)
                .where(KbIngestJob.tenant_id == self.tenant_id, KbIngestJob.document_id == document_id)
                .order_by(KbIngestJob.created_at.desc(), KbIngestJob.id.desc())
            ).scalars()
        )

    def running_job(self, session: Session, document_id: str) -> KbIngestJob | None:
        """同文档同一时刻只允许一个进行中的任务（stage 未终态）。"""
        return session.execute(
            select(KbIngestJob)
            .where(
                KbIngestJob.tenant_id == self.tenant_id,
                KbIngestJob.document_id == document_id,
                KbIngestJob.stage.in_(("pending", "parsing", "chunking", "embedding")),
            )
            .limit(1)
        ).scalar_one_or_none()

    def log_query(self, session: Session, row: dict[str, Any]) -> KbQueryLog:
        entry = KbQueryLog(id=_new_id(), tenant_id=self.tenant_id, **row)
        session.add(entry)
        return entry

    # ---- 租户与成员（仅 admin / G1 使用） ------------------------------

    @staticmethod
    def tenant_by_code(session: Session, code: str) -> KbTenant | None:
        return session.execute(select(KbTenant).where(KbTenant.code == code)).scalar_one_or_none()

    @staticmethod
    def list_tenants(session: Session) -> list[KbTenant]:
        return list(session.execute(select(KbTenant).order_by(KbTenant.created_at, KbTenant.id)).scalars())

    @staticmethod
    def membership(session: Session, tenant_id: str, user_id: str) -> KbTenantUser | None:
        return session.execute(
            select(KbTenantUser).where(
                KbTenantUser.tenant_id == tenant_id,
                KbTenantUser.user_id == user_id,
            )
        ).scalar_one_or_none()

    @staticmethod
    def memberships_of_user(session: Session, user_id: str) -> list[KbTenantUser]:
        return list(
            session.execute(select(KbTenantUser).where(KbTenantUser.user_id == user_id)).scalars()
        )


def _new_id() -> str:
    from core.ids import ulid

    return ulid()


def sql_false():
    """显式恒假谓词（空集全拒）。SQLAlchemy 的 false() 方言兼容写法。"""
    from sqlalchemy import false

    return false()


def now(clock: Any) -> datetime:
    return clock.now()
