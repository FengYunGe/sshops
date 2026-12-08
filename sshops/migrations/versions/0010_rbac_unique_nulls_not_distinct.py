"""修复 RBAC 授权表 NULL 资产组重复行

`role_asset_group_permissions` 原唯一约束 `(role_id, asset_group_id, operation_type)`
对 `asset_group_id IS NULL`（全局授权）无效（NULL 互不相等），历史初始化重复执行
导致 super_admin 的 10 个全局权限各有 2 条重复记录。

本迁移去重并改用 `UNIQUE NULLS NOT DISTINCT`（PostgreSQL 15+），使全局授权
也受唯一约束保护。

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM role_asset_group_permissions a
        USING role_asset_group_permissions b
        WHERE a.id > b.id
          AND a.role_id = b.role_id
          AND a.operation_type = b.operation_type
          AND a.asset_group_id IS NOT DISTINCT FROM b.asset_group_id
        """
    )
    op.execute(
        "ALTER TABLE role_asset_group_permissions "
        "DROP CONSTRAINT IF EXISTS role_asset_group_permissions_role_id_asset_group_id_operati_key"
    )
    op.execute(
        """
        ALTER TABLE role_asset_group_permissions
        ADD CONSTRAINT uq_ragp_role_group_op
        UNIQUE NULLS NOT DISTINCT (role_id, asset_group_id, operation_type)
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE role_asset_group_permissions DROP CONSTRAINT IF EXISTS uq_ragp_role_group_op")
    op.execute(
        "ALTER TABLE role_asset_group_permissions "
        "ADD CONSTRAINT role_asset_group_permissions_role_id_asset_group_id_operati_key "
        "UNIQUE (role_id, asset_group_id, operation_type)"
    )
