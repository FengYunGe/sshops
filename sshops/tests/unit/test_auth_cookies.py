"""浏览器 Cookie 会话与 CSRF 校验单元测试。"""

from __future__ import annotations

import time

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request
from starlette.responses import Response

from app.api import deps
from app.services import auth_cookies


def _request(
    method: str = "GET",
    *,
    cookies: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    scheme: str = "http",
    host: str = "testserver",
) -> Request:
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", host.encode())]
    if cookies:
        raw_headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode(), value.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": scheme,
        "path": "/api/test",
        "raw_path": b"/api/test",
        "query_string": b"",
        "root_path": "",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": (host.split(":")[0], 80),
    }
    return Request(scope)


def test_cookie_mode_requested_is_explicit() -> None:
    assert auth_cookies.cookie_mode_requested(_request(headers={"X-Auth-Mode": "cookie"}))
    assert not auth_cookies.cookie_mode_requested(_request())
    assert not auth_cookies.cookie_mode_requested(_request(headers={"X-Auth-Mode": "bearer"}))


def test_set_auth_cookies_flags_and_paths() -> None:
    resp = Response()
    auth_cookies.set_auth_cookies(
        resp,
        _request(),
        {"access_token": "a", "refresh_token": "r", "access_expires_in": 60, "refresh_expires_in": 120},
    )
    parts = resp.headers.getlist("set-cookie")
    access = next(p for p in parts if p.startswith(f"{auth_cookies.COOKIE_ACCESS}="))
    refresh = next(p for p in parts if p.startswith(f"{auth_cookies.COOKIE_REFRESH}="))
    csrf = next(p for p in parts if p.startswith(f"{auth_cookies.COOKIE_CSRF}="))

    assert "HttpOnly" in access and "Path=/" in access and "SameSite=lax" in access
    assert "HttpOnly" in refresh and "Path=/api/auth" in refresh
    assert "HttpOnly" not in csrf and "Path=/" in csrf
    # HTTP 环境不得设置 Secure，否则本地/内网浏览器会丢弃 Cookie
    assert "Secure" not in access


def test_set_auth_cookies_secure_behind_https_proxy() -> None:
    resp = Response()
    auth_cookies.set_auth_cookies(
        resp,
        _request(headers={"X-Forwarded-Proto": "https"}),
        {"access_token": "a", "refresh_token": "r", "access_expires_in": 60, "refresh_expires_in": 120},
    )
    assert all("Secure" in p for p in resp.headers.getlist("set-cookie"))


def test_clear_auth_cookies_expires_all() -> None:
    resp = Response()
    auth_cookies.clear_auth_cookies(resp, _request())
    parts = resp.headers.getlist("set-cookie")
    assert any(p.startswith(f"{auth_cookies.COOKIE_ACCESS}=") and "Max-Age=0" in p for p in parts)
    assert any(p.startswith(f"{auth_cookies.COOKIE_REFRESH}=") and "Max-Age=0" in p for p in parts)
    assert any(p.startswith(f"{auth_cookies.COOKIE_CSRF}=") and "Max-Age=0" in p for p in parts)


def test_csrf_double_submit() -> None:
    ok = _request(
        "POST",
        cookies={auth_cookies.COOKIE_CSRF: "token-1"},
        headers={"X-CSRF-Token": "token-1"},
    )
    bad = _request(
        "POST",
        cookies={auth_cookies.COOKIE_CSRF: "token-1"},
        headers={"X-CSRF-Token": "token-2"},
    )
    missing = _request("POST", cookies={auth_cookies.COOKIE_CSRF: "token-1"})
    assert auth_cookies.csrf_token_matches(ok)
    assert not auth_cookies.csrf_token_matches(bad)
    assert not auth_cookies.csrf_token_matches(missing)


def _patch_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "sub": "7",
        "username": "alice",
        "roles": ["ops"],
        "ver": 0,
        "jti": "jti-1",
        "exp": int(time.time()) + 300,
    }

    monkeypatch.setattr(deps.auth_service, "decode_access_token", lambda token: payload)
    monkeypatch.setattr(
        deps.users_repo,
        "get_user_by_id",
        lambda _uid: _async({"id": 7, "is_active": True, "token_version": 0}),
    )
    monkeypatch.setattr(deps.auth_tokens_repo, "is_access_token_revoked", lambda _jti: _async(False))


async def _async(value: object) -> object:
    return value


@pytest.mark.asyncio
async def test_get_current_user_accepts_cookie_get(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_auth(monkeypatch)
    user = await deps.get_current_user(
        _request(cookies={auth_cookies.COOKIE_ACCESS: "access-cookie"}),
        None,
    )
    assert user["user_id"] == 7
    assert user["auth_mode"] == "cookie"


@pytest.mark.asyncio
async def test_cookie_write_requires_csrf(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_auth(monkeypatch)
    with pytest.raises(HTTPException) as excinfo:
        await deps.get_current_user(
            _request("POST", cookies={auth_cookies.COOKIE_ACCESS: "access-cookie"}),
            None,
        )
    assert excinfo.value.status_code == 403

    user = await deps.get_current_user(
        _request(
            "POST",
            cookies={auth_cookies.COOKIE_ACCESS: "access-cookie", auth_cookies.COOKIE_CSRF: "c"},
            headers={"X-CSRF-Token": "c"},
        ),
        None,
    )
    assert user["auth_mode"] == "cookie"


@pytest.mark.asyncio
async def test_cookie_rejects_cross_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_auth(monkeypatch)
    with pytest.raises(HTTPException) as excinfo:
        await deps.get_current_user(
            _request(
                cookies={auth_cookies.COOKIE_ACCESS: "access-cookie"},
                headers={"Origin": "https://evil.example"},
            ),
            None,
        )
    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_bearer_still_works_without_csrf(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_auth(monkeypatch)
    user = await deps.get_current_user(
        _request("POST"),
        HTTPAuthorizationCredentials(scheme="Bearer", credentials="header-token"),
    )
    assert user["auth_mode"] == "bearer"
