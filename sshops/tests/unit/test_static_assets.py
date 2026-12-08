"""Web UI 静态资源与健康检查的 ASGI 级测试（不触发 lifespan，不依赖数据库）。"""

from __future__ import annotations

import httpx
import pytest

from app.main import app


async def _get(path: str, cookie: str | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    headers = {"Cookie": cookie} if cookie else {}
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path, headers=headers)


async def test_health_live() -> None:
    resp = await _get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


async def test_ui_index_served() -> None:
    resp = await _get("/ui")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "SSHops" in resp.text


async def test_ui_theme_is_server_rendered_from_cookie() -> None:
    """主题 Cookie 必须在首个 HTML 字节生效；非法值回退深色且不得被反射。"""
    default = await _get("/ui")
    assert 'data-theme="dark"' in default.text
    assert default.headers.get("vary") == "Cookie"

    light = await _get("/ui", cookie="sshops_theme=light")
    assert 'data-theme="light"' in light.text

    dark = await _get("/ui", cookie="sshops_theme=dark")
    assert 'data-theme="dark"' in dark.text

    invalid = await _get("/ui", cookie="sshops_theme=<script>alert(1)</script>")
    assert 'data-theme="dark"' in invalid.text
    assert "<script>alert(1)</script>" not in invalid.text


async def test_static_app_js_served() -> None:
    resp = await _get("/static/js/app.js")
    assert resp.status_code == 200
    assert "javascript" in resp.headers["content-type"]


@pytest.mark.parametrize(
    "path",
    [
        "/static/css/app.css",
        "/static/js/api.js",
        "/static/js/ui.js",
        "/static/js/pages/assets.js",
        "/static/js/pages/credentials.js",
        "/static/js/pages/terminal.js",
        "/static/js/pages/sftp.js",
        "/static/js/pages/rules.js",
        "/static/js/pages/bulk.js",
        "/static/js/pages/scripts.js",
        "/static/js/pages/scheduled.js",
        "/static/js/pages/executions.js",
        "/static/js/pages/audit.js",
        "/static/js/pages/users.js",
        "/static/js/vendor/xterm.js",
        "/static/js/vendor/xterm.css",
        "/static/js/vendor/addon-fit.js",
    ],
)
async def test_static_assets_served(path: str) -> None:
    resp = await _get(path)
    assert resp.status_code == 200
    assert len(resp.content) > 0


async def test_api_docs_disabled_by_default() -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        resp = await _get(path)
        assert resp.status_code == 404, path


async def test_security_headers_and_no_cors_reflection() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health/live", headers={"Origin": "https://evil.example"})

    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers
    csp = resp.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "script-src 'self' 'unsafe-inline'" not in csp
    assert "strict-transport-security" not in resp.headers
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cross-origin-opener-policy"] == "same-origin"
    assert resp.headers["cross-origin-resource-policy"] == "same-origin"
    assert resp.headers["x-content-type-options"] == "nosniff"


async def test_frontend_cache_policy() -> None:
    """UI/API 不允许缓存；静态资源必须 revalidate，避免升级后旧 JS 残留。"""
    ui = await _get("/ui")
    assert ui.headers["cache-control"] == "no-store"

    js = await _get("/static/js/app.js")
    assert js.headers["cache-control"] == "no-cache"
