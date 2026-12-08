"""Pydantic 基础模型：兼容 asyncpg.Record。

asyncpg 返回的 Record 是序列类型，FastAPI/Pydantic 直接校验时会把字段当成
“按位置取值”而报 missing。这里在 before validator 中统一转成 dict。
"""

from __future__ import annotations

from typing import Any

import asyncpg
from pydantic import BaseModel, ConfigDict, model_validator


class RecordModel(BaseModel):
    """所有 API Schema 的基类，兼容 Record 与普通 dict。"""

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="before")
    @classmethod
    def _record_to_mapping(cls, data: Any) -> Any:
        if isinstance(data, asyncpg.Record):
            return dict(data)
        if isinstance(data, (list, tuple)) and not isinstance(data, (str, bytes)):
            converted = [dict(item) if isinstance(item, asyncpg.Record) else item for item in data]
            return converted
        return data
