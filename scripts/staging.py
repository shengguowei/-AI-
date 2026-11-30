"""本机 staging：把「生产档位」跑起来需要的东西收成一条命令。

和根目录 `docker-compose.yml` 的分工：
- 那份是**开发档**：SQLite + mock + 单进程，端口与日常开发共用；
- 这份是**预发档**：PG + Redis + 独立数据目录，按 `APP_ENV=prod` 的硬校验运行。

它证明什么：这套配置在**生产档位**下能起来、能迁移、能自检、能响应请求。
它不证明什么：外部平台真的通了。`ADAPTER_MODE=mock` 下所有外部调用仍走仿真世界，
LLM 未接时结论由规则模板生成——这两条只能靠真实凭证解决，见 `PRODUCTION.md` 第 5 节。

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
    python scripts/staging.py up          # 生成配置 + 起容器 + 迁移 + 打一份备份
    python scripts/staging.py preflight   # 按生产口径自检（--expect-prod --strict）
    python scripts/staging.py smoke       # 起 API 跑四条冒烟，跑完关掉
    python scripts/staging.py status
    python scripts/staging.py down        # 停容器，数据保留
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
        # LLM 三项显式置空：不写的话，子进程会从开发者自己的根 `.env` 里读到
        # "指向 127.0.0.1:8088 的 hub" —— 那里通常没起服务，于是 staging 是
        # "看起来接了模型、实际每次调用都降级"，而 preflight 还报"未配置 LLM"。
        # 两处说法不一致，比两边都报缺更危险。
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
    lines = [
        "# 由 scripts/staging.py 生成，不要手改（重跑 up 会补键，但不会动已有值）。",
        "# 这是预发档：APP_ENV=prod，按生产硬校验跑，但外部依赖全在本机。",
        "",
    ]
    lines.extend(f"{key}={value}" for key, value in env.items())
    text = "\n".join(lines) + "\n"
    if not ENV_FILE.exists() or ENV_FILE.read_text(encoding="utf-8") != text:
        ENV_FILE.write_text(text, encoding="utf-8")
    # 打印用相对路径，但测试里 ENV_FILE 会被指到临时目录（不在 ROOT 下），别因此崩。
    try:
        shown: Path | str = ENV_FILE.relative_to(ROOT)
    except ValueError:
        shown = ENV_FILE
    print(f"配置：{shown}（{state}）")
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


# ---------------------------------------------------------------- 子进程


def run(cmd: list[str], *, env: dict[str, str] | None = None, quiet: bool = False) -> int:
    if not quiet:
        print("$ " + " ".join(cmd))
    return subprocess.run(cmd, cwd=ROOT, env=env, check=False).returncode


def _docker_health(container: str) -> str:
    result = subprocess.run(
        ["docker", "inspect", "-f", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", container],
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

    print("1/4 起 PG 与 Redis")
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
    print("2/4 迁移数据库结构（幂等）")
    if run([PY, str(ROOT / "scripts" / "init_db.py")], env=child_env) != 0:
        return 1

    print("3/4 打一份基线备份（preflight 会查新鲜度）")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    if run([PY, str(ROOT / "scripts" / "backup.py"), "--out", str(BACKUP_DIR)], env=child_env) != 0:
        print("     备份失败；preflight 的「备份」一项会红，先修这一步")
        return 1

    print("4/4 环境就绪")
    print("     下一步：python scripts/staging.py preflight")
    print("     自检通过后再：python scripts/staging.py smoke（起 API 跑四条冒烟）")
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
    """四条冒烟：健康 / 就绪（含限流后端）/ 登录 / 母钥 / 附件上传。

    用真 HTTP 而不是 TestClient：TestClient 看不到"依赖收尾在响应之后"这类时序问题，
    也验证不了限流后端到底是内存还是 Redis。
    """
    if not ENV_FILE.exists():
        print("还没有 staging 配置，先跑：python scripts/staging.py up")
        return 2

    import httpx

    env = clean_env(_parse_env(ENV_FILE))
    base = f"http://127.0.0.1:{API_PORT}/api/v1"
    print(f"起 API：127.0.0.1:{API_PORT}（APP_ENV=prod）")
    proc = subprocess.Popen(
        [PY, "-m", "uvicorn", "apps.api.main:app", "--host", "127.0.0.1", "--port", str(API_PORT), "--log-level", "warning"],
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

        health = (client.get("/health").json().get("data") or {})
        check("健康", health.get("service") == "wh-agent", f"service={health.get('service')} version={health.get('version')}")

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
        file_no = ((up.json().get("data") or {}) if up.headers.get("content-type", "").startswith("application/json") else {}).get("file_no")
        check("附件上传", up.status_code in (200, 201) and bool(file_no), f"status={up.status_code} file_no={file_no}")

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
    print("冒烟通过：4/4（多副本共享附件需在集群里验，本机只有一个副本）")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    for name in (PG_CONTAINER, REDIS_CONTAINER):
        print(f"{name:22s} {_docker_health(name)}")
    print(f"{'配置':22s} {'已生成' if ENV_FILE.exists() else '未生成'}")
    if BACKUP_DIR.exists():
        files = sorted(BACKUP_DIR.glob("wh-*.dump")) + sorted(BACKUP_DIR.glob("wh-*.db"))
        print(f"{'备份':22s} {len(files)} 份" + (f"，最新 {files[-1].name}" if files else ""))
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    code = run(["docker", "compose", "-f", str(COMPOSE), "down", "--remove-orphans"])
    if args.purge:
        for path in (DATA / "pg", DATA / "redis", FILES_DIR, BACKUP_DIR):
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        if ENV_FILE.exists():
            ENV_FILE.unlink()
        print("已清空 data/staging（配置、库、附件、备份）")
    else:
        print("容器已停，data/staging 保留；要重置加 --purge")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本机 staging：起来 / 自检 / 冒烟 / 关掉")
    sub = parser.add_subparsers(dest="command", required=True)

    up = sub.add_parser("up", help="生成配置 + 起容器 + 迁移 + 备份")
    up.add_argument("--force", action="store_true", help="重建 .env.staging（会换密钥，旧库的密文将解不开）")
    up.set_defaults(func=cmd_up)

    pre = sub.add_parser("preflight", help="按生产口径自检（--expect-prod --strict）")
    pre.add_argument("--with-k8s", action="store_true", help="同时检查 K8s 清单（需 kubectl 与真实密钥）")
    pre.set_defaults(func=cmd_preflight)

    smoke = sub.add_parser("smoke", help="起 API 跑四条冒烟")
    smoke.set_defaults(func=cmd_smoke)

    status = sub.add_parser("status", help="看容器与配置状态")
    status.set_defaults(func=cmd_status)

    down = sub.add_parser("down", help="停容器")
    down.add_argument("--purge", action="store_true", help="连数据一起删")
    down.set_defaults(func=cmd_down)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
