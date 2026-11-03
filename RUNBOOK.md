# 运维手册（RUNBOOK）

面向接手这个服务的人：出问题的时候不需要读代码，按这里的顺序查就能定位。
所有命令都在仓库根目录执行。

---

## 1. 启动与停止

**本地（推荐双击，不需要命令行）**

| 双击 | 作用 |
|---|---|
| `启动.bat` | 启动服务并打开浏览器；窗口关掉即停止 |
| `停止.bat` | 停掉不符合「窗口即服务」习惯的残留实例 |
| `状态.bat` | 打印运行状态、访问地址、当前快照 |

启动器会自动做四件事：环境自检（缺 venv 就建、缺依赖就装）、前端产物过期就重编、
端口被占用就顺延、就绪后打开浏览器。首次约 10–25 分钟，之后 3–5 秒。

**本地（命令行）**

```bash
make start            # 等同双击 启动.bat
make status
make stop
```

**手动分步**（需要精细控制时）

```bash
make install          # 建 .venv + 装依赖 + 装前端依赖
make migrate && make seed
make dev              # API 在 127.0.0.1:8000，同时托管前端
make web              # 前端热更新开发服务器 127.0.0.1:5173（另开一个终端）
```

> 停止脚本只结束「自己记录过的那一个」进程：先确认该进程号还活着、端口上确实是本服务
> （`/api/v1/health` 里 `service=wh-agent`），才会动手。没有运行记录时**不会按端口去猜**——
> 端口上可能跑着完全无关的服务，按端口杀等于随机破坏别人的环境。

**容器**

```bash
docker compose up -d --build
docker compose logs -f api
docker compose down            # 数据在 ./data 卷里，不会丢
```

**停止前先做一次备份**（见第 3 节）。SQLite 是单文件，进程被强杀时 WAL 里可能有未合并的事务。

---

## 2. 健康检查

| 用途 | 接口 | 判据 |
| --- | --- | --- |
| 进程活着 | `GET /api/v1/health` | `status=ok`，返回 `snapshot_version` |
| 可以接流量 | `GET /api/v1/observability/health/ready` | `ready=true`，且 `checks` 里没有 `critical=true` 的失败项 |
| 业务是否在动 | `make obs` | 成功率、P95、工具失败率 |

`/health` 返回的 `llm_mode=null` 表示降级运行：结论由规则模板生成，**数值与方案不受影响**，
这属于正常可运行状态，不是故障。

---

## 3. 备份与恢复

```bash
make backup                                  # → data/backups/wh-YYYYmmdd-HHMMSS.db（含 json manifest）
python scripts/backup.py --list              # 看已有备份
python scripts/backup.py --verify <file>     # 只体检，不动数据
python scripts/backup.py --restore <file> --yes
```

要点：

- **不要用 `cp data/wh.db`**。开着 WAL 时主文件可能缺最新事务，复制出来的库「看起来正常、其实少几张单」。
  `scripts/backup.py` 用 SQLite 官方 backup API 做一致性快照，并在备份后立刻跑 `integrity_check`。
- manifest 里记了 `sha256`、`snapshot_version` 和各关键表行数。恢复前先看 `snapshot_version` 对不对得上。
- 恢复会**先把当前库另存到 `data/backups/pre-restore/`**，恢复错了还能退回去。
- 恢复前会把当前库的 WAL checkpoint 回主库，否则旧 WAL 会被回放到新库上，得到「恢复了一半」的状态。
- `--keep N`（默认 7）只清理本脚本产出的 `wh-*.db`，目录里其它文件不碰。

---

## 4. 故障处置

| 现象 | 先看什么 | 处置 |
| --- | --- | --- |
| 前端一片「—」，表格空 | 顶栏是否显示「后端断开」 | 后端没起或被 502。`curl /api/v1/health` |
| 接口 500 | 响应里的 `trace_id` | `grep <trace_id> 日志`，P8 里按 trace 看 span 树 |
| 大量 429 | `Retry-After` 头 | `RATE_LIMIT_PER_MINUTE` 偏小，或前端在循环重试。注意批量跑场景会顶到写限流 |
| 审批点不动 | 审批单 `expires_at` | 24h 过期属设计行为，重新提一次申请；不要改库强推 |
| 场景 S05/S07/S08 报错 | 断言 vs 状态码 | 这三条是**反例场景**，用 4xx 证明闸门生效；4xx 不是失败 |
| `snapshot_version` 对不上 | `make invariants` | 有未闭环写入。先备份，再 `make reset` 回到演示基线 |
| LLM 全超时 | `LLM_BASE_URL` / 密钥 | 会自动降级为模板输出，业务可用；**改完 `.env` 必须 `launcher.py restart`**——`get_settings()` 是进程级单例（`core/config.py:154`），不重启配置不会生效 |
| 告警列表满屏「Agent 降级运行（无 LLM）」 | `curl /api/v1/health` 看 `llm_mode` | `llm_mode=null` 说明 `.env` 里 `LLM_BASE_URL`/`LLM_MODEL` 为空，`get_llm()` 返回 `NullLLM`，每次运行都会记一条 `RUN_DEGRADED`（`core/obs/alerts.py:24`）。这是设计行为不是故障：数值与方案不受影响，只有措辞回落模板。配好 `.env` 并重启后新运行为 `live`；已积压的 open 告警用 `POST /api/v1/observability/alerts/{alert_no}/ack` 逐条确认 |
| 数字看着不对 | P2/P4 的公式说明与证据 | 数值全部来自确定性计算工具，可点证据看 `source_table#source_pk` |
| 审核台空列表 / 待办数与审批页对不上 | 审核池是**读时补**的：打开页面才把新审批单、FBA 索赔、账实差异补进池子 | 先刷新一次；仍是空就看 `review_item` 里 `status` 是否已被置 `cancelled`（源单据已终结即出池，这是设计） |
| 日志反复出现「审核池维护失败（数据库忙），本轮跳过」 | `core/review/channel.py::maintain()` 吞了 `OperationalError` | 单条是正常兜底（读接口不该因维护失败而 500）；持续出现说明库锁争用严重，按第 5 节单写者原则排查，别开多 worker |
| 审核单超时了但状态没变 | 超时由 `sweep()` 在读接口前顺带跑，没有独立定时任务 | 打开一次审核台或调一次 `/review/items` 即触发；要求"到点必变"时需加调度器，当前是演示口径 |
| 想改"多久算超时/超时怎么办" | P23 底部规则表（需 `review:supervise`） | 下拉里**没有** `auto_approve`，服务层对它会直接报规则违例——这不是配置项缺失 |

---

## 5. 发布与回滚

```bash
python scripts/ci.py           # 与分析环境一致的全量检查（ruff/契约/测试/验收/前端构建）
make backup                    # 发布前必做
git tag release-YYYYMMDD
# 部署新版本
```

回滚两步：`git checkout <上一个 tag>` → `python scripts/backup.py --restore <发布前那份备份> --yes`。

schema 版本记录在 `schema_migration` 表，启动时会比对；出现「已补列」告警说明老库正在升级，
先备份再用。

**并发提示**：SQLite 只允许单写者。`uvicorn --workers N`（N>1）会让多个进程抢同一个库文件互相锁死。
要横向扩容，先切 MySQL/PostgreSQL（改 `DATABASE_URL` 一行），再考虑多副本。

---

## 6. 安全基线（对外暴露前逐条确认）

- [ ] `AUTH_MODE=jwt`（默认值）且 `AUTH_SECRET` 已显式配置（长度 ≥ 16）。
      **不要用 `dev`**——它信任 `X-Role` 请求头，等于任何人都能自封管理员；
      即便误配了，启动时也会因缺少 `WH_ALLOW_DEV_AUTH=1` 而拒绝起服务
- [ ] 首次部署后立刻登录 `admin` 修改初始口令（`Demo@2026` 是公开的），
      并按实际组织在「账号管理」里建号、在「角色权限」里核对授权
- [ ] 令牌密钥决定所有登录态：轮换 `AUTH_SECRET` 会让所有人立即掉线，安排在低峰期
- [ ] `CORS_ORIGINS` 只列真实域名，**不允许 `*`**（启动时会直接校验报错）
- [ ] 反向代理上启用 HTTPS，并让 uvicorn 带 `--proxy-headers`；
      `X-Forwarded-For` 未透传时登录审计里的 IP 会全部是 127.0.0.1
- [ ] 安全响应头已生效：`X-Content-Type-Options` / `X-Frame-Options` / `Content-Security-Policy` / `Referrer-Policy`
- [ ] `/api/v1/docs` 是否需要对外（默认开启，正式环境建议关掉或加网关鉴权）
- [ ] `/api/v1/auth/demo-accounts` 必须关闭（`WH_DEMO_HINTS=0`），
      否则登录页会把全部演示账号和口令列出来
- [ ] `data/` 目录权限收敛到服务账号，备份文件不要放在 Web 可访问目录
- [ ] 日志里不出现 token（`API_TOKENS` 的 actor 用前 8 位代替全量凭据）

---

## 7. 值班看四个数

1. **成功率**（`make obs`）：低于 95% 说明有链路在稳定失败，先看 `tools.failed` 里哪个工具。
2. **P95 耗时**：超过 `SLOW_RUN_MS`（默认 5s）会自己产生告警，看 P8 的 span 树找最慢那一段。
3. **待确认告警数**：长期挂着说明告警没人管，比没告警更危险。
4. **审核池积压**（P23 顶部「已超时」）：超时数持续上涨说明审核人手不足或 SLA 配得太紧；
   这一项比成功率更早暴露"业务正在堵"，而且堵的是钱和货。
