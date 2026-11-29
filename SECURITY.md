# 安全策略

## 支持范围

| 版本 | 状态 |
|---|---|
| 1.0.x | 接收安全报告并修复 |
| < 1.0 | 不再维护，请先升级 |

演示站（GitHub Pages 上的静态快照）只是录制产物，**不含后端、不接受真实登录**，
不属于安全响应范围；与它有关的问题按普通 issue 处理。

## 报告漏洞

请通过仓库的 **Security → Report a vulnerability**（GitHub Security Advisory）私下提交，
不要在公开 issue 里贴可利用细节。报告里请包含：

- 受影响的版本 / commit，以及部署形态（单机 SQLite、compose、K8s）
- 复现步骤或 PoC；涉及数据的请说明影响的是哪类数据
- 你认为的影响面（未授权读、未授权写、越权、拒绝服务、凭据泄漏）

我们会在 **3 个工作日内**确认收到，修复目标为 **30 天内**发布；
若属"设计如此"会说明理由并给出缓解建议。修复发布后会在 release notes 里致谢（除非你要求匿名）。

## 已经做到的（代码层）

这些不是承诺，是仓库里可验证的实现，逐条都能指到文件：

- **鉴权**：部门级账号 + 角色权限点；`jwt` 模式下校验签名与过期；`dev` 模式需显式
  `WH_ALLOW_DEV_AUTH=1`，且 `APP_ENV=prod` 时一律禁止（`core/config.py`）
- **口令与令牌**：PBKDF2 哈希存储口令，HS256 令牌；登录审计记录 IP / UA
- **越权**：资源级数据范围（仓库 / 店铺白名单），越界返回 403 而不是空列表
- **请求面**：请求体上限、读/写两档限流、CORS 白名单（禁止 `*`）、安全响应头
  （CSP / X-Frame-Options / nosniff / Referrer-Policy）
- **凭据**：店铺令牌 AES-256-GCM 加密落库，缺母钥直接 503，**不回落明文**
  （`core/stores/crypto.py`）
- **审计**：`action_log` 逐行 sha256 前向哈希，可验证完整性并定位断裂位置（`core/obs/audit_chain.py`）
- **附件**：魔数嗅探 + 可选 clamd 扫描 + 保留期物理清理（`core/storage/`）
- **注入与 SQL**：全部走 SQLAlchemy 参数绑定；迁移器只做已登记的补列动作
- **容器**：非 root（uid 10001）、只读根文件系统、drop ALL capabilities、
  镜像用不可变 tag（`Dockerfile`、`deploy/k8s/`）

## 依赖漏洞怎么办

依赖是"别人写的代码"，它出问题不会在本地报错，只会在线上多一个入口。这里的规矩有两条：

1. **版本锁定在 `uv.lock`。** 装什么版本由锁文件决定，不由"安装当天的 PyPI"决定。
   CI、镜像、本机三处都走 `uv sync --locked`，改了声明确实忘了重锁会直接失败。
2. **漏洞扫描是门禁，但留了一条带期限的通道。** `python scripts/audit.py`（CI 的 supply-chain 作业）：

   - 没有已知漏洞就是通过；
   - 确有漏洞但暂时修不了（无补丁、升级破坏兼容），写进 `security/audit-baseline.txt`，
     必须给出**复核日期**与"为什么不能修"；
   - 复核日期过了，脚本先失败——豁免不是永久许可证，是"到这天必须有人再看一眼"。

   之所以不一条硬拦到底：硬拦遇上刚公布的传递依赖漏洞，只会让人学会点重跑，门禁就废了。
   之所以不 `continue-on-error` 了事：只观察不拦，半年后没人再看那份报告。

改豁免基线要走 review：它等于对某个已知漏洞的书面接受。

## 需要部署方保证的（代码管不了）

完整清单在 `RUNBOOK.md` §6，核心是六项：`APP_ENV=prod`、显式 `AUTH_SECRET`、
https 来源、Redis 限流、`/docs` 关闭、母钥与备份就位。
一条命令自查：`python scripts/preflight.py --expect-prod --strict`。

## 密钥清单

| 变量 | 作用 | 泄漏后果 | 轮换方式 |
|---|---|---|---|
| `AUTH_SECRET` | 令牌签名 | 可伪造任意身份 | 换值即全员掉线，低峰期做 |
| `STORE_TOKEN_KEY` | 店铺凭据母钥 | 可解出平台令牌 | 需重加密迁移，见 RUNBOOK §3；**直接覆盖等于存量密文作废** |
| `API_TOKENS` | 脚本用静态令牌 | 以登记角色调用接口 | 增删即生效，支持多值灰度 |
| `METRICS_TOKEN` | `/metrics` 抓取 | 泄漏流量水位与故障状态 | 改值并同步抓取端 |
| `LLM_API_KEY` / `HUB_*` | 模型出口 | 产生费用 | 供应商侧吊销后换新 |
| `ALERT_WEBHOOK_URL` | 告警外发 | 可向群里发伪造告警 | 换 webhook key |

密钥一律不进仓库（`.gitignore` 已排除 `.env` / `.env.hub`），
K8s 用 `secretGenerator` + External Secrets / Sealed Secrets 覆盖占位符。

## 已知边界

- **单机 SQLite 部署**只适合演示与单副本：它没有行级权限，靠应用层控制访问。
- **限流降级**：Redis 不可达时自动退回进程内计数，多副本下真实上限按副本数放大。
  这是刻意的可用性取舍，`/observability/health/ready` 会如实报 `rate_limit_backend` 不 ok。
- **多租户**：当前是"单公司多部门"，不是 SaaS 多租户；不要把两家公司放进同一个库。
- **前端**：CSP 允许 `style-src 'unsafe-inline'`（AntD/ECharts 需要），脚本仍限同源。
