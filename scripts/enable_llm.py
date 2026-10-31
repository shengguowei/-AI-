"""一键启用真实 LLM：先直连验证密钥，通过才写 .env。

为什么要前置验证：core/config.py 的 validate() 在「配了 base_url/model 但没有 api_key」
时直接 raise，服务会起不来。所以宁可先打一次真实请求，确认能用再落盘，避免把能跑的服务改挂。

用法：
    python scripts/enable_llm.py --key sk-xxxx
    python scripts/enable_llm.py --key sk-xxxx --base-url https://dashscope.aliyuncs.com/compatible-mode/v1 --model qwen-plus
    python scripts/enable_llm.py --key sk-xxxx --check-only   # 只测不写

密钥不会回显，也不会写入日志。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"

LLM_KEYS = ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")


def probe(base_url: str, model: str, api_key: str, timeout_ms: int) -> tuple[bool, str]:
    """用项目自己的 HttpLLM 打一次真实请求，验证的就是线上那条链路。"""
    sys.path.insert(0, str(ROOT))
    from core.agents.llm import HttpLLM

    client = HttpLLM(base_url, model, api_key, timeout_ms=timeout_ms, retries=0)
    result = client.complete(
        system="你是连通性探针，只按用户要求回复。",
        user="请只回复四个字：链路正常",
        fallback="",
    )
    if result.degraded:
        return False, result.error or "unknown_error"
    return True, f"{result.text[:40]}（model={result.model}, in={result.tokens_in}, out={result.tokens_out}）"


def write_env(base_url: str, model: str, api_key: str, timeout_ms: int) -> tuple[Path, bool]:
    """把 LLM 三项写进 .env；文件不存在则以 .env.example 为底稿。返回 (路径, 是否备份过)。"""
    backed_up = False
    if ENV_PATH.exists():
        backup = ENV_PATH.with_suffix(".env.bak")
        shutil.copy2(ENV_PATH, backup)
        backed_up = True
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    elif ENV_EXAMPLE.exists():
        lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    else:
        lines = [
            "APP_ENV=local",
            "DATABASE_URL=sqlite:///./data/wh.db",
            "ADAPTER_MODE=mock",
            "LLM_BASE_URL=",
            "LLM_MODEL=",
            "LLM_API_KEY=",
            "LLM_TIMEOUT_MS=20000",
        ]

    desired = {
        "LLM_BASE_URL": base_url,
        "LLM_MODEL": model,
        "LLM_API_KEY": api_key,
        "LLM_TIMEOUT_MS": str(timeout_ms),
    }
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0] if "=" in stripped and not stripped.startswith("#") else None
        if key in desired:
            out.append(f"{key}={desired[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, value in desired.items():
        if key not in seen:
            out.append(f"{key}={value}")

    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    return ENV_PATH, backed_up


def main() -> int:
    parser = argparse.ArgumentParser(description="验证并启用真实 LLM")
    parser.add_argument("--key", required=True, help="API Key")
    parser.add_argument("--base-url", default="https://api.deepseek.com/v1", help="OpenAI 兼容 base url")
    parser.add_argument("--model", default="deepseek-chat", help="模型名")
    parser.add_argument("--timeout-ms", type=int, default=20000)
    parser.add_argument("--check-only", action="store_true", help="只验证不写文件")
    args = parser.parse_args()

    key = args.key.strip()
    if not key:
        print("key 为空")
        return 2
    masked = f"{key[:4]}***{key[-4:]}" if len(key) > 10 else "***"
    print(f"目标：{args.base_url}  模型：{args.model}  密钥：{masked}")
    print("正在直连验证……")

    ok, detail = probe(args.base_url, args.model, key, args.timeout_ms)
    if not ok:
        print(f"验证失败，未改动任何文件。\n原因：{detail}")
        if "401" in detail or "Unauthorized" in detail or "authentication" in detail.lower():
            print("提示：401 表示密钥本身无效（格式或已吊销），请到服务商控制台重新复制。")
        elif "404" in detail:
            print("提示：404 通常是 base url 或模型名不对。base url 应到 /v1 为止，不要带 /chat/completions。")
        elif "Timeout" in detail or "Connect" in detail:
            print("提示：连不上，检查网络或本地服务（如 Ollama 是否已启动）。")
        return 1

    print(f"验证通过：{detail}")
    if args.check_only:
        print("已按 --check-only 跳过写文件。")
        return 0

    path, backed_up = write_env(args.base_url, args.model, key, args.timeout_ms)
    print(f"已写入 {path}" + ("（原文件备份为 .env.bak）" if backed_up else "（以 .env.example 为底稿）"))
    print("\n下一步：重启服务使配置生效（配置进程内只加载一次，不重启不生效）")
    print("  python scripts/launcher.py restart")
    print("  然后确认 GET /api/v1/health 里 llm_mode 由 null 变为 live")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
