"""SSHops FastAPI 应用入口。

职责：
- 配置加载（config.get_settings）
- 日志初始化（logging_config.configure_logging）
- 中间件注册（middleware.register_middlewares）
- 异常处理器注册
- lifespan：初始化/关闭 DB 连接池、Scheduler、Dispatcher
- 健康检查端点（/health/live, /health/ready）
- 预留根路由和 API 路由注册位置

真正的业务路由在阶段 C 之后逐步注册。
"""

from __future__ import annotations

import contextlib
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config
from .config import AppRole, get_settings
from .exceptions import AppException
from .logging_config import configure_logging
from .middleware import register_middlewares

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


logger = logging.getLogger("sshops.main")

# 启动自检状态（供 /health/ready 使用）。
# credential_key_check: unknown / ok / failed；失败时 credential_key_failure 记录安全原因码。
_readiness_state: dict[str, str] = {}


def _master_key_readiness_failure() -> str | None:
    """返回主密钥自检失败原因；通过/未知时返回 None。"""
    if _readiness_state.get("credential_key_check") == "failed":
        return _readiness_state.get("credential_key_failure") or "master_key_decryption_failed"
    return None


# ---------------------------------------------------------------------------
# Lifespan：应用启动/关闭生命周期
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:  # noqa: ARG001
    """FastAPI lifespan context manager。"""
    settings = get_settings()
    configure_logging(settings.log_level)

    logger.info(
        "SSHops starting up",
        extra={
            "app_role": settings.app_role.value,
            "python_version": "3.12",
        },
    )

    # --- 数据库连接池 ---
    from .db.pool import close_pool, create_pool

    await create_pool()
    logger.info("PostgreSQL connection pool ready")

    # --- 启动对账：清理上次进程退出遗留的 pending/running 作业 ---
    # 拆分部署（web / scheduler）时只对账本角色创建的作业，避免误伤另一进程正在执行的作业；
    # 单实例 APP_ROLE=all 对账全部遗留行。
    from .services import bulk_executor

    recovery_role = None if settings.app_role is AppRole.ALL else settings.app_role.value
    try:
        await bulk_executor.recover_orphan_jobs(executor_role=recovery_role)
    except Exception:  # noqa: BLE001
        # 对账失败不阻断启动，但必须留下错误痕迹
        logger.exception("Startup reconciliation of orphan bulk jobs failed")

    # --- 启动自检：MASTER_KEY 能否解密活跃凭证 ---
    # 密钥配置错误时进程仍可启动，但所有远程连接都会失败；提前探测并降级 readiness，
    # 不阻断启动（用户仍可登录 UI 修复配置）。自检本身异常也不能导致进程崩溃。
    from .services import credential_management

    try:
        key_ok, key_reason = await credential_management.verify_master_key_decryptability()
    except Exception:  # noqa: BLE001
        logger.exception("MASTER_KEY self-check raised unexpectedly; treating as skipped")
        key_ok, key_reason = True, None
    if key_ok:
        _readiness_state["credential_key_check"] = "ok"
        _readiness_state.pop("credential_key_failure", None)
    else:
        _readiness_state["credential_key_check"] = "failed"
        _readiness_state["credential_key_failure"] = key_reason or "master_key_decryption_failed"
        logger.error("Readiness degraded: credential decryption self-check failed")

    # --- Scheduler / Dispatcher（根据角色决定是否启动）---
    scheduler_should_run = settings.app_role in (AppRole.SCHEDULER, AppRole.ALL)

    if scheduler_should_run:
        # 调度器启动失败必须快速失败：静默降级会让定时任务"看起来在跑"，实际全部不执行
        from .services.scheduler_service import start_scheduler

        await start_scheduler()
        logger.info("APScheduler started (role=%s)", settings.app_role.value)
    else:
        logger.info("Scheduler disabled (role=%s)", settings.app_role.value)

    # --- 后台看门狗 / 维护任务 ---
    # web 角色也可能执行批量作业，看门狗所有角色都启动；维护任务用 advisory lock 选主。
    bulk_executor.start_watchdog()

    from .services import retention_service

    retention_service.start_maintenance_task()

    try:
        yield
    finally:
        logger.info("SSHops shutting down")

        # 0. 停止后台看门狗与维护任务，避免停机过程中继续扫描/删除
        with contextlib.suppress(Exception):
            await bulk_executor.stop_watchdog()
        with contextlib.suppress(Exception):
            await retention_service.stop_maintenance_task()

        # 1. 先停 scheduler（不再产生新作业）并释放 advisory lock
        if scheduler_should_run:
            try:
                from .services.scheduler_service import shutdown_scheduler

                await shutdown_scheduler()
            except Exception:  # noqa: BLE001
                logger.exception("Scheduler shutdown failed")

        # 2. 优雅收尾在途批量作业：置位 stop_event，等待已开始的目标写完结果
        try:
            await bulk_executor.shutdown_running_jobs(timeout=25.0)
        except Exception:  # noqa: BLE001
            logger.exception("Bulk job graceful shutdown failed")

        # 3. 最后关闭数据库连接池
        await close_pool()
        logger.info("PostgreSQL connection pool closed")


# ---------------------------------------------------------------------------
# 创建 FastAPI 应用
# ---------------------------------------------------------------------------


def create_app() -> FastAPI:
    """构建并返回 FastAPI 应用实例。"""
    try:
        settings = config.load_settings()
    except Exception as exc:  # noqa: BLE001
        import sys

        print(f"FATAL: Configuration error: {exc}", file=sys.stderr)
        raise

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        # 生产默认关闭交互式文档与 OpenAPI，减少未认证攻击面
        docs_url="/docs" if settings.enable_api_docs else None,
        redoc_url="/redoc" if settings.enable_api_docs else None,
        openapi_url="/openapi.json" if settings.enable_api_docs else None,
        description=("SSHops - 商业级 Web 远程运维平台\n\n通过标准 SSH/Telnet 协议管理目标设备，不在目标安装 Agent。"),
    )

    # --- 中间件 ---
    register_middlewares(app)

    # --- 异常处理器 ---
    from fastapi.exceptions import RequestValidationError

    from .connectors.base import ConnectionError as ConnectorConnectionError
    from .exceptions import (
        app_exception_handler,
        connector_exception_handler,
        data_error_handler,
        request_validation_exception_handler,
        unhandled_exception_handler,
        unique_violation_handler,
    )

    # Starlette 对 add_exception_handler 的回调签名类型较严格
    app.add_exception_handler(AppException, app_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, request_validation_exception_handler)
    app.add_exception_handler(ConnectorConnectionError, connector_exception_handler)
    app.add_exception_handler(asyncpg.UniqueViolationError, unique_violation_handler)
    app.add_exception_handler(asyncpg.DataError, data_error_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    # --- 健康检查 ---
    @app.get("/health/live", tags=["health"])
    async def health_live() -> dict[str, str]:
        """Liveness：进程存活即 200。**不检查数据库**。"""
        return {"status": "ok", "service": "sshops"}

    @app.get("/health/ready", tags=["health"])
    async def health_ready() -> JSONResponse:
        """Readiness：数据库、迁移版本、调度器状态三重检查。"""
        from .config import AppRole
        from .db.pool import check_connection, is_pool_initialized

        if not is_pool_initialized():
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "reason": "database_pool_not_initialized"},
            )
        db_ok = await check_connection()
        if not db_ok:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "reason": "database_unavailable"},
            )

        # 迁移就绪检查：alembic_version 不存在或为空 = 未执行迁移，业务查询会全面失败
        from .db.pool import get_pool

        try:
            version = await get_pool().fetchval("SELECT version_num FROM alembic_version LIMIT 1")
        except Exception:
            version = None
        if not version:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "reason": "database_migrations_not_applied"},
            )

        # 主密钥自检：失败时服务可继续运行，但所有远程连接必然失败，标记为 degraded
        key_failure = _master_key_readiness_failure()
        if key_failure is not None:
            return JSONResponse(
                status_code=503,
                content={"status": "degraded", "reason": key_failure},
            )

        # 调度器就绪检查：角色要求 scheduler 但未运行 = 定时任务全部静默失效
        if get_settings().app_role in (AppRole.SCHEDULER, AppRole.ALL):
            from .services.scheduler_service import get_scheduler

            sched = get_scheduler()
            if sched is None or not sched.running:
                return JSONResponse(
                    status_code=503,
                    content={"status": "not_ready", "reason": "scheduler_not_running"},
                )

        return JSONResponse(
            status_code=200,
            content={"status": "ready", "database": "ok", "migration": str(version)},
        )

    # --- 根路由：跳转到 Web UI ---
    @app.get("/", tags=["root"], include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/ui")

    # --- 静态资源（CSS / JS / xterm.js 本地 vendor）---
    from pathlib import Path

    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    # 入口 HTML 在启动时一次读入：路由内只做字符串替换，避免事件循环中的阻塞文件 I/O
    index_html = (static_dir / "index.html").read_text(encoding="utf-8")

    @app.get("/ui", tags=["root"], include_in_schema=False)
    async def ui_index(request: Request) -> HTMLResponse:
        """单页应用入口（原生 HTML/CSS/ES2022，无构建步骤）。

        主题 Cookie 只允许 light/dark；在首个 HTML 字节就写入 data-theme，
        使刷新/新标签页无需等待 JS 即可得到正确配色，也避免深色闪白。
        """
        theme = request.cookies.get("sshops_theme")
        if theme not in ("light", "dark"):
            theme = "dark"
        html = index_html.replace(
            '<html lang="zh-CN" data-theme="dark">',
            f'<html lang="zh-CN" data-theme="{theme}">',
            1,
        )
        # no-store 已由中间件设置；Vary: Cookie 防止共享缓存把某个主题的入口发给其他人
        return HTMLResponse(content=html, headers={"Vary": "Cookie"})

    logger.info("SSHops FastAPI app created")

    # --- 注册 API 路由 ---
    from .api.routes import assets as assets_routes
    from .api.routes import audit as audit_routes
    from .api.routes import bulk as bulk_routes
    from .api.routes import command_rules as cmd_routes
    from .api.routes import credentials as cred_routes
    from .api.routes import ops as ops_routes
    from .api.routes import scheduled as scheduled_routes
    from .api.routes import scripts as script_routes
    from .api.routes import sftp as sftp_routes
    from .api.routes import terminal as terminal_routes
    from .api.routes import users as user_routes
    from .api.routes.auth import router as auth_router

    app.include_router(auth_router)
    app.include_router(user_routes.router)
    app.include_router(audit_routes.router)
    app.include_router(assets_routes.group_router)
    app.include_router(assets_routes.router)
    app.include_router(cred_routes.router)
    app.include_router(cmd_routes.router)
    app.include_router(script_routes.router)
    app.include_router(bulk_routes.router)
    app.include_router(scheduled_routes.router)
    app.include_router(ops_routes.router)
    app.include_router(terminal_routes.router)
    app.include_router(sftp_routes.router)

    return app


# ---------------------------------------------------------------------------
# 模块级 app（供 uvicorn app.main:app 直接引用）
# ---------------------------------------------------------------------------

app = create_app()


# ---------------------------------------------------------------------------
# 独立进程入口：python -m app.main / make run-scheduler
# ---------------------------------------------------------------------------


def _run_standalone() -> None:
    """以独立进程运行 ASGI 应用（lifespan 按 APP_ROLE 决定是否启动 scheduler）。

    默认监听 127.0.0.1:8001，避免与同机 web 角色的 8000 端口冲突；
    可通过 SCHEDULER_HOST / SCHEDULER_PORT 覆盖。
    """
    import os

    import uvicorn

    host = os.environ.get("SCHEDULER_HOST", "127.0.0.1")
    port = int(os.environ.get("SCHEDULER_PORT", "8001"))
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        workers=1,
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    _run_standalone()
