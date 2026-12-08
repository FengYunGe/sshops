"""JSON 结构化日志配置 - 标准库 logging + 自定义 JSON formatter。

不引入 structlog 等额外运行时依赖。每条日志携带 trace_id（可用时）。
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

# ---------------------------------------------------------------------------
# JSON Formatter
# ---------------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """将 LogRecord 序列化为单行 JSON。"""

    reserved = {
        "name",
        "msg",
        "args",
        "created",
        "relativeCreated",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "pathname",
        "filename",
        "module",
        "thread",
        "threadName",
        "process",
        "processName",
    }

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat()

        entry: dict[str, Any] = {
            "timestamp": ts,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }

        # 附加字段（从 extra= 传入）
        for key, value in record.__dict__.items():
            if key in self.reserved or key.startswith("_"):
                continue
            entry[key] = value

        # 异常信息
        if record.exc_info is not None:
            entry["exception"] = self.formatException(record.exc_info)

        # 清理不可 JSON 序列化的对象
        _sanitize(entry)

        return json.dumps(entry, ensure_ascii=False, default=str)


def _sanitize(obj: Any) -> None:
    """递归处理，把 bytes 转 hex，不可 JSON 序列化的对象换 repr。"""
    if isinstance(obj, dict):
        for key, value in list(obj.items()):
            if isinstance(value, bytes):
                obj[key] = value.hex()
            else:
                _sanitize(value)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, bytes):
                obj[i] = item.hex()
            else:
                _sanitize(item)


# ---------------------------------------------------------------------------
# 配置入口
# ---------------------------------------------------------------------------

_CONFIGURED = False


def configure_logging(level: str = "INFO") -> None:
    """一次性配置根 logger。幂等。"""
    global _CONFIGURED
    if _CONFIGURED:
        return

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # 清理已有 handler
    for h in list(root.handlers):
        root.removeHandler(h)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)

    # 降低第三方包噪声
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    _CONFIGURED = True


def reset_logging_for_testing() -> None:
    """测试用：重置日志配置。"""
    global _CONFIGURED
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(logging.StreamHandler(sys.stdout))
    _CONFIGURED = False


# ---------------------------------------------------------------------------
# 便捷 logger 获取
# ---------------------------------------------------------------------------


def get_logger(name: str) -> logging.Logger:
    """获取模块 logger。"""
    return logging.getLogger(name)


# ---------------------------------------------------------------------------
# 敏感字段脱敏工具
# ---------------------------------------------------------------------------

_SENSITIVE_KEY_PATTERNS = (
    "password",
    "passwd",
    "secret",
    "token",
    "key",
    "private_key",
    "master_key",
    "refresh_token",
    "authorization",
)


def redact_sensitive(obj: Any) -> Any:
    """递归脱敏。字典 key 命中敏感模式时值替换为 ***。"""
    if isinstance(obj, dict):
        result: dict[str, Any] = {}
        for k, v in obj.items():
            if any(s in k.lower() for s in _SENSITIVE_KEY_PATTERNS):
                result[k] = "***"
            else:
                result[k] = redact_sensitive(v)
        return result
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    if isinstance(obj, str) and len(obj) > 2000:
        return obj[:2000] + "...(truncated)"
    return obj
