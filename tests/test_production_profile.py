"""生产档位与上线自检：把"能跑起来"和"可以接客"之间的差距变成断言。

这些规则的价值不在"拦住谁"，而在**把隐性假设显性化**：
本地跑得好好的配置（dev 鉴权、SQLite、localhost 来源、内存限流），
恰恰因为本地跑得好，最容易被原样带上线。它们只在 APP_ENV=prod 时才拦，
所以本地开发的便利性不受影响。

另一半是 preflight 的函数级用例：备份新鲜度、母钥格式、磁盘余量。
这些检查如果自己写错（比如把"没有备份"判成通过），比没有检查更危险——
它会给人一种"已经查过了"的错觉。
"""

from __future__ import annotations

import base64
import os
import time
import tomllib
from pathlib import Path

import pytest

from core import CORE_VERSION
from core.config import Settings, _docs_enabled
from scripts import preflight

ROOT = Path(__file__).resolve().parent.parent


def prod_settings(**overrides) -> Settings:
    """一份"所有生产硬校验都满足"的基准配置，用例只改自己关心的那一项。"""
    base = Settings()
    values = {
        **base.__dict__,
        "app_env": "prod",
        "auth_mode": "jwt",
        "auth_secret": "x" * 40,
        "database_url": "postgresql+psycopg://wh:pw@pg:5432/wh",
        "metrics_token": "metrics-token",
        "rate_limit_backend": "redis",
        "rate_limit_redis_url": "redis://rl:6379/1",
        "cors_origins": ("https://wh.example.com",),
        "docs_enabled": False,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def prod_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """validate() 有两项直接读环境变量（显式密钥、演示提示），用例必须自己摆好。"""
    monkeypatch.setenv("AUTH_SECRET", "y" * 40)
    monkeypatch.setenv("WH_DEMO_HINTS", "0")
    monkeypatch.delenv("WH_METRICS_PUBLIC", raising=False)


# ---------------------------------------------------------------- 档位


def test_prod_baseline_passes(prod_env: None) -> None:
    prod_settings().validate()


@pytest.mark.parametrize(
    ("override", "expect"),
    [
        ({"auth_mode": "dev"}, "AUTH_MODE=dev"),
        ({"database_url": "sqlite:///./data/wh.db"}, "SQLite"),
        ({"cors_origins": ("http://wh.example.com",)}, "https"),
        ({"metrics_token": ""}, "METRICS_TOKEN"),
        ({"rate_limit_backend": "memory"}, "RATE_LIMIT_BACKEND=redis"),
    ],
)
def test_prod_blocks_dangerous_combinations(prod_env: None, override: dict, expect: str) -> None:
    with pytest.raises(ValueError) as exc:
        prod_settings(**override).validate()
    assert expect in str(exc.value)


def test_prod_accepts_memory_limiter_when_single_replica(prod_env: None) -> None:
    # 单副本是合法例外，但必须显式声明；默认不声明就该被拦
    prod_settings(rate_limit_backend="memory", single_replica=True).validate()


def test_prod_requires_explicit_auth_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """落盘自动生成的密钥在多副本下各签各的，表现为随机 401。"""
    monkeypatch.delenv("AUTH_SECRET", raising=False)
    monkeypatch.setenv("WH_DEMO_HINTS", "0")
    with pytest.raises(ValueError) as exc:
        prod_settings(auth_secret="z" * 40).validate()
    assert "AUTH_SECRET" in str(exc.value)


def test_prod_requires_demo_hints_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_SECRET", "y" * 40)
    monkeypatch.setenv("WH_DEMO_HINTS", "1")
    with pytest.raises(ValueError) as exc:
        prod_settings().validate()
    assert "WH_DEMO_HINTS" in str(exc.value)


def test_local_profile_keeps_dev_convenience() -> None:
    # 本地不能被生产规矩挡住：dev 鉴权 + SQLite 在 local 下必须放行
    Settings(auth_mode="dev", database_url="sqlite:///./data/wh.db", app_env="local").validate()


def test_unknown_profile_is_rejected() -> None:
    with pytest.raises(ValueError) as exc:
        Settings(app_env="staging2").validate()
    assert "APP_ENV" in str(exc.value)


# ---------------------------------------------------------------- 文档暴露面


def test_docs_default_follows_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WH_DOCS", raising=False)
    assert _docs_enabled("prod") is False
    assert _docs_enabled("staging") is True
    assert _docs_enabled("local") is True


def test_docs_can_be_forced_both_ways(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WH_DOCS", "1")
    assert _docs_enabled("prod") is True
    monkeypatch.setenv("WH_DOCS", "0")
    assert _docs_enabled("local") is False


def test_load_reads_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    settings = Settings.load()
    assert settings.app_env == "prod"
    assert settings.docs_enabled is False


# ---------------------------------------------------------------- preflight


def test_preflight_flags_local_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    findings = preflight.check_config(Settings(app_env="local"), expect_prod=True)
    assert any(item.status == preflight.FAIL and item.name == "运行档位" for item in findings)


def test_preflight_warns_about_mock_adapters() -> None:
    findings = preflight.check_config(Settings(adapter_mode="mock"), expect_prod=False)
    assert any(item.status == preflight.WARN and "mock" in item.detail for item in findings)


def test_preflight_fails_when_prod_docs_open(prod_env: None) -> None:
    findings = preflight.check_config(prod_settings(docs_enabled=True), expect_prod=True)
    assert any(item.status == preflight.FAIL and item.name == "接口文档" for item in findings)


def test_preflight_reports_validation_errors_and_stops(prod_env: None) -> None:
    # 配置都不过就不该继续判定细节，否则会刷一屏衍生问题
    findings = preflight.check_config(prod_settings(database_url="sqlite:///./x.db"), expect_prod=True)
    assert len(findings) == 1
    assert findings[0].status == preflight.FAIL


def test_master_key_missing_invalid_and_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STORE_TOKEN_KEY", raising=False)
    assert preflight.check_master_key()[0].status == preflight.FAIL

    monkeypatch.setenv("STORE_TOKEN_KEY", "not-base64!!")
    assert preflight.check_master_key()[0].status == preflight.FAIL

    monkeypatch.setenv("STORE_TOKEN_KEY", base64.b64encode(b"\x02" * 16).decode())
    assert preflight.check_master_key()[0].status == preflight.FAIL  # 长度不对

    monkeypatch.setenv("STORE_TOKEN_KEY", base64.b64encode(b"\x02" * 32).decode())
    assert preflight.check_master_key()[0].status == preflight.PASS


def _write_backup(directory: Path, *, age_days: float = 0.0, manifest: dict | None = None) -> Path:
    target = directory / "wh-20260101-021700.db"
    target.write_bytes(b"SQLite format 3\x00")
    if manifest is not None:
        target.with_suffix(".json").write_text(__import__("json").dumps(manifest), encoding="utf-8")
    if age_days:
        stamp = time.time() - age_days * 86400
        os.utime(target, (stamp, stamp))
    return target


def test_backup_missing_is_failure(tmp_path: Path) -> None:
    findings = preflight.check_backup(tmp_path)
    assert findings[0].status == preflight.FAIL


def test_backup_fresh_with_manifest_passes(tmp_path: Path) -> None:
    _write_backup(tmp_path, manifest={"rows": {"warehouse": 1}, "sha256": "x"})
    findings = preflight.check_backup(tmp_path)
    assert [item.status for item in findings] == [preflight.PASS]


def test_backup_stale_is_failure(tmp_path: Path) -> None:
    _write_backup(tmp_path, age_days=30)
    findings = preflight.check_backup(tmp_path, max_age_days=7)
    assert findings[0].status == preflight.FAIL
    assert "30" in findings[0].detail


def test_backup_without_manifest_warns_but_does_not_fail(tmp_path: Path) -> None:
    _write_backup(tmp_path)
    findings = preflight.check_backup(tmp_path)
    assert findings[0].status == preflight.PASS
    assert any(item.status == preflight.WARN for item in findings[1:])


def test_disk_check_passes_on_real_dir(tmp_path: Path) -> None:
    assert preflight.check_disk(tmp_path)[0].status == preflight.PASS


# ---------------------------------------------------------------- 版本一致性


def test_release_version_is_single_sourced() -> None:
    """pyproject / core / K8s 镜像 tag 必须是同一个版本号。

    三处各写一份的后果不是"文档过时"，而是**回滚时不知道回滚到哪个镜像**：
    清单里写着 0.1.0、pip 元数据显示 1.0.0、健康检查回报第三个值。
    """
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    assert version == CORE_VERSION, f"pyproject {version} 与 core.CORE_VERSION {CORE_VERSION} 不一致"

    base = (ROOT / "deploy" / "k8s" / "base" / "deployment.yaml").read_text(encoding="utf-8")
    assert f"ghcr.io/shengguowei/wh-agent:{version}" in base, "base 清单的镜像 tag 与版本号不一致"

    prod = (ROOT / "deploy" / "k8s" / "overlays" / "prod" / "kustomization.yaml").read_text(encoding="utf-8")
    assert f"newTag: {version}\n" in prod, "prod 覆盖层的镜像 tag 与版本号不一致"

    staging = (ROOT / "deploy" / "k8s" / "overlays" / "staging" / "kustomization.yaml").read_text(encoding="utf-8")
    assert f"newTag: {version}-rc" in staging, "staging 覆盖层的镜像 tag 与版本号不一致"
