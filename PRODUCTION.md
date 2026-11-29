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
| 日志聚合与 trace 后端 | 现状是结构化 JSON 写文件 + span 落库，接 Loki/Jaeger 是选型问题 | 有集群后按现有日志平台接入 |
| 附件改对象存储 | RWX PVC 已解决"丢"与"跨副本读不到"，对象存储是成本与扩展性优化 | 附件超过 50 GiB 或跨区域时 |
| 数据导出/删除权（个保法、GDPR） | 涉及产品流程与法务口径，不是纯技术动作 | 面向欧盟/境内个人用户正式运营前必须补 |
| 混沌与故障演练常态化 | 已有 7 类故障注入与场景回放，但没有定期演练机制 | 有值班表之后按月做 |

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
- `.github/workflows/ci.yml`：新增 `supply-chain` 作业（观察模式）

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
| 全量测试 | **1008 条收集，1005 条通过、3 条按环境跳过**（`EXIT=0`）；其中新增 33 条（限流后端 8 + 生产档位与自检 25） |
| 静态检查 / 分层契约 | `ruff` 通过；`lint-imports` 3 条契约全部 KEPT |
| K8s 渲染与断言 | `staging` PASS（12 份资源）；`prod` PASS（15 份资源）；`--strict` 仅剩 7 个占位符提醒（等真实密钥） |
| 上线自检 | 本机（`APP_ENV=local`）跑出 4 PASS / 2 WARN / 0 FAIL，如实反映"这是本地环境"，不伪装通过 |
| 未覆盖 | 未连真实 PG / Redis / 集群：限流 Redis 语义用假客户端验证，K8s 为渲染后静态断言。这两项必须由第 5 节的条件 2/3/4 在真实环境复核 |
