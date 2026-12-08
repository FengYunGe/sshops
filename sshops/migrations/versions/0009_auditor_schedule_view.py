"""审计角色补充定时任务只读权限

第八轮整改的读写矩阵要求 auditor 可读取定时任务列表/详情（审计用途），
0008 仅授予其 job_view。本迁移补授 schedule_view，仍不授予任何写权限。

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
        SELECT r.id, NULL, 'schedule_view'
        FROM roles r
        WHERE r.name = 'auditor' AND r.is_system = TRUE
        ON CONFLICT (role_id, asset_group_id, operation_type) DO NOTHING;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_asset_group_permissions p
        USING roles r
        WHERE p.role_id = r.id
          AND r.name = 'auditor'
          AND r.is_system = TRUE
          AND p.asset_group_id IS NULL
          AND p.operation_type = 'schedule_view';
        """
    )
