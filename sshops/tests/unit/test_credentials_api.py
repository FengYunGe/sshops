"""凭证 API 回归测试：列表不得因 BYTEA 字段序列化为 500。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.api import deps
from app.main import app


def _row() -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "id": 1,
        "name": "demo",
        "type": "ssh_password",
        "username": "root",
        "description": None,
        "created_at": now,
        "updated_at": now,
        # 真实数据库会返回这两个 BYTEA 字段
        "encrypted_data": b"\x00\x01\x02",
        "nonce": b"\x00" * 12,
    }


@pytest.mark.asyncio
async def test_list_credentials_filters_secret_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.routes import credentials as routes
    from app.repositories import credentials as repo

    async def fake_list(**_: Any) -> list[dict[str, Any]]:
        return [_row()]

    async def allow(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(repo, "list_credentials", fake_list)
    monkeypatch.setattr(routes, "assert_permission", allow)
    app.dependency_overrides[deps.get_current_user] = lambda: {"user_id": 1, "username": "admin"}

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/credentials")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    assert resp.json()[0]["name"] == "demo"
    assert "encrypted_data" not in resp.text
    assert "nonce" not in resp.text


@pytest.mark.asyncio
async def test_logout_rejects_refresh_token_in_query() -> None:
    app.dependency_overrides[deps.get_current_user] = lambda: {"user_id": 1, "username": "admin"}
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/api/auth/logout?refresh_token=leaked")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 400
    assert resp.json()["error_code"] == "INVALID_ARGUMENT"
