# K8s 部署

Kustomize（base + overlays），不引 Helm：只有一套 workload，模板层的抽象换不来收益，
反而让"生产到底跑的是什么"需要 `helm template` 才能看清。

```
deploy/k8s/
├── base/                 # 任何环境都必须成立的东西
│   ├── kustomization.yaml
│   ├── config.env        # 非敏感配置（连接池、日志、限流…）
│   ├── secrets.env       # 密钥占位符，真实值由外部注入
│   ├── deployment.yaml   # 探针 / 安全上下文 / 资源边界 / 优雅停机
│   ├── service.yaml
│   ├── ingress.yaml
│   ├── hpa.yaml
│   ├── pdb.yaml
│   ├── networkpolicy.yaml# default-deny + 白名单放通（含限流 Redis 与备份任务）
│   ├── job-migrate.yaml  # 幂等迁移，Argo CD PreSync
│   └── serviceaccount.yaml
└── overlays/{staging,prod}/  # 只改容量、暴露面与数据持久性
    └── prod/
        ├── kustomization.yaml   # 副本/容量/APP_ENV/限流后端/镜像 tag
        ├── pvc-data.yaml        # 附件卷（RWX）——多副本共享、重启不丢
        ├── pvc-backup.yaml      # 备份卷，与数据卷分开
        └── cronjob-backup.yaml  # 每日库备份 + 附件归档
```

## 自检（发布前必过）

```bash
python scripts/k8s_check.py                 # 渲染两个环境 + 静态断言
python scripts/k8s_check.py prod --strict   # 流水线用：占位符未替换即失败
python scripts/preflight.py --expect-prod --strict   # 连配置/母钥/备份/磁盘一起查
```

它拦的是 `kubectl apply --dry-run` 拦不住的那类问题：探针缺失、存活探针查库、
没有资源上限、以 root 运行、根文件系统可写、镜像用 `latest`、副本不足以滚动、
HPA 上限乘连接池超过 PG 连接预算、Service 端口对不上容器端口、prod 里还留着
`CHANGE_ME`，以及**数据面**那几条：

- prod 的 `data` 卷不是 PVC（多副本下附件互不可见、重启即丢）
- 没有备份 CronJob，或备份没落到独立 PVC，或并发策略不是 `Forbid`
- 备份 Pod 没有对应的 NetworkPolicy（default-deny 下连 DNS 都解析不了）
- prod 覆盖层没把 `APP_ENV` 设成 `prod`、限流后端不是 `redis`、没关演示账号提示

不需要集群，`kubectl kustomize` 渲染即可。

## 上线前必须自己补的四件事

1. **镜像**：`overlays/*/kustomization.yaml` 的 `newTag` 换成不可变 tag（版本号或 git sha）。
   版本号与 `pyproject.toml`、`core.CORE_VERSION` 由 `tests/test_release_consistency.py` 锁死。
   CI 已产出镜像，但没有推送凭据时不会替你 push。
2. **密钥**：`base/secrets.env` 里的 `CHANGE_ME` 换成真实值，或用 External Secrets /
   Sealed Secrets 覆盖。`--strict` 会拦住没换的情况。其中 `AUTH_SECRET`、
   `STORE_TOKEN_KEY`、`RATE_LIMIT_REDIS_URL` 是本次新增的三项：
   前两项缺失会让"登录"和"店铺授权"在运行期以最难排查的方式坏掉
   （随机 401 / 凭证解不开），第三项缺失会让限流静默降级。
3. **数据库**：`base/config.env` 的 `DATABASE_URL` 指向集群内/托管 PG。**不要在生产用 SQLite**：
   单文件写锁决定了它只能单副本，HPA 与滚动更新都会互相打架。prod 档位会直接拒绝启动。
4. **存储类**：附件卷要求 `ReadWriteMany`。集群只有 `ReadWriteOnce` 时，不要退回 emptyDir，
   应改用对象存储（S3/OSS）并把 `WH_FILES_DIR` 换成挂载点或改造存储层。

## 几个刻意的选择

- **三种探针分工不同**：startup 容忍首次建表/补列的慢启动（最多 90s）；
  liveness 只探端口，不查库——库抖一下就让全部 Pod 重启，等于把小故障放大成全站雪崩；
  readiness 查 `/api/v1/health`（它自己会查库），库连不上就摘流量。
- **`maxUnavailable: 0`**：先起新的再停旧的，滚动过程中任何时刻都有可服务的 Pod。
- **`preStop: sleep 5`**：给 Service 摘 endpoint 留时间，否则还没摘完就被 SIGTERM。
- **连接池按 HPA 上限算**：8 副本 × (4+6) = 80，留在 PG 默认 100 以内。
  调 `DB_POOL_SIZE` 前先改这个算式，`k8s_check.py` 会替你验算。
- **`readOnlyRootFilesystem`**：容器内只有 `/app/data` 与 `/tmp` 可写，其余一律只读。
- **base 的 `data` 仍是 emptyDir，但只服务 staging**。prod 覆盖层把它换成 RWX PVC：
  附件（面单/发票/退货照片）是理赔与税务回查的凭证，不是"丢了可重建"的缓存；
  多副本下 emptyDir 还会让 A 副本收的文件 B 副本读不到，表现为偶发 404。
- **备份与应用共用镜像**：镜像里装了 `postgresql-client`，`pg_dump` 的版本与备份脚本
  的口径绑在一起，恢复时不会撞版本不兼容。

## 依赖（不在本目录部署）

| 依赖 | 说明 |
|---|---|
| PostgreSQL | 用托管实例或独立 StatefulSet；本目录假设它在 `wh-agent-pg:5432` |
| Redis | 两处用途：AI 中台的配额状态（必需，若启用中台）、业务限流计数（prod 需要）。建议分开实例或不同 db |
| AI 中台 hub | 可选，`LLM_BASE_URL` 指向它；不配则走 `LLM_DIRECT_BASE_URL` 直连 |
| ingress-nginx | `ingressClassName: nginx`，NetworkPolicy 依赖它的命名空间标签 |
| StorageClass（RWX） | 附件卷与备份卷；见上文第 4 条 |

## 发布顺序

```bash
kubectl apply -k deploy/k8s/overlays/prod
kubectl -n wh-agent-prod wait --for=condition=complete job/wh-agent-migrate --timeout=300s
kubectl -n wh-agent-prod rollout status deploy/wh-agent-api
kubectl -n wh-agent-prod get cronjob wh-agent-backup     # 备份任务是否就位
```

`job-migrate` 带 `ttlSecondsAfterFinished: 600`，跑完自清理，下次发布能重建同名 Job；
若用 Argo CD，`PreSync` 钩子会在滚动之前自动执行它。

**备份产物要出集群**：`wh-agent-backup` PVC 只解决"备份有地方放"，
盘坏了备份跟着一起没。生产应再同步到对象存储或另一台机器（`rclone` / 云厂商工具皆可），
并每季度做一次真实恢复演练——只验证"文件存在"不算验证过备份。
