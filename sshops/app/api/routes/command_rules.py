"""Command Rules API 路由 —— 规则 CRUD + 规则评估测试。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from ...schemas.commands import (
    CommandRuleCreate,
    CommandRuleResponse,
    CommandRuleUpdate,
)
from ...services import command_engine
from ...services.auth import assert_any_permission, assert_permission
from .. import deps

logger = __import__("logging").getLogger("sshops.api.command_rules")

router = APIRouter(prefix="/api/command-rules", tags=["command_rules"])


@router.get("")
async def list_rules(
    scope: str | None = None,
    enabled_only: bool = False,
    limit: int = 100,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import command_rules as rule_repo

    await assert_any_permission(current_user["user_id"], "rule_view", "config_change")
    rows = await rule_repo.list_command_rules(
        scope=scope,
        enabled_only=enabled_only,
        limit=limit,
        offset=offset,
    )
    return [dict(row) for row in rows]


@router.post("", response_model=CommandRuleResponse)
async def create_rule(
    request: Request,
    body: CommandRuleCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "config_change")

    # 先校验正则 + ReDoS 风险
    command_engine.validate_regex_pattern(body.pattern)

    from ...repositories import command_rules as rule_repo

    return await rule_repo.create_command_rule(
        name=body.name,
        action=body.action.value,
        pattern=body.pattern,
        description=body.description,
        scope=body.scope.value,
        enabled=body.enabled,
        created_by_id=current_user["user_id"],
    )


@router.get("/{rule_id}", response_model=CommandRuleResponse)
async def get_rule(
    rule_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...exceptions import NotFoundException
    from ...repositories import command_rules as rule_repo

    await assert_any_permission(current_user["user_id"], "rule_view", "config_change")
    row = await rule_repo.get_command_rule(rule_id)
    if row is None:
        raise NotFoundException("command_rule", rule_id)
    return row


@router.patch("/{rule_id}", response_model=CommandRuleResponse)
async def update_rule(
    request: Request,
    rule_id: int,
    body: CommandRuleUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "config_change")

    kwargs = body.model_dump(exclude_unset=True)
    # 如果 pattern 变更了，重新校验
    if "pattern" in kwargs:
        command_engine.validate_regex_pattern(kwargs["pattern"])

    # Enum → str
    for k in ("action", "scope"):
        if k in kwargs and hasattr(kwargs[k], "value"):
            kwargs[k] = kwargs[k].value

    from ...repositories import command_rules as rule_repo

    return await rule_repo.update_command_rule(rule_id, **kwargs)


@router.delete("/{rule_id}", status_code=204)
async def delete_rule(
    request: Request,
    rule_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> None:
    await assert_permission(current_user["user_id"], "config_change")
    from ...repositories import command_rules as rule_repo

    # 真实删除（而非仅置 enabled=false）。command_logs.risk_rule_id 为 ON DELETE SET NULL，
    # 历史审计记录的 risk_action 文本仍保留，不影响审计完整性。
    await rule_repo.delete_command_rule(rule_id)


@router.post("/test")
async def test_rule(
    body: dict[str, Any],
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    """即时测试一条命令字符串在指定 scope 下的规则命中情况（dry-run）。"""
    # DEF-02：与 list/get 端点统一权限，避免任意已认证用户枚举规则库
    await assert_any_permission(current_user["user_id"], "rule_view", "config_change")

    # DEF-05：scope 校验与创建端点统一（RuleScope 仅接受 all/bulk/terminal）
    # 非法值返回 422 Unprocessable Entity（与 Pydantic 校验失败状态码一致）
    from fastapi import HTTPException

    from ...schemas.commands import RuleScope

    command = body.get("command", "")
    scope = body.get("scope", "bulk")
    try:
        RuleScope(scope)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"scope 必须是 all/bulk/terminal 之一，当前为 {scope!r}",
        ) from exc

    hit = await command_engine.evaluate_command(command, scope)
    return {
        "matched": hit is not None,
        "action": hit.action if hit else None,
        "rule_id": hit.rule_id if hit else None,
        "rule_name": hit.rule_name if hit else None,
    }
