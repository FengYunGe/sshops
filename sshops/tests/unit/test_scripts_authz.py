"""脚本写操作对象级鉴权回归测试（不依赖数据库）。

对应第六轮复测发现：operator 仅凭 `bulk_script` 即可篡改/删除管理员脚本、
新增可执行版本。修复后写操作要求 `script_manage`，且非超管只能管理自己的脚本。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.api.routes import scripts as scripts_route
from app.exceptions import NotFoundException, PermissionDeniedException

_FAKE_REQUEST: Any = None


async def _allow(*_args: Any, **_kwargs: Any) -> None:
    return None


async def test_write_requires_script_manage(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _deny(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionDeniedException("No permission for 'script_manage'")

    monkeypatch.setattr(scripts_route, "assert_permission", _deny)
    with pytest.raises(PermissionDeniedException):
        await scripts_route._authorize_script_write(_FAKE_REQUEST, {"user_id": 5})


async def test_write_missing_script_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _missing(_script_id: int) -> None:
        return None

    monkeypatch.setattr(scripts_route, "assert_permission", _allow)
    monkeypatch.setattr(scripts_route.script_repo, "get_script", _missing)
    with pytest.raises(NotFoundException):
        await scripts_route._authorize_script_write(_FAKE_REQUEST, {"user_id": 5}, 9)


async def test_non_super_cannot_modify_others_script(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get(_script_id: int) -> dict[str, Any]:
        return {"id": 9, "created_by_id": 1}

    async def _not_super(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(scripts_route, "assert_permission", _allow)
    monkeypatch.setattr(scripts_route.script_repo, "get_script", _get)
    monkeypatch.setattr(scripts_route.user_repo, "has_role", _not_super)
    with pytest.raises(PermissionDeniedException):
        await scripts_route._authorize_script_write(_FAKE_REQUEST, {"user_id": 5}, 9)


async def test_non_super_can_modify_own_script(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get(_script_id: int) -> dict[str, Any]:
        return {"id": 9, "created_by_id": 5}

    async def _not_super(*_args: Any, **_kwargs: Any) -> bool:
        return False

    monkeypatch.setattr(scripts_route, "assert_permission", _allow)
    monkeypatch.setattr(scripts_route.script_repo, "get_script", _get)
    monkeypatch.setattr(scripts_route.user_repo, "has_role", _not_super)
    row = await scripts_route._authorize_script_write(_FAKE_REQUEST, {"user_id": 5}, 9)
    assert row is not None
    assert row["created_by_id"] == 5


async def test_super_admin_can_modify_others_script(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get(_script_id: int) -> dict[str, Any]:
        return {"id": 9, "created_by_id": 1}

    async def _is_super(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(scripts_route, "assert_permission", _allow)
    monkeypatch.setattr(scripts_route.script_repo, "get_script", _get)
    monkeypatch.setattr(scripts_route.user_repo, "has_role", _is_super)
    row = await scripts_route._authorize_script_write(_FAKE_REQUEST, {"user_id": 5}, 9)
    assert row is not None
    assert row["created_by_id"] == 1
