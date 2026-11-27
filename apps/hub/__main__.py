"""启动入口：`python -m apps.hub`。

不用 `uvicorn apps.hub.main:app` 的模块级 app，是因为配置在 import 阶段读取会产生
副作用（生成密钥文件、校验上游配置），测试 import 一下就改了本机状态。
把构造放在 `if __name__` 里，import 永远是干净的。
"""

from __future__ import annotations

import uvicorn

from apps.hub.config import Settings
from apps.hub.main import create_app


def main() -> None:
    settings = Settings.from_env()
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )


if __name__ == "__main__":
    main()
