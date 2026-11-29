"""上线前自检：一条命令把"能跑起来"和"可以接客"之间的差距逐条列出来。

为什么单独一个脚本，而不是全塞进 `Settings.validate()`：
启动校验只能看见"进程自己"，看不见部署环境里的东西——备份有多旧、母钥有没有、
磁盘还剩多少、K8s 清单里 APP_ENV 写了没有。这些恰恰是上线当天最容易漏、
漏了也最晚才发现的项。

用法：

    python scripts/preflight.py                      # 读 .env / 现有环境变量，按当前档位检查
    python scripts/preflight.py --env-file prod.env --expect-prod --strict
    python scripts/preflight.py --skip-k8s --max-backup-age-days 2

退出码：0 全部通过（WARN 不算失败）；1 有 FAIL；2 用法/环境错误。
`--strict` 把 WARN 也当失败，发布流水线用这个档。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import Settings, get_settings, override_settings  # noqa: E402
from core.stores import crypto  # noqa: E402

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"

# 备份新鲜度默认 7 天：比"每日备份"宽，是为了不把"周末没人值班"判成事故；
# 但超过一周没有一份可用备份，等于没有备份——真出事时恢复出来的数据本身就要重录。
DEFAULT_MAX_BACKUP_AGE_DAYS = 7
# 附件与数据库同卷。低于 1 GiB 时，一次批量导入就可能把盘写满，
# 而盘满时的报错形态（database or disk is full / could not extend）
# 常常被误读成"库坏了"。
MIN_FREE_GB = 1.0


@dataclass
class Finding:
    name: str
    status: str
    detail: str
    hint: str = ""


def _f(name: str, status: str, detail: str, hint: str = "") -> Finding:
    return Finding(name=name, status=status, detail=detail, hint=hint)


# ---------------------------------------------------------------- 配置档位


def check_config(settings: Settings, *, expect_prod: bool) -> list[Finding]:
    """配置项本身。生产档位的硬校验由 Settings 负责，这里补「部署意图」层的检查。"""
    out: list[Finding] = []
    try:
        settings.validate()
        out.append(_f("配置校验", PASS, f"APP_ENV={settings.app_env}，校验通过"))
    except ValueError as exc:
        out.append(_f("配置校验", FAIL, str(exc), "按提示逐条补齐；这与启动时会直接抛出的清单是同一份"))
        # 校验都不过就不必再往下判定细节，否则会刷一屏衍生问题
        return out

    if expect_prod and settings.app_env != "prod":
        out.append(
            _f(
                "运行档位",
                FAIL,
                f"期望生产档位，实际 APP_ENV={settings.app_env}",
                "部署清单里显式写 APP_ENV=prod；不写等于线上跑的是本地规矩",
            )
        )
    elif settings.app_env != "prod":
        out.append(_f("运行档位", WARN, f"APP_ENV={settings.app_env}，生产硬校验未启用"))

    if settings.app_env == "prod" and settings.docs_enabled:
        out.append(
            _f(
                "接口文档",
                FAIL,
                "prod 下 /docs 处于开启状态",
                "去掉 WH_DOCS=1；确需联调时改用 staging",
            )
        )

    if settings.adapter_mode == "mock":
        out.append(
            _f(
                "外部系统",
                WARN,
                "ADAPTER_MODE=mock：全部外部调用走仿真世界",
                "接真实平台前改成 live；mock 下的「同步成功」不代表平台侧真的通了",
            )
        )

    if settings.app_env == "prod" and settings.store_scheduler and not settings.single_replica:
        # 调度线程是进程内的：3 个副本就是同一家店被同步 3 次，白花平台配额并可能撞 429。
        # 这不是「配置不合法」，而是「部署形态与默认行为不匹配」，所以放 WARN 而不是 FAIL。
        out.append(
            _f(
                "店铺调度",
                WARN,
                "多副本 + 进程内调度：每家店会被同步 N 次（N=副本数）",
                "生产建议 STORE_AUTO_SYNC=0，改由外部 CronJob 调 POST /stores/sync-due",
            )
        )

    if settings.app_env == "prod" and settings.llm_mode == "null":
        out.append(
            _f(
                "模型出口",
                WARN,
                "未配置 LLM，结论由规则模板生成（degraded=true）",
                "业务可用，但对外承诺 AI 结论前先接上模型；数值与方案不受影响",
            )
        )
    return out


# ---------------------------------------------------------------- 密钥与数据


def check_master_key() -> list[Finding]:
    """店铺凭证母钥。丢了它，库里所有 `_enc` 列都解不开，且**没有任何补救手段**。"""
    raw = (os.getenv(crypto.KEY_ENV, "") or "").strip()
    if not raw:
        return [
            _f(
                "店铺母钥",
                FAIL,
                f"{crypto.KEY_ENV} 未配置",
                "生成：python -c \"import os,base64;print(base64.b64encode(os.urandom(32)).decode())\"；"
                "生成后立刻离线备份——换一把等于旧凭证全废",
            )
        ]
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception:  # noqa: BLE001
        return [_f("店铺母钥", FAIL, f"{crypto.KEY_ENV} 不是合法 base64", "重新生成并替换，不要手工拼接")]
    if len(key) != crypto.KEY_BYTES:
        return [
            _f(
                "店铺母钥",
                FAIL,
                f"{crypto.KEY_ENV} 长度 {len(key)} 字节，需要 {crypto.KEY_BYTES}",
                "重新生成 32 字节随机值，不要用口令截断凑长度",
            )
        ]
    return [_f("店铺母钥", PASS, f"{crypto.KEY_ENV} 已配置（{crypto.KEY_BYTES} 字节）")]


def check_backup(backup_dir: Path, *, max_age_days: int = DEFAULT_MAX_BACKUP_AGE_DAYS) -> list[Finding]:
    """备份新鲜度。有备份但一个月没更新，和没有备份在事故当天是同一件事。"""
    files = sorted([*backup_dir.glob("wh-[0-9]*-[0-9]*.db"), *backup_dir.glob("wh-[0-9]*-[0-9]*.dump")])
    if not files:
        return [
            _f(
                "备份",
                FAIL,
                f"{backup_dir} 下没有任何备份",
                "make backup；生产应由 CronJob / 外部定时任务每天跑，并确认备份落在另一块盘或对象存储",
            )
        ]
    newest = files[-1]
    age_days = (time.time() - newest.stat().st_mtime) / 86400
    manifest = newest.with_suffix(".json")
    if age_days > max_age_days:
        return [
            _f(
                "备份",
                FAIL,
                f"最新备份 {newest.name} 已 {age_days:.1f} 天（阈值 {max_age_days} 天）",
                "检查定时备份任务是否还在跑；顺便做一次 --verify 与恢复演练",
            )
        ]
    out = [_f("备份", PASS, f"最新 {newest.name}（{age_days:.1f} 天前）")]
    if not manifest.exists():
        out.append(
            _f("备份清单", WARN, "缺少 sidecar manifest（sha256 / 行数无从核对）", "用 scripts/backup.py 产出的备份才有清单")
        )
        return out
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        out.append(_f("备份清单", WARN, f"manifest 读不出来：{exc}"))
        return out
    if not (data.get("rows") or {}):
        out.append(_f("备份清单", WARN, "manifest 里没有行数信息", "恢复前无法判断少了几张单"))
    return out


def check_disk(data_dir: Path, *, min_free_gb: float = MIN_FREE_GB) -> list[Finding]:
    try:
        usage = shutil.disk_usage(data_dir)
    except OSError as exc:
        return [_f("数据目录", FAIL, f"{data_dir} 不可访问：{exc}", "确认卷已挂载、权限属于服务账号")]
    free_gb = usage.free / 1024**3
    status = PASS if free_gb >= min_free_gb else FAIL
    hint = "" if status == PASS else "扩容或清理；盘满时的报错常被误读成库损坏"
    return [_f("数据目录", status, f"{data_dir} 剩余 {free_gb:.1f} GiB", hint)]


# ---------------------------------------------------------------- K8s 清单


def check_k8s(*, overlay: str = "prod") -> list[Finding]:
    """静态核对渲染后的清单。没有 kubectl 时跳过而不是失败——本机不一定装了它。"""
    if shutil.which("kubectl") is None:
        return [_f("K8s 清单", WARN, "未安装 kubectl，跳过清单静态检查", "发布机上必须有 kubectl（含 kustomize 子命令）")]
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "k8s_check.py"), overlay, "--strict"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        first_line = (result.stdout or "").strip().splitlines()
        return [_f("K8s 清单", PASS, first_line[0] if first_line else "通过")]
    detail = (result.stdout or result.stderr).strip()
    return [_f("K8s 清单", FAIL, detail[:800], "逐条按输出修；--strict 下占位符未替换也会被拦")]


# ---------------------------------------------------------------- 存储后端


def check_storage(settings: Settings) -> list[Finding]:
    """附件后端能不能真的用起来。

    这一项的存在理由：配了 `STORAGE_BACKEND=s3` 而镜像里没装 boto3 时，启动、
    健康检查、上传按钮全都正常，直到第一个附件落到 `put()` 才炸——而错误在 boto3
    的导入栈里，看起来像"对象存储不可达"。上线当天最不该出现这种惊喜。
    """
    backend = (settings.storage_backend or "local").lower()
    if backend == "local":
        return [_f("附件存储", PASS, f"local（{settings.files_dir}）")]
    if not settings.storage_s3_bucket:
        return [_f("附件存储", FAIL, "STORAGE_BACKEND=s3 但没有 STORAGE_S3_BUCKET", "补桶名后重启")]
    try:
        import boto3  # noqa: F401
    except ModuleNotFoundError:
        return [
            _f(
                "附件存储",
                FAIL,
                "STORAGE_BACKEND=s3 但镜像/环境里没有 boto3",
                "构建时加 --build-arg WITH_S3=1，或 uv sync --extra s3",
            )
        ]
    target = f"s3://{settings.storage_s3_bucket}/{settings.storage_s3_prefix}".rstrip("/")
    return [_f("附件存储", PASS, f"s3（{target}）")]


# ---------------------------------------------------------------- 主流程


def run(
    *,
    settings: Settings,
    expect_prod: bool,
    backup_dir: Path,
    max_backup_age_days: int,
    skip_k8s: bool,
) -> list[Finding]:
    findings: list[Finding] = []
    findings.extend(check_config(settings, expect_prod=expect_prod))
    findings.extend(check_master_key())
    findings.extend(check_backup(backup_dir, max_age_days=max_backup_age_days))
    findings.extend(check_disk(settings.data_dir))
    findings.extend(check_storage(settings))
    if not skip_k8s:
        findings.extend(check_k8s(overlay="prod" if settings.app_env == "prod" else "staging"))
    return findings


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="上线前自检")
    parser.add_argument("--env-file", default="", help="要加载的环境文件（默认 .env；已存在的环境变量优先）")
    parser.add_argument("--expect-prod", action="store_true", help="要求 APP_ENV=prod，否则判失败")
    parser.add_argument("--strict", action="store_true", help="把 WARN 也当作失败（发布流水线用）")
    parser.add_argument("--skip-k8s", action="store_true", help="跳过 K8s 清单静态检查")
    parser.add_argument("--backup-dir", default="", help="备份目录，默认 <data>/backups")
    parser.add_argument(
        "--max-backup-age-days", type=int, default=DEFAULT_MAX_BACKUP_AGE_DAYS, help="备份最大允许天数"
    )
    args = parser.parse_args(argv[1:])

    if args.env_file:
        env_path = Path(args.env_file)
        if not env_path.exists():
            print(f"环境文件不存在：{env_path}", file=sys.stderr)
            return 2
        settings = Settings.load(env_path)
    else:
        settings = get_settings()
    # 预检不应污染运行期单例的假设：显式对齐一次，避免"检查用的配置"和"实际跑的配置"不是同一份
    override_settings(settings)

    backup_dir = Path(args.backup_dir) if args.backup_dir else settings.data_dir / "backups"
    findings = run(
        settings=settings,
        expect_prod=args.expect_prod,
        backup_dir=backup_dir,
        max_backup_age_days=args.max_backup_age_days,
        skip_k8s=args.skip_k8s,
    )

    width = max(len(item.name) for item in findings)
    for item in findings:
        print(f"{item.status:4} {item.name:<{width}}  {item.detail}")
        if item.hint:
            print(f"     {'':<{width}}  → {item.hint}")

    failed = [item for item in findings if item.status == FAIL]
    warned = [item for item in findings if item.status == WARN]
    print("-" * 62)
    print(f"通过 {len(findings) - len(failed) - len(warned)} 项，提醒 {len(warned)} 项，失败 {len(failed)} 项")
    if failed or (args.strict and warned):
        print("结果：未通过——按上面 → 的提示逐条处理后再跑一次")
        return 1
    print("结果：通过")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
