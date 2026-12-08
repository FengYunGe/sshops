#!/usr/bin/env python3
"""create_admin CLI —— 创建初始管理员账号。

必须提供 --username 和 --password。可选 --email --full-name。

在生产环境首次部署时必须执行此脚本；代码中不预置默认管理员。

用法：
    python scripts/create_admin.py --username admin --password "StrongPass123"
    python scripts/create_admin.py -u admin -p "StrongPass123" -e admin@example.com
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 让脚本可以 import app 包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def create_admin(args: argparse.Namespace) -> None:
    # 延迟 import，避免启动时触发完整 FastAPI 初始化
    from app.config import load_settings  # noqa: E402
    from app.db.pool import close_pool, create_pool  # noqa: E402
    from app.logging_config import configure_logging  # noqa: E402
    from app.repositories import audit_logs as audit_repo  # noqa: E402
    from app.repositories import users as users_repo  # noqa: E402
    from app.services.auth import hash_password  # noqa: E402

    # 加载配置（从环境变量）
    try:
        settings = load_settings()
    except ValueError as exc:
        print(f"❌ 配置错误: {exc}", file=sys.stderr)
        sys.exit(1)

    configure_logging(settings.log_level)

    await create_pool()

    try:
        # 检查用户名是否已存在
        existing = await users_repo.get_user_by_username(args.username)
        if existing is not None:
            print(f"⚠️  用户 '{args.username}' 已存在（id={existing['id']}），跳过。")
            # 如果已存在但不是 admin，补分配 role
            roles = await users_repo.get_user_roles(existing["id"])
            role_names = [r["name"] for r in roles]
            if "super_admin" not in role_names:
                await _assign_super_admin(existing["id"])
                print(f"✅ 已为用户 '{args.username}' 补充 super_admin 角色")
            return

        # 哈希密码
        password_hash = hash_password(args.password)

        # 创建用户
        user = await users_repo.create_user(
            username=args.username,
            password_hash=password_hash,
            email=args.email,
            full_name=args.full_name,
        )

        # 分配 super_admin 角色
        await _assign_super_admin(user["id"])

        # 审计
        await audit_repo.log_event(
            action="bootstrap.admin_create",
            object_type="user",
            object_id=str(user["id"]),
            result="success",
            risk_flags=["bootstrap"],
            detail={"username": args.username},
        )

        print("✅ 管理员创建成功:")
        print(f"   ID:    {user['id']}")
        print(f"   用户名: {user['username']}")
        print("   角色:   super_admin")
        print("   密码:   (已设置，请妥善保存)")

    finally:
        await close_pool()


async def _assign_super_admin(user_id: int) -> None:
    """确保用户有 super_admin 角色（若不存在则创建）。"""
    from app.db.pool import get_pool  # noqa: E402

    pool = get_pool()
    async with pool.acquire() as conn:
        # 确保 role 存在
        role = await conn.fetchrow("SELECT id FROM roles WHERE name = 'super_admin' AND deleted_at IS NULL")
        if role is None:
            role = await conn.fetchrow(
                """
                INSERT INTO roles (name, description, is_system)
                VALUES ('super_admin', '超级管理员，拥有全部权限', TRUE)
                RETURNING id
                """
            )

        # 确保用户有这个角色
        await conn.execute(
            """
            INSERT INTO user_roles (user_id, role_id)
            VALUES ($1, $2)
            ON CONFLICT (user_id, role_id) DO NOTHING
            """,
            user_id,
            role["id"],
        )

        # 给 super_admin 授予所有操作权限（asset_group_id=NULL 表示通配）
        operations = [
            "terminal",
            "bulk_command",
            "bulk_script",
            "script_manage",
            "schedule_manage",
            "asset_manage",
            "credential_manage",
            "audit_view",
            "user_manage",
            "read_only_command",
            "config_change",
            "asset_view",
            "group_view",
            "group_manage",
            "script_view",
            "rule_view",
            "schedule_view",
            "job_view",
        ]
        for op in operations:
            await conn.execute(
                """
                INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
                VALUES ($1, NULL, $2)
                ON CONFLICT (role_id, asset_group_id, operation_type) DO NOTHING
                """,
                role["id"],
                op,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="创建 SSHops 初始管理员")
    parser.add_argument("-u", "--username", required=True, help="管理员用户名")
    parser.add_argument("-p", "--password", required=True, help="管理员密码（至少 8 字符）")
    parser.add_argument("-e", "--email", default=None, help="邮箱（可选）")
    parser.add_argument("-n", "--full-name", default=None, help="全名（可选）")
    args = parser.parse_args()

    if len(args.password) < 8:
        print("❌ 密码至少 8 字符", file=sys.stderr)
        sys.exit(1)

    import asyncio  # noqa: E402

    asyncio.run(create_admin(args))


if __name__ == "__main__":
    main()
