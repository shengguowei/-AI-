# 生产就绪评审

评审日期：2026-11-29　版本：1.0.0　范围：`wh-agent` 主系统（API + Web + 中台）+ K8s 部署清单

## 1. 结论

**代码与单机部署已经是生产形态；"多副本 + 真实数据"这条路径上有四处会在上线后以难排查的方式坏掉，本次已就地补齐。**

具体说：鉴权、权限、审计链、迁移、探针、优雅停机、备份脚本、回滚路径、可观测指标这些"单机就能验证"的部分，此前已经做得很完整，不需要重做。缺的是**只有在多副本、真实附件、真实密钥下才会暴露的那一层**——它们共同的特征是"本地与 CI 全绿，上线后偶发"，而且症状指向的地方都不是根因：

| 症状 | 真实根因 | 后果 |
|---|---|---|
| 用户随机掉线，刷新又好了 | 每个 Pod 各自生成了 `AUTH_SECRET` | 令牌跨副本校验失败 |
| 附件上传成功、过一会儿点开 404 | `data` 卷是 emptyDir | 换副本读不到，Pod 重建即丢 |
| 限流规则"好像没生效" | 进程内计数 × 3 副本 | 防爆破上限放大 3 倍 |
| 配了 dev 鉴权 / SQLite 也能上线 | `APP_ENV` 是一个没人读的变量 | 生产跑的是本地规矩 |

除代码外还有 7 项属于**外部条件**（域名证书、托管库、存储类、密钥托管、告警通道、平台资质、合规），不是改代码能替代的，逐条列在第 5 节。

## 2. 评审口径

按"进程能起来 ≠ 可以接客"拆成六面，每面只问一个问题：

1. **启动面**：配置错了会不会 fail-fast？有没有"生产档位"这回事？
2. **暴露面**：未授权能碰到什么？文档、指标、限流、CORS、TLS 各是什么状态？
3. **数据面**：库、迁移、附件、备份、恢复、母钥——丢一样会怎样？
4. **运行面**：多副本一致吗？滚动更新会断流吗？扩容会锁库吗？
5. **观测面**：出故障时能不能在 5 分钟内定位到哪一段？
6. **交付面**：版本可追溯吗？回滚回得到哪个镜像？门禁拦得住什么？

评审手段是读代码 + 跑命令，不是看文档自述：

```bash
python scripts/ci.py                 # ruff / 分层契约 / 全量测试 / 验收 / 前端构建
python scripts/k8s_check.py          # 渲染 staging + prod 并静态断言
python scripts/preflight.py          # 档位、母钥、备份、磁盘
```

上线前还有一条**预发演练**：`python scripts/staging.py up` 会在本机起 PG + Redis、
按 `APP_ENV=prod` 生成配置并迁移，然后 `staging.py preflight` / `staging.py smoke`
分别回答"配置过不过得去"与"起来之后能不能响应"。这条路径的价值在
"SQLite 上绿、PG 上红"那类问题——它们只在真 PG 上才现形。

`up` 还会在 **18088** 起一个独立的 AI 中台实例（不是我日常用的 8088），用 `.env.hub`
里的上游 key 回填 `LLM_*`，并**真发一次请求**确认链路通。中台的库、pepper、admin token
都在 `data/staging/hub/` 下，与开发实例隔离——否则一次 `down --purge` 就会带走
开发环境的配额流水与已签发密钥。`preflight` 只判断配置里有没有 `base_url` 与 `model`，
喂一份会 401 的配置它照样 PASS，所以"接通"只能由这次真实调用来证明。

详见 `deploy/staging/README.md`。

## 3. 发现与处置

### 3.1 已修复（P0：会导致数据丢失或鉴权失效）

| # | 问题 | 影响 | 处置 |
|---|---|---|---|
| 1 | `APP_ENV` 写在 `.env` / `.env.example` 里，但**没有任何代码读取** | dev 鉴权、SQLite、localhost CORS、内存限流都能原样上生产，且没有任何提示 | `Settings.app_env` + 7 条 prod 硬校验（禁 dev 鉴权、禁 SQLite、CORS 必须 https、必须显式 ≥32 位 `AUTH_SECRET`、必须 `METRICS_TOKEN`、必须 Redis 限流或显式单副本、`WH_DEMO_HINTS=0`）；启动日志打印档位 |
| 2 | 未配 `AUTH_SECRET` 时每个 Pod 各自落盘生成一把 | A 副本签发的令牌到 B 副本一律 401，表现为**随机掉线**，排查时先怀疑前端/网关 | prod 拒绝自动生成，必须显式配置；K8s Secret 增加该项 |
| 3 | 限流是进程内令牌桶 | 3–8 副本下真实上限 = 配置值 × 副本数，防爆破与防误刷都打折 | 新增 `RedisRateLimiter`（Lua 原子令牌桶，用 Redis TIME 统一时钟）；Redis 不可达时降级进程内并计入 `degraded`；`/health/ready` 暴露后端状态 |
| 4 | prod 的 `data` 卷是 `emptyDir`，注释称"只放附件，丢了可重建" | 附件事实上是理赔/税务回查凭证；多副本下还会"上传成功、另一副本 404" | prod 覆盖层换 RWX PVC（`pvc-data.yaml`），base 保留 emptyDir 只服务 staging；`k8s_check` 增加断言 |

### 3.2 已修复（P0 运维：事故当天才会发现）

| # | 问题 | 影响 | 处置 |
|---|---|---|---|
| 5 | 备份只有"发布前手工跑一次"，运行期无定时备份 | 事故常发生在两次发版之间，最近备份可能已是上周 | 新增 `wh-agent-backup` CronJob：每日 `scripts/backup.py` + 附件 `tar.gz`，落到**独立**备份 PVC，`Forbid` 并发，14 天轮转；镜像加 `postgresql-client` 保证 `pg_dump` 版本与脚本口径一致 |
| 6 | 母钥 `STORE_TOKEN_KEY` 在库外，备份不含它，也没有轮换流程 | 母钥丢失 = 所有店铺凭据解不开，只能重新授权；直接覆盖 = 存量密文当场作废 | `preflight` 校验格式与长度；RUNBOOK 增补"母钥单独备份 + `_NEXT` 双钥轮换"流程 |
| 7 | 备份 Pod 在 default-deny 下没有出站规则 | `pg_dump` 连 DNS 都解析不了，报错像"PG 地址写错" | 新增 `wh-agent-backup` NetworkPolicy（DNS + PG）；API 侧补限流 Redis 的出站 |

### 3.3 已修复（P1：可运维性与可追溯性）

| # | 问题 | 处置 |
|---|---|---|
| 8 | 版本号三处不一致：`pyproject` 1.0.0 / K8s 镜像 0.1.0 / API `version` 硬编码 | 统一取 `core.CORE_VERSION`；清单 tag 对齐 1.0.0；`tests/test_release_consistency.py` 锁死三处 |
| 9 | `/docs`、`/redoc`、`/openapi.json` 在 prod 也对外开放 | 按档位默认关闭（`WH_DOCS=1` 可显式开，启动留 warning） |
| 10 | 没有"上线前一条命令"的入口 | 新增 `scripts/preflight.py`：档位 / 母钥 / 备份新鲜度 / 磁盘余量 / K8s 清单，`--strict` 把 WARN 也当失败 |
| 11 | 依赖只写范围、无漏洞扫描 | CI 增 `supply-chain` 作业（`pip-audit` + `npm audit --omit=dev`）。**观察模式**，见 3.4 |

### 3.4 明确没做（以及为什么）

| 项 | 为什么现在不做 | 什么时候做 |
|---|---|---|
| 依赖版本锁定文件 | 当前用范围约束 + CI 全量测试；锁文件在 Windows/Linux 混合开发下容易产生平台噪声，收益低于维护成本 | 出现"昨天还能装、今天装不上"时立即引入 |
| 漏洞扫描转为硬门禁 | 首次运行必然因某个传递依赖刚公布的漏洞变红，而阻塞发布并不能让上游更快修 | 基线清零后，把无补丁项登记进 `--ignore-vuln` 再转门禁 |
| SLO 数值与错误预算 | 指标（成功率 / P95 / 工具失败率）已经能取，但"99.5% 还是 99.9%"是业务承诺，不该由代码猜 | 上线后按真实流量定基线 |
| 日志聚合与 trace 后端 | 现状是 JSON 写 stdout + span 落库（写库失败才落 `spans_spill.jsonl`），接 Loki/Jaeger 是选型问题 | 有集群后按现有日志平台接入 |
| 附件改对象存储 | RWX PVC 已解决"丢"与"跨副本读不到"，对象存储是成本与扩展性优化 | 附件超过 50 GiB 或跨区域时 |
| 数据导出/删除权（个保法、GDPR） | 涉及产品流程与法务口径，不是纯技术动作 | 代码侧已补齐（§3.5 F）；保留期表待法务提供并签字，签字前删除请求一律阻挡 |
| 混沌与故障演练常态化 | 已有 7 类故障注入与场景回放，但没有定期演练机制 | 有值班表之后按月做 |

补法见 3.5，每项都写了"怎么算做完"，避免改完不知道算不算完。

### 3.5 补齐清单

顺序：**A → B** 是链式的，别跳；**F** 与它们无关可并行；**D、G** 等集群与值班表；**C** 等真实流量满两周；**E** 等容量触发。

- [x] **A 依赖版本锁定**：新增 `uv.lock`，改 Dockerfile / CI / Makefile 各一处
- [x] **B 漏洞扫描转硬门禁**（前置 A）：新增基线文件，CI 去掉 `continue-on-error`
- [x] **C SLO 与错误预算**（前置：真实流量 ≥ 2 周）：新增 `SLO.md` + 两条 burn-rate 告警
      ——代码与规则已就位，**目标值按初值冻结上线**，校准脚本已备好（`scripts/slo_baseline.py`）
- [x] **D 日志聚合与 trace 后端**（前置：集群 + 日志平台）：代码侧只补 trace_id 注入
      ——代码侧已就位，接采集器与 trace 后端属外部条件
- [x] **E 附件对象存储**（前置：容量触发）：新增 `S3FileStore` + 两处流式改造
      ——代码与测试就位，切换需要桶、凭据与 `WITH_S3=1` 的镜像
- [x] **F 数据导出/删除权**（前置：法务口径）：四个接口 + `PrivacyRequest` / `ErasedIdentity` 两张表
      ——代码与测试就位；`deploy/privacy/retention.yaml` 当前是空表（`approved=false`），
      **删除请求一律停在 `blocked_retention`**，法务文件到位并签字后才生效
- [ ] **G 混沌演练常态化**（前置：值班表）：每月 staging 演练 + 记录

#### A. 依赖版本锁定

当初拒掉的理由是"锁文件在 Windows/Linux 混合开发下容易产生平台噪声"。这个理由对 `pip freeze` 成立，
对 **uv 的 universal 解析**不成立：它把平台相关的包按 marker 记在同一个文件里，两套系统用同一份锁、
各装各的子集。所以这里用 uv，不必回头用 pip-tools 按平台出多份。

顺带修一个现存问题：`Dockerfile` 原先把依赖清单**手抄了一遍**（`pip install "fastapi>=..." ...`），
和 `pyproject.toml` 是两份，迟早会出现"本机能跑、镜像里缺包"。上锁文件正好把这两处合成一处。

1. `uv lock` 生成 `uv.lock`（覆盖 `dev` / `pg` / `stores` 三组 extra），入库。
2. Dockerfile：`COPY pyproject.toml uv.lock README.md ./` → `uv sync --locked --no-install-project --extra pg --extra stores`，
   删掉手抄的 `pip install` 那段。
3. CI 每次安装依赖用 `--locked`；`Makefile install` 同步；前端从 `npm install` 改 `npm ci`。
4. 升级单独提交：`uv lock --upgrade-package fastapi`，一个 PR 只升一个包。

**`--locked` 不是 `--frozen`**（实测踩过）：`--frozen` 只是"照锁装、不校验"，锁与
`pyproject` 已经脱节也照样装得出来；`--locked` 会校验，脱节时直接报
`The lockfile at uv.lock needs to be updated, but --locked was provided`。要的是后者。

**怎么算做完**
- Windows 本机与 Linux CI 用同一份锁装出可运行的依赖，全量测试通过。
- 只改 `pyproject.toml` 的范围、不跑 `uv lock`，CI 必须报错（`--locked` 的语义就是校验一致性）。
- `git diff uv.lock` 看得懂：升了哪几个包、各升到什么版本。

**已落地（2026-11-29）**
- `uv.lock`：50 个包，uv 0.13.10 解析；Dockerfile 的 uv 版本也写死同一个。
- Dockerfile 删掉手抄的 `pip install`，改成 `COPY pyproject.toml uv.lock` + `uv sync --locked`。
- CI 四个作业全部改 `uv sync --locked`；`Makefile install` 改 `uv sync --locked` + `npm ci`。
- 验证：本机 Windows 与锁解析一致；分块跑 700+ 用例通过（全量结果见提交说明）。

**坑**
- `uv.lock` 的 diff 长，混在业务提交里没人 review 得进去，单独一条提交。
- 镜像里不要同时留 `pip install` 与 `uv sync`，两套安装方式等于两份真相。
- uv 自己也要写死版本（`uv==0.13.10`）：锁文件格式与解析行为随版本变，工具漂移等于锁漂移。

#### B. 漏洞扫描转硬门禁

前置 A。没有锁文件时审计对象随每次安装漂移，今天红明天绿说不清原因，门禁会沦为"点重跑"。

1. 先跑一周，把结果落成 `security/audit-baseline.txt`：每条含漏洞 ID、包、版本、**为什么暂时不能升**、
   **复核日期**（不超过 90 天）。
2. CI 的 `supply-chain` 作业从基线生成 `--ignore-vuln`，然后删掉 `continue-on-error: true`。
3. 前端保持 `npm audit --omit=dev --audit-level=high`（`package-lock.json` 已入库，本来就稳定）。
4. 复核日期过期时让 CI 先红一次，逼人重新判断——否则基线会变成永久豁免名单。

**怎么算做完**
- 故意把一个包降到已知有漏洞的版本，CI 变红，报错里能直接看到 ID 与修复版本。
- 基线里每条都有复核日期，且有一条检查（preflight 或测试）在日期过期时报出来。

**已落地（2026-11-29）**
- `scripts/audit.py`：先校验基线复核日期，再按 ID 生成 `--ignore-vuln`，最后跑 pip-audit。
  顺序是刻意的——基线过期时先失败，避免"审计通过、豁免全过期"这种假绿。
- `security/audit-baseline.txt`：当前 **0 条**（用锁定环境实测无已知漏洞），
  也就是 §3.4 里说的"基线清零"状态，门禁可以硬拦。以后加条目必须写复核日期与不能修的理由。
- CI `supply-chain` 去掉 `continue-on-error`，改为 `uv run --with pip-audit python scripts/audit.py`；
  `make audit` 本地可跑。前端保留 `npm audit --omit=dev --audit-level=high`
  （实测有 1 个 moderate 在 echarts，按策略不阻塞，收紧时要单独决定）。
- 单测 6 条：基线可解析、无过期条目、格式错/日期错要报错、过期条目会被点名。

**坑**
- `--ignore-vuln` 按 **ID** 忽略，同一个包报出新 ID 仍然会红——这是想要的行为，别改成一包一忽略。

#### C. SLO 数值与错误预算

数值是业务承诺，不该由代码猜；但没有两周真实流量，定出来的数就是拍脑袋。所以先上线、再定。

现成可用的指标（`core/obs/prometheus.py`）：
`wh_agent_runs_window_total{status}`、`wh_agent_run_duration_ms{quantile}`、
`wh_tool_calls_window_total{result}`、`wh_queued_runs`、`wh_approvals_overdue`。

1. 先只定两条，不要一上来铺开：**可用性**（成功 run / 总 run）与 **延迟**（P95）。
2. 写 `SLO.md`（与 RUNBOOK 同级）：目标值、窗口（28 天滚动）、错误预算、预算烧完时的动作
   （冻结发布 / 关掉非核心功能 / 只修不增）。
3. 告警用 burn-rate 两档（1h 14.4x、6h 6x），不要用"单点超过阈值"——后者白天必响、晚上必漏。
4. RUNBOOK 值班页第一屏换成这两条 SLI，现在的"四个数"作为下钻。

**怎么算做完**
- recording rule 能算出 SLI，数值与 `/observability/metrics` 对得上。
- 人为制造失败率，两档告警在演练中都能触发，且能指到具体 burn-rate 图。

**已落地（2026-11-29，代码侧）**
- `core/obs/slo.py` + `GET /observability/slo`：三个 SLI、28 天滚动预算、1h/6h 烧穿速度。
  口径写死并测住：degraded 算成功、cancelled 两边都不算、样本 <50 标 `calibrating`。
- `SLO.md`：目标值与含义、烧穿阈值、预算烧完后的发布规矩、校准步骤与已知局限。
- `deploy/observability/slo-rules.yaml`：PrometheusRule 模板（2 条记录规则 + 4 条告警）。
  指标是窗口 gauge，所以算比率直接相除、6 小时用 `avg_over_time` 近似，不套 `rate()`。
- 单测 6 条：烧穿倍数、样本不足、degraded 不计失败、预算耗尽、延迟目标、接口字段。
- `scripts/slo_baseline.py`（2026-11-30 补）：一条命令出实测分布、逐日表与建议目标值，
  按 `SLO.md` §5 的三条规则算，样本不足时明确拒绝背书。校准那天不用再手工拼查询。
- `RUNBOOK.md` §7 第一屏改成 SLO：先看剩余预算与烧穿速度，再下钻成功率 / P95 / 积压，
  并写明 `calibrating` 不是故障。

**决定：目标值暂按初值（2026-11-30）**
- 99.5% / 8 000 ms / 99% 先随上线冻结，**不拿拍出来的数冒充实测**。
- 上线满两周、run 与工具调用各 ≥50 次后，跑 `python scripts/slo_baseline.py` 拿真实分布，
  按 `SLO.md` §5 改三处（`TARGETS` / `slo-rules.yaml` / `SLO.md` §2），并追加 §5.1 校准记录。
- 在这之前，`/observability/slo` 会一直返回 `calibrating: true`——这是提醒，不是故障。

**还没做完的部分**（等外部条件，不假装完成）
- 目标值是初值，校准等真实流量（流程与脚本已就绪，见上）。
- 规则文件要等 Prometheus 起来才能真正评估；现在只做了 YAML 静态校验。

**坑**
- 现有指标是**窗口值 gauge**，不是累计 counter。burn-rate 需要先在 recording rule 里做差分，
  直接拿 gauge 当计数器会算出一堆负数和跳变。
- 窗口参数别在值班时随手改，SLO 口径一变，历史曲线就断了。

#### D. 日志聚合与 trace 后端

比 §3.4 里写的乐观一些：日志**已经写 stdout**（`setup_logging` 用 `StreamHandler(sys.stdout)`），
不是写文件，所以接 Loki / 云日志是零代码改动，集群侧挂个采集器即可。

要补的是"按 trace_id 捞一条完整请求"这件事：
1. 57 处日志里只有 4 处带 `trace_id`（都在 `apps/api/main.py` 的中间件里）。加一个 `logging.Filter`，
   从 contextvar 取 trace_id 注入所有日志，一次覆盖，比逐条手写 `extra=` 可靠。
2. 采集侧：JSON 里的 `trace_id` 用 Loki 的 structured metadata（不是 label），别做标签——高基数会把索引打爆。
3. trace：`TraceSpan` 表保留（业务侧可查，是审计面），只加一个 OTLP exporter 指向 Jaeger/Tempo，
   不要改 `record_span` 的调用点；exporter 必须异步 + 有界队列，后端挂了不能拖慢业务。
4. `_spill_span` 落 `data/spans_spill.jsonl`，prod 是共享 RWX，多副本追加同一文件会交错——改成按
   `pod名-日期` 分文件，或直接打日志让采集器收。

**怎么算做完**
- 一条请求能在日志平台按 trace_id 捞到全部行（含业务行），在 trace 后端看到 span 树。
- 把 trace 后端停掉，业务接口延迟与错误率不变。

**已落地（2026-11-29，代码侧）**
- `core/obs/logging_setup.py`：`trace_id` 由 ContextVar + `TraceIdFilter` 统一注入，
  不再要求业务代码逐条写 `extra=`（全仓 50 多处 `log.*`，手写必漏，漏的那条恰好在最需要时断链）。
  显式 extra 优先，避免中间件出口那条用请求头值被覆盖。
- `apps/api/main.py`：只包住 `call_next` 这一段绑定/还原上下文；限流与 413 的提前返回本来就手写了 extra。
- `core/obs/tracer.py`：`spans_spill` 按主机名分文件（`spans_spill-<host>.jsonl`）。
  prod 是共享 RWX，多副本追加同一文件会交错，半行 JSON 在补录时只能整行丢弃。
- `RUNBOOK.md` §4.1：接采集器与 trace 后端时现场要知道的三件事。
- 单测 5 条 + 受中间件影响的 95 条用例（可观测性/契约/静态托管/鉴权）全部通过。

**还没做完的部分**：接 Loki / Jaeger 本身是集群与选型问题，代码侧不需要再改；
日志保留期、采样策略要与日志平台一起定。

**坑**
- 别把日志同时写 stdout 和文件，两份真相，采集器收哪份都不对。

#### E. 附件改对象存储

`LocalFileStore` 是唯一边界（`put` / `path` / `open` / `delete` / `stat`），实现一个 `S3FileStore`
同签名即可，**但 `path()` 是硬点**——对象存储没有本地路径，两处调用必须改：

- `apps/api/routers/files.py:216`：`FileResponse(path=...)` 直发本地文件 → 改 `StreamingResponse` 分块读。
- `core/storage/purge.py:123`：按 `store.path()` 删物理文件 → 改调 `store.delete()`。

1. 加 `STORAGE_BACKEND=local|s3` 开关，默认 local，行为不变。
2. `StoredBlob.storage_path` 现在同时是"相对路径"和未来的"key"——迁移期要允许两种并存
   （旧记录是路径、新记录是 key），否则回滚就断。
3. 迁移脚本按 `storage_path` 逐条搬、搬完回写 key、校验 sha256 再删源文件。
4. 备份 CronJob 在 s3 后端下跳过附件 tar，并在 RUNBOOK 里写清"附件备份由桶的版本策略负责"。

**怎么算做完**
- 同一套用例在 `local` 与 `s3`（本地 MinIO）两种后端都过。
- 下载 100MB 文件，进程内存不随文件大小增长。
- `purge_expired` 在 s3 后端也能真删，且台账里的 `purged_at` 照旧写。

**已落地（2026-11-29，代码侧）**
- `core/storage/store.py`：抽公共校验与 key 生成（`_validate_upload` / `_new_key`），
  新增 `S3FileStore`（put / open / open_stream / delete / exists / stat / iter_entries），
  两种后端的 key 形态一致（`YYYY/MM/DD/ULID.ext`），迁移或回滚都不用改库里的值。
- `LocalFileStore` 补齐 `open_stream` / `exists` / `local_path` / `iter_entries`；
  `build_store(settings)` 按 `STORAGE_BACKEND` 选后端，**默认 local，行为不变**。
- 两处硬点改动：下载接口（`files.py`）本地走 `FileResponse`、对象存储走 `StreamingResponse`
  并自己拼 RFC 5987 的 `filename*`（中文文件名）；清理逻辑（`purge.py`）改用 `exists/delete`，
  孤儿扫描改用 `iter_entries()`，否则切 s3 后清理会静默失效。
- `pyproject` 增 `s3` extra（boto3），`uv.lock` 同步到 57 个包；Dockerfile 增 `WITH_S3=1`
  构建参数；`scripts/preflight.py` 增"附件存储"检查（配了 s3 却没装 boto3 直接 FAIL）。
- `RUNBOOK` 补：切对象存储后附件备份改由桶策略负责，回切时"先库后文件"的顺序不变。
- 测试 11 条：key 形态、分块流、local_path 为 None、删除幂等、孤儿扫描、共用校验、
  缺桶报错、工厂切换，以及一条**端到端**（上传 → 假桶 → 下载，断言流式与 filename*）。

**还没做完的部分**：真实桶（MinIO/OSS）联调、迁移脚本、备份 CronJob 在 s3 下的分支，
都要等桶与凭据到位；现在的能力是"切后端不改调用方"，不是"已经切过去了"。

**坑**
- 只换了 `put` 没换 `path` 的话，本机能用、多副本就 404——正好是这次修掉的那个症状，别绕回去。

#### F. 数据导出/删除权

现状：`/exports/*` 是**业务单据**导出（`finance:read`），不是按人导出；`AppUser` 有 `status` 与
`token_version`，但没有任何删除路径。个保法/GDPR 要的是"以主体为键"的导出与删除。

**已实现（与下面原方案的差异）**：做成四个接口而不是两个——`POST /privacy/requests` 受理、
`POST /privacy/requests/{no}/approve` 批准、`POST /privacy/erase` 执行、`GET /privacy/export` 导出；
批准人按 `user_id` 校验，不得与受理人相同。新增 `ErasedIdentity` 台账（第二张表），
防止注销用户名被重新注册冒用；原 `DELETE /org/users/{id}` 改为 410 并指向新流程——
它此前能物理删号，是删除权的后门。历史流水里的用户名库里保留（审计链有哈希），
查询接口按台账显示为"已注销用户"。保留期表未获法务签字时一律阻挡删除。

1. `GET /privacy/export?subject=<username>`：导出该账号档案、以其为操作人的 `ActionLog` / `AgentRun` /
   `Approval`、其上传的附件清单；打 zip 带 `manifest.json`（含条数），导出动作本身写审计链。
2. `POST /privacy/erase`：**不是 `DELETE FROM`**，是匿名化 + 停用——`username` / `display_name` / `email`
   置为不可逆占位（`erased-<hash>`）、`status=disabled`、`token_version+1` 立即踢下线；
   单据上的操作人保留 id，显示名走"已注销"。
3. 新增 `PrivacyRequest` 表（主体、类型、状态、处理人、依据条款、受理时间），30 天时限靠它算，
   别靠邮件。新表由 `create_all` 建，不用写 `COLUMN_PATCHES`；给既有表加列才写。
4. 附件不立即删，走保留期 `purge_expired`；财务/税务必须留存的单据按保留期表挡住删除。

**怎么算做完**
- 导出包能核对：manifest 条数与实际行数一致，缺哪张表能一眼看出。
- erase 之后：原账号登不上、同名不能再注册、审计链能证明"谁在何时批准了这次删除"。
- 有一张"什么必须留、留多久"的表，来自法务，而不是代码里硬编码。

**坑**
- 审计链是对抗删除的：erase 只能**追加**记录，不能改写既有 `ActionLog`，否则等于自己把证据链拆了。
- 保留义务与删除请求冲突时以法务口径为准，这一条要写进 `PrivacyRequest` 的处理说明，别让研发临场判断。

#### G. 混沌与故障演练常态化

`tests/test_fault_injection.py` 是**代码级**的 7 类注入，跑在 CI 里，验证的是"代码分支对不对"。
常态化要的是**环境级**：真实网络断、真实 Pod 消失、真实备份能不能恢复。

每月在 staging 做四个场景，顺序从便宜到贵：

1. `kubectl delete pod`：验证滚动重建、`/health/ready` 在重建期间不误判、连接池能自愈。
2. PG 主库不可达：验证就绪探针摘流量、错误码是 5xx 而不是 200 带空数据。
3. Redis 断开：验证限流按设计降级到进程内，且 `/health/ready` 的 `rate_limit_backend` 报 degraded。
4. 备份恢复：拿 `pvc-backup` 里最近一份，恢复到空库，核对 manifest 行数与 `integrity_check`。

每场记录落 `DRILLS.md`（与 RUNBOOK 同级）：时间线、发现的问题、负责人、是否改了 RUNBOOK 或告警。

**怎么算做完**
- 每月一条记录；连续两次演练"首次发现的严重问题"为 0 才算进入稳态。
- 恢复演练有**实测** RTO/RPO 数字，写回 RUNBOOK，替换掉现在的估计值。

**坑**
- 演练前先确认最新备份可读（`preflight` 已查新鲜度），否则恢复演练会变成真事故。
- 生产只做"删 Pod"这一个实验，其余在 staging；先通知值班人，别让告警把人半夜叫起来。

**整体验收**：`make test` 全绿、`python scripts/preflight.py --expect-prod --strict` 无 FAIL、
`python scripts/k8s_check.py prod` PASS，三项都过再算这一节收工。

## 4. 本次改动清单

**代码**

- `core/config.py`：新增 `app_env` / `rate_limit_backend` / `rate_limit_redis_url` / `single_replica` / `docs_enabled`；`_prod_problems()` 七条硬校验；`_docs_enabled()` 按档位取默认
- `core/obs/ratelimit.py`：新增 `RedisRateLimiter`（Lua 令牌桶、降级、`ping`、`stats`）与 `build_limiter()`；进程内实现语义不变
- `apps/api/main.py`：限流后端按配置构造；版本取 `CORE_VERSION`；文档端点按档位开关；启动日志打印档位与降级项
- `apps/api/routers/observability.py`：`/health/ready` 增加 `rate_limit_backend` 检查（非致命，但可见）

**脚本与清单**

- `scripts/preflight.py`（新增）：配置 / 母钥 / 备份 / 磁盘 / K8s 五组检查，`--strict`、`--env-file`、`--expect-prod`
- `scripts/k8s_check.py`：新增数据面断言（prod 必须 PVC、备份 CronJob 与独立卷、备份 Pod 的 NetworkPolicy、`APP_ENV=prod`、Redis 限流、演示提示关闭）
- `deploy/k8s/overlays/prod/`：`pvc-data.yaml`、`pvc-backup.yaml`、`cronjob-backup.yaml`；`kustomization.yaml` 增加卷替换与 ConfigMap 档位补丁
- `deploy/k8s/base/`：`secrets.env` 增加 `AUTH_SECRET` / `STORE_TOKEN_KEY` / `RATE_LIMIT_REDIS_URL`；`networkpolicy.yaml` 增加限流 Redis 与备份 Pod 放通；镜像 tag 对齐 1.0.0
- `Dockerfile`：安装 `postgresql-client`（备份 CronJob 与应用共用镜像）
- `.github/workflows/ci.yml`：新增 `supply-chain` 作业（观察模式）；`backend` 与 `postgres`
  两个作业各加一步 `docker run` 起 Redis（参数照抄 compose 的 `wh-hub-redis`）
  ——中台有 40 条用例缺 Redis 就 skip，等于从没进过自动化

**文档与测试**

- `PRODUCTION.md`（本文）、`SECURITY.md`（新增）；`RUNBOOK.md` 增补备份 CronJob、附件恢复、母钥轮换、发布自检、故障行；`deploy/k8s/README.md`、`README.md`、`.env.example` 同步
- `tests/test_rate_limit_backends.py`（8 条）、`tests/test_production_profile.py`（25 条）：限流后端契约、prod 档位规则、preflight 函数、版本一致性

## 5. 仍需外部条件（不是代码能替代的）

| # | 条件 | 为什么必须有 | 验收方式 |
|---|---|---|---|
| 1 | 域名 + 有效证书 | 无 TLS 时令牌与口令在链路上明文 | `ingress` 的 `wh-agent-tls` Secret 存在；`curl -vI https://<域名>` 证书链完整、无过期 |
| 2 | 托管 PostgreSQL（含 PITR） | 自建单实例 PG 没有时间点恢复，误删只能回昨天的备份 | 连接数 ≥100；确认 PITR 窗口；做一次从 PITR 恢复到临时实例 |
| 3 | Redis（限流 + 中台） | 无它则限流降级为单副本口径 | `preflight` 通过；`/health/ready` 的 `rate_limit_backend` ok |
| 4 | RWX StorageClass 或对象存储 | RWO 卷下多副本附件不可共享 | 两个副本先后上传/读取同一附件均成功 |
| 5 | 密钥托管（Vault / Sealed Secret）+ 母钥离线副本 | 明文 Secret 进 Git 等于长期泄漏 | `k8s_check prod --strict` 无 `CHANGE_ME`；母钥副本在密钥库可检索 |
| 6 | 告警通道与值班表 | 告警发不出去等于没有告警；无人值班等于没有 SLA | `scripts/alert_push.py --test` 收到消息；值班表与升级路径成文 |
| 7 | 平台资质与合规 | Amazon SP-API / TikTok Shop 应用需审核；跨境数据涉及出境与个保法 | 应用审核通过、授权回调域名登记一致；合规评审留档 |

## 6. 上线当天步骤

```bash
# 1. 门禁
python scripts/ci.py
python scripts/k8s_check.py prod --strict
python scripts/preflight.py --expect-prod --strict

# 2. 备份（哪怕刚备份过）
kubectl -n wh-agent-prod create job --from=cronjob/wh-agent-backup backup-prerelease

# 3. 部署
kubectl apply -k deploy/k8s/overlays/prod
kubectl -n wh-agent-prod wait --for=condition=complete job/wh-agent-migrate --timeout=600s
kubectl -n wh-agent-prod rollout status deploy/wh-agent-api

# 4. 冒烟（四条，缺一条都不算上线成功）
curl -fsS https://<域名>/api/v1/health            # service=wh-agent、version=1.0.0
#  ① 登录一个非 admin 账号，确认菜单与权限符合预期
#  ② 「店铺管理」显示 master_key_ready=true，点一次授权不报 503
#  ③ 上传一张附件，分别在两个副本的 Pod 里 curl 同一路径，都必须 200
#  ④ /api/v1/observability/health/ready 全绿（rate_limit_backend 也必须是 ok）
```

观察 30 分钟：成功率、P95、待确认告警、审核池积压、`rate_limit_backend`、最近备份时间（RUNBOOK §7 的六个数）。
任一致命项不达标即回滚：`kubectl rollout undo deploy/wh-agent-api`，
数据侧按 `RUNBOOK §3` 用发布前那份备份恢复。

## 7. 验收证据

| 项 | 结果 |
|---|---|
| 全量测试 | **1041 条收集，1038 条通过、3 条按环境跳过**（`EXIT=0`，2026-11-30 复跑）；3 条跳过均为 `test_pg_backup`（需 PG 容器与 `postgresql-client`）。补齐前是 42 条跳过：40 条因无 Redis——已改为 CI 里起 Redis，见 §4 |
| 静态检查 / 分层契约 | `ruff` 通过；`lint-imports` 3 条契约全部 KEPT |
| K8s 渲染与断言 | `staging` PASS（12 份资源）；`prod` PASS（15 份资源）；`--strict` 仅剩 7 个占位符提醒（等真实密钥） |
| 上线自检 | 本机（`APP_ENV=local`）跑出 6 PASS / 2 WARN / 0 FAIL，如实反映"这是本地环境"，不伪装通过 |
| 预发演练 | staging（`APP_ENV=prod` + 真 PG + 真中台）：`--strict` **5 PASS / 1 WARN / 0 FAIL**；六项冒烟全过，其中模型调用 `DEGRADED=false`、中台流水有对应 `request_id`。余下 1 条 WARN 是 `ADAPTER_MODE=mock`，只能靠真实平台凭证消除 |
| 个人信息权利（F） | 15 条定向测试通过：manifest 条数与 sha256 一致、匿名化后旧用户名不可注册、审计链原文保留而查询显示"已注销"、保留期未批准时阻挡、受理/批准权限分离；SQLite 与 PG 均可建出两张新表。**未验收项**：法务保留期表尚未提供，当前所有删除请求按设计阻挡 |
| 未覆盖 | 未连集群：K8s 为渲染后静态断言；多副本行为（共享附件、跨副本令牌）仍需第 5 节条件 4 在集群里复核 |
