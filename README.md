# 智能电商管理平台（WH-CORE + 部门登录权限）

跨境电商经营底座：**一个 core + 四个 Agent + 一套仿真世界 + 十二屏前端 + 8 部门登录体系**。
按《02 需求文档 v2》《03 开发计划 v1》《04 接口文档 v1》《05 表设计 v1》《06 任务卡 v1》实现，
每个数字都能点回一条来源行与一个快照版本。

在生产级能力上做了四件事：**部门级登录与权限**（8 部门 / 9 角色 / 26 权限点）、
**全链路可观测**（span / 黄金指标 / 告警）、
**人工增改**（HITL Edit，不只是审批通过/驳回）、**运行加固**（鉴权 / 限流 / 迁移 / 探针 / 结构化日志）。

> 系统从"仓储模块"扩展而来：仓储仍是业务纵深最深的一个域（四个 Agent 都在这里），
> 但登录、组织与权限已经按整家公司建模——采购、运营、客服、财务、物流、管理层
> 各有独立账号，登录后只看到与自己职责相关的那一部分。
> 权限体系的设计与账号清单见 **[AUTH.md](AUTH.md)**。

```
wh-agent/
├─ core/                    # WH-CORE 底座：算、查、闸门、Agent 执行带（不依赖任何业务模块）
│  ├─ auth/                 # 部门级登录：PBKDF2 口令 / HS256 令牌 / 权限矩阵 / 组织维度种子
│  ├─ obs/                  # 可观测：tracer（span）/ metrics（黄金指标）/ alerts / ratelimit / 日志
│  ├─ hitl/                 # 人工增改：12 种修订操作、乐观锁、修订后重校验
│  └─ db/migrate.py         # 轻量迁移器：补列 + 回填 + schema_migration 台账
├─ modules/                 # 业务模块：inventory_risk / discrepancy / aging_disposition / returns_grading
│  └─ _example_inbound_forecast/   # 扩展性验收用的占位模块（enabled=false）
├─ mock/                    # 仿真世界：数据集、事件重放、7 类故障、12 个业务场景
├─ apps/api/                # FastAPI：79 个接口，统一 {data, meta, error} 封套
├─ apps/web/                # React 18 + TS + AntD 5 + ECharts：登录页 + 十二屏
├─ scripts/                 # init_db / seed / reset / demo / verify / launcher（一键启动器）
└─ tests/                   # 214 个用例（17 个文件）：计算契约 / 闸门 / 输出契约 / 接口 / 场景 / 扩展性 / 修订 / 可观测性 / 认证与权限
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
make install          # 或：python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"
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
make test      # 171 个用例
make verify    # pytest + C1–C12 场景 + I1–I6 不变量，失败即非零退出
make lint      # ruff + 三条分层依赖契约（import-linter）
make demo      # CLI 依次跑 4 个 Agent，打印七段式结论
make scan      # 告警巡检（超期审批 + 不变量），写库并去重
make obs       # 打印黄金指标（成功率 / P95 / 工具失败率）
```

`make verify` 的输出就是答辩时可以投屏的那张表：

```
  S01_baseline_gap       C1 / C10  PASS  10/10 断言
  ...
  S12_replay             C12       PASS  9/9 断言
  用例覆盖：12/12
  不变量：6/6 通过
结果：PASS —— 12 个场景 + 全部不变量通过，可交付
```

## 部门与登录权限

打开系统先到登录页，用部门账号进入；登录后左侧菜单只显示该部门被授予的功能。
默认口令统一为 `Demo@2026`，登录页可点击演示账号卡片直接进入。

| 部门 | 角色 | 账号 | 登录后可见 |
|---|---|---|---|
| 仓储部 | 仓储主管 / 作业员 | `liuyang` / `wangfang` | 补货、差异、库龄、退货、审批（+ 在途只读） |
| 采购部 | 采购专员 | `chenhao` | **采购管理**（算净需求、下单、提交审批）、补货只读、在途跟踪、审批只读 |
| 运营部 | 运营专员 | `zhaomin` | **促销与页面健康**、补货、库龄、退货 |
| 客服部 | 客服专员 | `sunli` | **客服工单与客户声音**、退货分级 |
| 财务部 | 财务分析 | `zhouqiang` | **资金与成本**（估值/持有成本/敞口/台账）、采购只读、库龄、审批只读 |
| 物流部 | 物流协调 | `wujun` | **在途与入仓**（逐批判断能否接上缺口、改 ETA）、采购只读、补货、差异 |
| 管理层 | 管理层 | `zhangwei` | **全公司总览** + 全局概览 + 八部门只读 + 审批决策 + 运行监控 |
| 系统管理 | 系统管理员 | `admin` | 全部，含账号、角色权限、仿真与监控 |

完整清单、权限点表、令牌设计与扩展步骤见 **[AUTH.md](AUTH.md)**。

三个要点：

1. **权限与能力是两层。** 权限（`replenishment:read`）决定"看得到什么资源"，
   能力（`run_agent` / `decide`）决定"能对资源做什么动作"。合并会导致
   "给客服开一个菜单，顺手给了她审批权"。
2. **令牌里不带权限。** 权限每次请求现查，管理员改完立即生效；
   改密、调岗、停用会把 `token_version` +1，历史令牌全部作废。
3. **账号、角色这类管理接口强制后端校验。** 其余业务接口按"菜单级隔离"处理，
   但运行 Agent 这一动作额外做了「Agent → 权限点」映射，避免菜单藏起来而接口敞着。

## 十八个页面

| 页面 | 内容 | 对应 Agent |
|---|---|---|
| 部门工作台 | 按部门渲染的 KPI、待办聚合、风险清单、库龄分布、权限边界、上下游接口；管理员可切换部门视角 | — |
| **P0 全公司总览** | 八个部门各三个指标 + 待办，点进去落到该部门工作台 | — |
| P1 全局概览 | 在库 SKU / 库存金额 / 超 90 天占比 / 可信度、风险清单、待办（`workbench:cross`） | — |
| P2 补货与断货 | 覆盖天数、逐日余额 B(t)、净需求、方案对比与冲突、采购草稿 | A1 `inventory_risk` |
| P3 账实差异 | 差异矩阵、口径说明、归因假设排序（含反证条件）、复核工单 | A2 `discrepancy` |
| P4 库龄与处置 | 库龄分桶、批次明细、处置方案净回收对比、不可售禁促销拦截 | A3 `aging_disposition` |
| P5 退货分级 | 退款/实物/质检三态、图像辅助分、分级建议、未质检回写被拦 | A4 `returns_grading` |
| P6 审批与审计 | 审批通过/驳回（理由 ≥5 字）、执行（幂等键）、动作日志、运行回放 | — |
| P7 Mock 控制台 | 数据集重置、时间旅行、7 类故障注入、12 场景一键跑、不变量检查 | — |
| **P8 运行监控** | 6 个黄金 KPI、耗时趋势、依赖健康检查、告警 ack/close、运行链路 waterfall + 事件时间线 | — |
| **P9 账号管理** | 账号增删改、部门/角色绑定、停用、重置口令（令牌即时失效）、登录审计 | — |
| **P10 角色权限** | 角色 × 权限点勾选矩阵，保存后该角色全部账号强制重新登录 | — |
| **P11 我的账号** | 身份卡、全系统权限清单（自有高亮 / 其他部门置灰）、改密 | — |
| **P12 采购管理** | 净需求（覆盖 45 天 − 可用 − 在途，按 MOQ 取整）、采购单草稿→提交审批、供应商绩效 | — |
| **P13 促销与页面** | 促销方案（建→启动→结束）、页面健康分（四项扣分可追问）、清货候选 | — |
| **P14 客服工单** | 工单建单→接手→解决（必须写说明）→关闭、SLA 按业务时钟判定逾期、客户声音 | — |
| **P15 资金与成本** | 库存估值（按 SKU/仓/SKU×仓）、持有成本（按实际库龄摊）、采购敞口、金额审批台账 | — |
| **P16 在途与入仓** | 在途批次逐批判断"能否接上缺口"、ETA 变更留痕、入仓及时率 | — |

P2–P5 四个业务页的结论卡片右上角都有「人工修订」入口，改完立即重跑七段式校验。

## 核心设计（答辩时最容易被追问的 9 点）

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

## 环境

- Python 3.11+（实测 3.13.14）、Node 20+（实测 22.22.2）
- 数据库：SQLite（WAL）。切 PostgreSQL 只需改 `DATABASE_URL`，模型层无 SQLite 方言依赖
- 所有外部系统（WMS/OMS/ERP/TMS/SCM/BI）均为 Mock Adapter，接口形态对齐真实系统，
  未来接真系统只需替换 `mock/adapters/mock_all.py` 的六个类，业务代码不动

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
- **备份**：不是 `cp wh.db`。WAL 模式下主文件可能缺最新事务，脚本用 SQLite backup API 做一致性快照，
  备完立刻 `integrity_check` + 数关键表行数，并写 manifest。
- **容器**：两段构建（node 编译前端 → python 运行），非 root 用户、`HEALTHCHECK` 用 python 自检
  （slim 镜像不带 curl）、数据走卷。SQLite 只允许单写者，**不要开多 worker**。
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
| 告警 | 落库 + ack/close，邮件/IM 未接 | 需接通知渠道，否则只能靠看板轮询 |
| 并发 | `expected_revision` 乐观锁 | 审批与执行之间无分布式锁，多实例下靠幂等键兜底 |
| 幂等 | 键 + `request_hash` 比对；同键重试返回首次回执，键被挪用直接 400 | 键由客户端生成，服务端无法强制；跨实例仍靠唯一键约束 |
| 备份 | SQLite 一致性快照 + 体检 + 恢复前另存 | 只支持 SQLite；MySQL/PG 要走自己的 dump 工具，未做定时任务 |
| 部署 | Dockerfile + compose；镜像 280MB、非 root、`HEALTHCHECK` 实测转 healthy | 未做 K8s manifest、未配 TLS 终止与 WAF；单副本（SQLite 单写者） |
| 前端测试 | 类型检查 + 构建 + 接口层封装 | **没有浏览器端 E2E**，八屏交互靠手工点；接 Playwright 才有回归保护 |
