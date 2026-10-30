#!/usr/bin/env python3
"""WH-CORE 仓储 AI Agent —— 一键启动器。

日常使用不需要打开命令行：双击项目根目录的「启动.bat」即可。
命令行里的等价用法（给习惯敲命令的人）：

    python scripts/launcher.py start      # 启动并自动打开浏览器（默认动作）
    python scripts/launcher.py stop       # 停止
    python scripts/launcher.py status     # 看运行状态
    python scripts/launcher.py restart    # 重启

为什么要有这个文件，而不是让人记 `uvicorn apps.api.main:app ...`：

1. **自检自修**：venv 不存在就建、依赖缺了就装、前端产物过期就重建。
   使用者不需要知道 pip / npm 是什么，更不需要记住 `-m uvicorn` 后面那串参数。
2. **端口自动避让**：8000 被别的程序占用时依次往后找，不会一句
   `[Errno 10048]` 就卡死在这里。
3. **脱离终端**：服务用 DETACHED_PROCESS 启动，黑窗口关掉服务照常跑；
   需要停的时候双击「停止.bat」，而不是去任务管理器里猜哪个 python.exe。
4. **失败可读**：任何一步失败都会把日志最后几行打出来。启动器最怕的
   不是失败，而是失败后只留一句「启动失败」让人无从下手。

要做成别的项目的启动器，只改下面 CONFIG 区三行即可（端口 / 启动命令 / 前端目录）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------- CONFIG
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PORT = int(os.getenv("WH_PORT", "8000"))
APP_TARGET = "apps.api.main:app"  # uvicorn 的 <module>:<attr>
WEB_DIR = ROOT / "apps" / "web"  # 前端工程目录（没有就跳过构建）
HEALTH_PATH = "/api/v1/health"
# ---------------------------------------------------------------------------


WIN = sys.platform == "win32"
VENV_PY = ROOT / ".venv" / ("Scripts/python.exe" if WIN else "bin/python")
STATE_DIR = ROOT / "data" / "run"
STATE_FILE = STATE_DIR / "server.json"
LOG_DIR = ROOT / "data" / "logs"
PORT_TRIES = 20
START_TIMEOUT = 120  # 首次启动要建表 + 迁移，给足时间


# --------------------------------------------------------------------------- 输出
def _fix_console() -> None:
    """双击 bat 时控制台是 UTF-8 代码页，但直接跑 python 时可能是 GBK。

    统一成 utf-8 并丢弃无法编码的字符，避免「启动成功」四个字变成问号。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def say(text: str = "") -> None:
    print(text, flush=True)


def step(text: str) -> None:
    print(f"  [..] {text}", flush=True)


def done(text: str) -> None:
    print(f"  [OK] {text}", flush=True)


def warn(text: str) -> None:
    print(f"  [!!] {text}", flush=True)


def die(text: str, code: int = 1) -> int:
    print(f"\n  [XX] {text}\n", flush=True)
    return code


def wait_key(message: str = "按回车键关闭这个窗口") -> None:
    """双击启动时停一下，让人看清结果。

    只有真人在控制台前（stdin 是终端）才等；被脚本或服务调用时直接返回，
    否则会挂住调用方。
    """
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return
        input(f"\n  {message} … ")
    except (EOFError, KeyboardInterrupt):
        pass


# --------------------------------------------------------------------------- 环境自检
def _py_ok(interpreter: Path, probe: str) -> bool:
    if not interpreter.exists():
        return False
    result = subprocess.run(
        [str(interpreter), "-c", probe],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    return result.returncode == 0


def _system_python() -> str | None:
    for candidate in ("py", "python3", "python"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def ensure_venv() -> str | None:
    """返回可用的 venv 解释器路径；需要时自动创建并安装依赖。"""
    probe = "import uvicorn, fastapi, sqlalchemy"
    if _py_ok(VENV_PY, probe):
        done("运行环境就绪（.venv + 依赖）")
        return str(VENV_PY)

    if not VENV_PY.exists():
        base = _system_python()
        if base is None:
            die("这台机器上找不到 Python 3，无法创建运行环境。请先安装 Python 3.11+ 再双击启动。")
            return None
        step("首次运行：正在创建独立运行环境（约 10 秒）…")
        result = subprocess.run(
            [base, "-m", "venv", str(ROOT / ".venv")],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
        )
        if result.returncode != 0 or not VENV_PY.exists():
            die(f"创建运行环境失败：{result.stderr.strip()[:300]}")
            return None

    # 首次安装依赖是最慢的一步（本机实测 20 分钟，主要耗在下载），
    # 必须明确告诉用户「在装，别关窗口」，否则一定会被当成卡死然后强杀。
    step("首次运行：正在下载依赖，这一步最慢（视网速 5-20 分钟），请不要关闭窗口…")
    result = subprocess.run(
        [str(VENV_PY), "-m", "pip", "install", "--no-cache-dir", "-e", ".[dev]"],
        cwd=str(ROOT),
    )
    if result.returncode != 0 or not _py_ok(VENV_PY, probe):
        die("依赖安装失败。多数是网络问题，重试一次通常就好；持续失败请检查是否能访问 PyPI。")
        return None
    done("依赖安装完成")
    return str(VENV_PY)


def _newest_mtime(path: Path) -> float:
    newest = 0.0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                newest = max(newest, item.stat().st_mtime)
            except OSError:
                continue
    return newest


def _needs_build() -> bool:
    index = WEB_DIR / "dist" / "index.html"
    if not index.exists():
        return True
    built_at = index.stat().st_mtime
    watched = [WEB_DIR / "src", WEB_DIR / "index.html", WEB_DIR / "package.json"]
    for path in watched:
        if path.is_dir():
            if _newest_mtime(path) > built_at:
                return True
        elif path.exists() and path.stat().st_mtime > built_at:
            return True
    return False


def ensure_frontend(force: bool = False) -> bool:
    """确保 dist 存在且不比源码旧。构建失败时只要有旧产物就继续跑。"""
    has_dist = (WEB_DIR / "dist" / "index.html").exists()
    if not force and not _needs_build():
        done("前端页面就绪（产物比源码新）")
        return True
    if not WEB_DIR.exists():
        warn("没有前端工程，跳过构建（只用接口）")
        return True

    if not (WEB_DIR / "node_modules").exists():
        warn("前端依赖未安装，正在安装（首次约 2-3 分钟）…")
        result = subprocess.run(["cmd", "/c", "npm", "install", "--no-audit", "--no-fund"]
                                if WIN else ["npm", "install", "--no-audit", "--no-fund"],
                                cwd=str(WEB_DIR))
        if result.returncode != 0:
            if has_dist:
                warn("前端依赖安装失败，沿用上次构建的页面（可能不是最新代码）")
                return True
            die("前端依赖安装失败，且没有任何可用的页面产物。请检查 Node.js 是否安装。")
            return False

    step("正在编译前端页面（约 30 秒）…")
    result = subprocess.run(["cmd", "/c", "npm", "run", "--silent", "build"]
                            if WIN else ["npm", "run", "--silent", "build"],
                            cwd=str(WEB_DIR))
    if result.returncode != 0 or not (WEB_DIR / "dist" / "index.html").exists():
        if has_dist:
            warn("前端编译失败，沿用上次构建的页面（新改的代码不会生效）")
            return True
        die("前端编译失败，且没有任何可用的页面产物。上面是编译输出，把它发给我即可定位。")
        return False
    done("前端页面编译完成")
    return True


# --------------------------------------------------------------------------- 端口与进程
def port_in_use(port: int) -> bool:
    """端口是否已经被别人占着。

    这里刻意不用「bind 一下试试」的单步判断，更不能带 SO_REUSEADDR：
    Windows 上它的语义是**允许绑定到已被监听的端口**，与 Linux 正好相反。
    带着它去试探，会把已经占用的端口判成空闲（本机实测踩过：8000 被别的
    容器监听，启动器仍认为可用），结果是启动器报「启动成功」，uvicorn 却
    抢不到端口，用户看到的是「说启动了，但页面打不开」。

    改成两步：
    1. 先试连 —— 有人在监听就一定连得上（或者被 RST 掉）；
    2. 再裸绑 —— 连不上却绑不上，说明监听队列还没清干净，同样算占用。
    """
    connector = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    connector.settimeout(0.4)
    try:
        if connector.connect_ex(("127.0.0.1", port)) == 0:
            return True
    except OSError:
        pass
    finally:
        connector.close()

    binder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        binder.bind(("127.0.0.1", port))
    except OSError:
        return True
    finally:
        binder.close()
    return False


def pick_port(preferred: int) -> int | None:
    for offset in range(PORT_TRIES):
        candidate = preferred + offset
        if not port_in_use(candidate):
            if offset:
                warn(f"端口 {preferred} 被占用，改用 {candidate}")
            return candidate
    return None


def pid_alive(pid: int) -> bool:
    """判断进程是否还活着。

    不用 tasklist：一来要解析本地化输出，二来 `/FI` 这类参数在 Git Bash 里
    会被 MSYS 当成路径改写（实测 `- 'D:/.../PortableGit/FI'` 直接报错），
    三来中文系统的 GBK 输出会让 text=True 解码崩掉。直接问内核最稳。
    """
    if pid <= 0:
        return False
    if WIN:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def pid_on_port(port: int) -> int | None:
    """兜底：状态文件丢了但服务还占着端口。"""
    if not WIN:
        return None
    result = subprocess.run(
        ["netstat", "-ano", "-p", "TCP"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3] == "LISTENING":
            try:
                return int(parts[4])
            except ValueError:
                continue
    return None


def kill_tree(pid: int) -> bool:
    """结束进程树。

    taskkill 的输出一律丢弃：它的提示文本是本地化中文，`text=True` 会按系统
    代码页解码，非中文环境下直接抛 UnicodeDecodeError（实测就在停止时炸了
    一个线程）。这里只需要退出码，不需要它说什么。
    """
    if WIN:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        return result.returncode == 0
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------- 状态文件
def read_state() -> dict | None:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_state(payload: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temp = STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(STATE_FILE)


def clear_state() -> None:
    try:
        STATE_FILE.unlink()
    except OSError:
        pass


def _age_hours(state: dict) -> float:
    started = state.get("started_at")
    if not started:
        return 1e9
    try:
        return (datetime.now() - datetime.fromisoformat(started)).total_seconds() / 3600
    except ValueError:
        return 1e9


def is_our_process(pid: int, port: int, state: dict) -> bool:
    """这个进程号还确定是我们启动的那个服务吗？

    进程号会被系统回收再分配。一条几天前的记录，pid 很可能已经被别的程序
    （甚至别的项目的服务）占用了。杀之前必须验明正身，宁可停不掉，
    也不能因为「记录里写着这个号」就去杀一个陌生进程。

    还有个容易踩的坑：venv 里的 python.exe 会把执行转交给系统 Python，
    于是 Popen 拿到的 pid 是「转发进程」，真正 listen 的是它的子进程。
    所以既要认 pid，也要认记录下来的 listen_pid。
    """
    if not pid_alive(pid):
        return False
    holder = pid_on_port(port) if port else None
    if holder is None:
        # 端口上没人监听：可能还在初始化，只有很新的记录才敢认
        return _age_hours(state) < 1
    recorded = state.get("listen_pid")
    if recorded and holder == recorded:
        return True
    # 老记录没有 listen_pid 字段，退一步靠探针认亲
    return probe(port) is not None


# --------------------------------------------------------------------------- 健康探测
def probe(port: int, timeout: float = 2.0) -> dict | None:
    url = f"http://127.0.0.1:{port}{HEALTH_PATH}"
    request = urllib.request.Request(url, headers={"X-Role": "admin"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 本机回环
            if response.status != 200:
                return None
            body = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None

    data = body.get("data") if isinstance(body, dict) else None
    # 认亲：只认带 service=wh-agent 的响应。同一个端口上完全可能跑着别的
    # 应用，它也回 200 + JSON，不能当成「自己的服务起来了」。
    if not isinstance(data, dict) or data.get("service") != "wh-agent":
        return None
    return data


def wait_ready(port: int, process: subprocess.Popen, timeout: float) -> dict | None:
    """边等边看进程是否已经死了——否则 120 秒空等会让人以为卡住。"""
    deadline = time.time() + timeout
    started = time.time()
    while time.time() < deadline:
        if process.poll() is not None:
            return None
        info = probe(port)
        if info:
            return info
        if time.time() - started > 8:
            print("       仍在启动…", flush=True)
        time.sleep(0.7)
    return None


def tail_log(path: Path, lines: int = 20) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "（读不到日志文件）"
    return "\n".join(content[-lines:]) if content else "（日志为空）"


# --------------------------------------------------------------------------- 子命令
def _spawn(interpreter: str, port: int, background: bool) -> tuple[subprocess.Popen, Path | None]:
    """启动 uvicorn。前台模式日志直接打到控制台，后台模式落文件并脱离父进程。

    默认走前台：这是唯一在**任何**环境都可靠的方式——窗口在，服务就在；
    关窗口或按 Ctrl+C 就停。后台模式（--background）看着更高级，但它依赖
    Windows 允许子进程脱离父进程的作业对象，某些终端/守护进程会禁止这一操作，
    结果就是「提示启动成功，几秒后没了」，还不如老老实实留个窗口。
    """
    command = [
        interpreter,
        "-m",
        "uvicorn",
        APP_TARGET,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    if not background:
        return (
            subprocess.Popen(command, cwd=str(ROOT), env=env),  # noqa: S603
            None,
        )

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"server-{datetime.now():%Y%m%d}.log"
    log_handle = open(log_path, "ab", buffering=0)  # noqa: SIM115 - 句柄要留给子进程
    log_handle.write(
        f"\n\n===== {datetime.now():%Y-%m-%d %H:%M:%S} 后台启动 端口={port} =====\n".encode()
    )
    CREATE_BREAKAWAY_FROM_JOB = 0x01000000
    base_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if WIN else 0

    def spawn(flags: int) -> subprocess.Popen:
        return subprocess.Popen(  # noqa: S603 - 参数全部来自本文件的常量
            command,
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=flags,
            start_new_session=not WIN,
            close_fds=True,
        )

    if WIN:
        try:
            return spawn(base_flags | CREATE_BREAKAWAY_FROM_JOB), log_path
        except OSError:
            # 当前作业不允许 breakaway 时降级：至少还带着 DETACHED
            return spawn(base_flags), log_path
    return spawn(0), log_path


def cmd_start(args: argparse.Namespace) -> int:
    say("")
    say("  仓储 AI Agent —— 一键启动")
    say("  " + "-" * 46)

    # 已经在跑就直接开浏览器，不重复起第二个实例（SQLite 只允许单写者）
    state = read_state()
    if state and pid_alive(int(state.get("pid", 0))):
        port = int(state.get("port", DEFAULT_PORT))
        if probe(port):
            done(f"服务已经在运行：http://127.0.0.1:{port}/")
            say("")
            say("  重新打开了浏览器。要停止请双击「停止.bat」。")
            if not args.no_browser:
                webbrowser.open(f"http://127.0.0.1:{port}/")
            wait_key()
            return 0
        warn("上次的记录显示在运行，但探活没通过，正在重启…")
        if is_our_process(int(state.get("pid", 0)), port, state):
            kill_tree(int(state.get("pid", 0)))
        else:
            warn("但那个进程号已经不属于本服务了，不会去动它")
        clear_state()
        # 端口不会瞬间释放（SQLite 还要刷盘），这里等它放开再往下走，
        # 否则马上挑端口会挑到「刚被判为空闲、其实还没放开」的那个
        for _ in range(20):
            if not port_in_use(port):
                break
            time.sleep(0.25)
    elif state:
        clear_state()

    interpreter = ensure_venv()
    if interpreter is None:
        return 1

    if not ensure_frontend(force=args.rebuild):
        return 1

    port = pick_port(args.port or DEFAULT_PORT)
    if port is None:
        return die(f"从 {args.port or DEFAULT_PORT} 往后 {PORT_TRIES} 个端口都被占用了，请先关掉一些程序。")

    step(f"正在启动服务（端口 {port}）…")
    try:
        process, log_path = _spawn(interpreter, port, args.background)
    except OSError as exc:
        return die(f"启动失败：{exc}")

    info = wait_ready(port, process, START_TIMEOUT)
    if info is None:
        exited = process.poll()
        if exited is not None:
            say("")
            say(f"  服务进程启动后立刻退出了（退出码 {exited}）。日志最后几行：")
            say("  " + "-" * 46)
            say(tail_log(LOG_DIR / f"server-{datetime.now():%Y%m%d}.log") if log_path else "（前台模式，见上方输出）")
            say("  " + "-" * 46)
            if port_in_use(port):
                say(f"  另外：端口 {port} 现在被别的程序占用着，很可能是两个服务抢同一个端口。")
                say("  把占用的程序关掉，或换一个端口：启动.bat --port 8010")
            return die("启动失败。把上面这段发给我即可定位原因。")
        kill_tree(process.pid)
        return die(f"等了 {START_TIMEOUT} 秒还没准备好，已中止。")

    # 探针刚通过不代表稳住了（进程可能随后就崩）。确认还活着再写状态文件，
    # 否则「停止.bat」会对着一个已死的 PID 操作。
    if process.poll() is not None:
        say("")
        say("  服务启动后马上就退出了。上面是错误输出，把它发给我即可定位。")
        return die("启动失败。")

    write_state(
        {
            "pid": process.pid,
            # 真正监听端口的进程号。venv 的 python.exe 会把执行转交给系统
            # Python，Popen 拿到的是转发进程，两者常常不是同一个号；
            # 停止时两个都要认，否则会出现「明明在跑却说不认识它」。
            "listen_pid": pid_on_port(port),
            "port": port,
            "url": f"http://127.0.0.1:{port}/",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "log": str(log_path) if log_path else "（前台模式，输出在本窗口）",
            "mode": "background" if args.background else "foreground",
        }
    )
    done("服务已启动")

    url = f"http://127.0.0.1:{port}/"
    say("")
    say("  " + "=" * 46)
    say(f"   访问地址   {url}")
    say(f"   快照版本   {info.get('snapshot_version') or '（空库，已自动装载演示数据）'}")
    say(f"   鉴权模式   {info.get('auth_mode', '-')}      数据源   {info.get('mock_mode', '-')}")
    if log_path:
        say(f"   日志文件   {log_path}")
    say("  " + "=" * 46)
    say("")

    if not args.no_browser:
        webbrowser.open(url)

    if args.background:
        say("  这个窗口可以直接关掉，服务会继续在后台运行。")
        say("  要停止服务，双击「停止.bat」。")
        say("")
        return 0

    say("  服务正在本窗口运行，下面是请求日志（属正常现象）。")
    say("  停止服务：按 Ctrl+C，或直接关掉这个窗口。")
    say("")
    try:
        code = process.wait()
    except KeyboardInterrupt:
        say("")
        say("  正在停止…")
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        clear_state()
        say("  已停止。")
        wait_key()
        return 0

    clear_state()
    say("")
    if code != 0:
        warn(f"服务异常退出（退出码 {code}）。把上面的输出发给我即可定位问题。")
        wait_key()
        return 1
    say("  服务已停止。")
    wait_key()
    return 0


def cmd_stop(_: argparse.Namespace) -> int:
    say("")
    say("  仓储 AI Agent —— 停止服务")
    say("  " + "-" * 46)

    state = read_state()
    if not state:
        # 这里绝对不做「按端口找进程杀掉」的兜底。
        # 端口上是谁完全无法从端口号推断：本机 8000 长期被另一个项目的
        # 容器占着，按端口猜等于随机杀别人的服务（真踩过，把 Docker 的
        # 端口转发进程一起带走了）。没有记录就老实说没有。
        say("")
        say("  没有找到本服务的运行记录，因此不会去动任何进程。")
        say("  如果服务是在别的窗口手动启动的，在那个窗口按 Ctrl+C 即可。")
        say("")
        return 0

    pid = int(state.get("pid", 0))
    port = int(state.get("port", 0))
    listen_pid = int(state.get("listen_pid") or 0)

    if not pid_alive(pid):
        # 父进程没了、服务却还活着：venv 的 python.exe 会把活转交给系统 python，
        # 单独结束父进程时，真正监听的那个会留下来当孤儿继续占端口。
        if listen_pid and pid_alive(listen_pid) and pid_on_port(port) == listen_pid:
            step(f"父进程 {pid} 已退出，但服务仍在运行（进程 {listen_pid}），正在停止")
            if kill_tree(listen_pid):
                clear_state()
                say("")
                say("  已停止。下次双击「启动.bat」即可再用。")
                say("")
                return 0
            warn(f"进程 {listen_pid} 停止失败")
            say("")
            return 0
        done(f"进程 {pid} 已经不在运行")
        clear_state()
        say("")
        say("  记录已清理。下次双击「启动.bat」即可。")
        say("")
        return 0

    if not is_our_process(pid, port, state):
        warn(f"进程 {pid} 活着，但无法确认是本服务（端口 {port} 上的不是它）")
        say("")
        say("  为了不误杀别的程序，这次不做任何结束操作，运行记录也保留着。")
        say("  如果确认它是残留的服务进程，可以在任务管理器里结束它。")
        say("")
        return 0

    step(f"正在停止进程 {pid}" + (f"（端口 {port}）" if port else ""))
    stopped = kill_tree(pid)
    if not stopped:
        warn(f"进程 {pid} 停止失败，可能已经在退出中")

    # 只等「自己这个进程」把端口放开。端口上如果本来就是别人的服务
    # （本机 8000 就长期被另一个项目占着），那不是「没释放完」，
    # 报出来只会让人以为停止没成功。
    graceful = True
    if stopped and port:
        for _ in range(20):
            if pid_on_port(port) != pid:
                break
            time.sleep(0.25)
        else:
            graceful = False

    clear_state()

    say("")
    if stopped and graceful:
        say("  已停止。下次双击「启动.bat」即可再用。")
    elif stopped:
        say("  已停止，但端口还没完全放开，稍等几秒再启动即可。")
    else:
        say("  没能停下进程。可以打开任务管理器结束它。")
    say("")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    say("")
    say("  仓储 AI Agent —— 运行状态")
    say("  " + "-" * 46)
    state = read_state()
    if not state:
        say("  状态：未运行")
        say("")
        say("  双击「启动.bat」即可启动。")
        say("")
        return 0

    port = int(state.get("port", DEFAULT_PORT))
    pid = int(state.get("pid", 0))
    alive = pid_alive(pid)
    info = probe(port) if alive else None

    say(f"  状态：{'运行中' if alive and info else '进程在但服务无响应' if alive else '未运行（记录已失效）'}")
    say(f"  访问：http://127.0.0.1:{port}/")
    say(f"  进程：{pid}")
    if state.get("started_at"):
        say(f"  启动：{state['started_at']}")
    if info:
        say(f"  快照：{info.get('snapshot_version') or '-'}")
        say(f"  模式：鉴权 {info.get('auth_mode')} / 数据源 {info.get('mock_mode')} / LLM {info.get('llm_mode')}")
    if state.get("log"):
        say(f"  日志：{state['log']}")
    if not alive or not info:
        say("")
        say("  双击「启动.bat」会直接重新启动（残留记录会被自动清理）。")
    say("")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    cmd_stop(args)
    time.sleep(1.0)
    return cmd_start(args)


def main(argv: list[str] | None = None) -> int:
    _fix_console()
    parser = argparse.ArgumentParser(
        description="仓储 AI Agent 一键启动器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="日常直接双击根目录的「启动.bat」「停止.bat」即可。",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="start",
        choices=["start", "stop", "status", "restart"],
        help="默认 start",
    )
    parser.add_argument("--port", type=int, default=None, help=f"首选端口，默认 {DEFAULT_PORT}")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--rebuild", action="store_true", help="强制重新编译前端")
    parser.add_argument(
        "--background",
        action="store_true",
        help="后台运行（不占用窗口，但取决于系统是否允许子进程脱离，日常不建议）",
    )
    args = parser.parse_args(argv)

    handlers = {
        "start": cmd_start,
        "stop": cmd_stop,
        "status": cmd_status,
        "restart": cmd_restart,
    }
    try:
        return handlers[args.action](args)
    except BrokenPipeError:
        # 输出管道被关闭时（比如前面接了 head、或者终端被关掉），
        # print 会抛 BrokenPipeError。这不是「服务出错」，不该让整个启动器
        # 连着服务一起退出。把 stdout 指到黑洞，安静收场。
        try:
            devnull = open(os.devnull, "w")  # noqa: SIM115
            sys.stdout = devnull
            sys.stderr = devnull
        except OSError:
            pass
        return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
