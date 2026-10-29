"""制度检索（BM25，纯 Python）。

选它的理由：制度只有十几篇，向量库会破坏"零依赖启动"，而全文塞提示词又无法溯源到段落。
返回必须带 doc_code / version / section，答案才能被审计。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select

from core.db.models import PolicyChunk, PolicyDoc
from core.tools.spec import SourceMeta, ToolContext

_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]")


def tokenize(text: str) -> list[str]:
    return [token.lower() for token in _TOKEN_RE.findall(text or "")]


@dataclass
class _Doc:
    chunk_id: str
    doc_code: str
    version: str
    section: str
    content: str
    tokens: Counter


class Bm25Index:
    def __init__(self, docs: list[_Doc], k1: float = 1.5, b: float = 0.75) -> None:
        self.docs = docs
        self.k1 = k1
        self.b = b
        self.avg_len = sum(sum(doc.tokens.values()) for doc in docs) / max(len(docs), 1)
        df: Counter = Counter()
        for doc in docs:
            for token in doc.tokens:
                df[token] += 1
        self.idf = {
            token: math.log(1 + (len(docs) - freq + 0.5) / (freq + 0.5)) for token, freq in df.items()
        }

    def search(self, query: str, top_k: int = 5) -> list[dict]:
        terms = tokenize(query)
        scored: list[tuple[float, _Doc]] = []
        for doc in self.docs:
            length = sum(doc.tokens.values()) or 1
            score = 0.0
            for term in terms:
                freq = doc.tokens.get(term, 0)
                if not freq:
                    continue
                numerator = freq * (self.k1 + 1)
                denominator = freq + self.k1 * (1 - self.b + self.b * length / (self.avg_len or 1))
                score += self.idf.get(term, 0.0) * numerator / denominator
            if score > 0:
                scored.append((score, doc))
        scored.sort(key=lambda item: -item[0])
        return [
            {
                "doc_code": doc.doc_code,
                "version": doc.version,
                "section": doc.section,
                "text": doc.content,
                "chunk_id": doc.chunk_id,
                "score": round(score, 4),
            }
            for score, doc in scored[:top_k]
        ]


def build_index(ctx: ToolContext) -> Bm25Index:
    rows = ctx.session.execute(
        select(PolicyChunk, PolicyDoc)
        .join(PolicyDoc, PolicyDoc.id == PolicyChunk.doc_id)
        .where((PolicyDoc.effective_from <= ctx.clock.today()) | (PolicyDoc.effective_from.is_(None)))
    ).all()
    docs = [
        _Doc(
            chunk_id=chunk.id,
            doc_code=doc.doc_code,
            version=doc.version,
            section=chunk.section or "",
            content=chunk.content,
            tokens=Counter(tokenize(chunk.content)),
        )
        for chunk, doc in rows
    ]
    return Bm25Index(docs)


def search_policy(ctx: ToolContext, query: str, top_k: int = 3) -> tuple[list[dict], SourceMeta]:
    index = build_index(ctx)
    results = index.search(query, top_k)
    from core.domain import snapshot as snapshot_service

    return (
        results,
        SourceMeta(
            source_system="policy:local",
            snapshot_version=snapshot_service.current_version(ctx.session),
            as_of=ctx.clock.now(),
            quality_flag="ok" if results else "missing",
        ),
    )


def seed_policy(session, docs: list[dict]) -> None:
    """种子制度文档（seed 脚本调用）。docs: [{doc_code,title,version,effective_from,chunks:[{section,content}]}]"""
    from core.ids import ulid

    for doc in docs:
        exists = session.execute(
            select(PolicyDoc).where(PolicyDoc.doc_code == doc["doc_code"], PolicyDoc.version == doc["version"])
        ).scalar_one_or_none()
        if exists:
            continue
        doc_id = ulid()
        session.add(
            PolicyDoc(
                id=doc_id,
                doc_code=doc["doc_code"],
                title=doc["title"],
                version=doc["version"],
                effective_from=date.fromisoformat(doc["effective_from"]),
                uri=doc.get("uri"),
                checksum=None,
                created_at=ctx_now(),
            )
        )
        # 无 relationship 时 SQLAlchemy 不保证插入顺序，先落父行再落子行，避免 FK 失败
        session.flush()
        for seq, chunk in enumerate(doc["chunks"], start=1):
            session.add(
                PolicyChunk(
                    id=ulid(),
                    doc_id=doc_id,
                    seq=seq,
                    section=chunk.get("section"),
                    content=chunk["content"],
                    tokens=len(tokenize(chunk["content"])),
                    created_at=ctx_now(),
                )
            )


def ctx_now():
    from datetime import UTC, datetime

    return datetime.now(UTC)
