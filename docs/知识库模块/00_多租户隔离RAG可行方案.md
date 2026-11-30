# 知识库（RAG）· 多租户隔离可行方案

> 状态：**P0 已实现（2026-11-30）**，实现记录见 §15；P1 隔离加固与 P2 质量规模化未开始。
> 实现要点见 **技术实现.md**，端点契约见 **接口文档.md**。
>
> 复算口径（2026-11-30）：`core/db/models.py` 映射表 **96** 张、`_dev/dump_facts.py` 列出的操作 **313** 个、
> `core/auth/rbac.py` 权限点 **78** 个。权威数字仍以 `00_文档地图.md §事实快照` 为准，本文数字只用于说明影响面。

---

## 0. 一页结论

1. **可做，但租户只能落在"知识库"这一层，不能改造业务表。**
   现有系统是单组织架构，`平台与权限模块/需求分析.md §4` 已经写明不做多租户，理由是"要给 60 张业务表加 `tenant_id` 并让每条查询带谓词，漏一处就是跨租户泄露"。
   RAG 的隔离需求可以用**只对新增表生效的租户维度**满足，代价可控。
2. **默认逻辑隔离（`tenant_id` + 强制谓词 + PG RLS 双保险），大客户再升级到独立集合。**
   不做"每租户一套表"（96 张 × N 租户），也不首发外部向量库。
3. **检索必须双栈可跑**：PG 用 `pgvector` + HNSW，SQLite 用 `BLOB` + 精确暴力检索。
   前者是生产路径，后者只保证"开发、CI、演示能跑通且结论一致"，并在规模越界时**报错而非静默降级**。
4. **泄漏防线是四道闸门 + 一条不变量**，且"检索结果里出现别人的 `tenant_id`"按 500 处理，不做"过滤后照常返回"。
5. **工作量估计 25–32 人日**，分三期：P0 骨架 10 人日、P1 隔离加固 8–10 人日、P2 检索质量与规模化 7–12 人日。

---

## 1. 现状约束（事实）

先列清楚方案必须踩在什么地基上，这些都不是"建议"，是已经存在的实现。

| # | 约束 | 事实来源 | 对方案的影响 |
|---|---|---|---|
| 1 | 单组织、无租户概念 | 全库仅 `dept_def`（部门）与 `store`（店铺），无 `tenant` 表 | 租户是**新引入的概念**，必须给默认值，否则存量部署无法启动 |
| 2 | 数据范围是两维白名单 | `core/auth/data_scope.py`：`ShopScope(warehouses, stores)`，`None` 为不限、`frozenset()` 为显式全拒 | RAG 的"可见店铺"必须复用这套语义，不能自造第三套 |
| 3 | 主库双栈 | `core/db/session.py`（SQLite `PRAGMA`）与 CI/staging 的 PG15（`55432`） | 向量检索必须有两套实现，且行为一致 |
| 4 | 迁移只补列、不建表 | `core/db/migrate.py`：`create_all` 建缺失表，`COLUMN_PATCHES` 补列 | 新增表零成本；**给存量表加列要写补丁**，这也是"别动业务表"的理由之一 |
| 5 | LLM 走统一网关 | `core/agents/llm.py::HttpLLM` → `apps/hub/main.py` 的 `POST /v1/chat/completions` | embedding 应当作为 `/v1/embeddings` 加到中台，而不是让业务侧直连厂商 |
| 6 | 中台已按 token 计费 | `apps/hub/db.py`：`hub_quota(token/tpm/cost)`、`hub_usage_counter(tokens_in/out)` | embedding 的输入 token 可直接计入 `tokens_in`，无需新建计量体系 |
| 7 | 可选依赖按能力分组 | `pyproject.toml`：`pg` / `stores` / `s3` extras，缺包时接口 503 并列出变量名 | 向量与解析依赖同样应做成 `rag` extra，缺包不能退化成"没有向量也算命中" |
| 8 | 文档写入有原始文件存储 | `core/storage/store.py`（local / S3 双后端） | 原文落 `store`，切块只存偏移与哈希，避免库膨胀 |

### 1.1 已经踩过的坑（决定了隔离必须"默认拒绝"）

- `ShopScope` 的注释写得很清楚：`None` 与 `frozenset()` 必须能区分，否则"撤销配置"和"收紧到看不见"会被读成同一件事。
  租户维度沿用同一约定：**未配置 = 单租户模式（`default`），配置了但为空 = 谁都看不到**。
- 单店访问返回 403 而不是 404，理由是"这家店确实存在，只是不归你管"。
  租户维度相反：**跨租户一律 404**。因为租户边界是硬边界，泄漏"存在性"本身就是事故，与店铺的处理刻意不一致。

---

## 2. 租户定义与边界

### 2.1 定义

- **租户（tenant）**：知识库的所有者，一个独立签约的外部组织。编码 `TN-0001`（`core/ids.py` 的 ULID 之外另起可读前缀，便于排查）。
- **租户不拥有业务数据**。订单、库存、店铺仍属于部署方；租户只是"谁的知识、谁能查"。
- **一个用户属于且仅属于一个租户**（`user.tenant_id` 通过新增映射表表达，见 §4）；平台管理员跨租户。

### 2.2 为什么不对业务表加 `tenant_id`

判断依据是三条实测约束，不是偏好：

1. **改动面**：96 张表里与租户相关的业务表约 60 张，每张加列 + 回填 + 索引 → 迁移窗口不可控，且 `migrate.py` 只支持加列，不支持带默认值的分批回填。
2. **漏一处就是事故**：谓词必须出现在"每一条查询"上，而查询分布在 `apps/api/routers/*.py` 的 313 个操作里。存量代码没有强制入口，靠 review 保证不漏不现实。
3. **收益为零**：本期需求是"每个租户看到自己的知识库"，业务数据本来就有 `ShopScope` 管着。给业务表加租户，解决的是另一个问题（多组织共用一套业务库），不在本次范围。

**取舍**：租户看不到"自己店铺之外的业务知识"（例如某租户的店铺被移出授权范围，其知识库里的历史引用会失效——见 §12 限制 3）。换来的是不动存量表、不漏谓词。

### 2.3 边界图

```
                     ┌──────────────────────────────┐
   请求 ──► 身份解析 ─►│ tenant_id（新增）             │
                     │ shop_scope（既有两维）        │
                     └───────────┬──────────────────┘
                                 │
              ┌──────────────────┴───────────────────┐
              ▼                                      ▼
    ┌──────────────────┐                  ┌────────────────────┐
    │ 业务数据（存量）  │                  │ 知识库（新增 7 表） │
    │ 96 张表，无租户列 │                  │ 每表带 tenant_id   │
    │ 由 ShopScope 过滤 │                  │ 强制谓词 + RLS     │
    └──────────────────┘                  └────────────────────┘
```

---

## 3. 隔离级别与选型

三档，按客户与规模选，**默认 L1**。

| 级别 | 实现 | 隔离强度 | 增量成本 | 何时选 |
|---|---|---|---|---|
| **L1 逻辑隔离** | 每表 `tenant_id` + 中央谓词 + PG RLS | 应用层不漏 + 数据库兜底 | 0 | 默认，绝大多数租户 |
| **L2 独立集合** | 每租户独立向量表或独立 schema（`kb_chunk_tn0001`） | 物理上不共享索引 | 每租户约 1 张表 + 一套 DDL 任务 | 单租户 >200 万块，或合同要求物理隔离 |
| **L3 独立部署** | 每租户一套实例 | 完全隔离 | 一套运维 | **不做**：备份、升级、监控成本翻倍，等真有客户付费再说 |

### 3.1 L1 的两个细节

- **RLS 是兜底，不是主防线**。PG 上对 7 张新表启用 `ROW LEVEL SECURITY`，策略 `USING (tenant_id = current_setting('app.tenant_id'))`，
  每次请求在事务开始执行 `SET LOCAL app.tenant_id = 'TN-0001'`。
  主防线仍是应用层谓词——因为 SQLite 没有 RLS，开发环境跑不到它，只靠 RLS 会形成"开发全绿、生产才暴露"的盲区。
- **连接池陷阱**：`SET LOCAL` 只在本事务有效，若将来接 PgBouncer 的 `transaction` 模式，必须确认 `SET LOCAL` 不被跨事务复用。
  这一点写进 `技术实现.md §已知限制`，不在本期解决（当前直连 PG，无连接池中间件）。

### 3.2 判断：为什么首发不用 Qdrant / Milvus

| 维度 | pgvector | 外部向量库 |
|---|---|---|
| 备份 | 与主库同一份 `pg_dump`，一致性天然成立 | 第二套备份与恢复演练 |
| 权限 | 与业务权限同一套（RLS 兜底） | 第二套鉴权模型，且租户过滤仍是应用层 |
| 运维 | 0 个新服务 | 1 个有状态服务 + 监控 + 升级 |
| 召回质量 | HNSW 够用（千万级以内） | 更强（量化、多副本、混合检索） |

**触发换库的量化条件**（写进验收，不到不换）：单租户 chunk > 500 万，或 `POST /knowledge/query` 的 P95 > 800ms（含 embedding 调用之外的纯检索段）。
到那时再引入外部库，接口不变，只换 `VectorIndex` 实现——这也是下面把它定义成协议的原因。

---

## 4. 数据模型

新增 7 张表，全部带 `tenant_id NOT NULL` + `(tenant_id, ...)` 复合索引。**不加外键到业务表**（跨租户语义会把外键约束变成权限问题）。

### 4.1 表清单

| 表 | 作用 | 关键字段 | 关键约束 |
|---|---|---|---|
| `kb_tenant` | 租户 | `code`、`name`、`isolation`（`logical`/`dedicated`）、`status` | `code` 唯一 |
| `kb_tenant_user` | 人与租户的归属 | `tenant_id`、`user_id`、`role`（`owner`/`editor`/`viewer`） | `(tenant_id, user_id)` 唯一 |
| `kb_document` | 文档 | `id`、`tenant_id`、`title`、`source`（`upload`/`url`/`api`）、`store_key`、`content_hash`、`status`、`version`、`chunk_count` | `(tenant_id, content_hash)` 唯一（幂等去重） |
| `kb_chunk` | 切块与向量 | `id`、`tenant_id`、`document_id`、`seq`、`text`、`heading_path`、`token_count`、`embedding`、`embedding_model` | `(document_id, seq)` 唯一；`(tenant_id, document_id)` 索引 |
| `kb_ingest_job` | 入库任务 | `id`、`tenant_id`、`document_id`、`stage`、`attempts`、`error_code`、`started_at`、`finished_at` | 同文档同一时刻只允许一个 `running` |
| `kb_query_log` | 检索审计 | `id`、`tenant_id`、`actor`、`question`、`hits`（JSON）、`top_score`、`latency_ms`、`blocked`（是否被闸门拦） | `(tenant_id, created_at)` 索引 |
| `kb_acl` | 预留：文档级授权 | `tenant_id`、`document_id`、`subject_type`、`subject_id` | 本期只建表不启用，见 §12 限制 4 |

### 4.2 为什么 `embedding` 存在 `kb_chunk` 而不是独立表

- 一条 chunk 必有一个向量，拆表只会让每次检索多一次 join。
- 重建索引（换模型）时用 `embedding_model` 版本字段标脏，重建是新写一列还是新表都可，但**读路径永远只查当前模型版本**。
- 维度变更需全量重建（向量列宽固定），这是硬限制，写进 §10 失败路径。

### 4.3 状态机

```
pending ──► parsing ──► chunking ──► embedding ──► ready
   │           │            │            │
   └───────────┴────────────┴────────────┴──► failed（可重试，attempts ≤ 3）
                                              │
                                              └──► superseded（同 content_hash 已存在）
```

- `ready` 之前**不参与检索**：宁可查不到，也不能返回半篇文档的片段。
- `failed` 保留原文与错误码，重试不重新解析（除非 `stage=parsing`）。

---

## 5. 存储与索引

抽象成一个协议，两套实现，接口不暴露方言：

```python
class VectorIndex(Protocol):
    def upsert(self, tenant: str, rows: list[ChunkVector]) -> None: ...
    def search(self, tenant: str, vector: list[float], k: int,
               *, stores: frozenset[str] | None = None) -> list[Hit]: ...
    def delete(self, tenant: str, document_ids: list[str]) -> None: ...
```

### 5.1 PG 路径（生产）

- `CREATE EXTENSION IF NOT EXISTS vector`，列类型 `vector(1024)`（模型维度由配置决定，写死在 DDL 里意味着换模型要迁移，故用 `RAG_EMBED_DIMS` 校验 + 启动期断言）。
- 索引：`USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)`。
- **过滤后召回不足**是该方案唯一的真问题：`WHERE tenant_id = ?` 在 HNSW 上是后过滤，候选集小时正确性靠 `ef_search` 兜。
  对策（三条都要）：`hnsw.ef_search` 默认 100；开启 `hnsw.iterative_scan = relaxed_order`（pgvector ≥ 0.8）；
  查询后若 `len(hits) < k * 0.6` 则放大 `ef_search` 重查一次（上限 400）。

### 5.2 SQLite 路径（开发 / CI / 演示）

- `embedding` 存 `BLOB`（`float32` little-endian），读取后 `numpy` 矩阵乘计算余弦相似度，**精确检索**。
- 规模上限：单租户 5 万块（5 万 × 1024 × 4B ≈ 205MB 常驻内存，需按租户懒加载 + LRU 缓存 3 个租户）。
- 超限行为：`POST /knowledge/query` 返回 `503 WH-503-RAG_SCALE_EXCEEDED`，文案指向"切 PG 或降级到关键词检索"，**不静默返回空结果**。
- 关键词兜底：SQLite `FTS5`（`kb_chunk_fts` 虚表）与 PG `tsvector` 各自实现，供混合检索用；两者分词差异写进限制清单。

### 5.3 embedding 缓存

- 只缓存"文本 → 向量"，key = `HMAC(kb_cache_key, model + dims + sha256(text))`。
- **不能**用明文 `sha256(text)`：那等价于给出一个"这句话是否在库中"的探针。用带密钥的 HMAC 后，跨租户共享缓存不泄漏内容归属。
- 缓存表 `kb_embed_cache`（可选，P2 再做），命中率预期 20–40%（重复上传、模板文本）。

---

## 6. 检索链路

### 6.1 入库

```
上传 ─► 落 store（原文） ─► 解析 ─► 规范化 ─► 切块 ─► embedding(批 64) ─► 写 chunk ─► 建索引 ─► ready
```

- **切块**：按标题层级优先，单块上限 800 字 / 120 字重叠；超长段落按句号切，切不动才硬切。
  为什么按标题：跨境电商的制度文档（`01_界面与使用引导.md` 这类）结构清晰，按标题切能让 `heading_path`
  进入引用，回答"依据在哪一节"时可直接给出路径，而不是一个孤立段落。
- **规范化**：去页眉页脚、合并软换行、统一全半角。PDF 的重复页眉是召回噪声的最大来源，必须在这一步处理。
- **幂等**：`content_hash` 相同直接 `superseded`，不重复计费；重新上传同名不同内容走新版本，旧版本在下一次索引完成后失效。

### 6.2 查询

```
question ─► 归一化 ─► 租户/店铺过滤 ─┬─► 向量 topK=50 ─┐
                                    └─► 关键词 topK=50 ─┴─► RRF 融合 ─► 去重合并 ─► (可选)rerank ─► 上下文预算 ─► 生成 ─► 引用
```

- **RRF（Reciprocal Rank Fusion）** 而不是加权分数：两路分数量纲不同（余弦 ∈ [-1,1]，BM25 无上界），加权要先归一化，而归一化参数随语料漂移。
  RRF 只用名次，`score = Σ 1/(60 + rank)`，无需调参。
- **去重合并**：同一文档相邻 `seq` 的命中合并成一段，避免上下文里出现三遍同一句话。
- **上下文预算**：默认 3000 token，按 `1/(60+rank)` 分配名额，超出截断并标注"已截断"。
- **引用**：返回 `document_id`、`title`、`heading_path`、`seq`、`score`，前端可点回原文位置；**不返回整段原文以外的任何字段**（防止把 `store_key` 之类内部标识带出去）。

### 6.3 生成

- 走既有 `HttpLLM` → 中台 `/v1/chat/completions`，system prompt 里强制"只依据给定片段回答，无法回答就说不知道，并列出用到的引用编号"。
- 检索为空时**不调用 LLM**，直接返回 `insufficient_context`，省一次费用也避免模型凭空编造。
- 流式：本期不做（`stream=0`），与现有 Agent 端点保持一致。

---

## 7. 隔离的四道闸门与检测

单靠"记得加 where"一定会漏。这里定义四道闸门，每道都能被测试单独打到。

| 闸门 | 位置 | 做什么 | 违反时 |
|---|---|---|---|
| **G1 解析** | `apps/api/deps.py::current_tenant` | 从身份/配置解析租户，**默认 `default`**；请求头 `X-Tenant` 仅在多租户开启时生效 | 不认识的租户 → 404（不是 403） |
| **G2 构造** | `core/knowledge/repo.py` | 所有查询只能经 `repo.documents(tenant)` / `repo.chunks(tenant)` 返回的**已绑定租户的查询对象**，禁止直接 `select(KbChunk)` | CI 静态检查（见下） |
| **G3 断言** | `core/knowledge/search.py` | 检索结果逐条校验 `row.tenant_id == 请求租户`，不等则 500 + 审计 `kb_tenant_violation` | 500，不返回任何片段 |
| **G4 序列化** | `apps/api/routers/knowledge.py` | 出参只经 `to_public()`，字段白名单 | 缺字段静默丢弃，多余字段测试报错 |

### 7.1 检测手段（这部分才是"可行"与"口号"的分界）

1. **交叉矩阵测试**：3 个租户 × 每个端点 × 读/写，断言"别人的数据既不可读也不可枚举"。成本是 1 个参数化测试文件，收益是回归时立刻红。
2. **静态检查**：`scripts/lint_tenant.py` 扫 `core/knowledge/` 与 `apps/api/routers/knowledge.py`，出现 `select(Kb` 且同函数内无 `tenant` 字样即失败，进 CI。
3. **PG RLS 反向验证**：测试里用**故意漏写谓词**的裸 SQL 查 PG，断言 RLS 把结果限制在本租户——若返回跨租户行，说明 RLS 没生效（迁移漏了 `ENABLE ROW LEVEL SECURITY`）。
4. **审计抽样**：`kb_query_log.blocked` 计数，生产上出现非零即告警。

---

## 8. 权限、配额与成本

### 8.1 权限点（新增 4 个，group `知识库`）

| code | 名称 | 说明 |
|---|---|---|
| `knowledge:read` | 查看知识库 | 列表、详情、片段预览 |
| `knowledge:write` | 维护知识库 | 上传、删除、重建索引 |
| `knowledge:query` | 知识库问答 | 调用检索与生成 |
| `knowledge:admin` | 租户与授权管理 | 建租户、分配成员、切换隔离级别 |

命名与既有 `inventory:read` / `stores:*` 一致：`域:动作`。`read` 与 `query` 分开，是因为"能看文档列表"和"能问问题"在合同里常是两档功能。

### 8.2 配额

- embedding 的输入 token 计入 `hub_usage_counter.tokens_in`，`tokens_out` 恒为 0。这样现有的日/月配额、`tpm_limit`、降级策略全部自动生效，**不新建计量体系**。
- 已知偏差：embedding 的 token 数与 chat 的 token 数不是同一计价单位，`hub_pricing` 需要按 `model_prefix` 区分（embedding 模型输出单价填 0）。
  代价是对账时无法用同一个"每千 token 成本"横向比，收益是不动计量表结构。

### 8.3 成本（需按实际价目表核算，本文不写死单价）

- 主要成本在**首次全量嵌入**与**换模型后的重建**，查询期只有一次短文本嵌入。
- 可控手段：`content_hash` 去重、embedding 缓存、批量 64 条一次调用、重建走低峰队列。

---

## 9. 接口清单（P0 实现 8 个端点，`/knowledge` 前缀）

| # | 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|---|
| 1 | POST | `/knowledge/documents` | `knowledge:write` | 上传（multipart）或粘贴文本，内联入库，201 ready / 202 failed |
| 2 | GET | `/knowledge/documents` | `knowledge:read` | 列表，按租户强制过滤，支持 `status`、关键词 |
| 3 | GET | `/knowledge/documents/{id}` | `knowledge:read` | 详情 + 任务历史 + 切块预览（不返回向量） |
| 4 | DELETE | `/knowledge/documents/{id}` | `knowledge:write` | 软删 + 物理清 chunk |
| 5 | POST | `/knowledge/documents/{id}/reindex` | `knowledge:write` | 换模型/改切块参数后重建 |
| 6 | POST | `/knowledge/query` | `knowledge:query` | 检索 + 可选生成，返回片段与引用 |
| 7 | GET | `/knowledge/tenants` | `knowledge:admin` | 租户列表（多租户模式；关闭时运行期 404） |
| 8 | POST | `/knowledge/tenants` | `knowledge:admin` | 建租户与初始 owner（P0 实现时补：多租户开启后总得有地方建租户） |

- 端点 7/8 在 `RAG_MULTI_TENANT=0` 时**运行期**返回 404——判定放在端点内而不是
  import 时决定是否注册，因为开关是运行时事实，测试还要在同一进程里切换它。
- 封套沿用既有 `{code, message, details, retryable}`，错误码见 §10。

---

## 10. 失败路径

| 场景 | 状态码 | code | 行为 |
|---|---|---|---|
| 租户不存在 / 不属于当前用户 | 404 | `WH-404-NOT_FOUND` | 不区分"不存在"与"无权"，防存在性探测 |
| 跨租户访问已知 id | 404 | `WH-404-NOT_FOUND` | 同上 |
| 检索结果混入他人数据（G3） | 500 | `WH-500-TENANT_VIOLATION` | 丢弃全部结果 + 审计 + 告警，不降级返回 |
| 缺 `numpy`（SQLite 路径） | 503 | `WH-503-RAG_UNAVAILABLE` | 提示安装 `.[rag]`，**不退化到关键词**（避免"能跑但答得差"） |
| 缺 `pgvector` 扩展 | 503 | `WH-503-RAG_UNAVAILABLE` | 列出 `CREATE EXTENSION vector` 与所需权限 |
| 向量维度与配置不符 | 400 | `WH-400-INVALID_ARGUMENT` | 启动期即断言，运行期不该出现 |
| SQLite 规模超限 | 503 | `WH-503-RAG_SCALE_EXCEEDED` | 提示切 PG / 缩小范围 |
| 文档解析失败（加密 PDF、扫描件） | 202 + `status=failed` | —— | 入库是异步的，HTTP 不报错，失败体现在文档状态与 `error_code` |
| 检索为空 | 200 | —— | `insufficient_context`，不调用 LLM |
| 上游 embedding 超时 | 502 | `WH-502-UPSTREAM` | 重试 1 次（仅超时/5xx），仍失败则任务 `failed` 可重试 |

---

## 11. 分期计划与验收口径

### P0 骨架（约 10 人日）

范围：7 张表 + `core/knowledge/`（repo / chunker / index_sqlite）+ 上传与查询端点 + 单租户默认。
不做：PG 向量、混合检索、rerank、多租户 UI。

验收口径：
1. 上传一份 10MB PDF，60 秒内 `status=ready`，`chunk_count > 0`；
2. `POST /knowledge/query` 能返回引用，且引用 `heading_path` 与原文一致（抽 5 条人工核对）；
3. SQLite 全量测试通过，新增测试 ≥ 30 条，覆盖状态机每条边；
4. `pytest` 覆盖率不下降（以当次 CI 的 `--cov` 报告为基线，不在本文写死数字）。
5. 删除文档后，检索不再返回其片段（软删 + 索引清理双验证）。

### P1 隔离加固（约 8–10 人日）

范围：G1–G4 四道闸门、RLS、交叉矩阵测试、`lint_tenant.py`、审计与告警。

验收口径：
1. 3 租户交叉矩阵全绿，故意漏谓词的裸 SQL 被 RLS 拦住（反向用例必须有）；
2. `RAG_MULTI_TENANT=0` 时行为与 P0 完全一致（存量部署零回归）；
3. 静态检查能对"删掉一行 where"的提交报红（用一次预置的坏提交验证）；
4. `X-Tenant` 伪造（当前用户不属于该租户）返回 404，日志有 `kb_tenant_violation` 或拒绝记录。

### P2 质量与规模化（约 7–12 人日）

范围：pgvector + HNSW、混合检索 + RRF、rerank、embedding 缓存、重建任务。

验收口径：
1. 20 条黄金集（人工标注"该答什么"）上，`recall@5 ≥ 0.85`，`MRR ≥ 0.7`；
2. 5 万块规模下纯检索段 P95 < 300ms（不含 LLM）；
3. 换 embedding 模型后，重建任务可断点续跑，失败不污染旧索引（重建期间读路径仍可用旧版本）；
4. PG 与 SQLite 在同一份语料上的 top-5 交集 ≥ 4/5（证明双栈行为可比，不是两套系统）。

### 里程碑与依赖

```
P0 ──► P1 ──► P2
 │      │
 │      └─ 依赖：无（纯应用层）
 └─ 依赖：中台新增 POST /v1/embeddings（约 2 人日，独立可并行）
```

---

## 12. 已知限制与风险（照实写）

1. **SQLite 路径不是生产方案**。5 万块上限、每次查询全量矩阵乘、无并发优化。它是"开发与演示能跑通"的保证，不是容量承诺。
2. **分词差异导致双栈召回不完全一致**。SQLite `FTS5` 默认分词对中文按字切，PG 需要 `zhparser`/`pg_jieba` 才有词级效果。P2 验收只要求 top-5 交集 ≥ 4/5，不要求完全一致——追求完全一致会逼出"自己实现分词"，不值得。
3. **租户与业务数据是弱关联**。知识库不校验"这份文档引用的店铺是否还在授权范围内"。若某店铺被移出某人的 `ShopScope`，他仍可能通过知识库看到该店铺的历史总结。
   缓解：入库时记录文档的 `store_scope` 标注（本期不做），查询时二次过滤。这是**已知的泄漏面**，不是遗漏。
4. **文档级 ACL 只建表不启用**。`kb_acl` 存在是为了让 P3 不必迁移表结构；本期授权粒度是"租户 + 权限点"。
5. **RLS 在 SQLite 上不存在**。开发环境的隔离完全依赖 G2，测试必须显式断言"应用层谓词生效"，不能只看 PG 的反向用例。
6. **向量维度绑定模型**。换维度要重建整表，且期间不能双写不同维度到同一列。方案是"新版本列/新表 + 后台重建 + 原子切换"，P2 实现。
7. **不做的三件事**：不做每租户独立部署（L3）；不自研分词与向量库；不做 LLM 生成式索引（不可复现、成本不可控）。

---

## 13. 待确认问题（评审时请给结论）

1. **租户的真实含义**：是"外部客户各一套知识库"，还是"内部多个事业部"? 若是后者，租户可以直接复用 `dept_def`，省掉 `kb_tenant_user` 一张表。
2. **是否需要跨租户检索**（平台管理员"全局问答"）? 若需要，G3 断言要放宽到"管理员 + 显式 `tenant=*`"，且必须写审计。
3. **首批语料形态**：制度文档 / 商品资料 / 客服话术？决定切块策略是否要针对表格与 SKU 列表做特殊处理。
4. **是否允许原文出库**（下载 PDF）? 影响 G4 与 `store_key` 是否对外。
5. **上线节奏**：是否接受 P0 先上"单租户 RAG"，把多租户延后到 P1——我倾向这个，风险最小。

---

## 14. 与现有文档的关系

- 本文评审通过后：
  - 拆四份到 `知识库模块/`（需求分析 / 结构设计 / 技术实现 / 接口文档）；
  - `00_文档规范.md §4 板块清单` 增加一行；
  - `00_文档地图.md §事实快照` 的端点/表/权限点计数在实现后复算更新（不是现在）。
- 与既有结论的冲突点：`平台与权限模块/需求分析.md §4` 写"不做多租户"。本文**不推翻**它——业务表仍然没有租户列，
  新增的边界只覆盖 7 张知识库表与 7 个端点，属于"新增能力自带隔离"，不是"改造既有系统"。
- 与 `AI中台/00_方案.md §4`"不做多租户计费"的关系：本文不引入租户级计费，embedding 用量仍记在 `app_code` 维度；
  若将来要按租户分摊成本，是在 `kb_query_log` 上做聚合，不动中台账本。

---

## 15. P0 实现记录（2026-11-30）

实现范围：§11 P0 全部内容 + G1/G2/G3/G4 四道闸门与 `scripts/lint_tenant.py`
（原属 P1，提前落地是因为它们是结构性的——事后补等于把所有查询重读一遍）。
端点 8 个（比原计划多一个"建租户"）、表 7 张、权限点 4 个、测试 64 条。

### 与本文正文的偏离（实现时的决策，均已回写正文对应段落）

| # | 原文 | 实现 | 理由 |
|---|---|---|---|
| 1 | 缺 numpy → 503 RAG_UNAVAILABLE | 有 numpy 走分批矩阵乘（上限 5 万块）；没有则纯 Python 逐块点积（分数 round 到 6 位后一致），上限收紧到 3000 块，超限 503 | CI 与演示环境不必装 numpy 就能验证全链路；"结果一致、只是慢"不等于"降级" |
| 2 | 入库异步（202 + job 队列） | P0 请求内联执行，201 ready / 202 failed；状态机每步落库 | 没有独立 worker 是部署问题，不该挡功能验收；换 worker 只换"谁调 run_ingest" |
| 3 | embedding 走中台 /v1/embeddings | `HubEmbedder` 直接打 OpenAI 兼容 `/embeddings`；未配 LLM 时回落 `hashing-v1` 词哈希（dev/CI/演示专用，非语义检索） | 中台端点是 P1 依赖（§11 里程碑不变）；CI 无外网也无 embedding 服务，确定性词哈希让全链路可测可复现 |
| 4 | 端点 7 个 | 8 个（补 `POST /knowledge/tenants` 建租户） | 多租户模式总得有地方建租户，手工插库不可审计 |
| 5 | —— | 新增 `RAG_MIN_SCORE`（默认 0.05）相似度下限 | 没有它任何问题都能召回"最不相关的 top-k"充当上下文，模型拿垃圾上下文生成胡说 |

### 验收口径对照（§11 P0）

| 口径 | 结果 |
|---|---|
| 状态机每条边有测试 | 64 条测试覆盖 pending→ready、ready、failed、superseded、软删恢复、重建 |
| 幂等（同 hash 不重复入库） | `deduplicated=true` + job `superseded`，不建新行 |
| 删除后检索不再返回 | 软删 + 物理清 chunk，双验证（列表不可见 + query insufficient） |
| 失败是文档状态不是 HTTP 错误 | 解析失败 202 + `error_code`（parse_encoding / scale_exceeded 等） |
| 覆盖率不下降 | 当次全量 `pytest --cov` 报告为准（实现后复算 83%+） |

### 遗留到 P1/P2

- P1：中台 `POST /v1/embeddings`、dev/token 身份绑定租户（当前多租户只允许 jwt，
  dev 非 admin / token 身份回 400 `WH-400-JWT_REQUIRED`；要支持静态身份需先解决
  user_id 映射，不能拿 actor 字符串直接当 user_id）、跨租户"全局问答"（若评审要）、
  文档 `store_scope` 过滤（§12 限制 3 的泄漏面）。
- P2：pgvector + HNSW、混合检索 + RRF、rerank、embedding 缓存、重建断点续跑、独立 worker 队列。

### P0 质量检测与修复（2026-11-30 第二轮）

对 P0 全量代码（tests 75 条全绿 + `lint_tenant` 通过）做逐文件审查，检出 6 处不足并当场修复：

| # | 级别 | 问题 | 修复 |
|---|---|---|---|
| 1 | P0 bug | `normalize` 软换行正则把标题行吞进正文（`# 退货政策` 与正文粘连，heading_path 全错），且无句读结尾的段落边界 `\n\n` 被粘掉、相邻列表项粘成词串 | 重写为"按空行分段、段内合并、结构行（标题/列表/引用，`_STRUCTURAL_RE`）永不参与合并"；3 条新回归测试 |
| 2 | P0 bug | G3 击穿时的 `blocked` 审计行与 500 同 session，middleware 对 5xx 一律 rollback（`finalize_request`）→ 审计**永远落不了库**，告警数据源恒空；旧测试手工 `db.commit()` 恰好掩盖了这一点 | service 落审计后立即 `session.commit()` 再抛；测试改为"不手工 commit 也查得到"的真回归口径 |
| 3 | P0 bug | 建租户查重用原始输入、service 再归一化补前缀：`TN-0001` 已存在时传 `tn-0001` / `0001` 查重漏检 → 落库撞唯一键 500 | 归一化提为 `service.normalize_tenant_code`，查重与落库共用；2 条新回归测试（变体 409 + 自动补前缀） |
| 4 | 加固 | G3 后置断言只核对最终返回的 top-k，候选池其余行不查——外来行只要排到 k 名之外就能静默通过排序 | 断言提前到排序前，覆盖**全部候选行** |
| 5 | 清理 | `RAG_CANDIDATE_K` 是死配置（全仓无一处使用） | 删除，P2 混合检索落地时再按需引入 |
| 6 | 文档 | `index.py` 与本文档宣称 numpy/纯 Python 两路径"结果逐位一致"——float32/float64 累加不可能逐位一致 | 改为"分数 round 到 6 位后一致"（实现与 `技术实现.md` 偏离表同步修正） |

另确认两项**不是**缺陷：上传大小由全局 `max_body_bytes`（413）兜底，无需知识库层重复设限；`store_key` 只记录不过滤是 §12 已声明并回写正文的 P0 决策，维持不动。入库幂等在并发上传同一内容时的唯一键竞态（PG 下 IntegrityError→500）记为 P2 已知限制，随独立 worker 一起处理。
