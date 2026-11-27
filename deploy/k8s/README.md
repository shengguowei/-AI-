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
│   ├── networkpolicy.yaml# default-deny + 白名单放通
│   ├── job-migrate.yaml  # 幂等迁移，Argo CD PreSync
│   └── serviceaccount.yaml
└── overlays/{staging,prod}/  # 只改容量与暴露面
```

## 自检（发布前必过）

```bash
python scripts/k8s_check.py           # 渲染两个环境 + 静态断言
python scripts/k8s_check.py prod --strict   # 流水线用：占位符未替换即失败
```

它拦的是 `kubectl apply --dry-run` 拦不住的那类问题：探针缺失、存活探针查库、
没有资源上限、以 root 运行、根文件系统可写、镜像用 `latest`、副本不足以滚动、
HPA 上限乘连接池超过 PG 连接预算、Service 端口对不上容器端口、prod 里还留着
`CHANGE_ME`。不需要集群，`kubectl kustomize` 渲染即可。

## 上线前必须自己补的三件事

1. **镜像**：`overlays/*/kustomization.yaml` 的 `newTag` 换成不可变 tag（版本号或 git sha）。
   CI 已产出镜像，但没有推送凭据时不会替你 push。
2. **密钥**：`base/secrets.env` 里的 `CHANGE_ME` 换成真实值，或用 External Secrets /
   Sealed Secrets 覆盖。`--strict` 会拦住没换的情况。
3. **数据库**：`base/config.env` 的 `DATABASE_URL` 指向集群内/托管 PG。**不要在生产用 SQLite**：
   单文件写锁决定了它只能单副本，HPA 与滚动更新都会互相打架。

## 几个刻意的选择

- **三种探针分工不同**：startup 容忍首次建表/补列的慢启动（最多 90s）；
  liveness 只探端口，不查库——库抖一下就让全部 Pod 重启，等于把小故障放大成全站雪崩；
  readiness 查 `/api/v1/health`（它自己会查库），库连不上就摘流量。
- **`maxUnavailable: 0`**：先起新的再停旧的，滚动过程中任何时刻都有可服务的 Pod。
- **`preStop: sleep 5`**：给 Service 摘 endpoint 留时间，否则还没摘完就被 SIGTERM。
- **连接池按 HPA 上限算**：8 副本 × (4+6) = 80，留在 PG 默认 100 以内。
  调 `DB_POOL_SIZE` 前先改这个算式，`k8s_check.py` 会替你验算。
- **`readOnlyRootFilesystem`**：容器内只有 `/app/data` 与 `/tmp` 可写，其余一律只读。
- **附件卷用 emptyDir**：走 PG 时 `data` 只放附件与路由状态，丢了可重建。
  若继续用 SQLite，prod overlay 必须换 PVC——emptyDir 会让数据随 Pod 消失。

## 依赖（不在本目录部署）

| 依赖 | 说明 |
|---|---|
| PostgreSQL | 用托管实例或独立 StatefulSet；本目录假设它在 `wh-agent-pg:5432` |
| Redis | 仅 AI 中台需要（配额状态）；不部署中台时可不提供 |
| AI 中台 hub | 可选，`LLM_BASE_URL` 指向它；不配则走 `LLM_DIRECT_BASE_URL` 直连 |
| ingress-nginx | `ingressClassName: nginx`，NetworkPolicy 依赖它的命名空间标签 |

## 发布顺序

```bash
kubectl apply -k deploy/k8s/overlays/prod
kubectl -n wh-agent-prod wait --for=condition=complete job/wh-agent-migrate --timeout=300s
kubectl -n wh-agent-prod rollout status deploy/wh-agent-api
```

`job-migrate` 带 `ttlSecondsAfterFinished: 600`，跑完自清理，下次发布能重建同名 Job；
若用 Argo CD，`PreSync` 钩子会在滚动之前自动执行它。
