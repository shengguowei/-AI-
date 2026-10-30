"""运行期配置。只读环境变量与 .env，不引入额外依赖。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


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


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///./data/wh.db"
    adapter_mode: str = "mock"
    clock_start: str | None = None
    random_seed: int = 42
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None
    llm_timeout_ms: int = 20000
    mock_latency_ms: int = 0
    log_level: str = "INFO"
    log_format: str = "json"
    allowed_roles: tuple[str, ...] = ("viewer", "operator", "approver", "admin")
    # 鉴权：dev 信任 X-Role/X-Actor-Id（仅本地演示），token 强制 Bearer
    auth_mode: str = "dev"
    api_tokens: tuple[tuple[str, str, str], ...] = ()
    # 限流与请求约束
    rate_limit_per_minute: int = 600
    # 写操作更贵，限得更紧；但默认值要能容纳「批量跑场景 + 人工点几下」，
    # 120/min（突发 24）会让 make verify 连跑两遍就被自己挡住，实际是把保护变成了障碍。
    write_rate_limit_per_minute: int = 300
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
    # 审批
    approval_ttl_hours: int = 24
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

    @classmethod
    def load(cls, env_file: Path | None = None) -> Settings:
        _load_env_file(env_file or (ROOT / ".env"))
        roles = tuple(r.strip() for r in os.getenv("ALLOWED_ROLES", "viewer,operator,approver,admin").split(",") if r.strip())
        tokens = cls._parse_tokens(os.getenv("API_TOKENS", ""))
        return cls(
            database_url=os.getenv("DATABASE_URL", "sqlite:///./data/wh.db"),
            adapter_mode=os.getenv("ADAPTER_MODE", "mock"),
            clock_start=os.getenv("CLOCK_START") or None,
            random_seed=int(os.getenv("RANDOM_SEED", "42")),
            llm_base_url=os.getenv("LLM_BASE_URL") or None,
            llm_model=os.getenv("LLM_MODEL") or None,
            llm_api_key=os.getenv("LLM_API_KEY") or None,
            llm_timeout_ms=int(os.getenv("LLM_TIMEOUT_MS", "20000")),
            mock_latency_ms=int(os.getenv("MOCK_LATENCY_MS", "0")),
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            log_format=os.getenv("LOG_FORMAT", "json"),
            allowed_roles=roles,
            auth_mode=os.getenv("AUTH_MODE", "dev").strip().lower(),
            api_tokens=tokens,
            rate_limit_per_minute=int(os.getenv("RATE_LIMIT_PER_MINUTE", "600")),
            write_rate_limit_per_minute=int(os.getenv("WRITE_RATE_LIMIT_PER_MINUTE", "300")),
            max_body_bytes=int(os.getenv("MAX_BODY_BYTES", str(2 * 1024 * 1024))),
            request_timeout_ms=int(os.getenv("REQUEST_TIMEOUT_MS", "60000")),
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
        if self.auth_mode not in ("dev", "token"):
            problems.append(f"AUTH_MODE 只能是 dev 或 token，当前 {self.auth_mode}")
        if self.auth_mode == "token" and not self.api_tokens:
            problems.append("AUTH_MODE=token 但没有配置 API_TOKENS")
        if self.adapter_mode not in ("mock", "live", "hybrid"):
            problems.append(f"ADAPTER_MODE 非法：{self.adapter_mode}")
        if self.llm_enabled and not self.llm_api_key:
            problems.append("配了 LLM_BASE_URL/LLM_MODEL 但没有 LLM_API_KEY")
        if self.rate_limit_per_minute <= 0:
            problems.append("RATE_LIMIT_PER_MINUTE 必须为正数")
        if "*" in self.cors_origins:
            # allow_credentials=True 配 "*" 会被浏览器直接拒掉，属于「配了等于没配」
            problems.append('CORS_ORIGINS 不允许写 "*"，请列出具体来源（本服务带凭据）')
        if problems:
            raise ValueError("配置校验失败：" + "；".join(problems))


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
