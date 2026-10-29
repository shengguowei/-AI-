# 仓储模块 AI Agent（WH-CORE MVP）

跨境电商仓储模块的 AI 助手底座：**一个 core + 四个 Agent + 一套仿真世界 + 七屏前端**。
按《02 需求文档 v2》《03 开发计划 v1》《04 接口文档 v1》《05 表设计 v1》《06 任务卡 v1》实现，
每个数字都能点回一条来源行与一个快照版本。

```
wh-agent/
├─ core/                    # WH-CORE 底座：算、查、闸门、Agent 执行带（不依赖任何业务模块）
├─ modules/                 # 业务模块：inventory_risk / discrepancy / aging_disposition / returns_grading
│  └─ _example_inbound_forecast/   # 扩展性验收用的占位模块（enabled=false）
├─ mock/                    # 仿真世界：数据集、事件重放、7 类故障、12 个业务场景
├─ apps/api/                # FastAPI：60 个接口，统一 {data, meta, error} 封套
├─ apps/web/                # React 18 + TS + AntD 5 + ECharts：七屏工作台
├─ scripts/                 # init_db / seed / reset / demo / verify / check_invariants
└─ tests/                   # 58 个用例：计算契约 / 闸门 / 输出契约 / 接口 / 12 场景 / 扩展性
```

## 快速开始

```bash
# 1) 后端依赖 + 前端依赖
make install          # 或：python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"

# 2) 初始化数据库并导入演示数据集（空库首次启动会自动 seed）
make migrate && make seed

# 3) 启动（API + 已构建的前端静态托管，同一端口）
make build-web && make dev      # http://127.0.0.1:8000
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
make test      # 58 个用例
make verify    # pytest + C1–C12 场景 + I1–I6 不变量，失败即非零退出
make lint      # ruff + 三条分层依赖契约（import-linter）
make demo      # CLI 依次跑 4 个 Agent，打印七段式结论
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

## 七个页面

| 页面 | 内容 | 对应 Agent |
|---|---|---|
| P1 工作台 | 在库 SKU / 库存金额 / 超 90 天占比 / 可信度、风险清单、待办 | — |
| P2 补货与断货 | 覆盖天数、逐日余额 B(t)、净需求、方案对比与冲突、采购草稿 | A1 `inventory_risk` |
| P3 账实差异 | 差异矩阵、口径说明、归因假设排序（含反证条件）、复核工单 | A2 `discrepancy` |
| P4 库龄与处置 | 库龄分桶、批次明细、处置方案净回收对比、不可售禁促销拦截 | A3 `aging_disposition` |
| P5 退货分级 | 退款/实物/质检三态、图像辅助分、分级建议、未质检回写被拦 | A4 `returns_grading` |
| P6 审批与审计 | 审批通过/驳回（理由 ≥5 字）、执行（幂等键）、动作日志、运行回放 | — |
| P7 Mock 控制台 | 数据集重置、时间旅行、7 类故障注入、12 场景一键跑、不变量检查 | — |

## 核心设计（答辩时最容易被追问的 6 点）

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

## 与开发文档的偏差（都是实现时才暴露的问题，已在代码里注释）

| # | 偏差 | 原因 |
|---|---|---|
| 1 | 新增表 `batch_segment`（批次 × 可售状态 × 数量） | 快照的四量（可售/预留/冻结/不可售）无法只靠 `batch.qty_remaining` 表达，C1「可售 300」与 C6「调拨不重置计龄」都无法验证 |
| 2 | 需求基线改为"剔除缺货日的均值" | 按自然日数除会把「缺货导致 0 销量」当成「需求消失」，时间旅行到第 20 天时反而看不到风险 |
| 3 | 新采购可售日不做周末顺延 | 需求基线是自然日 42 天；顺延会让可售日与文档差 1 天，对账困难 |
| 4 | 证据 id 加 run 前缀（`<run>-EV-0001`） | Agent 内的 `EV-0001` 只在单次运行内唯一，跨运行会撞主键 |
| 5 | `viewer` 不具备 `run_agent` 权限 | 运行 Agent 会写审计、动作草稿与审批单，属于写边界 |
| 6 | 执行动作后立即生成新快照 | 不变量 I2 要求「快照数量 = 批次推导值」，否则调拨后立刻失衡 |

## 常用命令

```bash
make reset          # 清库 + 重新导入 sku_a_v1
make invariants     # 只跑 I1–I6
make help           # 全部入口
```

```bash
# 跑单个场景（也可在 P7 页面点「运行」）
curl -X POST -H "X-Role: admin" http://127.0.0.1:8000/api/v1/mock/scenarios/S01_baseline_gap/run
```

## 环境

- Python 3.11+（实测 3.13.14）、Node 20+（实测 22.22.2）
- 数据库：SQLite（WAL）。切 PostgreSQL 只需改 `DATABASE_URL`，模型层无 SQLite 方言依赖
- 所有外部系统（WMS/OMS/ERP/TMS/SCM/BI）均为 Mock Adapter，接口形态对齐真实系统，
  未来接真系统只需替换 `mock/adapters/mock_all.py` 的六个类，业务代码不动
