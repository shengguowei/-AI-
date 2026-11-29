# 两段式构建：前端在 node 里编译，运行镜像里不带 node_modules 和源码之外的构建工具。
# 目标镜像只做一件事：托管 API + 已构建的前端静态文件。

FROM node:20-alpine AS web
WORKDIR /web
# 先只拷依赖清单：npm ci 这一层能被缓存，改业务代码不会重装依赖
COPY apps/web/package.json apps/web/package-lock.json* ./
RUN npm ci --no-audit --no-fund
COPY apps/web/ ./
RUN npm run build


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=UTC \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# 先装依赖再拷源码：改代码不会让依赖层失效
#
# postgresql-client 只为 pg_dump / pg_restore：备份 CronJob 与应用共用同一个镜像，
# 分成两个镜像会让"备份用的 pg_dump 版本"和"数据库版本"各自漂移——恢复时才发现的
# 版本不兼容是最贵的一类问题。加上它也顺带让 docker compose exec api pg_dump 可用。
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

# 依赖由 `uv.lock` 决定，不由"构建当天的 PyPI"决定：锁文件里连 wheel 的 sha256 都写死了。
# uv 自己也写死版本——锁文件的格式与解析行为随版本变化，让"装依赖"这一步也可复现。
RUN pip install --no-cache-dir "uv==0.13.10"

# 只拷声明与锁：依赖层能被缓存，改业务代码不会重装依赖
COPY pyproject.toml uv.lock README.md ./
# 两个 extra 都必须在镜像里：
#   pg    —— psycopg，切 PostgreSQL 时用；
#   stores—— cryptography，店铺凭证的 AES-256-GCM。缺它时凭证接口按设计一律 503
#            （不回落明文），表现是"店铺管理能打开、授权按钮点了报错"，排查会先怀疑平台
#            凭证而不是少一个包。缺包不回落明文是刻意的，但生产镜像不该缺。
# 不装 dev extra：开发工具不该进运行镜像。
# `--locked` 而不是 `--frozen`：前者会校验"锁文件与 pyproject 是否一致"，不一致直接失败；
# 后者只是照锁装、不校验——构建出一个"锁定版本"的镜像却以为它对应现值，最容易骗过自己。
#
# WITH_S3=1 才装对象存储客户端（boto3）：用本地卷的部署不该为一个用不上的 SDK 多背依赖。
# 配了 STORAGE_BACKEND=s3 却没带这个参数时，`scripts/preflight.py` 会直接判 FAIL，
# 不会等到第一个附件上传才在 boto3 的导入栈里报错。
ARG WITH_S3=0
RUN if [ "$WITH_S3" = "1" ]; then \
        uv sync --locked --no-install-project --extra pg --extra stores --extra s3; \
    else \
        uv sync --locked --no-install-project --extra pg --extra stores; \
    fi

COPY . .
COPY --from=web /web/dist ./apps/web/dist

# 非 root 运行：容器逃逸后拿到的也只是普通用户权限
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

# 数据目录挂卷，容器删了数据还在
VOLUME ["/app/data"]
EXPOSE 8000

# slim 镜像里没有 curl，用 python 自检，少装一个包
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4).status == 200 else 1)"

# 单 worker：SQLite 写并发靠单进程 + 限流已经够用；
# 要横向扩容请先换 MySQL，否则多进程抢同一个库文件会互相锁死。
CMD ["uvicorn", "apps.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
