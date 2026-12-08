"""新增 group_manage 权限（资产组结构管理）

第九轮复测（9.3）指出 asset_admin 持 asset_manage 可删除他人资产组。
按“资产组结构属管理域”的方案拆分：
- group_manage：创建/删除资产组，仅授予 super_admin；
- asset_manage 仅保留资产本身的增删改；
- group_view 仍可读取组树（含组级授权范围）。

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
        SELECT r.id, NULL, 'group_manage'
        FROM roles r
        WHERE r.name = 'super_admin' AND r.is_system = TRUE
        ON CONFLICT (role_id, asset_group_id, operation_type) DO NOTHING
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_asset_group_permissions
        WHERE operation_type = 'group_manage' AND asset_group_id IS NULL
        """
    )
