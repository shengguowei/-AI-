"""embedding 出口。两套实现，接口一致，检索侧不感知差异。

- `HubEmbedder`：OpenAI 兼容 `POST /embeddings`。生产路径；走既有 LLM 配置
  （base_url 指向 AI 中台），鉴权与超时语义与 `HttpLLM` 一致。
- `HashingEmbedder`：本地确定性词哈希向量，**仅供开发、CI 与演示**。
  它是词法相似度（字符 bigram + 词 unigram 的特征哈希），不是语义相似度：
  "退货政策"与"退款规则"在它眼里是两段无关文本。模型名固定 `hashing-v1`
  并随 chunk 落库、随检索响应返回——就是要让所有人一眼看出这不是语义检索，
  防止"演示效果还行"被当成生产质量。

为什么 hashing 必须存在：CI、演示环境与绝大多数开发机没有 embedding 服务，
而向量检索链路（切块→嵌入→余弦→引用）每一环都值得测。用确定性哈希而不是
随机向量，同一份语料在任何机器上得到同一批结果，测试才可写、断言才可复现。

维度约定：`RAG_EMBED_DIMS` 启动期校验（方案 §10"向量维度与配置不符"），
运行期不再二次配置——embedder 产出的维度就是配置的维度。
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
from typing import Any, Protocol

from core.config import Settings
from core.errors import rag_unavailable

# 词元：连续的 CJK 字符按单字切（中文没有空格边界），连续的拉丁字母/数字
# 按词切。bigram 取相邻字符对的窗口，把"退货"这类二字词天然编码进去。
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


class Embedder(Protocol):
    model_name: str
    dims: int

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


def serialize_vector(vector: list[float]) -> bytes:
    """float32 little-endian。BLOB 里存的是它，读回来必须逐位一致。"""
    return struct.pack(f"<{len(vector)}f", *vector)


def deserialize_vector(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob[: count * 4]))


class HashingEmbedder:
    """确定性特征哈希向量（dev / CI / 演示专用，见模块 docstring）。

    实现说明：对每个词元做两次独立哈希（桶位 + 符号），累加成稀疏计数
    向量后 L2 归一化。hashlib 而不是内置 hash()——后者每个进程随机盐化，
    同一份文本两次启动得到不同向量，余弦分数漂移，测试断言会随机失败。
    """

    def __init__(self, dims: int) -> None:
        self.dims = dims
        self.model_name = "hashing-v1"

    def _tokens(self, text: str) -> list[str]:
        tokens: list[str] = []
        for raw in text.lower().split():
            if _CJK_RE.search(raw):
                chars = [ch for ch in raw if _CJK_RE.match(ch)]
                tokens.extend(chars)
                tokens.extend(f"{a}{b}" for a, b in zip(chars, chars[1:], strict=False))
            else:
                tokens.extend(_TOKEN_RE.findall(raw))
        return tokens

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dims
        for token in self._tokens(text):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            bucket = int.from_bytes(digest[:4], "little") % self.dims
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[bucket] += sign
        norm = math.sqrt(sum(value * value for value in vec))
        if norm == 0:
            return vec
        return [value / norm for value in vec]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed_one(text)


class HubEmbedder:
    """OpenAI 兼容 /embeddings 客户端。超时/5xx 重试一次（与 HttpLLM 同口径）。

    embedding 是**同步计数型**调用：一次拿不到就没法继续入库，所以这里
    不做"降级返回零向量"——零向量与任何文本余弦都是 0，混进索引就是
    一批永远查不到的哑块，比报错隐蔽得多。
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        dims: int,
        api_key: str | None = None,
        timeout_ms: int = 20000,
        batch: int = 64,
        extra_headers: dict[str, str] | None = None,
        transport: Any | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model_name = model
        self.dims = dims
        self.api_key = api_key or ""
        self.timeout = timeout_ms / 1000
        self.batch = max(int(batch), 1)
        self.extra_headers = dict(extra_headers or {})
        self.transport = transport  # 只给测试注入

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch):
            vectors.extend(self._call(texts[start : start + self.batch]))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        return self._call([text])[0]

    def _call(self, batch: list[str]) -> list[list[float]]:
        import httpx

        payload = {"model": self.model_name, "input": batch}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        headers.update(self.extra_headers)
        last_error = ""
        for _attempt in range(2):  # 1 次重试，只针对超时/连接/5xx
            try:
                with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                    response = client.post(f"{self.base_url}/embeddings", json=payload, headers=headers)
                if response.status_code >= 500:
                    last_error = f"upstream {response.status_code}"
                    continue
                if response.status_code >= 400:
                    raise rag_unavailable(
                        f"embedding 服务返回 {response.status_code}",
                        body=response.text[:200],
                    )
                data = response.json().get("data") or []
                if len(data) != len(batch):
                    raise rag_unavailable(
                        f"embedding 返回条数不符（期望 {len(batch)}，得到 {len(data)}）"
                    )
                vectors = [item["embedding"] for item in data]
                if any(len(vector) != self.dims for vector in vectors):
                    got = {len(vector) for vector in vectors}
                    raise rag_unavailable(
                        f"embedding 维度与 RAG_EMBED_DIMS 不符（期望 {self.dims}，得到 {sorted(got)}）"
                    )
                return vectors
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = type(exc).__name__
                continue
        raise rag_unavailable(f"embedding 服务不可达（{last_error}）")


def build_embedder(settings: Settings) -> Embedder:
    """按配置构造出口。auto：配了 LLM 就走 hub，否则本地 hashing。

    这里**故意不做**"hub 配置了但调用失败就回落 hashing"：生产语义检索
    静默退化成词法哈希，检索质量掉一个档位而日志里毫无痕迹——降级必须
    是显式配置（RAG_EMBED_MODE=hashing），不能是事故的副产品。
    """
    mode = settings.rag_embed_mode
    if mode == "hashing":
        return HashingEmbedder(settings.rag_embed_dims)
    if mode == "hub":
        if not settings.llm_base_url:
            raise rag_unavailable("RAG_EMBED_MODE=hub 但未配置 LLM_BASE_URL")
        return HubEmbedder(
            settings.llm_base_url,
            settings.rag_embed_model,
            settings.rag_embed_dims,
            api_key=settings.llm_api_key,
            timeout_ms=settings.llm_timeout_ms,
            batch=settings.rag_embed_batch,
            extra_headers=settings.llm_extra_headers,
        )
    # auto
    if settings.llm_enabled:
        assert settings.llm_base_url and settings.llm_model  # noqa: S101 - llm_enabled 已保证
        return HubEmbedder(
            settings.llm_base_url,
            settings.rag_embed_model,
            settings.rag_embed_dims,
            api_key=settings.llm_api_key,
            timeout_ms=settings.llm_timeout_ms,
            batch=settings.rag_embed_batch,
            extra_headers=settings.llm_extra_headers,
        )
    return HashingEmbedder(settings.rag_embed_dims)
