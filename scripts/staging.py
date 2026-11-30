"""本机 staging：把「生产档位」跑起来需要的东西收成一条命令。

和根目录 `docker-compose.yml` 的分工：
- 那份是**开发档**：SQLite + mock + 单进程，端口与日常开发共用；
- 这份是**预发档**：PG + Redis + 独立数据目录，按 `APP_ENV=prod` 的硬校验运行。

它证明什么：这套配置在**生产档位**下能起来、能迁移、能自检、能响应请求，
并且模型出口**真的通**（起自己的中台、拿真密钥、真发一次请求）。
它不证明什么：外部平台真的通了。`ADAPTER_MODE=mock` 下所有外部调用仍走仿真世界，
那条只能靠真实凭证解决，见 `PRODUCTION.md` 第 5 节。

中台为什么单独起一个：8088 是开发者日常那个实例（库与密钥都在 `data/` 根下）。
staging 用 18088 + 自己的 db/pepper/admin token，`down --purge` 不会顺手带走
开发环境的配额计数与已签发密钥。

为什么配置要单独生成而不是手写：`--strict` 会把 WARN 当失败，而最容易漏的恰恰是
"密钥忘了配，代码自动生成了一把"——多副本时表现为随机掉线。所以这三个密钥
（`AUTH_SECRET` / 母钥 / `METRICS_TOKEN`）在这里一次性生成，长度和格式当场就对。

数据与密钥都落在 `data/staging/`（`data/` 已被 .gitignore 覆盖）：
    data/staging/.env.staging   生成的配置与密钥，**不入库**
    data/staging/pg             PG 数据目录
    data/staging/redis          Redis AOF
    data/staging/files          附件
    data/staging/backups        备份（preflight 查的就是这里）

用法：
    python scripts/staging.py up          # 配置 + 容器 + 迁移 + 备份 + 接中台
    python scripts/staging.py preflight   # 按生产口径自检（--expect-prod --strict）
    python scripts/staging.py smoke       # 起 API 跑六项冒烟，跑完关掉
    python scripts/staging.py hub logs    # 中台日志
    python scripts/staging.py status
    python scripts/staging.py down        # 停容器与中台，数据保留
    python scripts/staging.py down --purge  # 连数据一起删（重置 staging）
"""

from __future__ import annotations

import argparse
import base64
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

DATA = ROOT / "data" / "staging"
ENV_FILE = DATA / ".env.staging"
COMPOSE = ROOT / "deploy" / "staging" / "docker-compose.yml"
BACKUP_DIR = DATA / "backups"
FILES_DIR = DATA / "files"

PG_CONTAINER = "wh-staging-pg"
REDIS_CONTAINER = "wh-staging-redis"
API_PORT = 8099

# ---- AI 中台（apps.hub）----
# 刻意不用 8088：那是开发者日常跑的那个实例，配置与库都在 data/ 根下。
# staging 要的是"随时可删、可重建"的东西，共用实例会让 `down --purge` 顺手带走
# 开发环境的 hub.db、密钥与配额计数——这类事故很难在事后分清是谁删的。
# 端口与库都独立，两个实例可以同时活着。
HUB_PORT = 18088
HUB_PORT_ENV = "STAGING_HUB_PORT"
HUB_DIR = DATA / "hub"
HUB_ENV_FILE = DATA / ".env.hub.staging"
HUB_PID_FILE = DATA / "hub.pid"
HUB_LOG_FILE = DATA / "hub.log"
HUB_APP_CODE = "wh-agent"

# 与 deploy/staging/docker-compose.yml 里写死的两个口令保持一致。
# 它们只用于 127.0.0.1 上的临时库，不代表任何真实环境的强度要求。
PG_PASSWORD = "wh_staging_pg"
REDIS_PASSWORD = "wh_staging_redis"


# ---------------------------------------------------------------- 配置与环境


def _parse_env(path: Path) -> dict[str, str]:
    """按 core/config.py 的同一套规则解析：`KEY=VALUE`，忽略注释与空行。"""
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip():
            out[key.strip()] = value.strip()
    return out


def _default_env() -> dict[str, str]:
    """staging 的配置基线。密钥三项每次生成，其余固定。"""
    return {
        "APP_ENV": "prod",
        "AUTH_MODE": "jwt",
        # 64 个十六进制字符。prod 档位要求显式 ≥32，且禁止落盘自动生成。
        "AUTH_SECRET": secrets.token_hex(32),
        # 指标端点的 bearer token；留空时 prod 启动校验会拒绝。
        "METRICS_TOKEN": secrets.token_urlsafe(24),
        # 店铺凭证母钥：32 字节随机值的 base64（44 字符，结尾 =）。换一把等于旧凭证全废。
        "STORE_TOKEN_KEY": base64.b64encode(os.urandom(32)).decode(),
        # 生产档位必须关掉：否则登录页向所有人列出演示账号。
        "WH_DEMO_HINTS": "0",
        # 生产档位要求 CORS 全是 https。staging 用假域名，只为满足形状。
        "CORS_ORIGINS": "https://staging.wh-agent.local",
        "DATABASE_URL": f"postgresql+psycopg://wh:{PG_PASSWORD}@127.0.0.1:55432/wh",
        # 多副本下进程内限流上限会乘副本数，所以生产必须走 Redis。
        "RATE_LIMIT_BACKEND": "redis",
        "RATE_LIMIT_REDIS_URL": f"redis://:{REDIS_PASSWORD}@127.0.0.1:56379/1",
        "RATE_LIMIT_PER_MINUTE": "600",
        # 进程内调度在多副本下会把同一家店同步 N 次（白花平台配额、可能撞 429），
        # 生产由外部 CronJob 调 POST /stores/sync-due。两个开关都要关：
        # STORE_AUTO_SYNC 是"同步开关"，STORE_SCHEDULER 是"调度线程"。
        "STORE_AUTO_SYNC": "0",
        "STORE_SCHEDULER": "0",
        "ADAPTER_MODE": "mock",
        # LLM 三项先置空，由 `setup_hub()` 在起完 staging 自己的中台后回填。
        # 不置空的话，子进程会从开发者根 `.env` 里读到"指向 127.0.0.1:8088 的 hub"——
        # 那里未必起着服务，于是 staging 变成"看起来接了模型、每次调用都降级"，
        # 而 preflight 还报"未配置 LLM"。两处说法不一致比两边都报缺更危险。
        "LLM_BASE_URL": "",
        "LLM_MODEL": "",
        "LLM_API_KEY": "",
        # 时钟偏移同理：开发库上的"时间旅行"测试会留下 `CLOCK_START`，
        # 带进 staging 就成了"业务时间停在某一天"，对账数字全错。
        "CLOCK_START": "",
        "STORAGE_BACKEND": "local",
        "WH_FILES_DIR": str(FILES_DIR).replace("\\", "/"),
        "DB_POOL_SIZE": "4",
        "DB_MAX_OVERFLOW": "6",
        "LOG_FORMAT": "json",
        "LOG_LEVEL": "INFO",
        # 宿主没有 pg_dump（Windows 上通常不装 PG 客户端），借 PG 容器里的客户端。
        # 容器内要连自己的 5432，所以额外覆盖 host/port —— 这两个变量是
        # scripts/backup.py 为"容器前缀模式"预留的，不是这里发明的。
        "WH_PG_DUMP_BIN": f"docker exec -i -e PGPASSWORD={PG_PASSWORD} {PG_CONTAINER} pg_dump",
        "WH_PG_RESTORE_BIN": f"docker exec -i -e PGPASSWORD={PG_PASSWORD} {PG_CONTAINER} pg_restore",
        "WH_PG_CONTAINER_HOST": "127.0.0.1",
        "WH_PG_CONTAINER_PORT": "5432",
    }


def _render_env(env: dict[str, str], header: list[str]) -> str:
    lines = list(header) + [""]
    lines.extend(f"{key}={value}" for key, value in env.items())
    return "\n".join(lines) + "\n"


def write_env(force: bool = False) -> dict[str, str]:
    """生成 data/staging/.env.staging。

    已存在时默认沿用——重跑 `up` 不该把上一次的密钥换掉，否则库里已加密的凭据
    会和母钥对不上，看起来像"数据坏了"。但**新增的键会补进去**：配置项会随版本
    增加，让"老文件缺一两个键"变成静默跑错档位，比重新生成危险得多。
    """
    defaults = _default_env()
    if force or not ENV_FILE.exists():
        env = defaults
        state = "已重建" if force else "新建"
    else:
        existing = _parse_env(ENV_FILE)
        env = {**defaults, **existing}
        state = "沿用已有"
        missing = [key for key in defaults if key not in existing]
        if missing:
            state += f"，补齐 {len(missing)} 个新键（{', '.join(missing[:3])}…）"

    DATA.mkdir(parents=True, exist_ok=True)
    text = _render_env(
        env,
        [
            "# 由 scripts/staging.py 生成，不要手改（重跑 up 会补键，但不会动已有值）。",
            "# 这是预发档：APP_ENV=prod，按生产硬校验跑，但外部依赖全在本机。",
        ],
    )
    if not ENV_FILE.exists() or ENV_FILE.read_text(encoding="utf-8") != text:
        ENV_FILE.write_text(text, encoding="utf-8")
    # 打印用相对路径，但测试里 ENV_FILE 会被指到临时目录（不在 ROOT 下），别因此崩。
    try:
        shown: Path | str = ENV_FILE.relative_to(ROOT)
    except ValueError:
        shown = ENV_FILE
    print(f"配置：{shown}（{state}）")
    return env


def update_env_file(updates: dict[str, str]) -> dict[str, str]:
    """只改指定键，其余原样保留。

    `up` 会先把配置写出来（迁移、备份都要用它），再接中台；模型三项要等中台起来
    才知道值，所以必须支持"事后回填"。整份重写会丢注释以外的顺序倒无所谓，
    但**绝不能**把用户手工调整过的调优参数冲掉。
    """
    env = _parse_env(ENV_FILE)
    changed = {key: value for key, value in updates.items() if env.get(key) != value}
    if not changed:
        return env
    env.update(changed)
    ENV_FILE.write_text(
        _render_env(
            env,
            [
                "# 由 scripts/staging.py 生成，不要手改（重跑 up 会补键，但不会动已有值）。",
                "# 这是预发档：APP_ENV=prod，按生产硬校验跑，但外部依赖全在本机。",
            ],
        ),
        encoding="utf-8",
    )
    return env


def clean_env(env: dict[str, str]) -> dict[str, str]:
    """构造子进程环境：摘掉根 `.env` 的键，再铺 staging 的值。

    这里必须说清隔离的边界：**真正的隔离靠 staging 文件里显式覆盖**，不靠"摘掉"。
    原因是 `Settings.load()` 自己会读根 `.env`，规则是"已存在的不覆盖"——
    被摘掉的键会在子进程里重新被读进来。所以凡是会让 staging 语义跑偏的键
    （`APP_ENV` / 库地址 / 三个密钥 / 限流后端 / 适配器 / LLM / 时钟），
    都必须在 `_default_env()` 里显式出现；剩下的调优参数（超时、阈值、保留天数）
    即便沿用开发值也不改变结论。

    反面教材：曾经用"把多余的键置空"来强行隔离，结果 `RANDOM_SEED` 变成空串，
    子进程 `int("")` 直接崩——空串不是"未设置"，它只是另一种坏值。
    """
    result = dict(os.environ)
    for key in _parse_env(ROOT / ".env"):
        if key in env:
            continue
        result.pop(key, None)
    result.update(env)
    return result


# ---------------------------------------------------------------- AI 中台


def hub_port() -> int:
    """中台端口。默认 18088，刻意避开开发者日常那个 8088。"""
    raw = os.getenv(HUB_PORT_ENV, "").strip()
    return int(raw) if raw.isdigit() else HUB_PORT


def hub_base() -> str:
    return f"http://127.0.0.1:{hub_port()}"


def _hub_source() -> dict[str, str]:
    """中台上游配置的来源：仓库里的 `.env.hub`。

    不从"当前环境已经有 LLM 变量"里取：那是主系统的出口，与中台的出口是两层，
    混用会让 staging 看起来接了中台、实际直连上游，preflight 的结论就没意义了。
    """
    return _parse_env(ROOT / ".env.hub")


def write_hub_env(force: bool = False) -> dict[str, str]:
    """生成 data/staging/.env.hub.staging。

    两个秘密必须显式给：不给时中台会退到 `ROOT/data/.hub_admin_token` 与
    `.hub_pepper`——那正是开发实例（8088）用的文件，一次 staging 启动就能让
    那边已签发的密钥全部失效。这类"跨实例污染"只在真的跑起来时才暴露。
    """
    source = _hub_source()
    defaults = {
        "HUB_HOST": "127.0.0.1",
        "HUB_PORT": str(hub_port()),
        # 绝对路径：中台会把引导密钥写在 db 同目录，相对路径会跟着 cwd 跑。
        "HUB_DB_PATH": str(HUB_DIR / "hub.db"),
        # db 2 与主系统限流（db 1）分开：两者都在写，混库会让按库统计与清理互相干扰。
        "HUB_REDIS_URL": f"redis://:{REDIS_PASSWORD}@127.0.0.1:56379/2",
        "HUB_REQUIRE_REDIS": "true",
        "HUB_ADMIN_TOKEN": secrets.token_urlsafe(32),
        "HUB_KEY_PEPPER": secrets.token_urlsafe(32),
        "HUB_UPSTREAM_NAME": source.get("HUB_UPSTREAM_NAME") or "deepseek",
        "HUB_UPSTREAM_BASE_URL": source.get("HUB_UPSTREAM_BASE_URL") or "",
        "HUB_UPSTREAM_API_KEY": source.get("HUB_UPSTREAM_API_KEY", ""),
        "HUB_MODELS": source.get("HUB_MODELS") or "deepseek-chat",
        "HUB_BOOTSTRAP_APP": HUB_APP_CODE,
        "HUB_LOG_LEVEL": "INFO",
    }

    if force or not HUB_ENV_FILE.exists():
        env = defaults
        state = "已重建" if force else "新建"
    else:
        existing = _parse_env(HUB_ENV_FILE)
        env = {**defaults, **existing}
        # 上游 key 允许从 `.env.hub` 刷新：轮换 key 时不该要求先删 staging 配置。
        if source.get("HUB_UPSTREAM_API_KEY"):
            env["HUB_UPSTREAM_API_KEY"] = source["HUB_UPSTREAM_API_KEY"]
        if source.get("HUB_UPSTREAM_BASE_URL"):
            env["HUB_UPSTREAM_BASE_URL"] = source["HUB_UPSTREAM_BASE_URL"]
        state = "沿用已有"

    DATA.mkdir(parents=True, exist_ok=True)
    text = _render_env(
        env,
        [
            "# 由 scripts/staging.py 生成，不要手改。",
            "# staging 专用中台实例：端口、库、密钥都与开发用实例（8088）隔离。",
        ],
    )
    if not HUB_ENV_FILE.exists() or HUB_ENV_FILE.read_text(encoding="utf-8") != text:
        HUB_ENV_FILE.write_text(text, encoding="utf-8")
    try:
        shown: Path | str = HUB_ENV_FILE.relative_to(ROOT)
    except ValueError:
        shown = HUB_ENV_FILE
    print(f"中台配置：{shown}（{state}）")
    return env


def _hub_request(
    method: str,
    path: str,
    *,
    token: str = "",
    admin: str = "",
    json_body: dict | None = None,
    timeout: float = 10.0,
):
    import httpx

    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if admin:
        headers["X-Hub-Admin-Token"] = admin
    with httpx.Client(base_url=hub_base(), timeout=timeout) as client:
        return client.request(method, path, headers=headers, json=json_body)


def hub_healthy(timeout: float = 2.0) -> bool:
    try:
        resp = _hub_request("GET", "/healthz", timeout=timeout)
    except Exception:  # noqa: BLE001 - 没起来就是 ConnectionRefused，这里只关心"能不能用"
        return False
    if resp.status_code != 200:
        return False
    try:
        return bool(resp.json().get("ok"))
    except ValueError:
        return False


def wait_hub(timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if hub_healthy():
            return True
        time.sleep(1)
    return False


def _hub_tail(lines: int = 12) -> str:
    if not HUB_LOG_FILE.exists():
        return "（没有日志文件）"
    text = HUB_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(text[-lines:]) or "（日志为空）"


def start_hub(env: dict[str, str]) -> bool:
    HUB_DIR.mkdir(parents=True, exist_ok=True)
    log = open(HUB_LOG_FILE, "ab")  # noqa: SIM115 - 子进程要持有这个句柄直到退出
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            [PY, "-m", "apps.hub"],
            cwd=ROOT,
            env=clean_env(env),
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
    finally:
        log.close()
    HUB_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    return True


def stop_hub() -> bool:
    if not HUB_PID_FILE.exists():
        return False
    raw = HUB_PID_FILE.read_text(encoding="utf-8").strip()
    HUB_PID_FILE.unlink(missing_ok=True)
    if not raw.isdigit():
        return False
    pid = int(raw)
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            return False
    return True


def _bootstrap_key() -> str:
    """中台首次启动会把引导密钥明文写在 db 同目录，文件名带应用 code。"""
    path = HUB_DIR / f"hub_bootstrap_key_{HUB_APP_CODE}.txt"
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def _key_valid(key: str) -> bool:
    if not key:
        return False
    try:
        resp = _hub_request("GET", "/v1/models", token=key, timeout=5.0)
    except Exception:  # noqa: BLE001
        return False
    return resp.status_code == 200


def _issue_key(admin_token: str) -> str:
    """应用已存在但密钥文件丢了（比如清了 data/staging/hub 之外的残留）。

    这时 bootstrap 不会重发密钥，只能走管理接口——明文只在响应里出现一次。
    """
    try:
        resp = _hub_request("POST", f"/admin/apps/{HUB_APP_CODE}/keys", admin=admin_token, json_body={})
    except Exception:  # noqa: BLE001
        return ""
    if resp.status_code not in (200, 201):
        return ""
    return str((resp.json().get("data") or {}).get("key") or "")


def setup_hub(*, force: bool = False) -> dict[str, str] | None:
    """起 staging 自己的中台，并把 LLM 三项回填进 staging 配置。

    顺序是有讲究的：先起服务并拿到**可用的**密钥，再回填配置。
    反过来（先写配置、再期望它能通）会让 preflight 因为"配置里有值"而放行，
    而实际每次调用都 401 降级——这正是本项目反复要避免的那类"绿得很假"。
    """
    hub_env = write_hub_env(force=force)
    if not hub_env.get("HUB_UPSTREAM_BASE_URL") or not hub_env.get("HUB_UPSTREAM_API_KEY"):
        print("中台缺上游配置：在 .env.hub 里补 HUB_UPSTREAM_BASE_URL 与 HUB_UPSTREAM_API_KEY")
        print("不填就起不来——这里不会用占位上游假装能通")
        return None

    if hub_healthy():
        print(f"中台已在运行：{hub_base()}")
    else:
        if not start_hub(hub_env):
            return None
        if not wait_hub():
            print("中台 60 秒内没起来，日志末尾：")
            print(_hub_tail())
            return None
        print(f"中台已启动：{hub_base()}")

    key = _bootstrap_key()
    if not _key_valid(key):
        key = _issue_key(hub_env["HUB_ADMIN_TOKEN"])
        if not _key_valid(key):
            print("拿不到可用的应用密钥：看日志 " + str(HUB_LOG_FILE))
            return None

    model = (hub_env.get("HUB_MODELS") or "deepseek-chat").split(",")[0].strip()
    env = update_env_file(
        {
            "LLM_BASE_URL": f"{hub_base()}/v1",
            "LLM_MODEL": model,
            "LLM_API_KEY": key,
        }
    )
    print(f"模型出口：{hub_base()}/v1（{model}，应用 {HUB_APP_CODE}）")
    return env


_VERIFY_SNIPPET = """
from core.agents.llm import get_llm
from core.config import Settings

settings = Settings.load()
# 带上 agent 标签：中台流水里能一眼分开"这是冒烟探活"和真实业务调用，
# 否则这部分花费会混进业务账里，成本归因时谁都说不清。
result = get_llm(
    settings,
    extra_headers={"X-Hub-Agent": "staging-verify", "X-Trace-Id": "staging-verify"},
).complete("只回复两个字：可以", "连通性检查", fallback="")
text = (result.text or "").strip()
print("MODE=" + settings.llm_mode)
print("DEGRADED=" + str(result.degraded).lower())
print("HUB_REQUEST_ID=" + str(result.hub_request_id or ""))
print("ERROR=" + (result.error or "").replace("\\n", " ")[:160])
print("TEXT=" + text.replace("\\n", " ")[:120])
raise SystemExit(0 if (not result.degraded and text) else 1)
"""


def verify_llm(env: dict[str, str]) -> tuple[bool, str]:
    """真调一次模型。

    这一步花的是真钱（一次极短请求，不到一分钱），但它是唯一能区分
    "配置里有值"与"链路真的通"的办法。preflight 只看 `llm_base_url and llm_model`，
    给它喂一份能连上但会 401 的配置，它照样报 PASS。
    """
    result = subprocess.run(
        [PY, "-c", _VERIFY_SNIPPET],
        cwd=ROOT,
        env=clean_env(env),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    detail = " ".join(
        line
        for line in (result.stdout or "").splitlines()
        if line.startswith(("MODE=", "DEGRADED=", "TEXT=", "ERROR=", "HUB_REQUEST_ID="))
        and not line.endswith("HUB_REQUEST_ID=")
    )
    if result.returncode == 0:
        return True, detail
    err = (result.stderr or "").strip().splitlines()
    return False, detail or (err[-1] if err else "无输出")


# ---------------------------------------------------------------- 子进程


def run(cmd: list[str], *, env: dict[str, str] | None = None, quiet: bool = False) -> int:
    if not quiet:
        print("$ " + " ".join(cmd))
    return subprocess.run(cmd, cwd=ROOT, env=env, check=False).returncode


def _docker_health(container: str) -> str:
    result = subprocess.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
            container,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return (result.stdout or "").strip() or "absent"


def wait_healthy(containers: tuple[str, ...], timeout: float = 120.0) -> bool:
    """等两个容器都 healthy。`compose --wait` 也行，但这里要能单独报是哪一个没起来。"""
    deadline = time.monotonic() + timeout
    pending = list(containers)
    while pending and time.monotonic() < deadline:
        pending = [name for name in pending if _docker_health(name) != "healthy"]
        if pending:
            time.sleep(2)
    if pending:
        for name in pending:
            print(f"  {name}: {_docker_health(name)}")
        return False
    return True


def wait_pg_accepts_sql(timeout: float = 90.0) -> bool:
    """等 PG 真的能跑 SQL，而不只是 healthcheck 绿。

    官方镜像的启动分两段：先临时起一个实例跑 initdb/初始化脚本，然后停掉、再起正式实例。
    这中间 healthcheck 会先绿一次（临时实例），此时连上去会得到
    `server closed the connection unexpectedly`——错误像"连错端口"，其实是"还没到正式实例"。
    所以这里用一条真查询确认。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = subprocess.run(
            ["docker", "exec", PG_CONTAINER, "psql", "-U", "wh", "-d", "wh", "-tAc", "select 1"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0 and "1" in result.stdout:
            return True
        time.sleep(2)
    return False


# ---------------------------------------------------------------- 各步动作


def cmd_up(args: argparse.Namespace) -> int:
    env = write_env(force=args.force)

    print("1/5 起 PG 与 Redis")
    if run(["docker", "compose", "-f", str(COMPOSE), "up", "-d"]) != 0:
        return 1
    if not wait_healthy((PG_CONTAINER, REDIS_CONTAINER)):
        print("容器未在 120 秒内就绪，看日志：docker logs " + PG_CONTAINER)
        return 1
    if not wait_pg_accepts_sql():
        print("PG 容器 healthy 但不接受 SQL，看日志：docker logs " + PG_CONTAINER)
        return 1
    print("     两个容器 healthy，PG 已能跑查询")

    child_env = clean_env(env)
    print("2/5 迁移数据库结构（幂等）")
    if run([PY, str(ROOT / "scripts" / "init_db.py")], env=child_env) != 0:
        return 1

    print("3/5 打一份基线备份（preflight 会查新鲜度）")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    if run([PY, str(ROOT / "scripts" / "backup.py"), "--out", str(BACKUP_DIR)], env=child_env) != 0:
        print("     备份失败；preflight 的「备份」一项会红，先修这一步")
        return 1

    print("4/5 起 AI 中台并接通模型出口")
    if args.no_llm:
        print("     --no-llm：跳过。preflight 的「模型出口」会是 WARN，属预期")
    else:
        env = setup_hub(force=args.force)
        if env is None:
            return 1
        ok, detail = verify_llm(env)
        print(f"     {'通' if ok else '不通'}：{detail}")
        if not ok:
            print("     中台起来了但模型调不通；看 data/staging/hub.log 与 .env.hub 的上游 key")
            return 1

    print("5/5 环境就绪")
    print("     下一步：python scripts/staging.py preflight")
    print("     自检通过后再：python scripts/staging.py smoke（起 API 跑冒烟）")
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    if not ENV_FILE.exists():
        print("还没有 staging 配置，先跑：python scripts/staging.py up")
        return 2
    cmd = [
        PY,
        str(ROOT / "scripts" / "preflight.py"),
        "--env-file",
        str(ENV_FILE),
        "--expect-prod",
        "--strict",
        "--backup-dir",
        str(BACKUP_DIR),
    ]
    if not args.with_k8s:
        # 默认跳过：清单里的密钥是占位符，替换它们属于部署机的动作（kubectl + 密钥库），
        # 在这里"填真值"等于把 prod Secret 抄进工作区。部署机上要跑不带 --skip-k8s 的那次。
        cmd.append("--skip-k8s")
    else:
        cmd = [item for item in cmd if item != "--skip-k8s"]
    return run(cmd, env=clean_env(_parse_env(ENV_FILE)))


def cmd_smoke(args: argparse.Namespace) -> int:
    """六项冒烟：健康 / 就绪（含限流后端）/ 登录 / 母钥 / 附件上传 / 模型调用。

    用真 HTTP 而不是 TestClient：TestClient 看不到"依赖收尾在响应之后"这类时序问题，
    也验证不了限流后端到底是内存还是 Redis。
    """
    if not ENV_FILE.exists():
        print("还没有 staging 配置，先跑：python scripts/staging.py up")
        return 2

    import httpx

    env = clean_env(_parse_env(ENV_FILE))

    # 冒烟要真调模型，得先保证中台在线。受管 shell 里上一条命令启动的进程会随命令
    # 结束被回收——这不是故障，按需重起即可；把"环境生命周期"当成"功能坏了"会让
    # 每次结论都取决于谁先跑，比没有结论更糟。
    if _parse_env(ENV_FILE).get("LLM_BASE_URL") and not hub_healthy():
        print("中台不在（随上一条命令结束被回收），重新拉起")
        if setup_hub() is None:
            print("中台起不来，模型调用一项会失败")
        env = clean_env(_parse_env(ENV_FILE))

    base = f"http://127.0.0.1:{API_PORT}/api/v1"
    print(f"起 API：127.0.0.1:{API_PORT}（APP_ENV=prod）")
    proc = subprocess.Popen(
        [
            PY,
            "-m",
            "uvicorn",
            "apps.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(API_PORT),
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
    )

    failures: list[str] = []

    def check(name: str, ok: bool, detail: str) -> None:
        print(f"  {'PASS' if ok else 'FAIL'}  {name:12s} {detail}")
        if not ok:
            failures.append(name)

    try:
        client = httpx.Client(base_url=base, timeout=20.0)
        ready = False
        for _ in range(60):
            try:
                if client.get("/health").status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                pass
            if proc.poll() is not None:
                break
            time.sleep(1)
        if not ready:
            print("API 60 秒内没起来；下面是进程输出")
            return 1

        health = client.get("/health").json().get("data") or {}
        check(
            "健康",
            health.get("service") == "wh-agent",
            f"service={health.get('service')} version={health.get('version')}",
        )

        login = client.post("/auth/login", json={"username": "admin", "password": "Demo@2026"})
        token = ""
        if login.status_code == 200:
            token = (login.json().get("data") or {}).get("token", "")
        check("登录", bool(token), f"status={login.status_code}")
        if token:
            client.headers["Authorization"] = f"Bearer {token}"

        # 就绪检查要带身份（它暴露内部依赖状态），所以排在登录之后。
        # checks 是**列表**不是字典：每项 {name, ok, detail, critical}。
        # rate_limit_backend 非 critical（Redis 挂了业务照跑，只是保护打折），
        # 但 staging 要的就是"确认真走了 Redis"，所以这里按硬条件判。
        resp = client.get("/observability/health/ready")
        body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        payload = body.get("data") or {}
        checks = {item.get("name"): item for item in (payload.get("checks") or []) if isinstance(item, dict)}
        rl = checks.get("rate_limit_backend") or {}
        check(
            "就绪",
            resp.status_code == 200 and bool(payload.get("ready")) and bool(rl.get("ok")),
            f"status={resp.status_code} ready={payload.get('ready')} "
            f"rate_limit_backend={'ok' if rl.get('ok') else rl.get('detail') or '缺失'}",
        )

        cred = client.get("/stores/credentials")
        master_ok = bool((cred.json().get("data") or {}).get("master_key_ready")) if cred.status_code == 200 else False
        check("母钥", master_ok, f"status={cred.status_code} master_key_ready={master_ok}")

        # 附件落盘：local 后端下写 WH_FILES_DIR，换副本读不到的问题在真实环境才暴露，
        # 这里至少确认写入路径是通的、没有权限问题。
        up = client.post(
            "/files",
            files={"file": ("staging-smoke.txt", b"staging smoke payload", "text/plain")},
            data={"biz_type": "general", "note": "staging smoke"},
        )
        file_no = (
            (up.json().get("data") or {}) if up.headers.get("content-type", "").startswith("application/json") else {}
        ).get("file_no")
        check("附件上传", up.status_code in (200, 201) and bool(file_no), f"status={up.status_code} file_no={file_no}")

        # 模型出口：preflight 只判断"配置里有没有 base_url 与 model"，喂一份能连上
        # 但会 401 的配置它照样 PASS。冒烟要的是"确实通了"，所以真调一次。
        llm_ok, llm_detail = verify_llm(env)
        check("模型调用", llm_ok, llm_detail)

        client.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()

    if failures:
        print(f"冒烟未通过：{', '.join(failures)}")
        return 1
    print("冒烟通过：6/6（多副本共享附件需在集群里验，本机只有一个副本）")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    for name in (PG_CONTAINER, REDIS_CONTAINER):
        print(f"{name:22s} {_docker_health(name)}")
    print(f"{'配置':22s} {'已生成' if ENV_FILE.exists() else '未生成'}")

    hub = "未启动"
    if hub_healthy():
        env = _parse_env(HUB_ENV_FILE)
        hub = f"在跑 {hub_base()}（{env.get('HUB_MODELS') or '?'}）"
    elif HUB_PID_FILE.exists():
        hub = "进程已退出，pid 文件残留（重跑 up 会重新拉起来）"
    print(f"{'中台':22s} {hub}")

    if BACKUP_DIR.exists():
        files = sorted(BACKUP_DIR.glob("wh-*.dump")) + sorted(BACKUP_DIR.glob("wh-*.db"))
        print(f"{'备份':22s} {len(files)} 份" + (f"，最新 {files[-1].name}" if files else ""))
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    if stop_hub():
        print("中台已停")
    code = run(["docker", "compose", "-f", str(COMPOSE), "down", "--remove-orphans"])
    if args.purge:
        for path in (DATA / "pg", DATA / "redis", HUB_DIR, FILES_DIR, BACKUP_DIR):
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        for path in (ENV_FILE, HUB_ENV_FILE, HUB_LOG_FILE):
            if path.exists():
                path.unlink()
        print("已清空 data/staging（配置、库、附件、备份、中台数据）")
    else:
        print("容器已停，data/staging 保留；要重置加 --purge")
    return code


def cmd_hub(args: argparse.Namespace) -> int:
    """单独操作中台：起（含接通验证）/ 停 / 看日志。"""
    if args.action == "down":
        if stop_hub():
            print("中台已停")
        elif hub_healthy():
            print("端口上还有中台在跑，但不是我起的（没有 pid 文件），没有动它")
        else:
            print("中台没在跑")
        return 0

    if args.action == "logs":
        print(_hub_tail(50))
        return 0

    if not ENV_FILE.exists():
        print("还没有 staging 配置，先跑：python scripts/staging.py up")
        return 2

    env = setup_hub(force=args.force)
    if env is None:
        return 1
    ok, detail = verify_llm(env)
    print(f"模型调用：{'通' if ok else '不通'}（{detail}）")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本机 staging：起来 / 自检 / 冒烟 / 关掉")
    sub = parser.add_subparsers(dest="command", required=True)

    up = sub.add_parser("up", help="生成配置 + 起容器 + 迁移 + 备份 + 接中台")
    up.add_argument("--force", action="store_true", help="重建配置（会换密钥，旧库的密文将解不开）")
    up.add_argument("--no-llm", action="store_true", help="不起中台，模型出口保持 WARN")
    up.set_defaults(func=cmd_up)

    pre = sub.add_parser("preflight", help="按生产口径自检（--expect-prod --strict）")
    pre.add_argument("--with-k8s", action="store_true", help="同时检查 K8s 清单（需 kubectl 与真实密钥）")
    pre.set_defaults(func=cmd_preflight)

    smoke = sub.add_parser("smoke", help="起 API 跑六项冒烟")
    smoke.set_defaults(func=cmd_smoke)

    hub = sub.add_parser("hub", help="操作 staging 中台（up / down / logs）")
    hub.add_argument("action", choices=("up", "down", "logs"))
    hub.add_argument("--force", action="store_true", help="重建中台配置（会换 admin token 与 pepper）")
    hub.set_defaults(func=cmd_hub)

    status = sub.add_parser("status", help="看容器、中台与配置状态")
    status.set_defaults(func=cmd_status)

    down = sub.add_parser("down", help="停容器与中台")
    down.add_argument("--purge", action="store_true", help="连数据一起删")
    down.set_defaults(func=cmd_down)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
