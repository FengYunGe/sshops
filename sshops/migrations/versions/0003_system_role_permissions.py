"""为系统角色补全默认权限

第二轮整改发现：迁移 0001 仅为 super_admin 写入了 role_asset_group_permissions，
导致 auditor / operator / asset_admin 三个系统角色没有任何权限，
其中 auditor 无法读取审计日志（疑似权限配置疏漏）。

本迁移按角色描述补全全局（asset_group_id=NULL）默认权限：
- auditor      → audit_view
- operator     → terminal, bulk_command, bulk_script, read_only_command
- asset_admin  → asset_manage, credential_manage

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
        SELECT r.id, NULL, op.op
        FROM roles r
        CROSS JOIN (
            VALUES
                ('auditor',      'audit_view'),
                ('auditor',      'read_only_command'),
                ('operator',     'terminal'),
                ('operator',     'bulk_command'),
                ('operator',     'bulk_script'),
                ('operator',     'read_only_command'),
                ('asset_admin',  'asset_manage'),
                ('asset_admin',  'credential_manage')
        ) AS op(role_name, op)
        WHERE r.name = op.role_name AND r.is_system = TRUE
        ON CONFLICT (role_id, asset_group_id, operation_type) DO NOTHING;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_asset_group_permissions p
        USING roles r
        WHERE p.role_id = r.id
          AND r.is_system = TRUE
          AND r.name IN ('auditor', 'operator', 'asset_admin')
          AND p.asset_group_id IS NULL
          AND p.operation_type IN (
              'audit_view', 'terminal', 'bulk_command', 'bulk_script',
              'read_only_command', 'asset_manage', 'credential_manage'
          );
        """
    )
