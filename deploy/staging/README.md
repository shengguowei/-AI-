# 本机 staging（预发）

一条命令把「生产档位」需要的外部依赖与配置准备好，用来回答两个问题：

1. 这套配置在 `APP_ENV=prod` 的硬校验下**能不能起来**？
2. 起来之后**能不能响应请求**？

```bash
python scripts/staging.py up          # 起 PG/Redis + 迁移 + 备份 + 接 AI 中台
python scripts/staging.py preflight   # --expect-prod --strict
python scripts/staging.py smoke       # 起 API，六项冒烟（含真实模型调用）
python scripts/staging.py hub logs    # 中台日志（起不来时先看这里）
python scripts/staging.py down        # 停容器与中台，数据保留；--purge 连数据一起删
```

等价 `make staging-up / staging-preflight / staging-smoke / staging-down`。

## 与根目录 `docker-compose.yml` 的分工

| | 根 compose | 本目录 |
|---|---|---|
| 档位 | `APP_ENV=local` | `APP_ENV=prod` |
| 数据库 | SQLite | PostgreSQL 15 |
| 限流 | 进程内 | Redis（跨副本共享计数） |
| AI 中台 | 8088（开发实例，`data/hub.db`） | **18088**（独立实例，`data/staging/hub/`） |
| 端口 | 8000 / 8088 / 6379 | 55432（PG）、56379（Redis）、18088（中台），只绑 127.0.0.1 |
| 用途 | 日常开发 | 上线前演练 |

两者混用会出现「本机绿、线上红」——这正是本目录想消掉的那类问题。

## AI 中台为什么要单独起一个

`up` 会在 18088 起一个**独立**的中台实例，用 `.env.hub` 里的上游 key，然后把
`LLM_BASE_URL / LLM_MODEL / LLM_API_KEY` 回填进 staging 配置。

不复用 8088 的理由是隔离，不是洁癖：

- 共用实例意味着共用 `data/hub.db`、`.hub_pepper` 与 `.hub_admin_token`。
  一次 staging 启动就能让开发实例已签发的密钥全部失效，而报错现场在另一边。
- `down --purge` 会删 `data/staging/`。共用实例时，这条"重置预发"的命令会顺手
  带走开发环境的配额计数与历史流水。

密钥由中台自己的 bootstrap 机制签发（明文落在 `data/staging/hub/hub_bootstrap_key_wh-agent.txt`），
不手写、不复用旧值。`up` 最后会**真发一次请求**，只有拿到模型回复才算接通——
`preflight` 只看配置里有没有 `base_url` 与 `model`，喂它一份会 401 的配置照样 PASS。

## 它证明什么，不证明什么

证明：

- `Settings` 的 7 条 prod 硬校验都能过（显式 `AUTH_SECRET`、禁 SQLite、CORS 全 https、
  有 `METRICS_TOKEN`、禁 dev 鉴权、关演示提示、Redis 限流）。
- 迁移能在 **PostgreSQL** 上跑完（94 张表 + 视图）。SQLite 容忍、PG 拒绝的那类问题
  （VARCHAR 长度、未排序结果顺序）只有在这条路上才会暴露。
- 备份能真的产出并校验（`pg_dump -Fc` + `pg_restore -l` 读目录表 + 行数）。
- 服务能以生产档位启动并响应：就绪探针里 `rate_limit_backend=ok` 说明限流确实走了 Redis，
  没有偷偷退回进程内。
- 模型出口**真的通**：`wh-agent → 中台 → 上游` 一次完整调用，中台流水里有对应记录
  （`HUB_REQUEST_ID` 会打出来）。

不证明：

- **外部平台真的通了**。`ADAPTER_MODE=mock` 下所有外部调用仍走仿真世界
  （`core/integrations` 目前只有 virtual 实现）。
- 多副本行为。本机只有一个副本，"两个 Pod 读同一份附件""令牌跨副本校验"这类问题
  必须在集群里验。
- 上游的稳定性与配额。只验证"链路通"，不验证"能扛住生产流量"。

因此 `--strict` 在这台机器上**停在 1 条 WARN**（外部系统），退出码 1。
这一项只能靠真实平台凭证消除，见 `PRODUCTION.md` 第 5 节。

## 密钥与数据

全部落在 `data/staging/`（`data/` 已在 `.gitignore` 里）：

```
data/staging/.env.staging   生成的配置与密钥，不入库
data/staging/pg/            PG 数据目录
data/staging/redis/         Redis AOF
data/staging/files/         附件
data/staging/backups/       备份（preflight 查的就是这里）
data/staging/hub/           中台库与引导密钥（独立于开发实例的 data/hub.db）
data/staging/hub.log        中台日志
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
- **中台进程可能随启动它的命令一起结束**。在 CI、交互式终端里它会长驻；但在受管
  shell / 一次性命令里，父进程退出后子进程可能被回收。所以 `smoke` 发现中台不在时
  会自己拉起来——这是设计，不是补救。反过来，若在 `up` 之后直接 `curl 18088`
  得到连接拒绝，先看 `python scripts/staging.py hub logs`，再跑一次 `hub up`。
- 中台依赖 Redis（`HUB_REQUIRE_REDIS=true`），用的是 staging Redis 的 db 2，
  与主系统限流（db 1）分开。Redis 没起时中台会**拒绝启动**而不是降级，
  这是刻意的：降级意味着配额与幂等全部失效。
