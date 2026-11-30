"""测试夹具：独立数据库 + admin 客户端 + 数据集重置。

注意 DATABASE_URL 必须在 import core.config 之前设置，所以放在模块顶部。
"""

from __future__ import annotations

import base64
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 默认 test.db；受管环境下旧库可能删不掉（回收站不可用），
# 用 WH_TEST_DB_NAME 指定一个新文件名即可隔离，不必和清理机制较劲。
TEST_DB = ROOT / "data" / os.environ.get("WH_TEST_DB_NAME", "test.db")
TEST_FILES = ROOT / "data" / "_test_uploads"
# 默认 SQLite；设 WH_TEST_DATABASE_URL 可让整套用例跑在 PostgreSQL 上（CI 的 pg job 用）。
# 这层开关不是"顺便支持一下"：SQLite 与 PG 在并发写、NULL 排序、类型严格度上完全不同，
# 只在 SQLite 上绿过的测试，证明不了换库之后还能跑。
_TEST_URL = os.environ.get("WH_TEST_DATABASE_URL", "").strip()
os.environ["DATABASE_URL"] = _TEST_URL or ("sqlite:///" + TEST_DB.as_posix())
IS_PG = os.environ["DATABASE_URL"].startswith(("postgresql", "postgres"))
# 附件必须写测试专用目录：附件用例会上传/软删文件，落到真实 data/uploads 会让
# 手工验证时分不清哪些是测试垃圾、哪些是演示素材。
os.environ["WH_FILES_DIR"] = str(TEST_FILES)
os.environ.setdefault("MOCK_LATENCY_MS", "0")
# 功能测试不该被限流干扰；限流本身在 test_observability.py 里用独立 app 单独验证
os.environ["RATE_LIMIT_PER_MINUTE"] = "1000000"
os.environ["WRITE_RATE_LIMIT_PER_MINUTE"] = "1000000"
os.environ["LOG_LEVEL"] = "WARNING"
# 店铺凭证加密的母钥。**测试必须给固定值**，不能靠本机 .env：不固定的话，
# 换一台机器跑就变成「凭证解密失败」，而那条错误看起来像代码 bug。
# 固定成 0x01 重复 32 次，一眼能看出是测试值，不会与任何真实部署混淆。
os.environ["STORE_TOKEN_KEY"] = base64.b64encode(b"\x01" * 32).decode()
# 启动时的提示词扫描会往 action_log 写 prompt_registered，而本套用例里有
# 几十条断言在数 action_log 的行数/取 items[0]。扫描与那些断言无关，
# 但每次建 app 都灌 6 条进去就会把它们全部冲掉——于是专门测扫描的用例自己显式调 scan()。
os.environ["WH_PROMPT_SCAN_ON_START"] = "0"
# 定时同步的调度线程默认会随 lifespan 起来。测试里必须关掉**线程**：
# 它是一个后台写者，会在用例跑到一半时同步商店、写审计、推进 last_sync_at，
# 那些断言（"审计里有几条"、"上次同步时间是多少"）会变成随机失败。
# 注意关的是 `STORE_SCHEDULER`（谁当调度者）而不是 `STORE_AUTO_SYNC`（功能开关）：
# 关掉功能开关会让页面上所有店铺显示"自动同步已关闭"，而那些用例测的是另一件事。
# 调度逻辑本身在 test_store_schedule.py 里直接调 tick() 验证，不依赖线程。
os.environ["STORE_SCHEDULER"] = "0"
# 测试必须与本机是否配了 .env 无关：显式置空 LLM 三项，强制回落到 NullLLM。
# 置成空串而不是 pop，是因为 config._load_env_file 只在 "key not in os.environ"
# 时才从 .env 读——pop 掉等于让 .env 重新灌进来。空串既挡住 .env，又让
# llm_enabled=False（= bool("") 为假），偏「降级」行为的用例才有确定性。
# 需要验证真实模型的用例应在自己体内用 override_settings 显式打开。
os.environ["LLM_BASE_URL"] = ""
os.environ["LLM_MODEL"] = ""
os.environ["LLM_API_KEY"] = ""
# 功能测试沿用 dev 鉴权（X-Role 头），这样一百多个既有用例不必为了"先登录拿令牌"
# 而全部重写；登录与权限本身在 test_auth.py 里用 jwt 模式单独验证。
# WH_ALLOW_DEV_AUTH 是启动门禁：dev 模式等价于"谁都能自封管理员"，必须显式开启。
os.environ["AUTH_MODE"] = "dev"
os.environ["WH_ALLOW_DEV_AUTH"] = "1"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-Actor-Id": "pytest", "X-Role": "admin"}


def _clean() -> None:
    TEST_DB.parent.mkdir(parents=True, exist_ok=True)
    if IS_PG:
        # PG 没有"删文件重来"这回事：整库重建比 drop schema 慢得多，直接重建 public。
        # 只在测试首次建夹具时发生一次，不在每个用例之间跑。
        from sqlalchemy import create_engine, text

        engine = create_engine(os.environ["DATABASE_URL"], future=True)
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        engine.dispose()
    else:
        for suffix in ("", "-wal", "-shm"):
            path = Path(str(TEST_DB) + suffix)
            if not path.exists():
                continue
            try:
                path.unlink()
            except OSError:
                # 某些受管环境禁用了删除（回收站不可用），unlink 会 fail-closed。
                # 让开旧文件、用新文件建库即可；改名同样失败时至少不要让整个
                # 套件停在夹具上——那会让"环境能力不足"看起来像"代码坏了"。
                try:
                    os.replace(path, str(path) + ".old")
                except OSError:
                    print(f"[conftest] 旧测试库无法移走：{path}")
    # 上次跑崩留下的附件也清掉，否则按 ULID 命名的文件会一直累积。
    if TEST_FILES.exists():
        shutil.rmtree(TEST_FILES, ignore_errors=True)


@pytest.fixture(scope="session")
def client():
    _clean()
    from apps.api.main import app

    with TestClient(app) as test_client:
        test_client.headers.update(ADMIN)
        yield test_client


@pytest.fixture()
def reset(client):
    """每个用例从干净的演示基线开始，避免用例之间互相污染。"""

    def _reset(dataset: str = "sku_a_v1"):
        response = client.post("/api/v1/mock/reset", json={"dataset": dataset})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    return _reset


@pytest.fixture()
def as_role(client):
    """切换 dev 模式的 X-Role 头，结束后还原成 admin。

    放在 conftest 而不是某个测试文件里：只要有用例要验证"某个角色看不到某样东西"，
    就需要它。分散定义会让不同文件各写一份，其中一份忘了还原，后续用例就带着
    上一个角色的身份跑，失败信息还会指向无关的断言。
    """
    original = {
        "X-Role": client.headers.get("X-Role", "admin"),
        "X-Actor-Id": client.headers.get("X-Actor-Id", "pytest"),
    }

    def _switch(role: str, actor: str = "pytest"):
        client.headers.update({"X-Role": role, "X-Actor-Id": actor})

    yield _switch
    client.headers.update(original)


@pytest.fixture()
def run_agent(client):
    def _run(agent: str, payload: dict, **options) -> dict:
        response = client.post(
            f"/api/v1/agents/{agent}/run",
            json={"input": payload, "trigger": "pytest", "options": options},
        )
        assert response.status_code == 200, response.text
        return response.json()

    return _run
