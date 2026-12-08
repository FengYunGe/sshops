# =============================================================================
# SSHops Dockerfile
# 多阶段构建：依赖安装 + 应用打包 + 最小运行镜像
# =============================================================================

# ---------- 阶段 1：构建 ----------
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 安装 uv（从 PyPI 安装，避免依赖 astral.sh 安装脚本）
RUN pip install --no-cache-dir "uv==0.13.12"

WORKDIR /build

# 先复制依赖定义，利用 Docker 缓存
COPY pyproject.toml uv.lock ./

# 仅安装运行时依赖
RUN uv sync --frozen --no-dev

# ---------- 阶段 1b：迁移工具（含 Alembic 等开发依赖）----------
FROM builder AS migrator

RUN uv sync --frozen

COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

# ---------- 阶段 2：运行 ----------
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/app/.venv/bin:/usr/local/bin:$PATH"

# 创建非 root 用户
RUN groupadd --gid 1000 sshops \
    && useradd --uid 1000 --gid sshops --shell /usr/sbin/nologin sshops

# python:3.12-slim 已内置 CA 证书，且运行时不访问 Debian 源，避免构建期拉取失败

WORKDIR /app

# 复制虚拟环境和应用代码
COPY --from=builder /build/.venv /app/.venv
COPY app ./app
COPY scripts ./scripts
COPY migrations ./migrations
COPY .env.example ./.env.example

# 创建存储目录
RUN mkdir -p /app/storage/recordings \
    && chown -R sshops:sshops /app

USER sshops

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health/live')" || exit 1

STOPSIGNAL SIGTERM
# 使用 python -m 启动：venv 在构建阶段位于 /build，复制后入口脚本 shebang 不适用
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--loop", "asyncio"]
