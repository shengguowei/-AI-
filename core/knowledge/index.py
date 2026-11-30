"""向量检索：kb_chunk 里 float32 BLOB 的精确余弦，numpy 可选加速。

P0 的检索路径与生产形态的差距要摆在明面上：
- 这里的实现是**精确暴力检索**（全量算余弦再取 top-k），不是近似索引。
  PG 上的 pgvector + HNSW 属于 P2；换库时只动本文件与 embedding 列类型，
  `search()` 的签名与返回不变——这也是方案 §5 把 VectorIndex 定义成协议的原因。
- numpy 有就用分批矩阵乘（5 万块 × 1024 维 ≈ 分批后每次只常驻 4096 行）；
  没有就用纯 Python 逐块点积，慢一个数量级。float32 与 float64 的累加
  顺序不同，两条路径的分数**不可能逐位一致**，但 round 到 6 位小数后
  一致（检索分数只保留 6 位），top-k 集合因此稳定。所以规模
  上限收紧到 `RAG_MAX_CHUNKS_NO_NUMPY`（默认 3000），超过直接 503，
  **不静默变慢，更不静默降级到关键词**。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.config import Settings
from core.errors import rag_scale_exceeded, tenant_violation
from core.knowledge.embedding import deserialize_vector
from core.knowledge.repo import TenantScope

try:  # numpy 是 .[rag] extra 的内容，缺了走纯 Python 路径
    import numpy as _np
except ImportError:  # pragma: no cover - CI 与演示环境可能未装
    _np = None

_BATCH = 4096  # numpy 分批大小：4096 × 1024 × 8B ≈ 33MB，内存与速度的平衡点


@dataclass(frozen=True)
class Hit:
    """检索命中。G3 断言通过之后才允许构造（tenant_id 由构造方负责核对）。"""

    chunk_id: str
    document_id: str
    tenant_id: str
    seq: int
    title: str
    heading_path: str | None
    text: str
    score: float


def _cosine(a: list[float], b: list[float]) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b, strict=False):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / math.sqrt(na * nb)


def search(
    session: Session,
    scope: TenantScope,
    query_vector: list[float],
    *,
    settings: Settings,
    k: int,
    store_keys: frozenset[str] | None = None,
) -> list[Hit]:
    """按余弦相似度取 top-k。G3 断言在这里做：结果里任何一行的 tenant_id
    不等于请求租户，抛 500 并由路由层留审计——**不返回任何片段**。"""
    stmt = scope.ready_chunks_stmt(store_keys=store_keys)
    limit = settings.rag_max_chunks if _np is not None else settings.rag_max_chunks_no_numpy
    # 总量先用 count 判：count 走索引很快；超限直接拒绝，而不是把 5 万行
    # 拉出来算到一半才 503——那种失败会让用户以为检索坏了，其实只是规模到了。
    total = session.execute(stmt.with_only_columns(func.count()).order_by(None)).scalar_one()
    if int(total) > limit:
        raise rag_scale_exceeded(limit, chunks=int(total))

    rows = session.execute(stmt).all()
    # G3（后置断言）：逐条核对租户——对**全部候选行**，不是只对最终返回的
    # top-k。只查返回的 k 条等于"被污染的候选池只要把外来行排到 k 名之外
    # 就能静默通过"；断言被击穿说明 G2 已经失效，宁可 500 也不能让别人的
    # 片段在任何位置参与排序。
    for row in rows:
        if row[0].tenant_id != scope.tenant_id:
            raise tenant_violation(
                expected=scope.tenant_id,
                actual=row[0].tenant_id,
                chunk_id=row[0].id,
            )
    hits: list[Hit] = []
    if _np is not None and rows:
        query_arr = _np.asarray(query_vector, dtype=_np.float32)
        qnorm = float(_np.linalg.norm(query_arr)) or 1.0
        for start in range(0, len(rows), _BATCH):
            batch = rows[start : start + _BATCH]
            matrix = _np.asarray([deserialize_vector(row[0].embedding or b"") for row in batch], dtype=_np.float32)
            norms = _np.linalg.norm(matrix, axis=1)
            norms[norms == 0.0] = 1.0
            sims = (matrix @ query_arr) / (norms * qnorm)
            hits.extend((row, float(score)) for row, score in zip(batch, sims, strict=False))
    else:
        for row in rows:
            chunk_row = row[0]
            blob = chunk_row.embedding or b""
            if not blob:
                continue
            hits.append((row, _cosine(query_vector, deserialize_vector(blob))))

    hits.sort(key=lambda item: item[1], reverse=True)
    top: list[Hit] = []
    for row, score in hits[: max(k, 0)]:
        chunk_row, title = row
        top.append(
            Hit(
                chunk_id=chunk_row.id,
                document_id=chunk_row.document_id,
                tenant_id=chunk_row.tenant_id,
                seq=chunk_row.seq,
                title=title,
                heading_path=chunk_row.heading_path,
                text=chunk_row.text,
                score=round(float(score), 6),
            )
        )
    return top


def merge_adjacent(hits: list[Hit]) -> list[Hit]:
    """同一文档相邻 seq 的命中合并成一段（方案 §6.2）。

    分数取合并组的最高值——合并是为了上下文可读，不是为了重排序。
    合并后顺序按分数不变，名次引用仍然指得回原文位置。
    """
    if not hits:
        return []
    merged: list[Hit] = []
    by_key: dict[tuple[str, int], int] = {}
    for hit in hits:
        key = (hit.document_id, hit.seq)
        prev_key = (hit.document_id, hit.seq - 1)
        if prev_key in by_key:
            idx = by_key[prev_key]
            base = merged[idx]
            merged[idx] = Hit(
                chunk_id=base.chunk_id,
                document_id=base.document_id,
                tenant_id=base.tenant_id,
                seq=base.seq,
                title=base.title,
                heading_path=base.heading_path,
                text=f"{base.text}\n{hit.text}",
                score=base.score,
            )
            by_key[key] = idx
        else:
            by_key[key] = len(merged)
            merged.append(hit)
    return merged


def context_blocks(hits: list[Hit], budget_tokens: int) -> tuple[list[Hit], bool]:
    """按名次装填上下文预算，返回（入选块，是否截断）。

    预算按"名次优先"而不是"分数均分"：靠前的命中通常信息密度更高，
    砍掉第 1 名的后半段比砍掉第 5 名整段更伤回答质量。
    token 用粗估（中文按字、英文按 4 字符一词），与 chunker 的口径一致。
    """
    used = 0
    kept: list[Hit] = []
    for hit in hits:
        cost = estimate_tokens(hit.text)
        if used + cost > budget_tokens and kept:
            return kept, True
        kept.append(hit)
        used += cost
    return kept, False


def estimate_tokens(text: str) -> int:
    """粗估 token：CJK 字符 1 字 ≈ 1 token，拉丁连续串按 4 字符 1 token。
    只用于预算分配，不参与计费——计费在中台账本上，两套口径不能混。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, cjk + other // 4)
