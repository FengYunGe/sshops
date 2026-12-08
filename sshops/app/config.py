"""应用配置 - 仅使用 Python 标准库，无 .env 运行时依赖。

启动时严格校验必需配置；格式错误或弱配置立即失败。
"""

from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Final

# ---------------------------------------------------------------------------
# 应用角色
# ---------------------------------------------------------------------------


class AppRole(StrEnum):
    """应用运行角色，决定启动哪些子系统。"""

    WEB = "web"  # 仅 Web API，不启动 scheduler
    SCHEDULER = "scheduler"  # 仅 scheduler + dispatcher
    ALL = "all"  # 单实例全功能（仅开发/演示）


# ---------------------------------------------------------------------------
# 配置类
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """全局配置。所有字段启动时从环境变量读取，不可变。"""

    # --- 应用基本 ---
    app_role: AppRole
    app_name: str = "SSHops"
    log_level: str = "INFO"

    # --- 数据库 ---
    postgres_dsn: str = ""
    db_pool_min: int = 2
    db_pool_max: int = 20
    # 每条 SQL 的 statement_timeout（毫秒，0=不限制）。防止慢查询/锁等待长期占住连接
    db_statement_timeout_ms: int = 30_000

    # --- 凭证加密 ---
    master_key: bytes = field(default_factory=bytes)  # 32 字节

    # --- JWT ---
    jwt_secret: str = ""
    jwt_access_expire_minutes: int = 15
    jwt_refresh_expire_days: int = 7
    jwt_algorithm: str = "HS256"

    # --- SSH ---
    ssh_known_hosts: str = ""
    # 仅测试环境允许资产 host_key="" 跳过校验；生产必须保持 False
    allow_insecure_host_key: bool = False
    ssh_connect_timeout_seconds: int = 15
    ssh_command_timeout_seconds: int = 300
    ssh_idle_eviction_seconds: int = 300
    # 连接池最大连接数；超出后回收最久未使用的空闲连接（活跃连接不参与）
    ssh_pool_max_connections: int = 256
    # 单条命令 stdout/stderr 各自的读取上限（字节），超出部分丢弃并标记截断，防止内存被打满
    ssh_exec_output_limit_bytes: int = 10 * 1024 * 1024

    # --- Telnet ---
    telnet_allowed_globally: bool = False

    # --- 终端 ---
    terminal_buffer_bytes: int = 2 * 1024 * 1024  # 2 MiB
    terminal_detached_ttl_seconds: int = 1800  # 30 min
    terminal_recordings_dir: str = "storage/recordings"
    terminal_record_input: bool = False  # 默认不录制键盘输入
    terminal_max_sessions_per_user: int = 10  # 单用户并发终端会话上限（资源保护）
    # 全进程并发终端会话总量上限（0 = 不限制）。对齐 Ansible forks：
    # 仅有单用户上限时，多用户叠加仍可耗尽 SSH 连接池与事件循环资源。
    terminal_max_sessions_total: int = 100

    # --- 批量执行 ---
    bulk_max_concurrency: int = 20  # 全局并发上限（所有作业共享，对齐 Ansible forks 语义）
    bulk_target_preview_limit: int = 500  # 单作业最大目标数（防止误选全库资产）
    bulk_job_max_runtime_seconds: int = 3600  # 作业最大运行时长，超时后未开始的目标标记 skipped
    # 同时运行中的作业数准入上限（0 = 不限制）。超限时提交立即拒绝（429），
    # 避免大量作业堆积在内存中把连接池/事件循环拖垮。
    bulk_max_running_jobs: int = 50
    # 后台慢任务看门狗：扫描间隔与超时宽限（秒）。作业超过运行时限 + 宽限仍存活时告警并标记。
    bulk_watchdog_interval_seconds: int = 30
    bulk_watchdog_grace_seconds: int = 60

    # --- 调度器 ---
    # APScheduler 单 job 并发实例上限；同一 job 不重叠执行（overlap 由业务层再判定）。
    scheduler_max_instances: int = 1
    # 连续错过的触发点只补执行一次，避免停机恢复后瞬间补跑多次。
    scheduler_coalesce: bool = True
    # 允许的 misfire 宽限（秒）；超过该时间的触发点直接跳过并记日志。
    scheduler_misfire_grace_seconds: int = 60
    # overlap_policy=queue 时等待前一次执行结束的最长时间（秒，0=无限等待）。
    # 前一次执行卡死时，排队触发不能永久占用 APScheduler 执行槽。
    scheduler_overlap_queue_timeout_seconds: int = 3600

    # --- SFTP ---
    # 单文件上传/下载大小上限（字节）。上传按流式累计校验，不依赖 Content-Length。
    sftp_max_upload_bytes: int = 10 * 1024 * 1024
    sftp_max_download_bytes: int = 20 * 1024 * 1024

    # --- 历史数据保留（0 = 不清理该项）---
    # 作业/审计这类只增不减的表必须有上限，否则长期运行会拖慢查询并占满磁盘。
    retention_job_days: int = 30
    retention_job_max_rows: int = 200_000
    retention_audit_days: int = 180
    retention_audit_max_rows: int = 1_000_000
    # 维护任务扫描间隔（小时）
    retention_cleanup_interval_hours: int = 24

    # --- 终端录制目录磁盘配额（字节，0 = 不限制）---
    # 录制文件按 mtime 从旧到新清理，直到目录体积回落到配额以内。
    terminal_recordings_quota_bytes: int = 10 * 1024 * 1024 * 1024

    # --- Webhook ---
    webhook_timeout_seconds: int = 10
    webhook_max_response_bytes: int = 10 * 1024  # 10 KB
    webhook_retry_max: int = 3

    # --- CORS（默认不开启跨域，仅允许同源 SPA）---
    cors_origins: tuple[str, ...] = ()

    # --- HTTP ---
    enable_api_docs: bool = False  # 生产默认关闭 /docs、/redoc、/openapi.json
    http_max_body_bytes: int = 100 * 1024 * 1024  # 100 MB
    # 请求体单次读取超时：防慢速攻击（slowloris）长期占用连接
    http_body_read_timeout_seconds: int = 30
    ws_max_message_bytes: int = 1 * 1024 * 1024  # 1 MB
    login_rate_limit_per_ip_per_minute: int = 5

    # --- 分页硬上限（防一次拉取超大列表） ---
    max_list_limit: int = 500


# ---------------------------------------------------------------------------
# 加载 + 校验
# ---------------------------------------------------------------------------


def _getenv(name: str, default: str | None = None) -> str:
    val = os.environ.get(name, default if default is not None else "")
    return val.strip() if isinstance(val, str) else val


def _getenv_bool(name: str, default: bool = False) -> bool:
    raw = _getenv(name).lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    if not raw:
        return default
    raise ValueError(f"{name} must be a boolean (true/false/1/0), got '{raw}'")


def _getenv_int(name: str, default: int) -> int:
    raw = _getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got '{raw}'") from exc


def _parse_master_key(name: str = "MASTER_KEY") -> bytes:
    """Base64 解码 MASTER_KEY，必须恰好 32 字节。"""
    raw = _getenv(name)
    if not raw:
        raise ValueError(f"{name} is required")
    try:
        key = base64.b64decode(raw)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"{name} is not valid Base64") from exc
    if len(key) != 32:
        raise ValueError(f"{name} must decode to exactly 32 bytes (got {len(key)})")
    return key


def _parse_cors_origins(name: str = "CORS_ORIGINS") -> tuple[str, ...]:
    raw = _getenv(name)
    if not raw:
        # 默认不返回任何 CORS 头：前端与 API 同源部署，无需跨域
        return ()
    if raw == "*":
        return ("*",)
    return tuple(o.strip() for o in raw.split(",") if o.strip())


# 分页硬上限常量（DEF-04）：所有列表端点统一引用，避免一次性拉取超大列表
MAX_LIST_LIMIT = 500


def load_settings() -> Settings:
    """加载并校验全部配置。配置错误立即抛出 ValueError。"""

    postgres_dsn = _getenv("POSTGRES_DSN")
    if not postgres_dsn:
        raise ValueError("POSTGRES_DSN is required")
    if not postgres_dsn.startswith("postgresql://") and not postgres_dsn.startswith("postgres://"):
        raise ValueError("POSTGRES_DSN must start with 'postgresql://' or 'postgres://'")

    jwt_secret = _getenv("JWT_SECRET")
    if len(jwt_secret) < 16:
        raise ValueError("JWT_SECRET must be at least 16 characters")

    master_key = _parse_master_key("MASTER_KEY")

    role_raw = _getenv("APP_ROLE", "all")
    try:
        app_role = AppRole(role_raw)
    except ValueError as exc:
        raise ValueError(f"APP_ROLE must be one of [web, scheduler, all], got '{role_raw}'") from exc

    log_level = _getenv("LOG_LEVEL", "INFO").upper()
    valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    if log_level not in valid_levels:
        raise ValueError(f"LOG_LEVEL must be one of {sorted(valid_levels)}, got '{log_level}'")

    known_hosts = _getenv("SSH_KNOWN_HOSTS")
    if known_hosts and not Path(known_hosts).is_file():
        # 不致命，但记录警告由调用方决定
        pass

    cors_origins = _parse_cors_origins()

    settings = Settings(
        app_role=app_role,
        log_level=log_level,
        postgres_dsn=postgres_dsn,
        db_pool_min=_getenv_int("DB_POOL_MIN", 2),
        db_pool_max=_getenv_int("DB_POOL_MAX", 20),
        db_statement_timeout_ms=_getenv_int("DB_STATEMENT_TIMEOUT_MS", 30_000),
        master_key=master_key,
        jwt_secret=jwt_secret,
        jwt_access_expire_minutes=_getenv_int("JWT_ACCESS_EXPIRE_MINUTES", 15),
        jwt_refresh_expire_days=_getenv_int("JWT_REFRESH_EXPIRE_DAYS", 7),
        ssh_known_hosts=known_hosts,
        allow_insecure_host_key=_getenv_bool("ALLOW_INSECURE_HOST_KEY", False),
        ssh_connect_timeout_seconds=_getenv_int("SSH_CONNECT_TIMEOUT", 15),
        ssh_command_timeout_seconds=_getenv_int("SSH_COMMAND_TIMEOUT", 300),
        ssh_idle_eviction_seconds=_getenv_int("SSH_IDLE_EVICTION", 300),
        ssh_pool_max_connections=_getenv_int("SSH_POOL_MAX_CONNECTIONS", 256),
        ssh_exec_output_limit_bytes=_getenv_int("SSH_EXEC_OUTPUT_LIMIT_BYTES", 10 * 1024 * 1024),
        telnet_allowed_globally=_getenv_bool("TELNET_ALLOWED_GLOBALLY", False),
        terminal_buffer_bytes=_getenv_int("TERMINAL_BUFFER_BYTES", 2 * 1024 * 1024),
        terminal_detached_ttl_seconds=_getenv_int("TERMINAL_DETACHED_TTL", 1800),
        terminal_recordings_dir=_getenv("TERMINAL_RECORDINGS_DIR", "storage/recordings"),
        terminal_record_input=_getenv_bool("TERMINAL_RECORD_INPUT", False),
        terminal_max_sessions_per_user=_getenv_int("TERMINAL_MAX_SESSIONS_PER_USER", 10),
        terminal_max_sessions_total=_getenv_int("TERMINAL_MAX_SESSIONS_TOTAL", 100),
        bulk_max_concurrency=_getenv_int("BULK_MAX_CONCURRENCY", 20),
        bulk_target_preview_limit=_getenv_int("BULK_TARGET_PREVIEW_LIMIT", 500),
        bulk_job_max_runtime_seconds=_getenv_int("BULK_JOB_MAX_RUNTIME_SECONDS", 3600),
        bulk_max_running_jobs=_getenv_int("BULK_MAX_RUNNING_JOBS", 50),
        bulk_watchdog_interval_seconds=_getenv_int("BULK_WATCHDOG_INTERVAL_SECONDS", 30),
        bulk_watchdog_grace_seconds=_getenv_int("BULK_WATCHDOG_GRACE_SECONDS", 60),
        scheduler_max_instances=_getenv_int("SCHEDULER_MAX_INSTANCES", 1),
        scheduler_coalesce=_getenv_bool("SCHEDULER_COALESCE", True),
        scheduler_misfire_grace_seconds=_getenv_int("SCHEDULER_MISFIRE_GRACE_SECONDS", 60),
        scheduler_overlap_queue_timeout_seconds=_getenv_int("SCHEDULER_OVERLAP_QUEUE_TIMEOUT_SECONDS", 3600),
        sftp_max_upload_bytes=_getenv_int("SFTP_MAX_UPLOAD_BYTES", 10 * 1024 * 1024),
        sftp_max_download_bytes=_getenv_int("SFTP_MAX_DOWNLOAD_BYTES", 20 * 1024 * 1024),
        retention_job_days=_getenv_int("RETENTION_JOB_DAYS", 30),
        retention_job_max_rows=_getenv_int("RETENTION_JOB_MAX_ROWS", 200_000),
        retention_audit_days=_getenv_int("RETENTION_AUDIT_DAYS", 180),
        retention_audit_max_rows=_getenv_int("RETENTION_AUDIT_MAX_ROWS", 1_000_000),
        retention_cleanup_interval_hours=_getenv_int("RETENTION_CLEANUP_INTERVAL_HOURS", 24),
        terminal_recordings_quota_bytes=_getenv_int("TERMINAL_RECORDINGS_QUOTA_BYTES", 10 * 1024 * 1024 * 1024),
        webhook_timeout_seconds=_getenv_int("WEBHOOK_TIMEOUT", 10),
        cors_origins=cors_origins,
        enable_api_docs=_getenv_bool("ENABLE_API_DOCS", False),
        http_max_body_bytes=_getenv_int("HTTP_MAX_BODY_BYTES", 100 * 1024 * 1024),
        http_body_read_timeout_seconds=_getenv_int("HTTP_BODY_READ_TIMEOUT_SECONDS", 30),
        ws_max_message_bytes=_getenv_int("WS_MAX_MESSAGE_BYTES", 1 * 1024 * 1024),
        login_rate_limit_per_ip_per_minute=_getenv_int("LOGIN_RATE_LIMIT_PER_IP_PER_MINUTE", 5),
    )
    _validate_settings(settings)
    return settings


def _validate_settings(settings: Settings) -> None:
    """校验数值型配置的取值范围，配置错误立即失败（fail fast）。

    允许 0 的字段显式标注为 non-negative；其余必须为正。
    负数/零值如果放任启动，会在运行期表现为忙轮询、除零或资源保护失效。
    """

    def _positive(name: str, value: int) -> None:
        if value <= 0:
            raise ValueError(f"{name} must be > 0, got {value}")

    def _non_negative(name: str, value: int) -> None:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value}")

    _positive("DB_POOL_MIN", settings.db_pool_min)
    _positive("DB_POOL_MAX", settings.db_pool_max)
    if settings.db_pool_max < settings.db_pool_min:
        raise ValueError(f"DB_POOL_MAX ({settings.db_pool_max}) must be >= DB_POOL_MIN ({settings.db_pool_min})")
    _non_negative("DB_STATEMENT_TIMEOUT_MS", settings.db_statement_timeout_ms)

    _positive("JWT_ACCESS_EXPIRE_MINUTES", settings.jwt_access_expire_minutes)
    _positive("JWT_REFRESH_EXPIRE_DAYS", settings.jwt_refresh_expire_days)

    _positive("SSH_CONNECT_TIMEOUT", settings.ssh_connect_timeout_seconds)
    _positive("SSH_COMMAND_TIMEOUT", settings.ssh_command_timeout_seconds)
    _positive("SSH_IDLE_EVICTION", settings.ssh_idle_eviction_seconds)
    _positive("SSH_POOL_MAX_CONNECTIONS", settings.ssh_pool_max_connections)
    _positive("SSH_EXEC_OUTPUT_LIMIT_BYTES", settings.ssh_exec_output_limit_bytes)

    _positive("TERMINAL_BUFFER_BYTES", settings.terminal_buffer_bytes)
    _non_negative("TERMINAL_DETACHED_TTL", settings.terminal_detached_ttl_seconds)
    _positive("TERMINAL_MAX_SESSIONS_PER_USER", settings.terminal_max_sessions_per_user)
    _non_negative("TERMINAL_MAX_SESSIONS_TOTAL", settings.terminal_max_sessions_total)

    _positive("BULK_MAX_CONCURRENCY", settings.bulk_max_concurrency)
    _positive("BULK_TARGET_PREVIEW_LIMIT", settings.bulk_target_preview_limit)
    _non_negative("BULK_JOB_MAX_RUNTIME_SECONDS", settings.bulk_job_max_runtime_seconds)
    _non_negative("BULK_MAX_RUNNING_JOBS", settings.bulk_max_running_jobs)
    _positive("BULK_WATCHDOG_INTERVAL_SECONDS", settings.bulk_watchdog_interval_seconds)
    _non_negative("BULK_WATCHDOG_GRACE_SECONDS", settings.bulk_watchdog_grace_seconds)

    _positive("SCHEDULER_MAX_INSTANCES", settings.scheduler_max_instances)
    _non_negative("SCHEDULER_MISFIRE_GRACE_SECONDS", settings.scheduler_misfire_grace_seconds)
    _non_negative("SCHEDULER_OVERLAP_QUEUE_TIMEOUT_SECONDS", settings.scheduler_overlap_queue_timeout_seconds)

    _positive("SFTP_MAX_UPLOAD_BYTES", settings.sftp_max_upload_bytes)
    _positive("SFTP_MAX_DOWNLOAD_BYTES", settings.sftp_max_download_bytes)

    _non_negative("RETENTION_JOB_DAYS", settings.retention_job_days)
    _non_negative("RETENTION_JOB_MAX_ROWS", settings.retention_job_max_rows)
    _non_negative("RETENTION_AUDIT_DAYS", settings.retention_audit_days)
    _non_negative("RETENTION_AUDIT_MAX_ROWS", settings.retention_audit_max_rows)
    _positive("RETENTION_CLEANUP_INTERVAL_HOURS", settings.retention_cleanup_interval_hours)
    _non_negative("TERMINAL_RECORDINGS_QUOTA_BYTES", settings.terminal_recordings_quota_bytes)

    _positive("WEBHOOK_TIMEOUT", settings.webhook_timeout_seconds)
    _positive("HTTP_MAX_BODY_BYTES", settings.http_max_body_bytes)
    _positive("HTTP_BODY_READ_TIMEOUT_SECONDS", settings.http_body_read_timeout_seconds)
    _positive("WS_MAX_MESSAGE_BYTES", settings.ws_max_message_bytes)
    _non_negative("LOGIN_RATE_LIMIT_PER_IP_PER_MINUTE", settings.login_rate_limit_per_ip_per_minute)


# ---------------------------------------------------------------------------
# 全局单例（启动时加载一次）
# ---------------------------------------------------------------------------

_settings: Settings | None = None


def get_settings() -> Settings:
    """获取全局配置。若尚未加载则尝试从环境变量加载；失败抛异常。"""
    global _settings
    if _settings is None:
        _settings = load_settings()
    return _settings


def reset_settings_for_testing() -> None:
    """测试用：重置全局配置，允许重新加载。"""
    global _settings
    _settings = None


# ---------------------------------------------------------------------------
# 密码学常量
# ---------------------------------------------------------------------------

AES_GCM_NONCE_SIZE: Final[int] = 12  # 12 字节 nonce
AES_GCM_KEY_SIZE: Final[int] = 32  # 256 bit
ARGON2ID_MEM_COST_KIB: Final[int] = 65536  # 64 MiB
ARGON2ID_TIME_COST: Final[int] = 3  # 3 iterations
ARGON2ID_PARALLELISM: Final[int] = 4
ARGON2ID_HASH_LEN: Final[int] = 32


# ---------------------------------------------------------------------------
# DSN 格式校验（前置检查，asyncpg 最终负责解析）
# ---------------------------------------------------------------------------

_DSN_RE: Final[re.Pattern[str]] = re.compile(
    r"^postgres(?:ql)?://[^:@]+(?::[^@]+)?@[^:/\s]+(?::\d+)?(?:/[^?]+)?(?:\?.*)?$"
)


def looks_like_postgres_dsn(dsn: str) -> bool:
    """启发式校验 DSN 格式。"""
    return bool(_DSN_RE.match(dsn))
