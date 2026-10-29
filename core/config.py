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
    allowed_roles: tuple[str, ...] = ("viewer", "operator", "approver", "admin")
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
            allowed_roles=roles,
            root=ROOT,
        )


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
