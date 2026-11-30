"""检索链路：问题向量 → 精确余弦 top-k → G3 断言 → 去重合并 → 引用 → 可选生成。

检索为空**不调用 LLM**（方案 §6.3）：省一次费用是小事，主要是避免模型
在零上下文时凭空编造——"编得像模像样"比"答不出来"对知识库产品的伤害
大得多，前者用户发现不了。

生成走既有 `get_llm`（NullLLM 时返回 fallback 文本，业务侧已有约定：
LLM 未配置是"降级"而不是"故障"，所以 generate=True 但服务未配置不算
错误，答案回落为片段摘录）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from core.config import Settings
from core.errors import ApiError, invalid_argument
from core.knowledge import index
from core.knowledge.embedding import Embedder
from core.knowledge.repo import TenantScope


@dataclass(frozen=True)
class QueryOutcome:
    """检索结果。`insufficient_context` 为 True 时 answer/citations 均为空，
    调用方据此不渲染"基于知识库的回答"。"""

    question: str
    hits: list[index.Hit]
    citations: list[dict[str, Any]]
    context: list[index.Hit]
    truncated: bool
    answer: str | None
    answer_model: str | None
    generated: bool
    insufficient_context: bool
    latency_ms: int
    top_score: float | None


def query(
    session: Session,
    scope: TenantScope,
    *,
    question: str,
    settings: Settings,
    embedder: Embedder,
    actor: str,
    clock: Any,
    store_keys: frozenset[str] | None = None,
    top_k: int | None = None,
    generate: bool = False,
    llm_factory: Any = None,
) -> QueryOutcome:
    started = time.perf_counter()
    question = question.strip()
    if not question:
        raise invalid_argument("问题不能为空")

    query_vector = embedder.embed_query(question)
    if len(query_vector) != settings.rag_embed_dims:
        # 运行期不该出现（启动期已断言），但 embedder 是可注入的（测试），
        # 维度不符时宁可显式失败，也不能让余弦算出一个错误的分数。
        raise invalid_argument(
            "问题向量维度与配置不符",
            expected=settings.rag_embed_dims,
            actual=len(query_vector),
        )

    k = top_k if top_k and top_k > 0 else settings.rag_top_k
    try:
        hits = index.search(
            session,
            scope,
            query_vector,
            settings=settings,
            k=max(k, 1),
            store_keys=store_keys,
        )
    except ApiError as exc:
        if exc.code != "WH-500-TENANT_VIOLATION":
            raise
        # G3 被击穿：先把这条查询按 blocked 落进 kb_query_log（生产上这个
        # 计数应为恒 0，非零即告警），再把 500 抛给调用方。必须先落再抛——
        # 路由层对 500 只记 trace，拿不到 hits 内容。
        scope.log_query(
            session,
            {
                "actor": actor,
                "question": question[:2000],
                "hits": None,
                "top_score": None,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "blocked": True,
                "answer_model": None,
                "created_at": clock.now(),
            },
        )
        # 立刻提交：middleware 对 5xx 一律 rollback（deps.finalize_request），
        # 不 commit 的话这条审计行会跟 500 一起被回滚——告警的数据源永远是
        # 空的，G3 击穿成了"只报错不留痕"。查询路径在这一点上没有其他
        # 未提交写入，提前提交不会把半截业务数据放出去。
        session.commit()
        raise

    merged = index.merge_adjacent(hits)
    # 相似度下限：低于阈值的命中直接丢弃。没有这条，任何问题都能从库里
    # 召回"最不相关的 top-k"充当上下文——模型拿垃圾上下文生成的不是
    # "不知道"，是"一本正经的胡说"。全被滤掉时走 insufficient_context。
    relevant = [hit for hit in merged if hit.score >= settings.rag_min_score]
    citations = [
        {
            "document_id": hit.document_id,
            "chunk_id": hit.chunk_id,
            "title": hit.title,
            "heading_path": hit.heading_path,
            "seq": hit.seq,
            "score": hit.score,
        }
        for hit in relevant
    ]

    answer: str | None = None
    answer_model: str | None = None
    generated = False
    truncated = False
    insufficient = not relevant

    if not insufficient and generate:
        context, truncated = index.context_blocks(relevant, settings.rag_context_budget)
        answer, answer_model, generated = _generate(
            question, context, settings=settings, llm_factory=llm_factory
        )

    latency_ms = int((time.perf_counter() - started) * 1000)
    top_score = relevant[0].score if relevant else None
    scope.log_query(
        session,
        {
            "actor": actor,
            "question": question[:2000],
            "hits": citations,
            "top_score": top_score,
            "latency_ms": latency_ms,
            "blocked": False,
            "answer_model": answer_model,
            "created_at": clock.now(),
        },
    )
    return QueryOutcome(
        question=question,
        hits=relevant,
        citations=citations,
        context=relevant,
        truncated=truncated,
        answer=answer,
        answer_model=answer_model,
        generated=generated,
        insufficient_context=insufficient,
        latency_ms=latency_ms,
        top_score=top_score,
    )


def _generate(question: str, context: list[index.Hit], *, settings: Settings,
              llm_factory: Any) -> tuple[str | None, str | None, bool]:
    """组装上下文并生成。system prompt 写死"只依据片段回答"——检索增强
    生成的价值全在这一句约束上，写成可配置等于邀请别人把它关掉。"""
    blocks = []
    for i, hit in enumerate(context, start=1):
        heading = f"（{hit.heading_path}）" if hit.heading_path else ""
        blocks.append(f"[{i}] {hit.title}{heading}\n{hit.text}")
    user = "以下是知识库片段：\n\n" + "\n\n".join(blocks) + f"\n\n问题：{question}"

    fallback = "（生成服务未配置）以下是检索到的知识库片段，请直接查看引用列表。"
    if llm_factory is None:
        from core.agents.llm import get_llm

        llm_factory = get_llm
    llm = llm_factory(settings)
    result = llm.complete(
        "你是跨境电商运营知识库的问答助手。只依据给定的片段回答，"
        "无法从片段中得出答案就明确说不知道。回答末尾列出用到的片段编号，"
        "格式如：引用 [1][3]。",
        user,
        fallback,
    )
    return result.text, result.model, True
