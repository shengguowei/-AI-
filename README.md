# 跨境电商经营中台 · WH-CORE

一套能跑、能测、能说清每个数字来源的跨境电商经营系统：**6 个只读 Agent + 8 部门 12 角色权限 + 90 张表的业务底座**。
金额全程十进制（后端 `Decimal` 四位小数、前端 BigInt 最小单位整数域），不出现浮点累加误差；
每个结论都能点回来源行、快照版本与执行链路。

[![在线演示](https://img.shields.io/badge/demo-在线试用-2f6feb)](https://wh-core-demo.app.workbuddy.host/?sharecode=LGY2T7KZHS)
[![ci](https://github.com/shengguowei/-AI-/actions/workflows/ci.yml/badge.svg)](https://github.com/shengguowei/-AI-/actions/workflows/ci.yml)
![coverage](https://img.shields.io/badge/coverage-83%25-brightgreen)
![tests](https://img.shields.io/badge/tests-784%20passed-brightgreen)
![python](https://img.shields.io/badge/python-3.12-blue)
![node](https://img.shields.io/badge/node-20-blue)
![license](https://img.shields.io/badge/license-MIT-green)

> **数据全仿真**。仓库内所有 SKU、供应商、订单、客户名均为构造数据，不含任何真实企业或个人信息。

---

## 它在解决什么问题

跨境电商的日常决策卡在三件事上：数字对不上（口径各自为政）、结论说不出依据（谁改的、依据哪张单据）、
改完不知道有没有变好（没有基线和回归）。

这个系统把三件事绑在一起：

- **口径唯一**：金额、数量、比率都从同一套计算入口出，前端与后端用同一套舍入规则，测试锁死。
- **可追溯**：每条结论带来源行、快照版本、执行 span；人工改过的结论留修订历史与乐观锁版本号。
- **可回归**：Agent 有评测样本集，改了 Prompt 先过评测门禁，退化就拦住不发版。

## 先看一眼

不想装环境？**[在线演示](https://wh-core-demo.app.workbuddy.host/?sharecode=LGY2T7KZHS)** —— 浏览器里直接打开，登录页点任意部门卡片即可进入。

演示站是**只读**的：数据来自真实跑起来的静态快照（71 个页面、132 个接口响应，`demo/api-snapshot.json`），
点得到、看得见、筛得了，但写操作不会落库，会明确提示。

做法不复杂：构建时注入一层 `window.fetch` 包装，命中快照就直接返回，**一个请求都不发出去**。
所以它没有后端、没有数据库、不会挂、不花钱——代价是数据冻结在录制那一刻。
快照由 `demo/record_snapshot.py` 逐页访问真实服务录得，`demo/verify_demo.py` 负责巡检有没有页面失配。

> 同一份产物在仓库启用 Pages 后也会自动发布（`.github/workflows/pages.yml`），
> 仓库名换了不用改代码——base 从 `github.event.repository.name` 取。

## 60 秒跑起来

需要 Python 3.12+、Node 20+。前端构建后由 API 一起托管，只起一个进程。

```bash
python -m venv .venv
.venv/Scripts/pip install -e ".[dev]"        # macOS / Linux 用 .venv/bin/pip
cd apps/web && npm ci && npm run build && cd ../..

.venv/Scripts/python scripts/init_db.py      # 建表（含迁移）
.venv/Scripts/python scripts/seed.py --dataset sku_a_v1   # 灌演示数据
.venv/Scripts/python -m uvicorn apps.api.main:app --port 8000
```

打开 <http://127.0.0.1:8000> ，演示账号 **`admin` / `Demo@2026`**（部门选「系统管理」；也可以直接点登录页右侧的部门卡片，用仓储部 `liuyang` 之类的角色视角进入）。
9 个部门账号与权限分配见 [AUTH.md](AUTH.md)。Windows 也可以双击 `启动.bat`，等价于初始化 + 启动 + 开浏览器。
不配任何 LLM 密钥也能跑：解释性文字会走内置 fallback，业务逻辑与数字不受影响。

## 界面

![登录](docs/screenshots/01-login.png)
![工作台](docs/screenshots/02-workbench.png)

| | |
|---|---|
| ![补货](docs/screenshots/03-inventory.png) | ![财务](docs/screenshots/04-finance.png) |
| 补货与断货：口径、日均、缺口日、首日缺口 | 财务：利润归因，只出结论不改账 |
| ![审核](docs/screenshots/05-review.png) | ![监控](docs/screenshots/06-observability.png) |
| 审核与决策：统一待办、认领租约、SLA 超时升级 | 运行监控：链路、黄金指标、告警确认 |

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

## 工程指标

| 指标 | 数值 |
|---|---|
| 数据表 | 90 |
| HTTP 接口 | 292 |
| 权限点 | 56（8 部门 / 12 角色） |
| 前端页面 | 60 |
| 自动化测试 | 784 条（3 条按环境跳过），全绿 |
| 覆盖率 | 83%，`fail_under = 80` 硬门槛 |
| 首屏体积 | 1563 KB（路由级分包 + ECharts 按需注册） |
| 运行时依赖 | 8 个 Python 包、5 个前端核心库 |

## 关键取舍

- **一套 DOM + 一层皮肤**：主题、密度、宽度、质感是四个维度，通过 `data-*` 属性与 CSS 变量驱动，60 个页面零改动跟随。
- **不用 Alembic**：自研 `SCHEMA_VERSION` + 列补丁迁移器，补列可空、回填有台账，回滚演练脚本可复现（`make drill`）。
- **不引 OTel**：`core/obs` 是接口边界，span / 黄金指标 / 告警自己落库，替换成 OTel 不碰业务代码。
- **LLM 只做措辞**：任何数值计算都不经过模型，模型挂了回落模板，业务不中断。
- **单写者**：SQLite 单副本，用 `expected_revision` 乐观锁与幂等键替代分布式锁，换来部署极简。

## 目录

```
core/        底座：鉴权 / 库存写入 / 可观测 / 人工增改 / 审核决策 / 附件 / 导入 / 迁移
modules/     六个业务 Agent（只读为主，写操作一律走人工确认）
apps/api/    FastAPI，统一 {data, meta, error} 封套
apps/web/    React 18 + TS + AntD 5 + ECharts
apps/hub/    AI 中台：模型路由、配额、灰度
mock/        仿真世界：数据集、事件重放、故障注入、14 个场景
scripts/     初始化 / 灌数 / 验收 / 备份 / 演练 / 压测
tests/       784 条测试
docs/        设计文档：需求、结构、接口、技术实现、运维
```

## 文档

- [内部手册](docs/内部手册.md)：60 个页面、核心设计 12 问、**上生产前还缺什么（诚实清单）**
- [AUTH.md](AUTH.md)：账号、角色、权限点分配
- [RUNBOOK.md](RUNBOOK.md)：故障排查顺序、备份恢复、发布回滚
- [docs/](docs/)：九个板块的需求 / 结构 / 接口 / 技术实现

## 这个项目不做什么

不做真实平台对接（虚拟接口层明示 `kind=virtual`）、不做多租户、不做 K8s 部署、不做移动端。
单副本 SQLite 是有意选择，代价写在[诚实清单](docs/内部手册.md)里，不藏。

## License

[MIT](LICENSE)
