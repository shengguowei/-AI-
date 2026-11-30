"""`scripts/staging.py` 的配置生成与环境隔离。

这层值得测，因为它决定"staging 跑的到底是不是生产档"：
密钥长度差一位、`.env` 的键漏覆盖一个，症状都是**没有报错**——
前者启动时才炸，后者表现为"自检说没配 LLM，API 日志说 llm_mode=live"。
"""

from __future__ import annotations

import base64

from scripts import staging


def test_parse_env_ignores_comments_and_blank_lines(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# 注释\n\nAPP_ENV=prod\nAUTH_SECRET=a=b=c\n", encoding="utf-8")
    parsed = staging._parse_env(path)
    assert parsed == {"APP_ENV": "prod", "AUTH_SECRET": "a=b=c"}


def test_write_env_creates_prod_grade_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(staging, "DATA", tmp_path)
    monkeypatch.setattr(staging, "ENV_FILE", tmp_path / ".env.staging")

    env = staging.write_env()

    assert env["APP_ENV"] == "prod"
    # prod 档位要求显式 ≥32 字符的签名密钥，长度不够启动即拒。
    assert len(env["AUTH_SECRET"]) == 64
    # 母钥必须是 32 字节随机值的 base64：少一位就解不开库里的 _enc 列。
    assert len(base64.b64decode(env["STORE_TOKEN_KEY"])) == 32
    assert env["WH_DEMO_HINTS"] == "0"
    assert env["DATABASE_URL"].startswith("postgresql")
    assert env["RATE_LIMIT_BACKEND"] == "redis"
    # 不写空值会让子进程从开发 .env 里读到"指向本地 hub"的 LLM 配置
    assert env["LLM_BASE_URL"] == ""


def test_write_env_keeps_secrets_but_fills_new_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(staging, "DATA", tmp_path)
    monkeypatch.setattr(staging, "ENV_FILE", tmp_path / ".env.staging")
    first = staging.write_env()

    # 模拟"老文件缺了新版本才有的键"
    text = staging.ENV_FILE.read_text(encoding="utf-8").replace("STORE_SCHEDULER=0\n", "")
    staging.ENV_FILE.write_text(text, encoding="utf-8")

    second = staging.write_env()

    # 密钥不能被换掉：换一把等于库里已加密的店铺凭证全废
    assert second["AUTH_SECRET"] == first["AUTH_SECRET"]
    assert second["STORE_TOKEN_KEY"] == first["STORE_TOKEN_KEY"]
    # 缺的键要补回来，否则老环境会静默跑在旧口径上
    assert second["STORE_SCHEDULER"] == "0"


def test_clean_env_blocks_dev_values_from_leaking(tmp_path, monkeypatch):
    dev_env = tmp_path / ".env"
    dev_env.write_text("APP_ENV=local\nLLM_BASE_URL=http://127.0.0.1:8088/v1\nRANDOM_SEED=42\n", encoding="utf-8")
    monkeypatch.setattr(staging, "ROOT", tmp_path)

    result = staging.clean_env({"APP_ENV": "prod"})

    assert result["APP_ENV"] == "prod"
    # 开发 .env 的键不该原样出现在子进程环境里
    assert result.get("LLM_BASE_URL") != "http://127.0.0.1:8088/v1"
