"""中台配置。只读环境变量与仓库根的 `.env.hub`，不读主系统的 `.env`。

为什么不复用 `core.config`：中台要能独立部署（甚至独立仓库），一旦 import 主系统
配置，就会出现"改主系统一个变量，中台启动失败"的隐性耦合。两边都用环境变量，
是这里唯一需要的约定。
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 默认配额（方案 §5.1 已确认）：日 500 万 token / 20 USD，月 1 亿 / 300 USD。
DEFAULT_DAILY_TOKENS = 5_000_000
DEFAULT_DAILY_USD = 20.0
DEFAULT_MONTHLY_TOKENS = 100_000_000
DEFAULT_MONTHLY_USD = 300.0
DEFAULT_RPM = 60
DEFAULT_TPM = 60_000
DEFAULT_DOWNGRADE_MODEL = "deepseek-chat"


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


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value: str | None, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _persisted_secret(path: Path, length: int) -> str:
    """密钥类配置：环境变量 → 本地文件 → 首次生成后落盘。

    与主系统 `core/config._resolve_auth_secret` 同一策略：本地演示不该被
    "先去配一个随机串"挡住，但文件放在 `data/`（已 gitignore）。
    """
    try:
        if path.exists():
            cached = path.read_text(encoding="utf-8").strip()
            if cached:
                return cached
        generated = secrets.token_urlsafe(length)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(generated, encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return generated
    except OSError:
        # 只读文件系统：退化为进程内随机值。重启后管理令牌会变，但不至于起不来。
        return secrets.token_urlsafe(length)


@dataclass(frozen=True)
class Upstream:
    """一个 OpenAI 兼容供应商。"""

    name: str
    base_url: str
    api_key: str = ""
    timeout_ms: int = 20_000
    models: tuple[str, ...] = ()

    def public(self) -> dict:
        """给 /v1/models 与自检用：不返回 key，也不返回内网地址。"""
        return {"name": self.name, "models": list(self.models)}


@dataclass
class Settings:
    host: str = "127.0.0.1"
    port: int = 8088
    db_path: Path = ROOT / "data" / "hub.db"
    redis_url: str = "redis://:hub_local_dev@127.0.0.1:6379/0"
    require_redis: bool = True
    admin_token: str = ""
    # /metrics 的口令。为空则不校验（只适合抓取端与中台同机/内网）。
    metrics_token: str = ""
    key_pepper: str = ""
    upstreams: dict[str, Upstream] = field(default_factory=dict)
    default_upstream: str = ""
    retries: int = 1
    retry_backoff_ms: int = 300
    connect_timeout_ms: int = 5_000
    # 幂等：键保留 24h；in_flight 租约 120s；显式复用缓存 10 分钟（方案 §5.5）
    idem_ttl_hours: int = 24
    idem_lease_seconds: int = 120
    cache_ttl_seconds: int = 600
    # 对账：默认 60s 一次；偏差超过 1% 告警（方案 §10.6）
    reconcile_interval_seconds: int = 60
    reconcile_tolerance: float = 0.01
    # 上游并发与排队：LLM 调用是秒级长请求，真正稀缺的是"在途连接"。
    # 排队必须有上限——无限排队的结局是延迟堆到超时，然后全部一起失败。
    upstream_max_concurrency: int = 200
    stream_max_concurrency: int = 200
    queue_timeout_ms: int = 3_000
    # Redis 连接池：redis-py 8 的默认上限是 100，比在途并发小，会在高峰
    # 直接抛 MaxConnectionsError。每条在途请求要占一个连接（配额与幂等的
    # 往返是串行的），因此上限跟着在途并发走，并留出对账/健康检查的余量。
    redis_max_connections: int = 512
    # SQLite 同步级别：WAL 下 NORMAL 已保证事务原子性，FULL 会为每批多付一次 fsync。
    sqlite_synchronous: str = "NORMAL"
    queue_maxsize: int = 2_000
    batch_size: int = 100
    batch_interval_ms: int = 200
    bootstrap_app: str = "wh-agent"
    bootstrap_enabled: bool = True
    log_level: str = "INFO"

    # ---- 上游解析 -------------------------------------------------------
    def resolve_upstream(self, model: str) -> tuple[Upstream, str]:
        """返回 (供应商, 实际发给上游的模型名)。

        支持 `provider:model` 显式指定，例如 `deepseek:deepseek-chat`。
        不指定时按 `models` 声明匹配，最后回落到默认供应商——保持与
        主系统 `LLM_MODEL` 只写模型名的用法兼容。
        """
        if not self.upstreams:
            raise RuntimeError("未配置任何上游（HUB_UPSTREAM_BASE_URL 或 HUB_UPSTREAMS）")
        if ":" in model:
            prefix, _, rest = model.partition(":")
            if prefix in self.upstreams:
                return self.upstreams[prefix], rest
        for upstream in self.upstreams.values():
            if model in upstream.models:
                return upstream, model
        default = self.upstreams.get(self.default_upstream) or next(iter(self.upstreams.values()))
        return default, model

    def model_catalog(self) -> list[dict]:
        items: list[dict] = []
        for upstream in self.upstreams.values():
            for model in upstream.models or ("*",):
                items.append(
                    {
                        "id": model if len(self.upstreams) == 1 else f"{upstream.name}:{model}",
                        "object": "model",
                        "owned_by": upstream.name,
                    }
                )
        return items

    def describe(self) -> dict:
        """启动日志与 /healthz 用。不含任何密钥。"""
        return {
            "host": self.host,
            "port": self.port,
            "db": str(self.db_path),
            "redis": _mask_url(self.redis_url),
            "require_redis": self.require_redis,
            "upstreams": [upstream.public() for upstream in self.upstreams.values()],
            "retries": self.retries,
        }

    # ---- 构造 -----------------------------------------------------------
    @classmethod
    def from_env(cls, env_file: Path | None = None) -> Settings:
        _load_env_file(env_file or ROOT / ".env.hub")

        db_path = Path(os.getenv("HUB_DB_PATH", str(ROOT / "data" / "hub.db")))
        if not db_path.is_absolute():
            db_path = ROOT / db_path

        upstream_concurrency = _as_int(os.getenv("HUB_UPSTREAM_MAX_CONCURRENCY"), 200)
        # 连接池默认值跟着在途并发算，而不是写死：并发调到 1000 却没放开池子，
        # 表现就是"越扩容越多 503"，且错误码说的是 Redis 挂了——很容易误判。
        redis_connections = _as_int(
            os.getenv("HUB_REDIS_MAX_CONNECTIONS"), max(512, upstream_concurrency * 2)
        )

        settings = cls(
            host=os.getenv("HUB_HOST", "127.0.0.1"),
            port=_as_int(os.getenv("HUB_PORT"), 8088),
            db_path=db_path,
            redis_url=os.getenv("HUB_REDIS_URL", "redis://:hub_local_dev@127.0.0.1:6379/0"),
            require_redis=_as_bool(os.getenv("HUB_REQUIRE_REDIS"), True),
            retries=max(_as_int(os.getenv("HUB_RETRIES"), 1), 0),
            retry_backoff_ms=_as_int(os.getenv("HUB_RETRY_BACKOFF_MS"), 300),
            idem_ttl_hours=_as_int(os.getenv("HUB_IDEM_TTL_HOURS"), 24),
            idem_lease_seconds=_as_int(os.getenv("HUB_IDEM_LEASE_SECONDS"), 120),
            cache_ttl_seconds=_as_int(os.getenv("HUB_CACHE_TTL_SECONDS"), 600),
            reconcile_interval_seconds=_as_int(os.getenv("HUB_RECONCILE_INTERVAL_SECONDS"), 60),
            reconcile_tolerance=_as_float(os.getenv("HUB_RECONCILE_TOLERANCE"), 0.01),
            upstream_max_concurrency=_as_int(os.getenv("HUB_UPSTREAM_MAX_CONCURRENCY"), 200),
            stream_max_concurrency=_as_int(os.getenv("HUB_STREAM_MAX_CONCURRENCY"), 200),
            queue_timeout_ms=_as_int(os.getenv("HUB_QUEUE_TIMEOUT_MS"), 3_000),
            redis_max_connections=redis_connections,
            sqlite_synchronous=os.getenv("HUB_SQLITE_SYNC", "NORMAL").upper(),
            connect_timeout_ms=_as_int(os.getenv("HUB_CONNECT_TIMEOUT_MS"), 5_000),
            queue_maxsize=_as_int(os.getenv("HUB_QUEUE_MAXSIZE"), 2_000),
            batch_size=_as_int(os.getenv("HUB_BATCH_SIZE"), 100),
            batch_interval_ms=_as_int(os.getenv("HUB_BATCH_INTERVAL_MS"), 200),
            bootstrap_app=os.getenv("HUB_BOOTSTRAP_APP", "wh-agent").strip(),
            bootstrap_enabled=_as_bool(os.getenv("HUB_BOOTSTRAP"), True),
            log_level=os.getenv("HUB_LOG_LEVEL", "INFO").upper(),
        )
        settings.admin_token = os.getenv("HUB_ADMIN_TOKEN", "").strip() or _persisted_secret(
            ROOT / "data" / ".hub_admin_token", 32
        )
        settings.key_pepper = os.getenv("HUB_KEY_PEPPER", "").strip() or _persisted_secret(
            ROOT / "data" / ".hub_pepper", 32
        )
        settings.metrics_token = os.getenv("HUB_METRICS_TOKEN", "").strip()
        settings.upstreams, settings.default_upstream = _parse_upstreams()
        return settings


def _parse_upstreams() -> tuple[dict[str, Upstream], str]:
    raw = os.getenv("HUB_UPSTREAMS", "").strip()
    if raw:
        try:
            items = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"HUB_UPSTREAMS 不是合法 JSON：{exc}") from exc
        upstreams: dict[str, Upstream] = {}
        for item in items:
            name = str(item.get("name") or "").strip()
            base_url = str(item.get("base_url") or "").strip()
            if not name or not base_url:
                raise RuntimeError("HUB_UPSTREAMS 每项都要有 name 与 base_url")
            api_key = str(item.get("api_key") or "").strip()
            if not api_key and item.get("api_key_env"):
                api_key = os.getenv(str(item["api_key_env"]), "").strip()
            upstreams[name] = Upstream(
                name=name,
                base_url=base_url.rstrip("/"),
                api_key=api_key,
                timeout_ms=_as_int(item.get("timeout_ms"), 20_000),
                models=tuple(item.get("models") or ()),
            )
        default = os.getenv("HUB_DEFAULT_UPSTREAM", "").strip() or next(iter(upstreams))
        if default not in upstreams:
            raise RuntimeError(f"HUB_DEFAULT_UPSTREAM={default} 不在 HUB_UPSTREAMS 里")
        return upstreams, default

    base_url = os.getenv("HUB_UPSTREAM_BASE_URL", "").strip()
    if not base_url:
        return {}, ""

    name = os.getenv("HUB_UPSTREAM_NAME", "default").strip() or "default"
    models = tuple(m.strip() for m in os.getenv("HUB_MODELS", "deepseek-chat").split(",") if m.strip())
    upstream = Upstream(
        name=name,
        base_url=base_url.rstrip("/"),
        api_key=os.getenv("HUB_UPSTREAM_API_KEY", "").strip(),
        timeout_ms=_as_int(os.getenv("HUB_UPSTREAM_TIMEOUT_MS"), 20_000),
        models=models,
    )
    return {name: upstream}, name


def _mask_url(url: str) -> str:
    """日志里不打印 Redis 密码。"""
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    _, _, host = rest.partition("@")
    return f"{scheme}://***@{host}"
