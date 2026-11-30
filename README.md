# 跨境电商经营中台 · WH-CORE

一套可以上线生产、也能自己跑起来的跨境电商经营系统：**真实店铺授权（Amazon / TikTok）+ 6 个只读 Agent +
8 部门 12 角色权限 + 107 张表的业务底座**。金额全程十进制（后端 `Decimal` 四位小数、前端 BigInt 最小单位整数域），
不出现浮点累加误差；每个结论都能点回来源行、快照版本与执行链路。

[![在线演示](https://img.shields.io/badge/demo-在线试用-2f6feb)](https://shengguowei.github.io/AI-cross-border-marketplace/)
[![pages](https://github.com/shengguowei/AI-cross-border-marketplace/actions/workflows/pages.yml/badge.svg)](https://github.com/shengguowei/AI-cross-border-marketplace/actions/workflows/pages.yml)
[![ci](https://github.com/shengguowei/AI-cross-border-marketplace/actions/workflows/ci.yml/badge.svg)](https://github.com/shengguowei/AI-cross-border-marketplace/actions/workflows/ci.yml)
![coverage](https://img.shields.io/badge/coverage%20gate-80%25-brightgreen)
![tests](https://img.shields.io/badge/tests-1231-brightgreen)
![python](https://img.shields.io/badge/python-3.12-blue)
![node](https://img.shields.io/badge/node-20-blue)
![license](https://img.shields.io/badge/license-MIT-green)

> **这一页的数据是模拟的，系统本身不是。** GitHub Pages 上的在线演示、仓库里的 `mock/` 数据集、
> `demo/api-snapshot.json` 全部是构造数据（模拟经营数据），不含任何真实企业或个人信息——
> 静态演示站不可能持有任何店铺凭证，这是部署形态决定的，不是能力边界。
>
> **生产环境接真实店铺**：店铺授权走平台官方 OAuth（Amazon LWA / TikTok Shop），
> 同步走 Selling Partner API / Shop Open API，业务请求带 SigV4 与 HMAC-SHA256 签名，
> 令牌按到期时间自动续期。默认跑沙箱（本地仿真同意页），把 `STORE_OAUTH_MODE=live`
> 与平台应用凭证配好就切到真实平台，**代码不改**。

---

## 它在解决什么问题

跨境电商的日常决策卡在三件事上：数字对不上（口径各自为政）、结论说不出依据（谁改的、依据哪张单据）、
改完不知道有没有变好（没有基线和回归）。

这个系统把三件事绑在一起：

- **口径唯一**：金额、数量、比率都从同一套计算入口出，前端与后端用同一套舍入规则，测试锁死。
- **可追溯**：每条结论带来源行、快照版本、执行 span；人工改过的结论留修订历史与乐观锁版本号。
- **可回归**：Agent 有评测样本集，改了 Prompt 先过评测门禁，退化就拦住不发版。

## 先看一眼

不想装环境？**[在线演示](https://shengguowei.github.io/AI-cross-border-marketplace/)** —— 浏览器里直接打开，登录页点任意部门卡片即可进入。
站点由 `pages` 工作流在每次推送 `main` 时重建，与仓库代码同步；不需要后端、不需要数据库。

演示站是**只读**的：数据来自真实跑起来的静态快照（`demo/api-snapshot.json`，139 条响应 / 122 个接口路径，
逐页访问真实服务录制），点得到、看得见、筛得了，但写操作不会落库，会明确提示。

做法不复杂：构建时注入一层 `window.fetch` 包装，命中快照就直接返回，**一个请求都不发出去**。
所以它没有后端、没有数据库、不会挂、不花钱——代价是数据冻结在录制那一刻。
快照由 `demo/record_snapshot.py` 逐页访问真实服务录得，`demo/verify_demo.py` 负责巡检有没有页面失配。

> 快照是**录制物**，不会随代码自动更新：新增页面或接口后要重录一次
> （`python demo/record_snapshot.py --base http://127.0.0.1:8010`，服务在跑即可），
> 再用 `python demo/verify_demo.py` 巡检，
> 否则演示站点到新页面会提示"这个接口没有录入演示快照"。
> 完整步骤与已踩过的坑见 [`demo/RECORDING.md`](demo/RECORDING.md)。
>
> 店铺域在快照里是**完整可见**的：店铺清单、授权状态、令牌到期、本月订单与 GMV 都是录制时的真实响应。
> 只有"点『去授权』跳平台登录页"这一步跑不了——OAuth 需要真实回调地址与平台侧应用，静态站没有服务端可以接。

> 同一份产物在仓库启用 Pages 后也会自动发布（`.github/workflows/pages.yml`），
> 仓库名换了不用改代码——base 从 `github.event.repository.name` 取。

## 真实店铺接入

店铺是商品、订单、结算的上游。系统里有一张 `store` 注册表，店铺不再是散落在 7 张表里的自由文本：
凭据独立加密存 `store_credential`（AES-256-GCM + `key_version` 支持轮换），
授权会话 `store_auth_session` 管一次性 state，`store_sync_run` 记录每次同步的每一步。

| 平台 | 授权与同步 | 状态 |
|---|---|---|
| **Amazon** | LWA 授权码换令牌 → SP-API（`marketplaceParticipations` / `listings` / `orders`），SigV4 签名 | 已实现；`live` 待生产凭证联调 |
| **TikTok Shop** | Shop Open API 授权码 + `shop_cipher`，HMAC-SHA256 签名 | 已实现；`live` 待生产凭证联调 |
| Walmart / 独立站 | 无可对接通道，店铺状态记 `manual`（页面灰色「人工维护」） | 人工维护，适配器可扩展 |

- **两层实现，一个开关**：`STORE_OAUTH_MODE=sandbox`（默认）走本地仿真同意页，可模拟"拒绝授权"与"令牌过期"，
  整条链路（state 校验 → 换 token → 落库 → 同步）都是真跑，只有平台那一端是仿真；
  `live` 走真实端点，**缺凭证直接 503 并列出缺哪个变量，不静默降级到沙箱**——
  "页面一切正常、数据全是假的"是最坏的失败模式。
- **同步写数原则：平台覆盖事实，不动判断**。Listing 只更新价格、状态与 `synced_at`，
  不覆盖运营维护的 A+ / 描述状态；渠道日汇总只 upsert 近 30 天。
- **店铺级数据权限**：`data_scope_store` 与仓库维度并列，`ShopScope` 同时表达两者；
  顶栏店铺切换器一改，财务、订单、结算、FBA 的筛选口径同步收窄。
- **上线前还差一次联调**：Listing 条数、30 天订单数、GMV 三项拿一家真店对账。
  Orders API 里没有退款、佣金、广告费（在结算报表里），所以 live 同步的这三项写 0 而不是按比例估计——
  估出来的毛利会被当成真的用。细节见 [店铺授权方案 §18.3](docs/运营模块/03_多店铺与店铺授权方案.md)。

新增平台的成本收敛在 `core/stores/providers.py` 的一个 `Provider` 协议（7 个方法）：
在 `_LIVE` 注册表里加一行即可接入，路由、凭据加密、同步编排、前端页面都不用改；
没有适配器的平台直接 503，不静默回落沙箱。

## 60 秒跑起来

需要 Python 3.12+、Node 20+。前端构建后由 API 一起托管，只起一个进程。

```bash
python -m venv .venv
.venv/Scripts/pip install -e ".[dev,stores]"   # macOS / Linux 用 .venv/bin/pip
cd apps/web && npm ci && npm run build && cd ../..

.venv/Scripts/python scripts/init_db.py        # 建表（含迁移）
.venv/Scripts/python scripts/seed.py --dataset sku_a_v1   # 灌演示数据
.venv/Scripts/python -m uvicorn apps.api.main:app --port 8000
```

打开 <http://127.0.0.1:8000> ，演示账号 **`admin` / `Demo@2026`**（部门选「系统管理」；也可以直接点登录页右侧的部门卡片，用仓储部 `liuyang` 之类的角色视角进入）。
9 个部门账号与权限分配见 [AUTH.md](AUTH.md)。Windows 也可以双击 `启动.bat`，等价于初始化 + 启动 + 开浏览器。

> `stores` 这个 extra 装的是 `cryptography`（店铺凭证的 AES-256-GCM）。刻意不塞进主依赖，
> 但不装就没有加密：凭证接口会返回 503 而不是回落明文。要用店铺管理就必须装它。
> 另外 `STORE_TOKEN_KEY`（32 字节 base64）要先生成写进 `.env`，否则授权接口按设计 503：
> `python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`

不配任何 LLM 密钥也能跑：解释性文字会走内置 fallback，业务逻辑与数字不受影响。

## 界面

以下截图全部取自**只读演示站的真实页面**（静态快照数据），不是设计稿；点开可看大图。

### 入口与总览

| | |
|---|---|
| ![登录](docs/screenshots/01-login.png) | ![我的工作台](docs/screenshots/02-workbench.png) |
| 登录：9 个部门入口，点部门卡片即可以该角色视角进入 | 我的工作台：本部门待办、异常口径与库存健康 |
| ![全公司总览](docs/screenshots/11-company.png) | |
| 全公司总览：八个部门的待办与指标一屏收敛，点部门进入其工作台 | |

### 业务域

| | |
|---|---|
| ![补货](docs/screenshots/03-inventory.png) | ![财务](docs/screenshots/04-finance.png) |
| 补货与断货：口径、日均、缺口日、首日缺口 | 财务：利润归因，只出结论不改账 |
| ![订单](docs/screenshots/08-orders.png) | ![店铺管理](docs/screenshots/07-stores.png) |
| 订单：多渠道订单与履约状态，店铺切换同步收窄筛选口径 | 店铺管理：授权状态、令牌到期、本月订单与 GMV |

### AI 与治理

| | |
|---|---|
| ![AI 治理](docs/screenshots/08b-ai-governance.png) | ![AI 中台监测](docs/screenshots/12-ai-monitor.png) |
| AI 治理：Prompt 版本、评测样本、模型与成本 | AI 中台监测：调用量、成本与异常 |
| ![审核](docs/screenshots/05-review.png) | ![运行监控](docs/screenshots/06-observability.png) |
| 审核与决策：统一待办、认领租约、SLA 超时升级 | 运行监控：链路、黄金指标、告警确认 |

### 平台能力

| | |
|---|---|
| ![审计](docs/screenshots/13-audit.png) | ![账号与权限](docs/screenshots/14-users.png) |
| 审计：操作留痕、越权告警 | 账号与角色：权限点按部门授予，菜单由权限推导 |
| ![数据导入](docs/screenshots/09-data-import.png) | ![对外接口](docs/screenshots/10-integrations.png) |
| 数据导入：文件校验与导入批次 | 对外接口：WMS / OMS / ERP 契约层 |
| ![运营中心](docs/screenshots/15-alerts.png) | |
| 运营中心：告警与待办收敛 | |

## 知识库与隐私权

- **知识库（RAG）**：多租户隔离，四道闸门（G1 租户成员 → G2 查询谓词 → G3 全候选后置断言 → 违规 `500` 留痕）；按标题切块、向量检索。未配 LLM 时回落 `hashing-v1` 词哈希（词法检索，非语义，仅供 dev / CI / 演示）。多租户模式要求 jwt 身份——dev/token 静态身份无 `user_id`，统一返回 `400 WH-400-JWT_REQUIRED`。前端入口 P44「知识库」页：文档库（上传 / 入库任务追踪 / 切块预览）、问答工作台（回答必附引用，可点回原文）、租户管理（仅多租户模式渲染）；租户 Tab 与检索模式横幅由 `GET /meta/knowledge` 驱动显隐。方案见[知识库模块](docs/知识库模块/00_多租户隔离RAG可行方案.md)。
- **数据导出与删除权**：导出为 zip（manifest + sha256）；删除走四步双人分离，审计链原文保留、接口层脱敏，注销用户名写入 `ErasedIdentity` 防止冒用重注册。保留期表 `deploy/privacy/retention.yaml` 当前 `approved: true` 且 `rules: []`（按明确要求开启，法务规则到位前不视为合规审批完成）。

## 竞品对标（P0：人工 CSV）

- **不做爬虫**：竞品快照只从人工录入的 CSV 进来（一天一只竞品一行：价格 / 评论数 / 评分 / 图片数 / 视频 / A+ / 标题长度）。爬虫既违反平台条款，也让每条证据失去"谁在什么时候记的"——而这份模块的全部价值在于证据可回溯。
- **五个指标全是确定性计算**：价格带、变价率、评论增速、价差、Listing 质量分，纯函数 + `Decimal`，同一份快照重算必得同一结果；`BSR` 只在趋势里展示，不参与任何计算（幂律反推销量的误差 ±30–50%，拿它算份额就是不可辩护的数字游戏）。
- **快照 append-only**：同日重复录入被 `409 COMP-SNAPSHOT-EXISTS` 挡回；改历史只能先作废再重录，唯一索引只约束未作废行（`superseded_at IS NULL`），作废记录本身留着——删行会让已发出的报告证据链断掉。
- **四条门禁在落库之前跑**：G3「数字有据」是硬失败（结论里的数字找不到对应指标就直接 `422`，整份报告不进库）；G1「证据完备」、G2「指标可依」、G4「措辞可证」只降级成"假设"——缺证据的结论仍有参考价值，但必须标注清楚。门禁是断言，不是 prompt 里的请求。
- 前端是商品页 P24 的行内只读面板（取全部历史版本，可翻版本、点回证据快照）；无 `competitor:read` 时整列不渲染。任务卡见[竞品分析模块](docs/竞品分析模块/02_任务卡.md)。

## 六个 Agent

| Agent | 域 | 干什么 | 边界 |
|---|---|---|---|
| 库存风险 | 仓储 | 算安全库存与补货点，出补货建议 | 只写建议，不直接下采购单 |
| 差异处理 | 仓储 | 盘点差异归因，给处理方案 | 方案需人工确认才落账 |
| 库龄处置 | 仓储 | 长库龄分级与处置建议 | 同上 |
| 退货分级 | 仓储 | 退货质检定级与二次销售判断 | 同上 |
| 利润归因 | 财务 | 利润变化拆到价 / 量 / 成本 / 费用 | **只读**，不碰账 |
| 销量诊断 | 运营 | 销量下滑逐项排除 | **只读**，判不了的明说 |

设计上刻意保留"判不了就说判不了"：证据不足时返回待核查清单，而不是编一个结论。

## 上线形态

| 维度 | 现状 |
|---|---|
| 进程 | 单进程 uvicorn；前端构建产物由同一个进程托管，一个容器、一个端口 |
| 容器 | 两段构建（node 编译前端 → python 运行），非 root（uid 10001）、`HEALTHCHECK` 走 python 自检、数据走卷 |
| 编排 | `docker compose` 五个常驻服务（api / hub / redis / notifier / prometheus）+ 一个按 profile 启动的 eval-scheduler；**K8s 清单已备**：Kustomize base + staging/prod overlay、HPA、PDB、NetworkPolicy、Ingress、迁移 Job |
| 数据库 | 默认 SQLite（WAL，单写者）；切 PostgreSQL 只改 `DATABASE_URL`，模型层无方言依赖，CI 有独立 PG job 跑全量测试 + 迁移演练 |
| 备份 | SQLite 用 backup API 做一致性快照 + `integrity_check` + 行数 manifest；PostgreSQL 用 `pg_dump -Fc`（支持 `docker exec` 前缀） |
| 发布门禁 | ruff → 分层依赖契约 → 前端构建与口径测试 → 全量测试（覆盖率 80% 硬门槛）→ C1–C12 验收 → K8s 清单自检 |

上生产前仍要做的事（OIDC、多副本限流、对象存储、clamd、E2E 进 CI）逐条列在
[诚实清单](docs/内部手册.md#上生产前还要做什么诚实清单) 里，不藏。

## 工程指标

| 指标 | 数值 |
|---|---|
| 数据表 | 107 |
| HTTP 接口 | 338 个操作 / 303 条路径 |
| 权限点 | 66（8 部门 / 12 角色） |
| 前端菜单项 | 73（64 个页面 key，9 项跨部门复用同一页面） |
| 自动化测试 | 1231 条（含 27 条 demo 护栏用例；少数按环境跳过）；覆盖率门槛 80%（`fail_under`，由 CI 采集与拦截） |
| 运行时依赖 | 8 个 Python 包 + 3 个可选 extra（`stores` / `pg` / `rag`）、6 个前端库 |

## 关键取舍

- **一套 DOM + 一层皮肤**：主题、密度、宽度、质感是四个维度，通过 `data-*` 属性与 CSS 变量驱动，全部页面零改动跟随。
- **不用 Alembic**：自研 `SCHEMA_VERSION` + 列补丁迁移器，补列可空、回填有台账，回滚演练脚本可复现（`make drill`）。
- **不引 OTel**：`core/obs` 是接口边界，span / 黄金指标 / 告警自己落库，替换成 OTel 不碰业务代码。
- **LLM 只做措辞**：任何数值计算都不经过模型，模型挂了回落模板，业务不中断。
- **单写者**：默认 SQLite 单副本，用 `expected_revision` 乐观锁与幂等键替代分布式锁，换来部署极简；
  要横向扩容先换 PostgreSQL。
- **仿真与真实同一个开关**：`ADAPTER_MODE` / `STORE_OAUTH_MODE` 缺实现时报错，不静默回落。

## 目录

```
core/        底座：鉴权 / 库存写入 / 可观测 / 人工增改 / 审核决策 / 附件 / 导入 / 迁移
  stores/      店铺域：平台适配器、OAuth、凭据加密、SigV4/HMAC 签名、令牌续期、定时同步
  knowledge/   知识库（RAG）：多租户隔离、按标题切块、向量检索、四道隔离闸门
  competitors/ 竞品对标：快照 append-only、五指标确定性计算、报告四道门禁
modules/     六个业务 Agent（只读为主，写操作一律走人工确认）
apps/api/    FastAPI，统一 {data, meta, error} 封套
apps/web/    React 18 + TS + AntD 5 + ECharts
apps/hub/    AI 中台：模型路由、配额、灰度
mock/        仿真世界：数据集、事件重放、故障注入、14 个场景
deploy/      Docker compose、Kustomize（base / staging / prod）、Prometheus 规则
scripts/     初始化 / 灌数 / 验收 / 备份 / 演练 / 压测
tests/       1231 条测试
docs/        设计文档：需求、结构、接口、技术实现、运维
```

## 文档

- [内部手册](docs/内部手册.md)：页面清单、核心设计 12 问、**上生产前还缺什么（诚实清单）**
- [AUTH.md](AUTH.md)：账号、角色、权限点分配
- [RUNBOOK.md](RUNBOOK.md)：故障排查顺序、备份恢复、发布回滚
- [店铺授权方案](docs/运营模块/03_多店铺与店铺授权方案.md)：授权时序、live 签名、对账口径
- [docs/](docs/)：九个板块的需求 / 结构 / 接口 / 技术实现

## 边界

- **多租户**：分两层。96 张业务表**不做**——一个客户一套部署（独立库、独立域名），比在单库里
  加 `tenant_id` 便宜且安全；整库 SaaS 化是另一次架构改动。知识库（RAG）层**已做**逻辑多租户：
  7 张 `kb_*` 表按租户隔离、四道闸门（成员校验 → 查询谓词 → 全候选后置断言 → 违规 500 留痕），
  `RAG_MULTI_TENANT` 默认关闭，打开后多租户身份只认 jwt。详见
  [知识库方案](docs/知识库模块/00_多租户隔离RAG可行方案.md)。
- **移动端**：不做原生 App。页面响应式，手机浏览器可用，但不为触屏重做交互。
- **内部系统适配器**：WMS / OMS / ERP / TMS / SCM / BI 六个外部系统走 `core/integrations` 的契约层，
  当前是 `kind=virtual` 的仿真实现（延迟、失败率、调用计数可注入），接真系统只换实现，调用方不改。
  对外部平台的对接走的是店铺域，那条链路是真端点（见上文）。
- **平台覆盖**：Amazon、TikTok Shop 已实现；Walmart / Shopify / 独立站待补适配器，当前人工维护。

## License

[MIT](LICENSE)
