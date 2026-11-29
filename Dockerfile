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
    TZ=UTC

WORKDIR /app

# 先装依赖再拷源码：改代码不会让依赖层失效
#
# postgresql-client 只为 pg_dump / pg_restore：备份 CronJob 与应用共用同一个镜像，
# 分成两个镜像会让"备份用的 pg_dump 版本"和"数据库版本"各自漂移——恢复时才发现的
# 版本不兼容是最贵的一类问题。加上它也顺带让 docker compose exec api pg_dump 可用。
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY core/__init__.py core/__init__.py
# redis：中台（apps/hub）的配额状态存储；psycopg：切 PostgreSQL 时用。
# 两个都装在同一个镜像里，是因为 hub 与 api 共用这个镜像（见 docker-compose.yml）——
# 分成两个镜像会让"版本对不上"变成一个新的故障源。
# cryptography：店铺凭证的 AES-256-GCM 母钥加密（pyproject 的 `stores` extra）。
# **镜像里必须装**：不装时凭证接口一律 503，表现是"店铺管理能打开、授权按钮点了报错"，
# 排查会先怀疑平台凭证而不是少一个包。缺包不回落明文是刻意的，但生产镜像不该缺。
RUN pip install --no-cache-dir "fastapi>=0.115,<1.0" "uvicorn[standard]>=0.30" \
    "sqlalchemy>=2.0.30,<2.1" "pydantic>=2.7,<3.0" "httpx>=0.27" "pyyaml>=6.0" \
    "python-multipart>=0.0.9" "redis>=5.0" "psycopg[binary]>=3.1" "cryptography>=42"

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
