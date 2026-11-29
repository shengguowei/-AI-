# 智能电商管理平台（WH-CORE + 部门登录权限）

跨境电商经营底座：**一个 core + 六个 Agent + 一套仿真世界 + 72 个菜单项（63 个页面 key，9 项复用）+ 8 部门 12 角色登录体系 + 真实店铺授权**。
按《02 需求文档 v2》《03 开发计划 v1》《04 接口文档 v1》《05 表设计 v1》《06 任务卡 v1》实现，
每个数字都能点回一条来源行与一个快照版本。

在生产级能力上做了六件事：**部门级登录与权限**（8 部门 / 12 角色 / 58 权限点）、
**全链路可观测**（span / 黄金指标 / 告警）、
**人工增改**（HITL Edit，不只是审批通过/驳回）、
**审核与决策通道**（统一待办池 / 认领租约 / SLA 超时 / 抽检复核）、
**真实平台接入**（Amazon SP-API / TikTok Shop 的 OAuth、签名、令牌续期、定时同步、店铺级数据权限）、
**运行加固**（鉴权 / 限流 / 迁移 / 探针 / 结构化日志 / K8s 清单）。

> 系统从"仓储模块"扩展而来：仓储仍是业务纵深最深的一个域（六个 Agent 里有四个在这里），
> 财务域接上了只读的利润归因，运营域接上了只读的销量诊断——它们只出结论与核查建议，不改账。
> 但登录、组织与权限已经按整家公司建模——采购、运营、客服、财务、物流、管理层
> 各有独立账号，登录后只看到与自己职责相关的那一部分。
> 权限体系的设计与账号清单见 **[AUTH.md](AUTH.md)**。

```
wh-agent/
├─ core/                    # WH-CORE 底座：算、查、闸门、Agent 执行带（不依赖任何业务模块）
│  ├─ auth/                 # 部门级登录：PBKDF2 口令 / HS256 令牌 / 权限矩阵 / 组织维度种子
│  ├─ inventory/            # 库存写入：四量原子增减（stock_ops）+ 盘点/调拨/报损（stock_docs）
│  ├─ obs/                  # 可观测：tracer（span）/ metrics（黄金指标）/ alerts / ratelimit / 日志
│  │  └─ audit_chain.py     # 审计链：action_log 逐行 sha256 前向哈希，可验完整性与断裂位置
│  ├─ hitl/                 # 人工增改：12 种修订操作、乐观锁、修订后重校验
│  ├─ review/               # 审核与决策：统一待办池、认领租约、SLA 超时、五分支决策、抽检
│  ├─ storage/              # 附件治理：ULID 落盘 / 魔数嗅探 / clamd 外挂 / 保留期物理清理
│  ├─ integrations/         # 虚拟接口层：6 个外部系统的契约、延迟/故障注入、调用计数
│  ├─ stores/               # 店铺域：平台适配器 / OAuth / 凭据加密 / SigV4·HMAC 签名 / 令牌续期 / 同步
│  ├─ imports/              # 批量导入：规格定义、逐行校验、upsert、期初库存（批次+分段+台账+快照）
│  ├─ paging.py             # 分页双模式：OFFSET 翻页（要页码）+ 游标深翻页（不减速）
│  └─ db/migrate.py         # 轻量迁移器：补列 + 回填 + schema_migration 台账
├─ modules/                 # 业务模块：inventory_risk / discrepancy / aging_disposition /
│                            #   returns_grading / profit_attribution（只读，财务域）/
│                            #   sales_diagnosis（只读，运营域）
│  └─ _example_inbound_forecast/   # 扩展性验收用的占位模块（enabled=false）
├─ mock/                    # 仿真世界：数据集、事件重放、7 类故障、14 个业务场景
├─ apps/api/                # FastAPI：252 个路径 / 275 个操作，统一 {data, meta, error} 封套
├─ apps/web/                # React 18 + TS + AntD 5 + ECharts：登录页 + 61 个页面 key
├─ scripts/                 # init_db / seed / reset / demo / verify / launcher / purge_files
└─ tests/                   # 1008 个用例（74 个文件）：计算契约 / 闸门 / 输出契约 / 接口 / 场景 /
                            #   扩展性 / 修订 / 可观测 / 认证与权限 / FBA / 审核决策 / AI 治理 /
                            #   库存写入 / 审计链 / 故障注入 / 利润归因 / 销量诊断
```

## 快速开始

### 最省事：双击就开，不用命令行

项目根目录有三个双击即用的入口：

| 双击这个文件 | 它做什么 |
|---|---|
| **`启动.bat`** | 启动服务并自动打开浏览器。弹出的小窗口就是服务本体，**关掉窗口即停止** |
| **`停止.bat`** | 停掉后台残留的服务（正常情况下直接关窗口就行） |
| **`状态.bat`** | 看是否在跑、访问地址、当前快照版本 |

第一次运行会自动完成所有准备工作（建运行环境、装依赖、编译前端，视网速 10–25 分钟，
只用等这一次），之后每次启动 3–5 秒。端口 8000 被占用会自动往后找（8001、8002…），
不需要改任何配置。

> 需要不占窗口的后台模式：`python scripts\launcher.py start --background`。
> 但后台模式依赖系统允许子进程脱离父进程，部分终端会禁止，日常建议用双击。

### 命令行

```bash
# 一键启动（等价于双击 启动.bat，但可加参数）
make start                          # 或 python scripts/launcher.py start
python scripts/launcher.py start --port 8010 --no-browser --rebuild

# 手动分步（想控制每一步时用）
# 依赖只从 uv.lock 装（含 pg / stores 两个 extra），版本不随"安装当天的 PyPI"漂移
pip install uv        # 只装 uv 本身；下一步按锁文件装项目依赖
make install          # 或：uv sync --locked --extra dev --extra pg --extra stores
make migrate && make seed          # 空库首次启动其实会自动 seed
make build-web && make dev         # http://127.0.0.1:8000
```

前端开发（热更新，代理到 8000）：

```bash
make web              # http://127.0.0.1:5173
```

没有 LLM 也能完整演示：系统默认走 `NullLLM`，响应封套 `meta.degraded=true`，
**数值与方案表不受影响**，只是结论的措辞由规则模板生成。接入真实模型只需：

```bash
# .env
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat
LLM_API_KEY=sk-xxx
```

## 验收（DoD 判据）

```bash
make test      # 1008 个用例
make verify    # pytest + C1–C14 场景 + I1–I6 不变量，失败即非零退出
make lint      # ruff + 三条分层依赖契约（import-linter）
make demo      # CLI 依次跑 6 个 Agent，打印七段式结论
make scan      # 告警巡检（超期审批 + 不变量），写库并去重
make obs       # 打印黄金指标（成功率 / P95 / 工具失败率）
python scripts/preflight.py --expect-prod --strict   # 上线前自检：档位 / 母钥 / 备份 / 磁盘 / K8s 清单
```

`preflight` 是"能不能对外接客"的检查，与 `make test`（代码对不对）不是一回事：
它看的是运行档位、显式密钥、备份新鲜度这些**部署事实**。
生产落地的完整口径见 **[PRODUCTION.md](PRODUCTION.md)**（评审结论、已补项、仍需外部条件的清单），
值班与故障处置见 **[RUNBOOK.md](RUNBOOK.md)**。

`make verify` 的输出就是答辩时可以投屏的那张表：

```
  S01_baseline_gap       C1 / C10  PASS  10/10 断言
  ...
  S12_replay             C12       PASS  9/9 断言
  用例覆盖：12/12
  不变量：6/6 通过
结果：PASS —— 14 个场景 + 全部不变量通过，可交付
```

## 部门与登录权限

打开系统先到登录页，用部门账号进入；登录后左侧菜单只显示该部门被授予的功能。
默认口令统一为 `Demo@2026`，登录页可点击演示账号卡片直接进入。

| 部门 | 角色 | 账号 | 登录后可见 |
|---|---|---|---|
| 仓储部 | 仓储主管 / 作业员 | `liuyang` / `wangfang` | 补货、差异、库龄、退货、入库质检、审核台、审批（+ 在途只读）；作业员只读审核、不能决策 |
| 采购部 | 采购专员（另有主管/负责人角色） | `chenhao` | **选品建档 + 采购管理 + 订单信息**、补货只读、在途跟踪、审核台、审批只读 |
| 运营部 | 运营专员 | `zhaomin` | **促销与页面健康**、补货、库龄、退货、FBA 只读、审核台 |
| 客服部 | 客服专员 | `sunli` | **客服工单与客户声音**、退货分级、审核台只读 |
| 财务部 | 财务分析（另有财务主管角色） | `zhouqiang` | **资金与成本**（19 页报表/台账）、采购只读、库龄、审核台、审批只读 |
| 物流部 | 物流协调 | `wujun` | **在途与入仓 + FBA 货件**（平台回执、索赔窗口）、采购只读、补货、差异、审核台 |
| 管理层 | 管理层 | `zhangwei` | **全公司总览** + 全局概览 + 八部门只读 + 审批决策 + 审核抽检与 SLA 规则 + 运行监控 |
| 系统管理 | 系统管理员 | `admin` | 全部，含账号、角色权限、仿真、监控、AI 治理、抽检规则 |

审核台的「决策」与「抽检」是两个权限点：管理层和管理员能抽检，日常审核人只能决策——
自己抽自己等于没有复核。

完整清单、权限点表、令牌设计与扩展步骤见 **[AUTH.md](AUTH.md)**。

三个要点：

1. **权限与能力是两层。** 权限（`replenishment:read`）决定"看得到什么资源"，
   能力（`run_agent` / `decide`）决定"能对资源做什么动作"。合并会导致
   "给客服开一个菜单，顺手给了她审批权"。
2. **令牌里不带权限。** 权限每次请求现查，管理员改完立即生效；
   改密、调岗、停用会把 `token_version` +1，历史令牌全部作废。
3. **账号、角色这类管理接口强制后端校验。** 其余业务接口按"菜单级隔离"处理，
   但运行 Agent 这一动作额外做了「Agent → 权限点」映射，避免菜单藏起来而接口敞着。

## 页面清单（72 个菜单项 / 63 个页面）

页面键的唯一来源是 `apps/web/src/App.tsx` 的 `PAGES` 数组（每项带 `module` / `label` / `permission` / `desc`），
菜单据此渲染，权限不足的项直接不出现。当前 8 个模块共 72 个菜单项，
对应 63 个页面 key——`p24`–`p27`、`p30` 被多个部门复用（同一页面组件，标签与参数不同）：

| 模块 | 菜单项 | 说明 |
|---|---|---|
| 商品与运营 | 23 | 商品管理、Listing、刊登、A+ 描述、调价队列、促销与折扣、订单列表/售后/标发、FBA 费差异、NFe 发票、店铺管理、运营计划与日志 |
| 财务与成本 | 19 | 财务概览到涉税报表：请款/收款、往来流水、结算中心、结账、广告发票、汇率折算、货源与资金链路、补录与修正、利润/业绩报表、费用、应收、发货结算、多渠道订单 |
| 组织与系统 | 12 | 账号管理、角色权限、我的账号、使用说明、仿真控制台、运行监控、AI 治理、中台监测、AI 治理闭环、附件中心、数据导入导出、对外接口 |
| 仓储作业 | 6 | 补货与断货、账实差异、库龄与处置、退货分级、入库质检、库存作业 |
| 采购与物流 | 5 | 选品与建档、采购管理、订单信息、在途与入仓、FBA 货件 |
| 我的工作台 | 3 | 部门工作台、全公司总览、全局概览 |
| 运营与客服 | 2 | 促销与页面、客服工单 |
| 决策与审计 | 2 | 审核与决策、审批与审计 |

下面按模块列出**核心页面**（Agent 直接相关 + 会改数据的作业页）及其内容；
纯列表/配置类页面（商品档案、价格任务、促销计划、店铺管理、用户角色等）不逐条展开，
字段与接口见各模块的 `接口文档.md`。

**我的工作台**

| 页面 | 内容 | 对应 Agent |
|---|---|---|
| 部门工作台 | 按部门渲染的 KPI、待办聚合、风险清单、库龄分布、权限边界、上下游接口；管理员可切换部门视角 | — |
| **P0 全公司总览** | 八个部门各三个指标 + 待办，点进去落到该部门工作台 | — |
| P1 全局概览 | 在库 SKU / 库存金额 / 超 90 天占比 / 可信度、风险清单、待办（`workbench:cross`） | — |

**仓储作业**

| 页面 | 内容 | 对应 Agent |
|---|---|---|
| P2 补货与断货 | 覆盖天数、逐日余额 B(t)、净需求、方案对比与冲突、采购草稿 | A1 `inventory_risk` |
| P3 账实差异 | 差异矩阵、口径说明、归因假设排序（含反证条件）、复核工单 | A2 `discrepancy` |
| P4 库龄与处置 | 库龄分桶、批次明细、处置方案净回收对比、不可售禁促销拦截 | A3 `aging_disposition` |
| P5 退货分级 | 退款/实物/质检三态、图像辅助分、分级建议、未质检回写被拦 | A4 `returns_grading` |
| **P17 入库质检** | 八道卡点逐关推进（外箱标 → 数量 → 品质 → 效期…）、不合格原因码、异常回流、卡点未过不算可售 | — |
| **P41 库存作业** | 盘点 / 调拨 / 报损三个页签：账面冻结、逐批录数、提交审批；调拨继承库龄；报损按分段扣并 500 美元以上加一级审批 | — |

**决策与审计**

| 页面 | 内容 | 对应 Agent |
|---|---|---|
| **P23 审核与决策** | 统一待办池（审批单 / FBA 索赔 / 账实差异）、认领 15 分钟租约、SLA 倒计时与超时动作、五分支决策（采纳/改后重提/驳回/升级/要求补充）、结构化原因码、批量采纳低风险、随机抽检、SLA 规则表 | — |
| P6 审批与审计 | 审批通过/驳回（理由 ≥5 字）、执行（幂等键）、动作日志、运行回放 | — |

**采购与物流**

| 页面 | 内容 |
|---|---|
| **P19 选品与建档** | 选品候选（做不做这个品）、推进/放弃立项并留原因、新 SKU 建档 + 首笔报价 |
| **P12 采购管理** | 净需求（覆盖 45 天 − 可用 − 在途，按 MOQ 取整）、采购单草稿→提交审批、供应商绩效 |
| **P20 订单信息** | 订单明细（商品/数量/计划日/发货方/收货地/各阶段费用/经手人）、采购计划、到货预定 |
| **P16 在途与入仓** | 在途批次逐批判断"能否接上缺口"、ETA 变更留痕、入仓及时率 |
| **P22 FBA 货件** | 货件台账、装箱明细、登记平台回执（接收数 → 差异自动开索赔）、索赔窗口倒计时、FBA 库存库龄与滞销判定 |

**运营与客服**

| 页面 | 内容 |
|---|---|
| **P13 促销与页面** | 促销方案（建→启动→结束）、页面健康分（四项扣分可追问）、清货候选 |
| **P14 客服工单** | 工单建单→接手→解决（必须写说明）→关闭、SLA 按业务时钟判定逾期、客户声音 |

**商品与运营**（2026-11 新增，领星式侧边栏 9 组 22 个菜单项，13 项复用 7 个页面）

| 页面 | 内容 |
|---|---|
| **P24 商品与刊登** | Listing（上下架 / A+ / 五点描述 / 人工库存采集，source=manual 照实显示；行内可发起 `sales_diagnosis` 销量诊断，按 `sales:run` 置灰）、刊登看板（4 组 + needs_content）、FBA 费差异 |
| **P25 调价与折扣** | 调价三步走（申请→审批→生效；降幅>30% 必须清货/促销原因、不能自审批、生效前重比价格）、商品折扣（低于成本需显式承认亏本） |
| **P26 平台订单** | 订单列表与详情（status=客户侧 / ship_status=我方，两个维度不合并）、售后订单 |
| **P27 自发货标发** | 待标发（按承诺时间升序）、标发强制跟踪号、订单规则启停、迟发统计 |
| **P28 缺货看板** | 复用 A1 风险口径 + 最晚下单日（断货日−平均交期），too_late 标红 |
| **P29 NFe 发票** | 巴西电子发票台账、24 小时作废窗口（`finance:fix`） |
| **P30 运营中心** | 运营日志（判断与交接）、运营待办（必须指回真实对象，P0 置顶，终态不可回退） |

**财务与成本**（19 页，共用 `finance:read`；写操作另需 `finance:draft` / `settle` / `fix`；
运行财务 Agent 另需 `finance:run`——它与 `finance:read` 分开，因为跑一次要花一次模型调用并写一条运行记录）

| 页面 | 内容 |
|---|---|
| F0–F7 概览与台账 | 财务概览、请款池、请款单、收款单、往来流水、结算中心、结账、广告发票 |
| F15–F17 口径与链路 | 汇率折算、货源与资金链路、补录与修正（改前改后全留痕） |
| P15 资金与成本 | 库存估值（按 SKU/仓/SKU×仓）、持有成本（按实际库龄摊）、采购敞口、金额审批台账 |
| F8–F14 报表 | 利润报表（含 A5 `profit_attribution` 归因面板）、业绩报表、费用管理、应收报告、发货结算报告、多渠道订单管理、涉税报表 |

**组织与系统**

| 页面 | 内容 |
|---|---|
| **P9 账号管理** | 账号增删改、部门/角色绑定、停用、重置口令（令牌即时失效）、登录审计 |
| **P10 角色权限** | 角色 × 权限点勾选矩阵，保存后该角色全部账号强制重新登录 |
| **P7 Mock 控制台** | 数据集重置、时间旅行、7 类故障注入、12 场景一键跑、不变量检查 |
| **P8 运行监控** | 6 个黄金 KPI、耗时趋势、依赖健康检查、告警 ack/close、运行链路 waterfall + 事件时间线 |
| **P21 AI 治理** | Prompt 版本与指纹、模型路由与成本、离线评测集与回归门禁、效果回流 |
| **P11 我的账号** | 身份卡、全系统权限清单（自有高亮 / 其他部门置灰）、改密 |
| **P18 使用说明** | 50 条内置页面说明（这页解决什么问题 / 操作步骤 / 字段口径 / 会卡住的地方）+ 术语表 + 常见问题 |

P2–P5 四个业务页的结论卡片右上角都有「人工修订」入口，改完立即重跑七段式校验。
每个页面右上角都有「本页说明」，与 P18 帮助中心同源（`apps/web/src/help/content.ts`）。

## 能力演进记录（2026-11-11 起，四轮）

下面是按轮次记的改造台账，每轮都写清了"关键决定"和"这一轮明确没做的"——后者的作用是防止
几轮之后把"没做"读成"做了"。数字（表数、权限点数）是当轮的数，不是当前值。

| 能力 | 落点 | 关键决定 |
|---|---|---|
| **真分页** | `core/paging.py`、`apps/api/paging.py` | 默认 `page_size=0`（不分页）保持旧契约，传了才在 SQL 侧 COUNT + LIMIT/OFFSET。统计块恒为全量口径——分页不该让指标卡片跟着翻页变。深翻页仍走 OFFSET，百万级要改 keyset |
| **附件** | `core/storage/`、`app_file`、`/files` | 落盘名用 ULID、原名只做展示（否则 `../../config.py` 就是一次任意写）；扩展名白名单不含 `.svg`/`.html`，因为前端与 API 同源托管；删除是软删且不删磁盘文件，物理清理由运维脚本按 `deleted_at` 批量做。根目录可用 `WH_FILES_DIR` 覆盖，测试与冒烟因此不必往真实的 `data/uploads` 里堆文件 |
| **虚拟接口** | `core/integrations/`、`/integrations` | 6 个外部系统（WMS/OMS/ERP/TMS/SCM/BI）统一注册，代理层统一注入延迟、失败率与调用计数。`kind=virtual` 明确标注当前是仿真实现；接真实系统只换实现，调用方不改 |
| **批量导入** | `core/imports/`、`/imports` | 预览一行不写库；提交默认「全对才导」；按 `code` / `sku+store` upsert；源文件自动留档成附件。单次上限 2000 行，超了拆文件 |
| **单据导出** | `/exports` | CSV 带 UTF-8 BOM（不带的话中文 Excel 必乱码）；只导明细不导汇总，避免与页面口径打架 |
| **AI 治理闭环** | `core/agents/governance.py`、`/ai/gate`·`/ai/releases`·`/ai/samples`·`/ai/closure` | 补上原来断掉的三根线：评测 `verdict` → 发布门禁（block 直接 409 并带回评测单号）；人工修订 → 回归样本（并入评测装载）；五段串成闭环视图并主动报 `gaps` |

表从 79 增至 82（`app_file` / `ai_eval_sample` / `ai_release`），权限点从 47 增至 51
（`file:read` / `file:write` / `file:purge` / `inventory:opening`）。

### 第二轮：把上一轮明确没做的四件事补掉

| 能力 | 落点 | 关键决定 |
|---|---|---|
| **游标分页** | `core/paging.py`、`?mode=keyset&after=…` | `(排序列, 主键) < (上一页最后一行)` 深翻页不减速；**故意不返回总数**——COUNT 要扫全表，与深翻页的目的相反，所以 `total` 恒为 `null`。附件 / 审计日志 / 渠道订单三个"一直往后拉"的列表接了它，后台表格仍用 OFFSET（要页码） |
| **内容嗅探** | `core/storage/sniff.py` | 扩展名白名单只挡后缀，挡不住 `invoice.exe.pdf`。判据是文件头魔数：`.pdf` 必须含 `%PDF`、图片必须是对应头，`MZ`/`ELF`/`Mach-O`/`#!` 一律拒；`.zip` 还要打开中央目录，内含 `.exe`/`.js` 直接拒 |
| **病毒扫描** | `core/storage/scan.py` | 直接实现 clamd 的 `INSTREAM` 协议（十行，不引依赖）。**没配 `CLAMAV_HOST` 就如实标 `skipped`**，绝不显示成"已检查"；连接失败记为 `error` 而不是 `passed` |
| **物理清理** | `core/storage/purge.py`、`/files/purge`、`scripts/purge_files.py` | 接口默认 `dry_run=true`，无人值守走 cron 脚本。清理后**保留台账行**并打 `purged_at`，下载返回 **410** 而不是 404——410 说"曾经存在、已销毁"，404 说"从来没有过"，后者会让审计以为单据没传过附件。孤儿文件默认只报告不删 |
| **期初库存导入** | `core/imports/opening.py`、`kind=opening_stock` | 不能当主数据灌：一次事务里建批次 + 拆四量分段 + 记台账 + **重建快照**，否则不变量 I1（分段之和=批次剩余）与 I2（快照=批次）立刻不成立。`batch_no` 已存在时整行报错，不做覆盖——覆盖会让台账里记过的 +500 与批次对不上 |
| **四个新页面** | `apps/web/src/pages/P37–P40` | 附件中心 / 数据导入导出 / 对外接口 / AI 治理闭环。同步补了 `uploadFile`、`downloadFile` 两个客户端助手（multipart 的 boundary 只能由浏览器生成；下载失败要读 JSON 错误体，否则会存出一个内容是 JSON 的"发票.pdf"） |

> P41 库存作业页的说明放在下一节的第三轮里——它不只是"又一个新页面"，而是补上了一个断链。

### 第三轮：把"能看不能改"的窟窿补上

这一轮的起点不是需求，是一次自查发现的断链：`apps/api/routers/inventory.py` 原本只有四个
GET（positions / ledger / batches / snapshots），库存**只能读不能写**；而期初导入的说明、
页面提示、README 三处都写着"要改数量请走盘点差异"——指着一个界面上根本不存在的功能。
文档说谎比功能缺失更坏，因为读的人会按它做决策。

| 能力 | 落点 | 关键决定 |
|---|---|---|
| **盘点单** | `core/inventory/stock_docs.py`、`/inventory/counts` | 建单那一刻**冻结账面数**，之后业务继续跑也不会让差异变成移动靶（否则永远盘不平）。未录数的行是 `NULL` 而不是 0，提交时被拦住——把"没盘"当"盘亏"，一次盘点就能凭空写出几十条盘亏。零差异必须写备注：零差异是结论，不写依据的结论没人能复核 |
| **调拨单** | `/inventory/transfers` | 调入批次命名 `原批次号-T1`，**继承原批次首次入库时间**（不变量 I4）。不这么做，货从 A 仓挪到 B 仓就变成"新货"，库龄归零，滞销判定集体失灵——这是仓库系统里最常见的一种账实相符却决策出错 |
| **报损单** | `/inventory/scraps` | 必须指明从哪个分段扣。原因 ≤5 字直接 422；500 美元以上自动进第二级审批（`exec`）。分段与凭证附件号是必填的，因为"东西没了但说不清从哪一类没的"在复盘时等于没记录 |
| **四量原子增减** | `core/inventory/stock_ops.py` | 所有改数量的路径都只走 `apply_delta()`，它在同一次写里更新分段**和** `qty_remaining`，并在函数内断言非负。扣减顺序固定为 可售 → 预留 → 冻结 → 不可售：宁可少卖也不要超卖，反过来先冲冻结等于拿被订单锁住的货去平账 |
| **审批后执行** | `core/gate/approval.py`、`stock_docs.apply_approved()` | 单据状态机与审批状态机是两套，`apply_approved` 是唯一的接缝。`rejected` 走回滚分支；`partially_approved` / `expired` **不执行**——多级审批没走完就等于没批。调拨在执行时会重新校验可售数量，因为"批准时够"不代表"执行时够" |
| **审计哈希链** | `core/obs/audit_chain.py`、`/audit/integrity` | `entry_hash = sha256(prev_hash + "\|" + 规范化 payload)`，由 Session 的 `before_flush` 统一封存，业务代码不用记得去算。**链序用主键 ULID，不用 `created_at`（仿真能时间旅行，按时间排会得到假断裂），也不用 `log_no`（单号前缀从 `LOG-` 改成 `ALOG-` 之后字典序整体错位，校验报两处断链而数据其实没错）**——单号是给人看的业务标识，拿它当物理顺序是把展示层的决定泄进了存储层 |
| **故障注入补测** | `tests/test_fault_injection.py` | 7 类故障的覆盖率从 21% 提到 84%，过程中改掉两个真 bug：短装会超扣批次剩余（破坏 I1）、预留泄漏在有预留分段时`applied=true` 但什么都没做 |

**这一轮明确没做的**（写在这里，免得被当成已完成）：

- 哈希链只能证明"应用写入的行没有被改过"。有数据库写权限的人可以重算整条链，让篡改
  自洽——真正的防篡改需要把链头定期锚定到系统之外（对象存储 / 时间戳服务），这里没有做。
- 盘点是"全仓或单 SKU"两档粒度，没有按库位/批次段抽盘，也没有循环盘点计划（ABC 分类、
  按周期自动生成盘点任务）。

### 第四轮：店铺域（2026-11-28 / 11-29）

这一轮把"店铺"从一个散落 7 张表的自由文本变成有授权的实体，也是全系统第一条真正对外部平台说话的链路。

| 能力 | 落点 | 关键决定 |
|---|---|---|
| **店铺注册表** | `core/db/models.py`（`store` / `store_credential` / `store_auth_session` / `store_sync_run`）、`core/stores/service.py` | 不引入 `store_id` 外键，用 `store.name` 唯一键与历史 `store_name` 对齐——改 7 张表的主关联键会牵动订单、结算、发票的既有口径，收益远小于风险；代价是改名要级联，所以"授权后只允许改一次 + 落审计" |
| **授权链路** | `core/stores/oauth.py`、`tokens.py`、`refresh.py` | 一次性 `state`（10 分钟）存库不存内存；回调结果走 `location.search` 而不是 hash——hash 路由是 `split("/")`，`#p43?auth=ok` 会解析成非法 key 并静默回首页 |
| **平台适配器** | `core/stores/providers.py` | `Provider` 协议 7 个方法 + 三实现（amazon / tiktok / sandbox）。沙箱跑**同一条真实链路**，只有平台端是仿真；`live` 缺凭证直接 503 并列缺失变量名，不静默降级 |
| **业务签名** | `core/stores/signing.py` | SigV4 用 AWS 官方 `get-vanilla` 向量守着；TikTok 的 `timestamp` 用墙钟（业务时钟会时间旅行，平台按 ±5 分钟校验会一律 106004） |
| **同步写数** | `core/stores/sync.py`、`schedule.py` | 平台覆盖事实、不动判断：Listing 只改价格/状态/`synced_at`，不碰运营维护的 A+/描述状态；订单日汇总只 upsert 近 30 天。Orders API 没有退款/佣金/广告费，这三项写 0 不估算 |
| **店铺级数据权限** | `core/stores/filter.py`、`ShopScope` | 与仓库维度并列表达，而不是加一个 `store_id` 参数到处传；顶栏切换器一改，财务/订单/结算/FBA 的筛选口径同步收窄 |

**这一轮明确没做的**：Walmart / Shopify / 独立站没有可对接通道，店铺记 `manual` 人工维护；
live 模式**尚未用生产凭证联调**，上线前要拿一家真店对账 Listing 条数 / 30 天订单数 / GMV。
设计与实施记录见 [`运营模块/03_多店铺与店铺授权方案.md`](docs/运营模块/03_多店铺与店铺授权方案.md)。
- 调拨只有仓到仓，没有在途状态：批准即移库，不存在"发出但未收到"的中间态。
- 报损没有审核后的处置流程（退供 / 销毁 / 折价），报损即出账。

## 核心设计（答辩时最容易被追问的 12 点）

1. **数值不由模型产出。** 11 个计算签名（`core/calc/`）全是纯函数 + `Decimal`，
   `inputs / steps / parts` 全量回填，可复算；LLM 只写措辞，失败即回落模板。
2. **七段式输出 + 5 条强校验。** 结论/证据/假设/协作/动作/待确认/风险/复盘；
   证据缺 `source_table`、`source_pk`、`snapshot_version` 直接 500，假设超过 5 条直接 500，
   出现"已调账""已下单"等完成态措辞直接 500。
3. **写操作必过闸门。** 草稿 → 审批（24h 过期、驳回理由 ≥5 字）→ 执行（幂等键
   `sha256(agent|action|business_key|snapshot_version)`）；执行会立即生成新快照，
   否则"当前快照"与批次对不上（不变量 I2）。
4. **证据可溯源。** 「可售 300」能点回到 `v_inventory_position` 的一行，
   再由该行关联到库存流水；`/api/v1/evidence/{id}` 返回来源行 + 快照 + 关联流水。
5. **仿真不是改日期。** 时间旅行 = 逐日重放收货/出库事件 + 每日重建快照；
   故障注入在数据层（短装、晚到、错放、预留泄漏、重复入库、负库存、跨系统不同步）。
6. **扩展性只加不改。** 新模块 = 新增 `modules/<name>/` 目录 + 在 `modules/__init__.py` 加一行；
   `core/` 一行都不用改。三条 import 契约把它变成机器可验的事实：
   `core` 不依赖上层、Agent 逻辑与业务模块不直连 ORM、计算服务不调 LLM。
7. **过程跟踪全是真数据。** 一次运行落 13 个 span（1 server → 1 agent → 11 tool），
   父子关系构成 waterfall；黄金指标按**分钟桶**聚合（成功率 / 降级率 / P50·P95·P99 /
   工具失败率 / 待审批积压 / 告警积压 / 磁盘饱和度）。
   三个刻意的取舍：**降级不算失败**（能力受损但可用，算成失败会让这个指标被习惯性忽略）、
   **墙钟与业务时钟分离**（`agent_run.created_at` 用真实时间，否则时间旅行后监控全空）、
   **提交在响应发出之前完成**（由中间件收尾：先落业务、再写 span，监控失败绝不回滚业务）。
8. **人工能改，而且改得可审计。** 修订是**追加而非覆盖**：每一次落一行
   `output_revision`（before/after 全量快照 + diff + 修订人 + 理由 + 校验结果），
   12 种操作（改结论 / 增删动作 / 补充证据 / 加风险 / 改复盘计划…），
   `expected_revision` 乐观锁防并发覆盖，改完**重跑七段式校验**（人改出来的也得合规），
   改动作会把原 pending 审批置 `superseded`（改了就重签），
   人工证据必须带 `basis` 才能与模型推断区分开。
9. **默认就能上生产边界。** `AUTH_MODE=token` 时 Bearer → 角色映射，未知角色 401 绝不回落 viewer；
   读/写分离令牌桶（看板轮询不会挤掉写操作）；请求体上限 2 MB；
   一行一条的 JSON 日志带 trace_id；`/health/live` 与 `/health/ready`（7 项依赖检查）；
   启动即 `apply_migrations()`——老库自动补列并回填，不会出现「新库正常、老库 500」。
10. **审核不是两个按钮，是一条可追责的链路。** 统一待办池 `review_item` 把审批单 / FBA 索赔 /
   账实差异汇到一个池子（`(source_type, source_id)` 唯一），**读时补池**而不是建单时推——
   三个来源都改一遍推送逻辑，漏一个不会报错。认领带 15 分钟租约（过期自动释放），
   SLA 按"来源 × 风险"配规则，超时动作只有升级 / 告警 / 退回，**服务层硬拒 `auto_approve`**。
   五分支决策里 `modify` = 原单驳回 + 按新内容重新建单重走审批，绝不"改一下就通过"。
   每一步写 `review_event`，批完的由抽检复核（不合格打回并累加返工次数）。
11. **收货方不同，就是两个域。** 自有仓的货看 P16（物流协调，只改 ETA），发往亚马逊的货看 P22
   （FBA）。状态机不可跳级、缺字段拒绝推进、平台回执一旦登记即锁定接收数、
   差异自动开索赔并倒计时（≤30 天标红、过期落账）。FBA 库存只按最新快照，不做二次推算。
12. **模型这一层也要可治理。** Prompt 带版本与指纹、真实版本落库（不写死 v1）；
   模型路由按任务分级，成本按 token 估算并落账；离线评测集跑门禁、失败明细与历史对比；
   新增失败才算回归。治理页与运行监控分开授权（`ai:govern` ≠ `observability:read`），
   因为前者能看到模型花掉多少钱。

## 与开发文档的偏差（都是实现时才暴露的问题，已在代码里注释）

| # | 偏差 | 原因 |
|---|---|---|
| 1 | 新增表 `batch_segment`（批次 × 可售状态 × 数量） | 快照的四量（可售/预留/冻结/不可售）无法只靠 `batch.qty_remaining` 表达，C1「可售 300」与 C6「调拨不重置计龄」都无法验证 |
| 2 | 需求基线改为"剔除缺货日的均值" | 按自然日数除会把「缺货导致 0 销量」当成「需求消失」，时间旅行到第 20 天时反而看不到风险 |
| 3 | 新采购可售日不做周末顺延 | 需求基线是自然日 42 天；顺延会让可售日与文档差 1 天，对账困难 |
| 4 | 证据 id 加 run 前缀（`<run>-EV-0001`） | Agent 内的 `EV-0001` 只在单次运行内唯一，跨运行会撞主键 |
| 5 | `viewer` 不具备 `run_agent` 权限 | 运行 Agent 会写审计、动作草稿与审批单，属于写边界 |
| 6 | 执行动作后立即生成新快照 | 不变量 I2 要求「快照数量 = 批次推导值」，否则调拨后立刻失衡 |

### 生产化阶段新增的 6 项（表数 31 → 36）

| # | 偏差 | 原因 |
|---|---|---|
| 7 | 新增 `trace_span` / `metric_point` / `alert_event` / `output_revision` / `schema_migration` 五张表 | 可观测与人工修订必须**落库**才能跨进程、跨重启追溯；只打日志无法支撑「点开一条运行看链路」 |
| 8 | span 与业务写**同库同事务**，请求级 span 在业务 commit 之后用独立连接写 | SQLite 单写锁：同事务会和业务抢锁；放在 commit 之前又会让 span 失败回滚业务（用户看到 200、库里没数据） |
| 9 | `agent_run` 增 `created_at`（墙钟），指标窗口用 `coalesce(created_at, started_at)` | 业务时钟可被 Mock 拨到过去，用它过滤监控数据会出现「时间旅行后监控全空」这种假故障 |
| 10 | 耗时改用 `time.perf_counter()` 而非业务时钟差值 | 同上，时间旅行后业务时钟算出的耗时恒为 0 |
| 11 | 成功率口径改为 `status not in ("failed","cancelled")`，另给 `failure_rate` | 降级是「能力受损但可用」，把它算成失败会让成功率永远难看，运维就会习惯性忽略这个指标 |
| 12 | `POST /mock/reset` 默认回退业务时钟（`reset_clock=true`） | 上一轮场景把时钟旅行到第 20 天后，重置不清时钟会让后续场景断言错位——重置的生产语义本就该回到初始状态 |
| 13 | 事务提交提前到**响应发出之前**（中间件 `finalize_request`） | FastAPI 的 yield 依赖在响应之后才收尾：客户端拿到 200 立刻回查链路会 404，因为数据还压在未提交事务里。真 HTTP 冒烟才暴露的问题 |
| 14 | span 的 `failed_count` 只统计 `status=error`，降级单列 `degraded_count` | 同第 11 条：把 degraded 算成失败，瀑布图上永远一条红线，运维就会无视它 |
| 15 | agent span 的时间轴改用**墙钟**（与 tool span、请求 span 一致） | 混用业务时钟会让父节点和它自己的子节点在瀑布图里排到不同年份 |
| 16 | 重置（`wipe`）连带清 `trace_span`/`metric_point`/`alert_event`/`output_revision`，并给 `/stats` 加 `orphan_spans` | 不清就会攒出指向已删运行的孤儿 span，看板上表现为「点进去啥也没有」，比没数据更误导 |

### 业务扩展阶段新增的 7 项（表数 36 → 73）

| # | 偏差 | 原因 |
|---|---|---|
| 17 | 审核池改为**读时补**（`ensure_items`），不在建单时推送 | 三个来源（审批单 / FBA 索赔 / 账实差异）各改一遍推送逻辑，漏一个不会有任何报错；读时补漏不掉，代价只是首次打开慢几十毫秒 |
| 18 | 池维护抽成 `maintain()`：独立短事务 + 进程内串行 | 在请求事务里补池子＝先持读快照再升级写锁，SQLite 下表现为偶发 500 `database is locked`；并发补池还会撞 `(source_type, source_id)` 唯一键。每条入池包 savepoint 吞冲突，维护失败只告警不影响读 |
| 19 | 源单据终结时置 `cancelled`（"已出池"）而非删除 | 审批批完了审核台还挂着"待认领"是典型的信息错位；删除又会丢掉轨迹。留一行状态 + 轨迹，问"这单怎么出池的"还能答 |
| 20 | 超时动作**不提供** `auto_approve` | 每张单都涉及资金或库存，无人签字放行等于没有审批。`check_timeout_action()` 硬拒，规则表下拉里也没有这一项 |
| 21 | 审核台与审批页拆成两套权限（`review:*` ≠ `approval:*`） | 一张单可以在审核台被认领、升级、要求补充，而审批状态完全没变。合成一套就表达不了"过程"与"结果"的区别 |
| 22 | 演示基线推演已决策样本时，提交时间与决定时间**同步回退** | 只回退决定时间会造出"先批后交"，平均处理时长算成负 620 分钟；统计里另剔除负值样本兜底 |
| 23 | FBA 索赔的证据读**当前工单**而非入池快照 | 事项是入池那一刻的副本，工单可能在入池后补了材料；读快照会把后补的证据判成"没有证据" |

## 演示数据集（mock/datasets）

8 个数据集 = 8 个 SKU，每个代表一类真实库存处境，重置后一起装载（`--dataset all`，也是默认值）。
数字都经过校准，能直接算出覆盖天数、缺口日与净需求；`scripts/gen_demo_datasets.py` 可重新生成，
生成时按不变量 I1（分段之和 = 剩余量）与 I4（调拨批次继承计龄）自检。

| 数据集 | SKU | 形态 | 关键事实（10-04 基线） |
|---|---|---|---|
| `sku_a_v1` | SKU-A 折叠收纳盒 | 基线样本 | 可售 300 / 日销 25 → 覆盖 12 天，在途 500 于第 42 天可售 |
| `sku_b_v1` | SKU-B 浴室置物架 | 文档案例 | 可售 320 / 日销 80 → 覆盖 4 天，净需求 1520（对应业务文档算例） |
| `sku_c_v1` | SKU-C 折叠露营桌 | 畅销断货 | 可售 160 / 日销 38.9 → 覆盖 4.1 天；在途 500 但要 10 天后才可售 |
| `sku_d_v1` | SKU-D 加厚防潮垫 | 滞销超龄 | 三批入库 106~177 天，可售 920 / 日销 6.4 → 覆盖 143 天、占用资金 20,020 USD |
| `sku_e_v1` | SKU-E 真空压缩袋 | 促销拉升 | 平时日销 30，促销 uplift 2.4 → 7 日均 51，覆盖被拉到 10.2 天 |
| `sku_f_v1` | SKU-F 折叠收纳凳 | 跨仓失衡 | WH-A 可售 620（够 56 天）/ WH-B 卖空（覆盖 0 天、次日缺口） |
| `sku_g_v1` | SKU-G 厨房置物架 | 退货高发 + 账实差异 | 3 单待质检；盘点账面 360 / 实盘 328（差 32 件、723.20 USD） |
| `sku_h_v1` | SKU-H 硅胶水壶 | 新品尝鲜 | 只有 12 天销量史、无在途，覆盖 8.6 天（样本少，日均置信度低） |

数据量：8 SKU × 9 个 SKU×仓、18 个批次 / 31 个分段、252 条销售日报、3 张采购单、7 单退货、2 条促销计划。

**故障注入默认全关**：7 类缺陷的 `params` 已钉在 SKU-A 的批次上，答辩时在 P7 打开任意一项，
只会影响 SKU-A，不会污染其他 SKU 已校准好的形态。

## 常用命令

```bash
make reset          # 清库 + 重新导入全部演示数据集（8 个 SKU）
make invariants     # 只跑 I1–I6
make scan           # 告警巡检：超期审批 + 不变量，写库并 5 分钟内去重
make alerts         # 列出未确认告警
make obs            # 打印黄金指标（成功率 / P95 / 工具失败率 / 积压）
make help           # 全部入口
```

`scripts/scan_alerts.py` 直接读库、不走 HTTP —— 服务挂了也能用它查现场。

```bash
# 先登录换令牌（默认 jwt 模式；dev 模式可直接用 X-Role 头，仅限本机调试）
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"Demo@2026"}' | python -c "import json,sys;print(json.load(sys.stdin)['data']['token'])")
AUTH="Authorization: Bearer $TOKEN"

# 跑单个场景（也可在 P7 页面点「运行」）
curl -X POST -H "$AUTH" http://127.0.0.1:8000/api/v1/mock/scenarios/S01_baseline_gap/run

# 看一次运行的链路与黄金指标
curl -H "$AUTH" http://127.0.0.1:8000/api/v1/observability/trace/<trace_id>
curl -H "$AUTH" "http://127.0.0.1:8000/api/v1/observability/summary?window_minutes=60"

# 人工改结论（乐观锁，expected_revision 不匹配返回 409）
curl -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"expected_revision":0,"reason":"现场盘点确认数量无误，补充人工核实情况",
       "ops":[{"op":"set_conclusion","value":{"conclusion":"经现场复核，可售 300 件属实，风险降级为观察。"}}]}' \
  http://127.0.0.1:8000/api/v1/runs/<run_id>/revisions

# 确认并关闭告警
curl -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"note":"已扩容磁盘并复核，指标恢复"}' \
  http://127.0.0.1:8000/api/v1/observability/alerts/<alert_no>/ack
```

> 用某个部门账号登录，能调通的接口就是这个部门权限范围内的那一部分。
> 例如 `chenhao`（采购专员）登录后调 `/org/users` 会得到 403 —— 这不是配置错误，是设计。

一次完整的自检（需要服务已启动）：

```bash
.venv/Scripts/python.exe scripts/smoke_prod.py
```

它按真实 HTTP 依次走：运行 Agent → 查链路 → 看时间线 → 人工修订 → 并发冲突必须 409 →
修订历史与 diff → 输出带修订痕迹 → 告警 ack/close → 黄金指标。
这几步专挑 TestClient 抓不到的问题：比如「响应已返回、事务还没提交」这种时序缺陷。

本轮改造另有一份冒烟脚本（31 条断言，打的是运行中的真实服务）：

```bash
# 先以 dev 鉴权起一个一次性库，附件也导到独立目录
DATABASE_URL="sqlite:///./data/smoke.db" AUTH_MODE=dev WH_ALLOW_DEV_AUTH=1 \
WH_FILES_DIR="data/_smoke/uploads" \
.venv/Scripts/python.exe -m uvicorn apps.api.main:app --port 8099

bash data/_smoke/smoke.sh     # 期望：PASS 31 / FAIL 0
```

覆盖九组：6 个虚拟接口均为 `virtual` 与故障注入、上传下载字节一致、`.exe` 被拒、
导入预览/提交、导出 BOM、OFFSET 分页与单页上限、游标分页（`mode=keyset`、`total=null`、坏游标 400）、
内容嗅探（伪装 PDF / 改名后的 MZ 都被拒）、清理默认 dry-run 与清理后 410、孤儿查询、
期初库存导入（四量之和 = 112、重建快照、重复批次号被拒）以及**导入后不变量全部成立**。
脚本用 `X-Role` 头，所以服务必须是 `AUTH_MODE=dev`，jwt 模式下会全部 401。

界面侧另有一条 DOM 断言脚本（25 条，含截图与控制台零错误检查）：

```bash
# 注意：必须是 jwt 模式的服务——dev 模式带令牌会被判 token_mismatch
DATABASE_URL="sqlite:///./data/smoke.db" WH_FILES_DIR="data/_smoke/uploads" \
.venv/Scripts/python.exe -m uvicorn apps.api.main:app --port 8098
.venv/Scripts/python.exe data/_ui_check/check_new_pages.py   # 期望：PASS 25 / FAIL 0
```

## 环境

- Python 3.11+（`requires-python = ">=3.11"`；CI 与镜像统一用 3.12，实测 3.13.x 亦可）、Node 20+（实测 22.22.2）
- 数据库：默认 SQLite（WAL）；切 PostgreSQL 只需改 `DATABASE_URL`，模型层无 SQLite 方言依赖。
  CI 有一条独立的 PostgreSQL 作业跑全量测试 + 迁移演练——「SQLite 上绿不代表换库能跑」这句话
  已经被三个真实缺陷证明过（`CREATE VIEW IF NOT EXISTS`、`VARCHAR(32)` 装不下 33 字符的 id、`GROUP BY` 漏列）。
- 内部系统（WMS/OMS/ERP/TMS/SCM/BI）均为 Mock Adapter，接口形态对齐真实系统，
  未来接真系统只需替换 `mock/adapters/mock_all.py` 的六个类，业务代码不动。
- **对外部平台（Amazon / TikTok Shop）走的是真端点**，见下节。

## 店铺域（真实平台接入）

`core/stores/` 是唯一一条不是仿真的对外链路：

| 文件 | 职责 |
|---|---|
| `providers.py` | `Provider` 协议 + 三实现：`amazon`（LWA/SP-API 端点与参数名）、`tiktok`（Shop Open API）、`sandbox`（本地仿真同意页） |
| `signing.py` | AWS SigV4、TikTok HMAC-SHA256。三个易错点有注释与用例：查询串按编码后排序、路径 `/` 不编码、`x-amz-access-token` 必须参与签名 |
| `crypto.py` / `credentials.py` | 凭据 AES-256-GCM 加密落库，`key_version` 支持轮换；缺 `cryptography` 时 503 并提示装 `.[stores]`，**不回落明文** |
| `tokens.py` / `refresh.py` | 令牌到期前续期；`invalid_grant`（卖家撤销授权）不重试，置 `revoked` 等重新授权 |
| `sync.py` / `schedule.py` | 同步编排（资料 / Listing / 近 30 天日汇总），进程内巡检 + 外部 cron 入口 |
| `filter.py` | `ShopScope`：仓库与店铺两维数据权限 |

模式开关：`STORE_OAUTH_MODE=sandbox|live`。缺凭证时 live 直接报错，不静默降级——"页面正常、数据是假的"是最坏的失败模式。
细分设计与实施记录见 [`运营模块/03_多店铺与店铺授权方案.md`](docs/运营模块/03_多店铺与店铺授权方案.md)。

## 交付与运维

```bash
python scripts/ci.py                 # 一键本地 CI：ruff → 分层契约 → 测试 → C1–C12 验收 → 前端构建
make backup                          # 一致性备份到 data/backups（含 sha256 与行数 manifest）
python scripts/backup.py --list      # 看已有备份
python scripts/backup.py --restore <file> --yes   # 恢复（会先另存当前库）
docker compose up -d --build         # 容器化部署，数据挂 ./data 卷
```

- **CI**：`.github/workflows/ci.yml` 只负责装环境，真正的步骤收在 `scripts/ci.py`，
  两个平台共用一份逻辑，避免 YAML 慢慢跑偏。跳过 ≠ 通过，汇总会分开报「通过/失败/跳过」。
  作业分三条：后端（SQLite + 覆盖率门槛 + C1–C12 验收）、PostgreSQL（全量测试 + 迁移演练）、
  K8s 清单自检（kustomize 渲染 + 静态断言，不连集群）。
- **备份**：不是 `cp wh.db`。WAL 模式下主文件可能缺最新事务，脚本用 SQLite backup API 做一致性快照，
  备完立刻 `integrity_check` + 数关键表行数，并写 manifest；PostgreSQL 走 `pg_dump -Fc`，
  允许写成 `WH_PG_DUMP_BIN="docker exec -i wh-pg-1 pg_dump"` 把归档从容器管道接出来。
- **容器**：两段构建（node 编译前端 → python 运行），非 root 用户、`HEALTHCHECK` 用 python 自检
  （slim 镜像不带 curl）、数据走卷。SQLite 只允许单写者，**不要开多 worker**。
- **K8s**：`deploy/k8s`（base + staging/prod overlay），含 HPA、PDB、NetworkPolicy、Ingress、
  迁移 Job 与 `scripts/k8s_check.py` 上线前自检；清单字段写错在 CI 就红，不等 apply 才发现。
- **安全基线**：`X-Content-Type-Options` / `X-Frame-Options` / `Referrer-Policy` /
  `Permissions-Policy` / `Content-Security-Policy` 由中间件统一补齐；CORS 白名单走
  `CORS_ORIGINS`，启动即校验，拒绝 `*`。
- **运维细节**（故障处置表、发布回滚、值班三指标）见 [`RUNBOOK.md`](./RUNBOOK.md)。
- **镜像验证记录**：`docker build` 实机构建通过（280MB，两段构建，运行层非 root uid 10001）；
  容器实测 health 200、`HEALTHCHECK` 转 healthy、前端产物与 `/assets` 可访问、SPA 深链接可用、
  目录穿越被拒（返回首页而非源码/库文件）、未知 `/api/**` 返回 404 JSON、五项安全头齐备；
  宿主目录挂载可读写，老库进容器会自动补建索引并保留原有数据。
- **幂等键约定**：客户端必须按「同一业务动作」确定派生（`idempotencyKey("exec", actionId)`），
  **不能掺时间戳或随机数**——否则重试永远命中不了幂等，等于没做。服务端会比对
  `request_hash`：同键同请求返回首次回执，同键换动作直接 400，首次仍在处理中则要求等待。

## 上生产前还要做什么（诚实清单）

| 项 | 现状 | 差距 |
|---|---|---|
| 鉴权 | Bearer token → 角色映射，token 写配置 | 未接 SSO/OIDC，token 轮换靠改配置重启 |
| 限流 | 进程内令牌桶 | 多副本需换 Redis 或网关层限流 |
| 迁移 | 声明式补列 + 回填 | 未引 Alembic，删列/改类型需手工写 SQL |
| 可观测 | 自建 span + 分钟桶指标，落同库 | 多副本或高写入量应落 OTel Collector + Prometheus，`core/obs` 是接口边界，替换不碰业务 |
| 告警 | 落库 + ack/close；`scripts/alert_push.py --loop` 按 `ALERT_WEBHOOK_URL` 外推（compose 里 `notifier` 服务） | 只推通用 webhook，钉钉/企业微信的签名与模板需各自适配；推送失败无重试队列 |
| 并发 | `expected_revision` 乐观锁 | 审批与执行之间无分布式锁，多实例下靠幂等键兜底 |
| 幂等 | 键 + `request_hash` 比对；同键重试返回首次回执，键被挪用直接 400 | 键由客户端生成，服务端无法强制；跨实例仍靠唯一键约束 |
| 备份 | SQLite 用 backup API 做一致性快照 + `integrity_check` + 行数 manifest；PostgreSQL 用 `pg_dump -Fc`（支持 `docker exec` 前缀） | 未做定时任务；PG 恢复依赖客户端版本不低于服务端 |
| 部署 | Dockerfile + compose；**K8s 清单已备**（Kustomize base + staging/prod、HPA、PDB、NetworkPolicy、Ingress、迁移 Job），CI 有清单自检作业 | 未配 TLS 终止与 WAF（交给 Ingress/网关）；默认单副本（SQLite 单写者），多副本须先切 PostgreSQL |
| 店铺域 | 授权 / 签名 / 续期 / 同步 / 店铺级数据权限全部实现，`live` 只切开关 | **未用生产凭证联调**：需平台应用资质、公网 HTTPS 回调、域名备案；上线前拿一家真店对账 Listing 条数 / 30 天订单数 / GMV |
| 前端测试 | 类型检查 + 构建 + 接口层封装；P23 审核台与 P37–P41 五个新页面有 Playwright 脚本（`data/_ui_check/`），DOM 断言 + 截图 + 控制台零错误 | **E2E 未入 CI**：脚本靠人触发；其余页面交互仍靠手工点 |
| 附件 | 本地卷 + 软删 + 保留期物理清理（`purge_files.py` 可 cron）；单文件 20MB、扩展名白名单、魔数嗅探、sha256 留档 | 多副本部署须换对象存储（`LocalFileStore` 是唯一接口边界）；清理未配定时任务，靠运维加 cron |
| 病毒扫描 | clamd `INSTREAM` 已实现，配 `CLAMAV_HOST` 即生效 | 默认没配 ⇒ 全部附件标 `skipped`（只做嗅探）。**上线前必须接一台 clamd**，否则"扫过没有"这个状态永远是"没有" |
| 批量导入 | CSV，2000 行/次，预览 + upsert，源文件留档；期初库存按批次+分段+台账+快照四件事落库，写前做不变量自检 | 不支持 Excel 多 sheet；期初导入**不覆盖已有批次**（导入是建账，改账请走「库存作业」页的盘点单，需审批后生效），也不支持冲销 |
| 分页 | 双模式：OFFSET（要页码/总数）+ 游标 keyset（深翻页不减速） | 游标模式不返回总数（刻意），前端只能"往后翻"；只接了附件/审计日志/渠道订单三个列表 |
