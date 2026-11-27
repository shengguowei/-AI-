"""压测用的假上游。只做一件事：按固定延迟返回一个 OpenAI 形状的响应。

为什么单独写而不打真实供应商：压测要测的是中台自身的开销与过载行为，
上游必须是一个"延迟已知且稳定"的参照物，否则测出来的数字无法归因。
"""

from __future__ import annotations

import asyncio
import os

from fastapi import FastAPI, Request

DELAY_MS = int(os.getenv("MOCK_DELAY_MS", "20"))
app = FastAPI()


@app.post("/v1/chat/completions")
async def chat(request: Request) -> dict:
    body = await request.json()
    await asyncio.sleep(DELAY_MS / 1000)
    return {
        "id": "mock-1",
        "object": "chat.completion",
        "model": body.get("model", "mock"),
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 5},
    }


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "delay_ms": DELAY_MS}
