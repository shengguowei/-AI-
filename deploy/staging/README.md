# 本机 staging（预发）

一条命令把「生产档位」需要的外部依赖与配置准备好，用来回答两个问题：

1. 这套配置在 `APP_ENV=prod` 的硬校验下**能不能起来**？
2. 起来之后**能不能响应请求**？

```bash
python scripts/staging.py up          # 起 PG/Redis + 迁移 + 打一份备份（首次会生成密钥）
python scripts/staging.py preflight   # --expect-prod --strict
python scripts/staging.py smoke       # 起 API，健康/就绪/登录/母钥/附件 四项
python scripts/staging.py down        # 停容器，数据保留；--purge 连数据一起删
```

等价 `make staging-up / staging-preflight / staging-smoke / staging-down`。

## 与根目录 `docker-compose.yml` 的分工

| | 根 compose | 本目录 |
|---|---|---|
| 档位 | `APP_ENV=local` | `APP_ENV=prod` |
| 数据库 | SQLite | PostgreSQL 15 |
| 限流 | 进程内 | Redis（跨副本共享计数） |
| 端口 | 8000 / 8088 / 6379 | 55432（PG）、56379（Redis），只绑 127.0.0.1 |
| 用途 | 日常开发 | 上线前演练 |

两者混用会出现「本机绿、线上红」——这正是本目录想消掉的那类问题。

## 它证明什么，不证明什么

证明：

- `Settings` 的 7 条 prod 硬校验都能过（显式 `AUTH_SECRET`、禁 SQLite、CORS 全 https、
  有 `METRICS_TOKEN`、禁 dev 鉴权、关演示提示、Redis 限流）。
- 迁移能在 **PostgreSQL** 上跑完（94 张表 + 视图）。SQLite 容忍、PG 拒绝的那类问题
  （VARCHAR 长度、未排序结果顺序）只有在这条路上才会暴露。
- 备份能真的产出并校验（`pg_dump -Fc` + `pg_restore -l` 读目录表 + 行数）。
- 服务能以生产档位启动并响应：就绪探针里 `rate_limit_backend=ok` 说明限流确实走了 Redis，
  没有偷偷退回进程内。

不证明：

- **外部平台真的通了**。`ADAPTER_MODE=mock` 下所有外部调用仍走仿真世界
  （`core/integrations` 目前只有 virtual 实现）。
- **模型真的可用**。未配 LLM 时结论由规则模板生成，`degraded=true`。
- 多副本行为。本机只有一个副本，"两个 Pod 读同一份附件""令牌跨副本校验"这类问题
  必须在集群里验。

因此 `--strict` 在这台机器上**必然停在 2 条 WARN**（外部系统 / 模型出口），
退出码 1。这不是配错了，而是这两项本来就不该由本机环境冒充——把它们调绿只能靠
真实凭证，见 `PRODUCTION.md` 第 5 节。

## 密钥与数据

全部落在 `data/staging/`（`data/` 已在 `.gitignore` 里）：

```
data/staging/.env.staging   生成的配置与密钥，不入库
data/staging/pg/            PG 数据目录
data/staging/redis/         Redis AOF
data/staging/files/         附件
data/staging/backups/       备份（preflight 查的就是这里）
```

重跑 `up` **不会**换密钥（只补新键）——换一把母钥等于库里已加密的店铺凭证全废。
确实要换用 `up --force`，并接受"旧库密文解不开"的后果。

## 几个容易踩的点

- 宿主通常没有 `pg_dump`，所以备份走 `WH_PG_DUMP_BIN="docker exec -i ... pg_dump"`，
  并用 `WH_PG_CONTAINER_HOST/PORT` 把容器内的地址改成 `127.0.0.1:5432`。
- PG 官方镜像启动分两段（临时实例跑初始化脚本 → 停 → 起正式实例），
  healthcheck 会先绿一次。脚本因此额外用一条真查询确认能跑 SQL，
  否则会撞上 `server closed the connection unexpectedly`。
- `preflight` 默认 `--skip-k8s`：清单里的密钥是占位符，替换属于部署机动作。
  部署机上要跑不带该参数的那一次。
