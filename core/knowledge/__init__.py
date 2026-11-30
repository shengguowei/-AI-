"""知识库（RAG）域：多租户隔离、切块、向量检索与问答。

模块地图（依据 知识库模块/00_多租户隔离RAG可行方案.md §7）：

- `chunker`   解析 / 规范化 / 按标题切块（heading_path 进引用）
- `embedding` embedding 出口：HubEmbedder（OpenAI 兼容 /embeddings）与
              HashingEmbedder（确定性词哈希，仅供开发 / CI / 演示）
- `index`     向量检索：kb_chunk 里 float32 BLOB 的精确余弦，numpy 可选加速
- `repo`      TenantScope——**所有** kb 表查询的唯一入口（G2：构造闸门）
- `service`   入库管线与状态机（pending→parsing→chunking→embedding→ready）
- `search`    检索 + G3 逐条租户断言 + 引用组装 + 可选生成

隔离的四道闸门分布：G1 在 `apps/api/deps.py::get_tenant_scope`（解析），
G2 在本包 `repo.py`（构造），G3 在本包 `search.py`（断言），G4 在
`apps/api/routers/knowledge.py::to_public`（序列化）。
"""
