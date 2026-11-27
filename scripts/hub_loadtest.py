"""中台压测客户端。

用法：
    python scripts/hub_loadtest.py --url http://127.0.0.1:8090/v1/chat/completions \
        --key hk_xxx --concurrency 200 --seconds 60

输出 JSON（可直接贴进压测报告）：请求数、QPS、状态码分布、错误码、p50/p95/p99。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from collections import Counter

import httpx


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int(len(ordered) * ratio), len(ordered) - 1)
    return round(ordered[index], 2)


async def run(url: str, key: str | None, concurrency: int, seconds: int, chars: int) -> dict:
    body = {
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": "压测" * max(chars // 2, 1)}],
        "temperature": 0.2,
    }
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    limits = httpx.Limits(max_connections=concurrency + 50, max_keepalive_connections=concurrency)
    latencies: list[float] = []
    codes: Counter[int] = Counter()
    errors: Counter[str] = Counter()
    deadline = time.perf_counter() + seconds

    async with httpx.AsyncClient(timeout=60, limits=limits) as client:
        async def worker() -> None:
            while time.perf_counter() < deadline:
                started = time.perf_counter()
                try:
                    response = await client.post(url, json=body, headers=headers)
                    latencies.append((time.perf_counter() - started) * 1000)
                    codes[response.status_code] += 1
                    if response.status_code != 200:
                        try:
                            errors[response.json().get("error", {}).get("code", "unknown")] += 1
                        except ValueError:
                            errors["non_json_error"] += 1
                except Exception as exc:  # noqa: BLE001
                    errors[type(exc).__name__] += 1

        started_at = time.perf_counter()
        await asyncio.gather(*[worker() for _ in range(concurrency)])
        elapsed = time.perf_counter() - started_at

    total = sum(codes.values()) + sum(errors.values())
    return {
        "url": url,
        "concurrency": concurrency,
        "seconds": round(elapsed, 2),
        "total": total,
        "qps": round(total / elapsed, 2) if elapsed else 0,
        "ok": codes.get(200, 0),
        "error_rate": round(1 - codes.get(200, 0) / total, 4) if total else 0,
        "codes": dict(sorted(codes.items())),
        "errors": dict(errors),
        "p50_ms": _percentile(latencies, 0.50),
        "p95_ms": _percentile(latencies, 0.95),
        "p99_ms": _percentile(latencies, 0.99),
        "mean_ms": round(statistics.fmean(latencies), 2) if latencies else 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--key", default=None)
    parser.add_argument("--concurrency", type=int, default=200)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--chars", type=int, default=200)
    args = parser.parse_args()
    print(json.dumps(
        asyncio.run(run(args.url, args.key, args.concurrency, args.seconds, args.chars)),
        ensure_ascii=False, indent=2,
    ))


if __name__ == "__main__":
    main()
