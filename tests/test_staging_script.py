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


def test_hub_never_shares_the_dev_instance(tmp_path, monkeypatch):
    """中台默认端口与密钥文件都不能落在开发实例上。

    共用 8088 意味着共用 `data/hub.db`、`.hub_pepper`、`.hub_admin_token`：
    一次 staging 启动就会让开发实例已签发的 key 全部失效，而报错现场在另一边。
    这类事故没有任何提示，只表现为"昨天还能用的 key 今天 401 了"。
    """
    monkeypatch.delenv(staging.HUB_PORT_ENV, raising=False)
    monkeypatch.setattr(staging, "ROOT", tmp_path)
    monkeypatch.setattr(staging, "DATA", tmp_path / "data" / "staging")
    monkeypatch.setattr(staging, "HUB_DIR", tmp_path / "data" / "staging" / "hub")
    monkeypatch.setattr(staging, "HUB_ENV_FILE", tmp_path / "data" / "staging" / ".env.hub.staging")
    (tmp_path / ".env.hub").write_text(
        "HUB_UPSTREAM_BASE_URL=https://api.deepseek.com/v1\nHUB_UPSTREAM_API_KEY=sk-test\n", encoding="utf-8"
    )

    assert staging.hub_port() != 8088

    env = staging.write_hub_env()
    assert env["HUB_PORT"] == str(staging.hub_port())
    # 两个秘密必须显式给：留空时中台会写 ROOT/data/.hub_admin_token 与 .hub_pepper
    assert env["HUB_ADMIN_TOKEN"]
    assert env["HUB_KEY_PEPPER"]
    # 数据库指向 staging 自己的目录，不是 data/hub.db
    assert env["HUB_DB_PATH"] == str(staging.HUB_DIR / "hub.db")


def test_setup_hub_refuses_without_upstream(tmp_path, monkeypatch):
    """没有上游 key 就明确失败，不起服务、不写假配置。

    用占位上游"先跑起来"会让 preflight 因为 llm_base_url 有值而 PASS，
    直到第一次真实调用才 401——绿得越早，发现得越晚。
    """
    monkeypatch.setattr(staging, "ROOT", tmp_path)
    monkeypatch.setattr(staging, "DATA", tmp_path / "data" / "staging")
    monkeypatch.setattr(staging, "HUB_DIR", tmp_path / "data" / "staging" / "hub")
    monkeypatch.setattr(staging, "HUB_ENV_FILE", tmp_path / "data" / "staging" / ".env.hub.staging")
    (tmp_path / ".env.hub").write_text("HUB_UPSTREAM_BASE_URL=\nHUB_UPSTREAM_API_KEY=\n", encoding="utf-8")

    assert staging.setup_hub() is None


def test_update_env_file_only_touches_given_keys(tmp_path, monkeypatch):
    """回填模型三项时不能把其它调优参数冲掉。"""
    monkeypatch.setattr(staging, "ROOT", tmp_path)
    monkeypatch.setattr(staging, "DATA", tmp_path)
    monkeypatch.setattr(staging, "ENV_FILE", tmp_path / ".env.staging")
    staging.write_env()
    staging.update_env_file({"DB_POOL_SIZE": "9"})

    env = staging.update_env_file(
        {"LLM_BASE_URL": "http://127.0.0.1:18088/v1", "LLM_MODEL": "deepseek-chat", "LLM_API_KEY": "k"}
    )

    assert env["LLM_MODEL"] == "deepseek-chat"
    assert env["DB_POOL_SIZE"] == "9"
    assert env["APP_ENV"] == "prod"
