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

**生产（K8s）由 CronJob 承担，不靠人记得**：

| 项 | 值 | 说明 |
|---|---|---|
| 任务 | `wh-agent-backup` | 每天 UTC 18:17（北京时间 02:17） |
| 产物 | 库备份 `wh-*.dump/.db` + 附件 `files-*.tar.gz` | 落在独立的 `wh-agent-backup` PVC |
| 保留 | 库 14 份（`--keep 14`）、附件 14 天 | 两类各自轮转，互不影响 |
| 并发 | `Forbid` | 两个 pg_dump 同时跑会互相拖慢并写满备份卷 |

```bash
kubectl -n wh-agent-prod get cronjob wh-agent-backup
kubectl -n wh-agent-prod create job --from=cronjob/wh-agent-backup backup-now   # 手工补跑一次
kubectl -n wh-agent-prod logs job/backup-now
```

**附件恢复**（库恢复只回数据，文件要单独解）：

```bash
# 1) 从最近一次备份 Job 的 Pod 里把归档取出来（Pod 处于 Completed，文件仍在）
kubectl -n wh-agent-prod get pods -l job-name --sort-by=.metadata.creationTimestamp
kubectl -n wh-agent-prod cp <backup-pod>:/backup/files-YYYYmmdd-HHMMSS.tar.gz ./files.tar.gz
tar -tzf files.tar.gz | head -3          # 顶层必须是 files/，不是散装文件

# 2) 送进业务 Pod 并解包（先看再解，别直接铺）
kubectl -n wh-agent-prod cp ./files.tar.gz deploy/wh-agent-api:/tmp/
kubectl -n wh-agent-prod exec deploy/wh-agent-api -- tar -xzf /tmp/files.tar.gz -C /app/data
```

顺序是**先恢复库、再解附件**：反过来的话，库里还指向旧路径，中间那段时间点开就是 404。
解包前先 `tar -tzf` 看一眼顶层目录必须是 `files/`，避免把文件铺到 `/app/data` 根上。
`kubectl cp` 对大文件很慢（走 API Server 转发），超过 1 GiB 时改用临时 Pod + 共享卷。

**切了对象存储（`STORAGE_BACKEND=s3`）之后**：附件不在这个卷里，上面两步只对数据库有效。
附件备份改由桶自身的版本控制 / 生命周期策略负责，备份 CronJob 只做 `pg_dump`。
换回本地卷时注意：库里存的是相对 key，两种后端形态一致，但文件不会自己回来——
需要先按 key 从桶里批量下载回 `data/files/`，顺序仍是"先库后文件"。

**母钥（`STORE_TOKEN_KEY`）必须单独备份，且不进数据库备份**：

- 它在库外，库备份里没有；丢了它，所有 `_enc` 列都解不开，只能让每家店重新授权。
- 存进密钥管理系统（Vault / KMS / Sealed Secret），并保留一份离线副本。
- 轮换流程：新钥写入 `STORE_TOKEN_KEY_NEXT` → 用「重加密」脚本逐条转存 → 确认
  `stores` 页面的 `master_key_ready=true` 且授权仍可用 → 再把 `NEXT` 提为当前钥。
  **不要直接覆盖 `STORE_TOKEN_KEY`**：那会让存量密文当场全部解不开。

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
| 随机掉线：刷新又好了、换个 Pod 就 401 | 各副本的 `AUTH_SECRET` 是否一致 | 未显式配置时每个 Pod 会各自生成一把密钥。统一从 Secret 注入同一个值并滚动重启；prod 档位已禁止这种配法 |
| 附件上传成功、过一会儿点开 404 | `data` 卷是不是共享 PVC | emptyDir 下 A 副本收的文件 B 副本读不到。生产必须 RWX PVC 或对象存储；base 清单只给 staging 用 |
| `/health/ready` 里 `rate_limit_backend` 不 ok | `RATE_LIMIT_REDIS_URL` / NetworkPolicy | Redis 不可达时限流**自动降级为进程内**（业务不中断，但多副本上限按副本数放大）。先修连通性，再确认告警 |
| 想改"多久算超时/超时怎么办" | P23 底部规则表（需 `review:supervise`） | 下拉里**没有** `auto_approve`，服务层对它会直接报规则违例——这不是配置项缺失 |

---

## 4.1 日志与链路（接采集器之后用）

日志是 **stdout 一行一个 JSON**，不写文件——接 Loki / 云日志只要在集群侧挂采集器，
代码不用改。要接 trace 后端（Jaeger / Tempo）时只加一个 OTLP exporter，`record_span`
的调用点不动。

三条现场要知道的事：

1. **每行日志都带 `trace_id`**（中间件在请求入口绑一次，日志 Filter 统一注入）。
   排一个具体请求：先拿响应头 `X-Trace-Id`，再去日志平台按这个值过滤。
   它必须存成 structured metadata 而不是 label——高基数的 label 会把索引打爆。
2. **`JSON` 里没有 `trace_id` 的行**只会出现在启动阶段（没有请求上下文）。
   如果业务日志里成片缺失，说明有人在中间件之外直接调 logger，去查那条路径。
3. **`data/spans_spill-<主机名>.jsonl`**：写库彻底失败时 span 的兜底落点。
   多副本共用 RWX 卷，所以按 Pod 名分文件，避免半行 JSON 交错导致整行被丢。
   恢复后可用它补录，处理完记得清掉。

## 5. 发布与回滚

```bash
python scripts/ci.py           # 与分析环境一致的全量检查（ruff/契约/测试/验收/前端构建）
python scripts/preflight.py --expect-prod --strict   # 上线前自检（档位/母钥/备份/磁盘/K8s 清单）
python scripts/k8s_check.py prod --strict            # 清单静态断言（含占位符未替换）
make backup                    # 发布前必做
git tag release-YYYYMMDD
# 部署新版本
```

`preflight` 与启动校验是同一份规则的两个入口：`--strict` 下 WARN 也算失败，发布流水线用这个档；
本地想快速看缺口就去掉它。它**不替代**启动校验——配置错误时进程会直接拒绝启动，
这是刻意的（宁可起不来，也不要带着 dev 鉴权对外服务）。

回滚两步：`git checkout <上一个 tag>` → `python scripts/backup.py --restore <发布前那份备份> --yes`。

**镜像 tag 必须与版本号一致**：`pyproject.toml`、`core.CORE_VERSION`、
`deploy/k8s` 的 `newTag` 三处由 `tests/test_release_consistency.py` 锁死。
三处各写一份的后果不是"文档过时"，而是回滚时说不清该回哪个镜像。

schema 版本记录在 `schema_migration` 表，启动时会比对；出现「已补列」告警说明老库正在升级，
先备份再用。

**并发提示**：SQLite 只允许单写者。`uvicorn --workers N`（N>1）会让多个进程抢同一个库文件互相锁死。
要横向扩容，先切 MySQL/PostgreSQL（改 `DATABASE_URL` 一行），再考虑多副本。

---

## 6. 安全基线（对外暴露前逐条确认）

> 前四条由 `APP_ENV=prod` 在启动时强制校验，配错直接起不来；
> 其余是"代码管不了"的部署侧动作，只能靠这份清单。
> 一条命令跑完：`python scripts/preflight.py --expect-prod --strict`

- [ ] **`APP_ENV=prod` 已设置**。不设它，下面所有生产校验都不会生效——这是整份清单的总开关
- [ ] `AUTH_MODE=jwt`（默认值）且 `AUTH_SECRET` **显式配置且 ≥32 字符**。
      **不要用 `dev`**——它信任 `X-Role` 请求头，等于任何人都能自封管理员；
      prod 下即使配了 `WH_ALLOW_DEV_AUTH=1` 也会被拒绝启动。
      也不能依赖"留空自动生成"：多副本各生成一把，令牌跨 Pod 校验必然失败（随机 401）
- [ ] `CORS_ORIGINS` 只列真实 **https** 域名，**不允许 `*`**（本地地址在 prod 也会被拦）
- [ ] `RATE_LIMIT_BACKEND=redis`（或显式 `WH_SINGLE_REPLICA=1`）。进程内计数在 3 副本下
      真实上限是配置值的 3 倍，防爆破按副本数打折
- [ ] `/docs` 已关闭（prod 默认关；只有显式 `WH_DOCS=1` 才开，启动日志会留一条 warning）
- [ ] `STORE_TOKEN_KEY` 已配置并**离线备份**（丢失等于所有店铺凭证作废）
- [ ] 备份 CronJob 处于 Enabled 且最近一次成功（`kubectl get cronjob,jobs`）
- [ ] 首次部署后立刻登录 `admin` 修改初始口令（`Demo@2026` 是公开的），
      并按实际组织在「账号管理」里建号、在「角色权限」里核对授权
- [ ] 令牌密钥决定所有登录态：轮换 `AUTH_SECRET` 会让所有人立即掉线，安排在低峰期
- [ ] 反向代理上启用 HTTPS，并让 uvicorn 带 `--proxy-headers`；
      `X-Forwarded-For` 未透传时登录审计里的 IP 会全部是 127.0.0.1
- [ ] 安全响应头已生效：`X-Content-Type-Options` / `X-Frame-Options` / `Content-Security-Policy` / `Referrer-Policy`
- [ ] `/api/v1/docs` 是否需要对外（默认开启，正式环境建议关掉或加网关鉴权）
- [ ] `/api/v1/auth/demo-accounts` 必须关闭（`WH_DEMO_HINTS=0`），
      否则登录页会把全部演示账号和口令列出来
- [ ] `data/` 目录权限收敛到服务账号，备份文件不要放在 Web 可访问目录
- [ ] 日志里不出现 token（`API_TOKENS` 的 actor 用前 8 位代替全量凭据）

---

## 7. 值班看什么

**第一屏看 SLO，不看零散指标**：`GET /observability/slo` 给三个 SLI（可用性 / P95 / 工具成功率）、
28 天滚动窗口还剩多少预算、1h 与 6h 的烧穿速度。判断顺序：

- `remaining_ratio` < 10% → 按 `SLO.md` §4 冻结功能发布，只修稳定性问题；
- `burn_rate.fast_burn` = true → 5 分钟内约两天烧光预算，先确认要不要回滚，再谈原因；
- `calibrating` = true → **不是故障**。样本不到 50 次运行，百分比还没有统计意义，
  这时候的"99.2%"和"96%"只差随机性，别拿它做发布决策。目标值校准见 `SLO.md` §5。

SLO 看的是"整体算不算好"，下面这些是"哪里坏了"，用来下钻：

1. **成功率**（`make obs`）：低于 95% 说明有链路在稳定失败，先看 `tools.failed` 里哪个工具。
2. **P95 耗时**：超过 `SLOW_RUN_MS`（默认 5s）会自己产生告警，看 P8 的 span 树找最慢那一段。
3. **待确认告警数**：长期挂着说明告警没人管，比没告警更危险。
4. **审核池积压**（P23 顶部「已超时」）：超时数持续上涨说明审核人手不足或 SLA 配得太紧；
   这一项比成功率更早暴露"业务正在堵"，而且堵的是钱和货。
5. **限流后端是否降级**（`/observability/health/ready` 的 `rate_limit_backend` 项）：
   Redis 不通业务照跑，但保护打折且**页面不会报错**——这是最容易静默恶化的一项。
6. **最近一次备份时间**（`preflight` 的「备份」项）：超过 1 天就该看 CronJob，
   超过 7 天等同于没有备份。事故当天才发现备份断了，是最贵的一种发现方式。
