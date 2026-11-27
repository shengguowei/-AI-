# apps/hub — AI 中台

一个 OpenAI 兼容的网关，把项目里所有模型调用收进一条链路：**统一入口 + Token 管控 + 链路溯源**。

```
调用方 ──▶ /v1/chat/completions ──▶ 认证 → 幂等 → 限流 → 预扣配额 → 上游 → 结算 → 落流水
                     │                                                     │
                 Redis（热状态：配额/幂等/限流）                      SQLite（账本：8 张表）
```

不含任何业务语义：它不知道"补货建议"是什么，只知道 `X-Hub-Agent: inventory_risk`。

## 跑起来

```bash
cd wh-agent
docker compose -f deploy/docker-compose.hub.yml up -d     # Redis（必须 noeviction + AOF）
cp .env.hub.example .env.hub                              # 填上游 base_url 与 api_key
.venv/Scripts/python.exe -m apps.hub                      # 监听 127.0.0.1:8088
```

首次启动会建应用 `wh-agent` 与一个密钥，明文写 `data/hub_bootstrap_key_wh-agent.txt`。
控制台在 `http://127.0.0.1:8088/console`（令牌：`data/.hub_admin_token`）。

自检：

```bash
curl -s http://127.0.0.1:8088/healthz | python -m json.tool
.venv/Scripts/python.exe -m pytest tests/test_hub_gateway.py tests/test_hub_redis.py \
    tests/test_hub_quota.py tests/test_hub_stream.py tests/test_hub_client.py \
    tests/test_hub_intent.py -q
```

## 模块地图

| 文件 | 行数 | 一句话 |
|---|---|---|
| `main.py` | 768 | 路由、认证、管理 API、生命周期、60s 对账 |
| `gateway.py` | 847 | 一次调用的完整编排（顺序本身是设计的一部分） |
| `db.py` | 855 | 10 表 schema、列迁移、读写双连接、单写者批量队列 |
| `quota.py` | 322 | 配额语义、超额策略、意图分灶预算、`NullQuota` 显式降级 |
| `intent.py` | 272 | 意图判定（纯函数，四档来源）、策略缓存 |
| `upstream.py` | 203 | 供应商客户端、信号量、流式上下文 |
| `redis_state.py` | 161 | 阻塞连接池、启动自检、健康检查 |
| `idempotency.py` | 109 | 幂等四态机 |
| `scripts.py` | 103 | 5 个 Lua：reserve / settle / release / ratelimit / claim |
| `errors.py` | 91 | `WH-<status>-<REASON>` + OpenAI 兼容错误结构 |
| `pricing.py` | 87 | 单价三级来源（override → table → default） |
| `config.py` | 286 | 只读 `.env.hub`，不 import `core.*` |
| `security.py` / `ids.py` | 36 / 27 | `hk_` 密钥与 ULID |
| `static/console.html` | 704 | 零构建单页控制台 |

## 六个不能改错的地方

1. **顺序**：意图判定 → 天花板 → 幂等 → 预扣。三条都不能反：
   判定不出就没法知道用哪个上限；天花板在预扣之后会让被拒请求占着 `reserved` 到超时；
   幂等在预扣之后会让"传输层重发"也扣一次钱。见 `gateway.py` 顶部注释。
2. **判定与占位必须在同一个 Lua 里**。"读—判—写"三次往返在并发下必然超发。
3. **Redis 自检不合规就拒绝启动**。`allkeys-lru` 会造成"配额静默重置"——页面正常，账单翻倍。
4. **Redis 故障是 fail-closed**。运行中连不上就 503，不放行、不降级为"无限制"。
   唯一例外是显式 `HUB_REQUIRE_REDIS=false`（`NullQuota`，控制台常驻横幅）。
5. **正文不入库**。只存 `prompt_digest`（sha256 前 12 位）与 `prompt_chars`。
6. **别给意图加 `default_model`**。意图一旦影响发给上游的请求，幂等的"同内容同结果"
   承诺就被破坏（`request_hash` 不含 intent）。它只该影响限额、降档与归因。

## 三个已修的坑（都写在压测报告里）

| 坑 | 症状 | 修法 |
|---|---|---|
| `PRAGMA synchronous=FULL` | 10 并发只有 9.76 qps | 改 `NORMAL` + 读写双连接 → 66 qps |
| `socket_timeout=3s` | 高并发下把"很忙"误判成"挂了" | 放宽到 5s |
| redis-py 8 连接池默认 **100** | 每次恰好 100 个 `STATE_UNAVAILABLE` | `BlockingConnectionPool(512, timeout=5)`；池满改判为 `OVERLOADED` |

第三个的教训值得记：**整数故障是配置默认值**；而且错误码分错层会把局部排队放大成全局故障。

## 配置

`.env.hub`（不进版本库）或环境变量，完整清单见 `../跨境电商/AI中台/运维手册.md` §2.2。
最常动的四个：`HUB_UPSTREAM_BASE_URL`、`HUB_UPSTREAM_MAX_CONCURRENCY`、
`HUB_QUEUE_TIMEOUT_MS`、`HUB_LOG_LEVEL`。

配额、意图策略与密钥**不在配置里**，走管理 API 或控制台，改完立即生效，不用重启。
分不清某个值该改哪里时，看 `GET /admin/config`——它按"要不要重启"分两组返回。

## 指标抓取

`GET /metrics`（根路径，不在 `/v1` 下）输出 Prometheus 文本。`HUB_METRICS_TOKEN`
非空时要求 `Authorization: Bearer <token>` 或 `?token=<token>`。

窗口型指标名字里带 `_window_`，是"最近 1 小时"的聚合值，**不能套 `rate()`**。
中台是管钱的那个组件，它自己的指标必须能被外部抓到——否则"配额快烧完了"
只有刚好打开控制台的人知道。

## 文档

| 想知道 | 看 |
|---|---|
| 为什么做、服务谁、不做什么 | `../跨境电商/AI中台/需求分析.md` |
| 表怎么建、状态怎么流、代码怎么分层 | `../跨境电商/AI中台/结构设计.md` |
| 关键判断写在哪、失败时什么样 | `../跨境电商/AI中台/技术实现.md` |
| 传什么、返回什么、什么码 | `../跨境电商/AI中台/接口文档.md` |
| **额度在哪设、意图怎么判** | `../跨境电商/AI中台/意图与配额配置.md` |
| 实测数字与 22 条验收 | `../跨境电商/AI中台/压测报告.md` |
| 半夜被叫起来怎么办 | `../跨境电商/AI中台/运维手册.md` |
| 方案全文（含阶段记录） | `../跨境电商/AI中台/00_方案.md` |

## 边界

- **不 import `core.*`**（`__init__.py` 里显式声明）。中台要能独立部署，一旦依赖主系统配置，
  就会出现"改主系统一个变量，中台启动失败"。
- **主系统不依赖中台内部**。中台挂了，主系统按自己的超时降级，业务不中断
  （`tests/test_hub_client.py` 覆盖）。
- **不做 Prompt 管理、不做自动路由、不做语义缓存**。理由见需求分析 §4。
