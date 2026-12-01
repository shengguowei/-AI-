"""运行期配置。只读环境变量与 .env，不引入额外依赖。"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 与 core/auth/rbac.py 的 ROLE_CODES 保持一致。
# 这里不直接 import，是为了让 core.config 保持"零业务依赖"——配置层一旦反向依赖
# 业务包，就会出现"改一个角色名要先改配置"的怪现象。不一致会被 test_auth 抓到。
BUILTIN_ROLES: tuple[str, ...] = (
    "viewer",
    "operator",
    "approver",
    "admin",
    "exec",
    "wh_manager",
    "wh_operator",
    "pur_buyer",
    "pur_manager",
    "pur_head",
    "ops_specialist",
    "cs_agent",
    "fin_analyst",
    "fin_controller",
    "log_coordinator",
)

# 与 core/competitors/collect/registry.py 的 COLLECTORS 保持一致。
# 这里不直接 import，理由与 BUILTIN_ROLES 相同：配置层保持零业务依赖。
# 不一致会被 tests/test_competitor_collector_contract.py 抓到——同一套办法，同一个坑。
KNOWN_COLLECTORS: tuple[str, ...] = ("manual_csv", "keepa_api", "http_api", "rpa")


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key and key not in os.environ:
            os.environ[key] = value


def _parse_headers(raw: str) -> dict[str, str]:
    """`LLM_EXTRA_HEADERS` 的解析。只接受字符串到字符串，其它形态一律忽略。"""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): str(value) for key, value in data.items() if isinstance(value, (str, int, float))}


def _docs_enabled(app_env: str) -> bool:
    """接口文档的默认开关：prod 关、其它开，`WH_DOCS` 显式覆盖。

    默认值按档位算，而不是"默认开、上线记得关"——后者依赖人记得，
    而这个项目已经证明过：靠人记得的开关，总会在某次部署里漏掉。
    """
    flag = os.getenv("WH_DOCS", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    return app_env != "prod"


def _resolve_auth_secret() -> str:
    """令牌签名密钥。三级来源：环境变量 → data/.auth_secret 文件 → 首次生成后落盘。

    为什么允许落盘而不是强制配环境变量：本地演示和答辩现场不该被"先去配一个
    随机串"挡住；但落盘的文件必须能被生产部署忽略（配了 AUTH_SECRET 就优先用）。
    为什么不用进程内随机：那样每次重启都会把所有人踢下线，且多进程部署时各进程
    密钥不同，令牌在 A 进程签发、B 进程校验必然失败。
    """
    env = os.getenv("AUTH_SECRET", "").strip()
    if env:
        return env
    path = ROOT / "data" / ".auth_secret"
    try:
        if path.exists():
            cached = path.read_text(encoding="utf-8").strip()
            if cached:
                return cached
        generated = secrets.token_urlsafe(48)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(generated, encoding="utf-8")
        return generated
    except OSError:
        # 只读文件系统（容器只挂代码不挂数据卷）下退化为进程内密钥：
        # 重启后需要重新登录，这比启动直接失败要好。
        return secrets.token_urlsafe(48)


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///./data/wh.db"
    # PostgreSQL 连接池。默认值按「单进程 5 常驻 + 10 突发」给，配合 4 worker
    # 就是 60 个上限连接——留在 PG 默认 100 连接以内，给运维与迁移工具留余量。
    # 这三个数都可覆盖：调 pool_size 前先算 worker 数，别让 web 进程把连接吃光。
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 30
    # 长时间空闲的连接会被中间设备（LB / 防火墙）掐断，pre_ping 会先探活再取用。
    # recycle 比常见设备的 5 分钟空闲超时短一半，取到旧连接的概率压到很低。
    db_pool_recycle_seconds: int = 120
    adapter_mode: str = "mock"
    clock_start: str | None = None
    random_seed: int = 42
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None
    llm_timeout_ms: int = 20000
    # 走 AI 中台时附带的请求头（JSON）。用于 X-Hub-App / X-Trace-Id 等透传；
    # 解不出来就当空字典——配置写坏不该让整个系统起不来。
    llm_extra_headers: dict[str, str] = field(default_factory=dict)
    # 中台域名会被 provider_of 识别成 local/custom；由响应头 X-Hub-Provider 纠正，
    # 拿不到响应头时用这个提示值兜底。
    llm_provider_hint: str | None = None
    # 中台管理令牌。只在"从面板增删模型"时用到，运行期调用模型不需要它。
    # 留空则该能力关闭，不影响其它一切——把可选能力做成"没配就是不可用"
    # 比做成"没配就用一个默认值"安全。
    hub_admin_token: str = ""
    # 直连出口（绕过中台）。中台故障或维护时用，由 core/agents/route.py 在运行时切换，
    # 不需要改 .env 重启。为空表示"没有可用降级路径"，route 会明确说出来而不是假装有。
    llm_direct_base_url: str | None = None
    llm_direct_api_key: str | None = None
    # 路由状态文件：记住上次的出口模式，重启后不会被悄悄重置成 auto
    llm_route_state_file: str = "data/llm_route.json"
    mock_latency_ms: int = 0
    # 运行档位：local / staging / prod。
    # 这不是给日志看的标签：prod 会打开一整套启动硬校验（见 validate），
    # 把"进程能起来"与"可以对外接客"分成两件事。默认 local，
    # 是为了不让本地开发被线上规矩挡住——但也意味着**忘了设它就等于没上生产规矩**，
    # 所以部署清单里必须显式写 APP_ENV（scripts/preflight.py 会核对）。
    app_env: str = "local"
    log_level: str = "INFO"
    log_format: str = "json"
    allowed_roles: tuple[str, ...] = BUILTIN_ROLES
    # 鉴权三模式：
    #   jwt  —— 默认。必须带 Authorization: Bearer <登录下发的令牌>
    #   token —— 静态服务令牌，供脚本与场景回归使用
    #   dev  —— 信任 X-Role / X-Actor-Id，**仅供测试与本地调试**，绝不可用于部署
    auth_mode: str = "jwt"
    api_tokens: tuple[tuple[str, str, str], ...] = ()
    auth_secret: str = field(default_factory=_resolve_auth_secret)
    token_ttl_seconds: int = 8 * 3600
    # 限流与请求约束
    rate_limit_per_minute: int = 600
    # 写操作更贵，限得更紧；但默认值要能容纳「批量跑场景 + 人工点几下」，
    # 120/min（突发 24）会让 make verify 连跑两遍就被自己挡住，实际是把保护变成了障碍。
    write_rate_limit_per_minute: int = 300
    # 限流计数存在哪：
    #   memory —— 进程内令牌桶。单实例部署够用，**多副本时每个 Pod 各算各的**，
    #             真实上限 = 配置值 × 副本数，防爆破能力按副本数打折。
    #   redis  —— 多副本共享计数。prod 默认要求它（或显式声明单副本）。
    rate_limit_backend: str = "memory"
    # 复用中台的 Redis 也可以，但**建议独立 db 或独立实例**：
    # 中台的配额键用 noeviction 保护，业务限流的键混进去会把两套容量口径搅在一起。
    rate_limit_redis_url: str = ""
    # 显式声明"我就跑一个副本"。prod 下用它替代 Redis 后端，
    # 是一个需要主动写下来的例外，而不是"忘了配 Redis"的默认结果。
    single_replica: bool = False
    max_body_bytes: int = 2 * 1024 * 1024
    request_timeout_ms: int = 60000
    # CORS 白名单：写死 localhost:5173 只适合本机开发，上线必须显式配置，
    # 否则运营域名要么被挡、要么有人图省事改成 "*"。
    cors_origins: tuple[str, ...] = ("http://localhost:5173", "http://127.0.0.1:5173")
    # 可观测性阈值
    slow_run_ms: int = 5000
    slow_tool_ms: int = 1500
    slow_request_ms: int = 3000
    span_retention_days: int = 14
    # /metrics 的口令。为空则不校验（只适合"抓取端与业务在同一内网/同机"的部署）；
    # 一旦这个端口对公网可达，必须设非空——指标本身不含业务数据，但它暴露流量水位
    # 与故障状态，等于给对手一张"什么时候打最疼"的时间表。
    metrics_token: str = ""
    # /docs、/redoc、/openapi.json 是否对外。默认 prod 关闭：
    # 接口清单本身不是机密，但它把"有哪些写接口、参数叫什么"一次性交给扫描器，
    # 而生产上没有任何一类用户需要它。staging 保留，方便联调时对照。
    # 需要临时打开时用 WH_DOCS=1 显式覆盖（会在启动日志里留一条提醒）。
    docs_enabled: bool = True
    # 启动时扫一遍提示词文件、为变化写审计。默认开：不开的话，"提示词什么时候被换掉"
    # 就只能等有人想起来手点一次；而审计最不该依赖"有人记得"。
    # 测试要关掉——每次建 app 都会写一批 prompt_registered，把审计断言全冲掉。
    prompt_scan_on_start: bool = True
    # 提示词灰度状态文件。与 LLM 出口状态同一类：运维动作，重启后仍生效，
    # 多 worker 读同一份原子替换的 JSON。
    prompt_gray_state_file: str = "data/prompt_gray.json"
    # 审批
    approval_ttl_hours: int = 24
    # 模型成本治理：单次运行的成本预算（美元）。超过只告警不阻断——
    # 成本超预算是"要人看一眼"，不是"本次结论作废"，拿它拦业务会把偶发的大
    # 上下文正常请求一起挡掉。预算为 0 表示不设限。
    llm_cost_budget_usd: float = 0.0
    # 单次运行的 token 预算，超过即告警（配合 prompt 压缩策略使用）
    llm_token_budget: int = 0
    # 单次运行成本硬上限（USD）。与 llm_cost_budget_usd 的分工：
    # budget 是"这个数看着不对劲，去查一下"（只告警）；
    # cap 会参与路由淘汰——某个模型平均成本长期超过 cap，下次就不选它。
    # 两者都不拦业务本身：拦业务会把偶发的大上下文正常请求一起挡掉。
    llm_cost_cap_usd: float = 0.0
    # 路由健康度回看窗口（小时）。窗口越短越"记仇"，越容易因为一次抖动就换模型
    llm_routing_lookback_hours: int = 24
    # 外部依赖熔断：连续失败这么多次就跳闸，跳闸后冷却这么久再放一次探测请求。
    # 阈值不设成 1~2 是刻意的：单次抖动就断供，等于把偶发故障放大成全体不可用。
    breaker_failure_threshold: int = 5
    breaker_cooldown_seconds: int = 60
    # 模型定价覆盖：JSON 字符串 {"model": {"in": 0.15, "out": 0.6}}，单位 USD / 1M tokens。
    # 没有它时成本只能按默认价估算，账单口径不精确——所以留一个可配置的口子。
    llm_pricing_json: str = ""
    # 附件存储：根目录固定在 data 下（与数据库同卷），备份脚本能一起带走。
    # 单文件上限必须在读取时判断，所以它是配置而不是硬编码常量。
    upload_max_bytes: int = 20 * 1024 * 1024
    # 存储后端：local（默认，本地卷）| s3（对象存储，兼容 MinIO/OSS/COS）。
    # 默认 local 是刻意的——没配这一项的部署行为必须与以前完全一致，
    # 否则升级一次就变成"附件全丢"。切 s3 时还要装 `s3` extra（boto3）。
    storage_backend: str = "local"
    storage_s3_bucket: str = ""
    storage_s3_prefix: str = ""
    storage_s3_region: str = ""
    # 自建 MinIO / 兼容 S3 的服务要填 endpoint；AWS 留空即可。
    storage_s3_endpoint: str = ""
    # 附件保留期：软删超过这么多天才允许物理清理。默认 180 天不是拍脑袋——
    # 平台纠纷与税务回查的窗口通常在一个财务年度内，删早了等于自证不了。
    file_retention_days: int = 180
    # 个人信息删除请求的处理时限（天）。到期未完成转 expired，不能一直挂着。
    privacy_request_days: int = 30
    # 保留期表由法务提供，代码只读不写；未批准（approved=false）时一律阻挡删除。
    privacy_retention_file: str = "deploy/privacy/retention.yaml"
    # ClamAV 的 clamd 地址。留空表示"没接杀毒"，此时只做内容嗅探（魔数校验）。
    # 之所以不打包一个内置扫描器：真正的病毒库比对不是靠正则能做出的东西，
    # 假杀毒比没有杀毒更危险——它会让人以为传上去的文件已经被检查过。
    clamav_host: str = ""
    clamav_port: int = 3310
    clamav_timeout_ms: int = 5000
    # 店铺 OAuth 回调地址（完整 URL）。live 模式必填：平台在应用后台登记了回跳域名，
    # 我们自己换一个 host 就会以 invalid_grant / redirect_uri_mismatch 的形式失败，
    # 而那时看错误信息根本猜不到是地址不一致。sandbox 模式允许留空，由请求源推断，
    # 这样换端口演示不必改配置。
    store_oauth_redirect_base: str = ""
    # 定时同步（二期）。
    #
    # 为什么有一个总开关：调度线程是**进程内**的，多 worker 部署时每个进程都会跑一份，
    # 结果是同一家店被同步 N 次（后果不是数据错，而是白花平台配额并可能撞 429）。
    # 多 worker 部署应当只让一个进程开它，其余用 `STORE_AUTO_SYNC=0` 关掉；
    # 或者干脆关掉它、由外部 cron 调 `POST /stores/sync-due`——两条路都留着，
    # 因为"能不能加一个 cron"取决于部署环境，不是我们能替对方决定的。
    store_auto_sync: bool = True
    # 是否在**本进程内**起调度线程。与上面的功能开关分开：
    # 功能开关回答"这家店该不该自动同步"（页面显示、`sync_due` 判定都读它），
    # 这个开关只回答"这个进程要不要当调度者"。合成一个的后果是——为了让测试
    # 不起线程而关掉全局开关，页面上所有店铺的"自动同步"就都变成关闭，
    # 而它们其实配得好好的。
    store_scheduler: bool = True
    # 调度线程的检查间隔。300 秒是"同步间隔按小时算"这个量级下的合理粒度：
    # 检查本身只是一条 SELECT，但每 10 秒查一次对 SQLite 是没必要的写锁竞争。
    store_sync_tick_seconds: int = 300
    # 默认同步间隔（分钟）。6 小时是跨境店铺的常见节奏：Listing 价格一天变不了几次，
    # 而 30 天日汇总每天补一次就够；比这更密只会在平台上撞限流。
    store_sync_interval_minutes: int = 360
    # 知识库（RAG）。
    #
    # 多租户默认**关闭**：单租户部署（绝大多数存量）没有租户管理面可言，
    # 关闭时所有 kb_* 行都落在 "default" 租户，`X-Tenant` 头被忽略——
    # 这样存量部署的行为与没有这个功能时完全一致，升级零回归。
    rag_multi_tenant: bool = False
    # embedding 出口：auto（配了 LLM 走 hub 的 /embeddings，否则 hashing）/
    # hub（强制走 OpenAI 兼容 /embeddings，没配直接 503）/ hashing（本地
    # 确定性词哈希向量，仅供开发、CI 与演示——它是词法相似度，不是语义
    # 相似度，模型名固定 hashing-v1，检索结果里可见，防止被当成真语义检索）。
    rag_embed_mode: str = "auto"
    # hub 模式下的 embedding 模型名。与 chat 模型分开设：embedding 模型
    # 决定向量维度，换模型 = 全量重建，不能跟着 chat 模型悄悄变。
    rag_embed_model: str = "text-embedding-3-small"
    rag_embed_dims: int = 1024
    # 切块参数：单块上限 800 字 / 重叠 120 字（方案 §6.1）。
    rag_chunk_chars: int = 800
    rag_chunk_overlap: int = 120
    rag_top_k: int = 8
    # 相似度下限：低于它的命中直接丢弃（而不是返回"最不相关的 top-k"）。
    # 没有这条，"量子力学是什么"也能从退货制度里召回 0.01 分的片段当上下文，
    # 模型拿着垃圾上下文生成一本正经的胡说。hashing 向量的无关对在 0.03 以下、
    # 词法相关对在 0.1 以上；换语义模型后可按实际分布调（写进接口文档）。
    rag_min_score: float = 0.05
    # 生成阶段喂给模型的上下文 token 预算。超出按名次截断并标注"已截断"。
    rag_context_budget: int = 3000
    # embedding 批量。批太小打一次 API 一条向量，配额与延迟都吃亏；
    # 批太大超时风险集中。64 是 OpenAI 兼容接口的常见安全值。
    rag_embed_batch: int = 64
    # SQLite 精确检索的规模上限（单租户 chunk 数）。有 numpy 时 5 万块
    # （分批算，不常驻内存）；没有 numpy 时纯 Python 逐块点积，上限收紧到
    # 3000——超过直接 503 RAG_SCALE_EXCEEDED，**不静默变慢**。
    rag_max_chunks: int = 50000
    rag_max_chunks_no_numpy: int = 3000
    # 竞品采集器的启用清单（COMPETITOR_COLLECTORS，逗号分隔）。默认只开人工 CSV。
    # 新部署不配置这一行时，即使仓库里已经有抓取实现，也不会跑起来——采集违规的代价
    # （封号、法务）落在业务侧，所以"默认关闭、显式开启"是唯一可接受的默认值。
    competitor_collectors: tuple[str, ...] = ("manual_csv",)
    # 第三方价格历史接口（`keepa_api` 采集器用）。base_url 指向数据源网关，token 是它签发的
    # 凭据。**留空不是错误**：采集器探活会如实报 unconfigured，且不会发出任何请求。
    # 两项缺任一项，取数直接 502 COLLECT_AUTH 并点名缺哪个变量——不做"就近猜一个地址"。
    competitor_keepa_base_url: str = ""
    competitor_keepa_token: str = ""
    # 单次取数超时。第三方接口偶发慢，20 秒足够；设太大只会让批量作业卡在第一个目标上。
    competitor_keepa_timeout_s: float = 20.0
    # 是否在本进程内起采集作业的调度线程。
    #
    # **默认关闭，与 `store_scheduler=True` 不同**：店铺同步同步的是自家数据，多跑一次
    # 只是白花自家配额；采集打的是别人的接口、花的是按积分计的额度，而且多 worker
    # 部署时每个进程各跑一份，同一只竞品会被抓 N 次——先封号再谈数据。
    # 单进程部署想开就设 `COMPETITOR_COLLECT_SCHEDULER=1`，或全部关掉、由外部
    # cron 调 `POST /competitors/collect-jobs/{id}/run`（两条路都留着，同店铺同步）。
    competitor_collect_scheduler: bool = False
    # 调度线程的检查间隔。默认 600 秒：作业间隔按小时算，检查得比作业还勤没有意义，
    # 只会在 SQLite 上白抢写锁。
    competitor_collect_tick_seconds: int = 600
    root: Path = field(default_factory=lambda: ROOT)

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_base_url and self.llm_model)

    @property
    def llm_mode(self) -> str:
        return "live" if self.llm_enabled else "null"

    @property
    def data_dir(self) -> Path:
        path = self.root / "data"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def static_dir(self) -> Path:
        return self.root / "apps" / "web" / "dist"

    @property
    def files_dir(self) -> Path:
        """附件根目录。放在 data 下，备份与迁移只要搬一个目录。

        允许用 ``WH_FILES_DIR`` 覆盖：测试与冒烟必须写自己的临时目录，
        否则会往真实附件区里堆垃圾，既污染手工验证的观察也拖慢清理。
        """
        override = os.getenv("WH_FILES_DIR", "").strip()
        path = Path(override) if override else self.data_dir / "uploads"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def hub_control_base(self) -> str:
        """中台控制面根地址（不含 `/v1`）。

        `LLM_BASE_URL` 指向的是 OpenAI 兼容的推理路径，管理端点在根上；
        两者共用一个 host 但路径不同，所以在这里剥一次后缀，
        而不是让运维再配一个变量——多一个必须填对的变量就多一处配置漂移。
        """
        base = (self.llm_base_url or "").strip().rstrip("/")
        for suffix in ("/v1/chat/completions", "/chat/completions", "/v1"):
            if base.endswith(suffix):
                return base[: -len(suffix)]
        return base

    @property
    def hub_db_path(self) -> Path:
        """中台流水库路径（只读用途）。

        「按模型看延迟分位和 attempt 瀑布」这两件事，中台的 `/admin/usage/*`
        给不了——那边只有聚合结果。所以面板直读库，代价是多知道一个路径，
        换来的是排障时能一路点到单次调用。

        只读连接 + WAL：不参与写锁，对中台吞吐没有影响。
        """
        override = os.getenv("WH_HUB_DB_PATH", "").strip()
        return Path(override) if override else self.root / "data" / "hub.db"

    @property
    def hub_demo_db_path(self) -> Path:
        """演示库。刻意与真实库分开：合成数据一旦混进 `hub.db`，
        「这个月到底花了多少钱」就再也说不清了。"""
        return self.data_dir / "hub_demo.db"

    @classmethod
    def load(cls, env_file: Path | None = None) -> Settings:
        _load_env_file(env_file or (ROOT / ".env"))
        roles = tuple(r.strip() for r in os.getenv("ALLOWED_ROLES", ",".join(BUILTIN_ROLES)).split(",") if r.strip())
        tokens = cls._parse_tokens(os.getenv("API_TOKENS", ""))
        return cls(
            database_url=os.getenv("DATABASE_URL", "sqlite:///./data/wh.db"),
            db_pool_size=int(os.getenv("DB_POOL_SIZE", "5")),
            db_max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "10")),
            db_pool_timeout_seconds=int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "30")),
            db_pool_recycle_seconds=int(os.getenv("DB_POOL_RECYCLE_SECONDS", "120")),
            adapter_mode=os.getenv("ADAPTER_MODE", "mock"),
            clock_start=os.getenv("CLOCK_START") or None,
            random_seed=int(os.getenv("RANDOM_SEED", "42")),
            llm_base_url=os.getenv("LLM_BASE_URL") or None,
            llm_model=os.getenv("LLM_MODEL") or None,
            llm_api_key=os.getenv("LLM_API_KEY") or None,
            llm_timeout_ms=int(os.getenv("LLM_TIMEOUT_MS", "20000")),
            llm_extra_headers=_parse_headers(os.getenv("LLM_EXTRA_HEADERS", "")),
            llm_direct_base_url=os.getenv("LLM_DIRECT_BASE_URL") or None,
            llm_direct_api_key=os.getenv("LLM_DIRECT_API_KEY") or None,
            llm_route_state_file=os.getenv("LLM_ROUTE_STATE_FILE", "data/llm_route.json"),
            llm_provider_hint=os.getenv("LLM_PROVIDER_HINT") or None,
            hub_admin_token=os.getenv("HUB_ADMIN_TOKEN", "").strip(),
            store_oauth_redirect_base=os.getenv("STORE_OAUTH_REDIRECT_BASE", "").strip(),
            store_auto_sync=os.getenv("STORE_AUTO_SYNC", "1").strip().lower() not in ("0", "false", "no", "off"),
            store_scheduler=os.getenv("STORE_SCHEDULER", "1").strip().lower() not in ("0", "false", "no", "off"),
            store_sync_tick_seconds=int(os.getenv("STORE_SYNC_TICK_SECONDS", "300")),
            store_sync_interval_minutes=int(os.getenv("STORE_SYNC_INTERVAL_MINUTES", "360")),
            rag_multi_tenant=os.getenv("RAG_MULTI_TENANT", "0").strip().lower() in ("1", "true", "yes", "on"),
            rag_embed_mode=os.getenv("RAG_EMBED_MODE", "auto").strip().lower(),
            rag_embed_model=os.getenv("RAG_EMBED_MODEL", "text-embedding-3-small").strip(),
            rag_embed_dims=int(os.getenv("RAG_EMBED_DIMS", "1024")),
            rag_chunk_chars=int(os.getenv("RAG_CHUNK_CHARS", "800")),
            rag_chunk_overlap=int(os.getenv("RAG_CHUNK_OVERLAP", "120")),
            rag_top_k=int(os.getenv("RAG_TOP_K", "8")),
            rag_min_score=float(os.getenv("RAG_MIN_SCORE", "0.05")),
            rag_context_budget=int(os.getenv("RAG_CONTEXT_BUDGET", "3000")),
            rag_embed_batch=int(os.getenv("RAG_EMBED_BATCH", "64")),
            rag_max_chunks=int(os.getenv("RAG_MAX_CHUNKS", "50000")),
            rag_max_chunks_no_numpy=int(os.getenv("RAG_MAX_CHUNKS_NO_NUMPY", "3000")),
            competitor_collectors=tuple(
                item.strip()
                for item in os.getenv("COMPETITOR_COLLECTORS", "manual_csv").split(",")
                if item.strip()
            ),
            competitor_keepa_base_url=os.getenv("COMPETITOR_KEEPA_BASE_URL", "").strip(),
            competitor_keepa_token=os.getenv("COMPETITOR_KEEPA_TOKEN", "").strip(),
            competitor_keepa_timeout_s=float(os.getenv("COMPETITOR_KEEPA_TIMEOUT_S", "20")),
            competitor_collect_scheduler=os.getenv("COMPETITOR_COLLECT_SCHEDULER", "0").strip().lower()
            in ("1", "true", "yes", "on"),
            competitor_collect_tick_seconds=int(os.getenv("COMPETITOR_COLLECT_TICK_SECONDS", "600")),
            mock_latency_ms=int(os.getenv("MOCK_LATENCY_MS", "0")),
            app_env=os.getenv("APP_ENV", "local").strip().lower(),
            docs_enabled=_docs_enabled(os.getenv("APP_ENV", "local").strip().lower()),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            log_format=os.getenv("LOG_FORMAT", "json"),
            allowed_roles=roles,
            auth_mode=os.getenv("AUTH_MODE", "jwt").strip().lower(),
            api_tokens=tokens,
            token_ttl_seconds=int(os.getenv("TOKEN_TTL_SECONDS", str(8 * 3600))),
            rate_limit_per_minute=int(os.getenv("RATE_LIMIT_PER_MINUTE", "600")),
            write_rate_limit_per_minute=int(os.getenv("WRITE_RATE_LIMIT_PER_MINUTE", "300")),
            rate_limit_backend=os.getenv("RATE_LIMIT_BACKEND", "memory").strip().lower(),
            rate_limit_redis_url=(os.getenv("RATE_LIMIT_REDIS_URL") or os.getenv("REDIS_URL") or "").strip(),
            single_replica=os.getenv("WH_SINGLE_REPLICA", "").strip() == "1",
            max_body_bytes=int(os.getenv("MAX_BODY_BYTES", str(2 * 1024 * 1024))),
            request_timeout_ms=int(os.getenv("REQUEST_TIMEOUT_MS", "60000")),
            metrics_token=os.getenv("METRICS_TOKEN", "").strip(),
            prompt_scan_on_start=os.getenv("WH_PROMPT_SCAN_ON_START", "1").strip().lower()
            not in ("0", "false", "no", "off"),
            prompt_gray_state_file=os.getenv("WH_PROMPT_GRAY_STATE_FILE", "data/prompt_gray.json").strip()
            or "data/prompt_gray.json",
            cors_origins=tuple(
                item.strip()
                for item in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")
                if item.strip()
            ),
            slow_run_ms=int(os.getenv("SLOW_RUN_MS", "5000")),
            slow_tool_ms=int(os.getenv("SLOW_TOOL_MS", "1500")),
            slow_request_ms=int(os.getenv("SLOW_REQUEST_MS", "3000")),
            span_retention_days=int(os.getenv("SPAN_RETENTION_DAYS", "14")),
            approval_ttl_hours=int(os.getenv("APPROVAL_TTL_HOURS", "24")),
            llm_cost_budget_usd=float(os.getenv("LLM_COST_BUDGET_USD", "0")),
            llm_token_budget=int(os.getenv("LLM_TOKEN_BUDGET", "0")),
            llm_cost_cap_usd=float(os.getenv("LLM_COST_CAP_USD", "0")),
            llm_routing_lookback_hours=int(os.getenv("LLM_ROUTING_LOOKBACK_HOURS", "24")),
            breaker_failure_threshold=int(os.getenv("BREAKER_FAILURE_THRESHOLD", "5")),
            breaker_cooldown_seconds=int(os.getenv("BREAKER_COOLDOWN_SECONDS", "60")),
            llm_pricing_json=os.getenv("LLM_PRICING_JSON", ""),
            upload_max_bytes=int(os.getenv("UPLOAD_MAX_BYTES", str(20 * 1024 * 1024))),
            storage_backend=os.getenv("STORAGE_BACKEND", "local").strip().lower() or "local",
            storage_s3_bucket=os.getenv("STORAGE_S3_BUCKET", "").strip(),
            storage_s3_prefix=os.getenv("STORAGE_S3_PREFIX", "").strip(),
            storage_s3_region=os.getenv("STORAGE_S3_REGION", "").strip(),
            storage_s3_endpoint=os.getenv("STORAGE_S3_ENDPOINT", "").strip(),
            file_retention_days=int(os.getenv("FILE_RETENTION_DAYS", "180")),
            privacy_request_days=int(os.getenv("PRIVACY_REQUEST_DAYS", "30")),
            privacy_retention_file=os.getenv("PRIVACY_RETENTION_FILE", "deploy/privacy/retention.yaml").strip(),
            clamav_host=os.getenv("CLAMAV_HOST", "").strip(),
            clamav_port=int(os.getenv("CLAMAV_PORT", "3310")),
            clamav_timeout_ms=int(os.getenv("CLAMAV_TIMEOUT_MS", "5000")),
            root=ROOT,
        )

    @staticmethod
    def _parse_tokens(raw: str) -> tuple[tuple[str, str, str], ...]:
        """`token:role:actor,token2:role2:actor2` → 元组。

        actor 省略时用 token 前 8 位，避免日志里出现完整凭据。
        """
        items: list[tuple[str, str, str]] = []
        for chunk in raw.split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            parts = [part.strip() for part in chunk.split(":")]
            if len(parts) < 2 or not parts[0] or parts[1] not in ("viewer", "operator", "approver", "admin"):
                continue
            actor = parts[2] if len(parts) > 2 and parts[2] else f"svc-{parts[0][:8]}"
            items.append((parts[0], parts[1], actor))
        return tuple(items)

    def validate(self) -> None:
        """启动即校验，配置错了不要等到第一个请求才炸。"""
        problems: list[str] = []
        if self.app_env not in ("local", "staging", "prod"):
            problems.append(f"APP_ENV 只能是 local / staging / prod，当前 {self.app_env}")
        if self.rate_limit_backend not in ("memory", "redis"):
            problems.append(f"RATE_LIMIT_BACKEND 只能是 memory / redis，当前 {self.rate_limit_backend}")
        if self.rate_limit_backend == "redis" and not self.rate_limit_redis_url:
            problems.append("RATE_LIMIT_BACKEND=redis 但没有配置 RATE_LIMIT_REDIS_URL（或 REDIS_URL）")
        if self.auth_mode not in ("dev", "token", "jwt"):
            problems.append(f"AUTH_MODE 只能是 dev / token / jwt，当前 {self.auth_mode}")
        if self.auth_mode == "token" and not self.api_tokens:
            problems.append("AUTH_MODE=token 但没有配置 API_TOKENS")
        if self.auth_mode == "jwt" and self.app_env != "prod" and len(self.auth_secret or "") < 16:
            # 短密钥让 HS256 的签名可被离线暴力枚举，等于没签名。
            # prod 的门槛更严（≥32 且必须显式配置），由 _prod_problems 负责，不在这里重复报。
            problems.append("AUTH_SECRET 长度不足 16，令牌签名强度不够")
        if self.auth_mode == "dev" and os.getenv("WH_ALLOW_DEV_AUTH", "").strip() != "1":
            # dev 模式等价于"谁都能自封管理员"。默认禁止，必须显式开一个开关，
            # 目的是让"不小心用 dev 模式上线"变成一件需要主动操作两次的事。
            problems.append("AUTH_MODE=dev 需要同时设置 WH_ALLOW_DEV_AUTH=1 才允许启动")
        if self.adapter_mode not in ("mock", "live", "hybrid"):
            problems.append(f"ADAPTER_MODE 非法：{self.adapter_mode}")
        unknown_collectors = [name for name in self.competitor_collectors if name not in KNOWN_COLLECTORS]
        if unknown_collectors:
            # 拼错的名字不能"静默等于没配"：那会让人以为采集开着，实际一个都没跑。
            problems.append(
                f"COMPETITOR_COLLECTORS 含未注册的采集器：{', '.join(unknown_collectors)}"
                f"（可用：{', '.join(KNOWN_COLLECTORS)}）"
            )
        if self.llm_enabled and not self.llm_api_key:
            problems.append("配了 LLM_BASE_URL/LLM_MODEL 但没有 LLM_API_KEY")
        if self.rate_limit_per_minute <= 0:
            problems.append("RATE_LIMIT_PER_MINUTE 必须为正数")
        if self.db_pool_size < 1 or self.db_max_overflow < 0:
            problems.append("DB_POOL_SIZE 必须 >=1、DB_MAX_OVERFLOW 必须 >=0")
        if self.db_pool_size + self.db_max_overflow > 100:
            problems.append("单进程 DB_POOL_SIZE + DB_MAX_OVERFLOW 不得超过 100（PG 默认最大连接数）")
        if self.db_pool_timeout_seconds < 1 or self.db_pool_recycle_seconds < 1:
            problems.append("DB_POOL_TIMEOUT_SECONDS 与 DB_POOL_RECYCLE_SECONDS 必须 >=1")
        if self.storage_backend not in ("local", "s3"):
            problems.append(f"STORAGE_BACKEND 只能是 local / s3，当前 {self.storage_backend}")
        if self.storage_backend == "s3" and not self.storage_s3_bucket:
            # 配了 s3 却没有桶：启动时不报，第一个上传才 500，且报错在 boto3 里。
            problems.append("STORAGE_BACKEND=s3 但没有配置 STORAGE_S3_BUCKET")
        if "*" in self.cors_origins:
            # allow_credentials=True 配 "*" 会被浏览器直接拒掉，属于「配了等于没配」
            problems.append('CORS_ORIGINS 不允许写 "*"，请列出具体来源（本服务带凭据）')
        if self.store_auto_sync:
            if self.store_sync_tick_seconds < 10:
                # 小于 10 秒的检查间隔在 SQLite 上就是持续抢写锁，而同步本身按小时算，
                # 快了没有任何收益。
                problems.append("STORE_SYNC_TICK_SECONDS 必须 >=10")
            if not 15 <= self.store_sync_interval_minutes <= 1440:
                # 低于 15 分钟等于把平台配额当无限用；高于 24 小时则"定时"名不副实。
                problems.append("STORE_SYNC_INTERVAL_MINUTES 必须在 15~1440 之间")
        if self.competitor_collect_scheduler and self.competitor_collect_tick_seconds < 30:
            # 采集 tick 比店铺同步更"贵"（一次要发外部请求）。间隔太小会让同一批作业
            # 在没跑完时被反复判定到期，最后表现为"每天都在跑同一件事"。
            problems.append("COMPETITOR_COLLECT_TICK_SECONDS 必须 >=30")
        if self.rag_embed_mode not in ("auto", "hub", "hashing"):
            problems.append("RAG_EMBED_MODE 只能是 auto / hub / hashing")
        if self.rag_chunk_overlap >= self.rag_chunk_chars:
            # 重叠不小于块长，切块就永远收敛不了（每块都比上一块"前进"不了）。
            problems.append("RAG_CHUNK_OVERLAP 必须小于 RAG_CHUNK_CHARS")
        if not 64 <= self.rag_embed_dims <= 4096:
            problems.append("RAG_EMBED_DIMS 必须在 64~4096 之间")
        if self.app_env == "prod":
            problems.extend(self._prod_problems())
        if problems:
            raise ValueError("配置校验失败：" + "；".join(problems))

    def _prod_problems(self) -> list[str]:
        """生产档位专属的硬校验。

        这些条件在本地全是"能跑"的——dev 鉴权、SQLite、localhost 来源、内存限流，
        恰恰因为"本地跑得挺好"，它们最容易被原样带上线。所以不在本地拦，
        只在 APP_ENV=prod 时把"能跑"和"可以接客"之间的差距逐条摆出来。

        每条都写成"缺什么 + 怎么补"，因为上线卡住时最需要的是下一步动作，
        不是一句"配置不合法"。
        """
        problems: list[str] = []
        if self.auth_mode == "dev":
            # 即便设了 WH_ALLOW_DEV_AUTH=1 也不放行：dev 模式信任请求头，
            # 等于任何人都能自封管理员，"显式开启"在这里没有正当理由。
            problems.append("prod 禁止 AUTH_MODE=dev（它信任 X-Role 头，等于人人可自封管理员）")
        # 必须是**显式配置**的密钥，不能是 _resolve_auth_secret 落盘生成的那把：
        # 多副本时每个 Pod 的 data 目录各自独立，会各自生成一把，
        # 于是 A Pod 签发的令牌到 B Pod 校验必然失败——表现为随机 401，极难定位。
        explicit_secret = os.getenv("AUTH_SECRET", "").strip()
        if len(explicit_secret) < 32:
            problems.append("prod 必须显式配置 AUTH_SECRET（≥32 字符）；靠落盘自动生成会让多副本各签各的，令牌随机失效")
        if os.getenv("WH_DEMO_HINTS", "").strip().lower() not in ("0", "false", "no", "off"):
            problems.append("prod 必须设置 WH_DEMO_HINTS=0，否则登录页向所有人列出演示账号")
        insecure = [origin for origin in self.cors_origins if not origin.startswith("https://")]
        if insecure:
            problems.append(f"prod 的 CORS_ORIGINS 必须是 https 来源，当前包含：{', '.join(insecure)}")
        if self.database_url.startswith("sqlite"):
            # SQLite 只允许单写者，多副本会互相锁死；单副本也会在滚动更新时
            # 让新旧两个 Pod 抢同一个库文件。生产必须是 PG。
            problems.append("prod 不能用 SQLite（单写者，多副本互锁；请配置 DATABASE_URL 指向 PostgreSQL）")
        if not self.metrics_token and os.getenv("WH_METRICS_PUBLIC", "").strip() != "1":
            problems.append("prod 必须配置 METRICS_TOKEN（或显式设置 WH_METRICS_PUBLIC=1 承担指标暴露风险）")
        if self.rate_limit_backend != "redis" and not self.single_replica:
            # 多副本时进程内限流的上限 = 配置值 × 副本数，防爆破按副本数打折。
            problems.append(
                "prod 多副本必须用 RATE_LIMIT_BACKEND=redis；确实只有一个副本请显式设置 WH_SINGLE_REPLICA=1"
            )
        return problems


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.load()
    return _settings


def override_settings(settings: Settings) -> None:
    """测试专用：替换全局配置（例如临时 SQLite 文件、强制 NullLLM）。"""
    global _settings
    _settings = settings
