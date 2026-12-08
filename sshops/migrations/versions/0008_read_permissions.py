"""新增读权限并写入系统角色矩阵

第八轮复测发现读侧完全缺少对象级授权：任何已认证用户（含 roles=[]）都能读取
资产、脚本正文、定时任务命令、命令历史、命令规则与资产组。

本迁移新增读权限项，并按最小权限授予系统角色：
- super_admin  → 全部读权限
- asset_admin  → asset_view, group_view
- operator     → asset_view, group_view, script_view, job_view
- auditor      → job_view（配合已有 audit_view 可审计全量作业；无脚本/资产读权限）

写权限不变；无角色用户不获得任何读权限，读端点统一返回 403。

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
        SELECT r.id, NULL, p.op
        FROM roles r
        JOIN (
            VALUES
                ('super_admin', 'asset_view'),
                ('super_admin', 'group_view'),
                ('super_admin', 'script_view'),
                ('super_admin', 'rule_view'),
                ('super_admin', 'schedule_view'),
                ('super_admin', 'job_view'),
                ('asset_admin', 'asset_view'),
                ('asset_admin', 'group_view'),
                ('operator',    'asset_view'),
                ('operator',    'group_view'),
                ('operator',    'script_view'),
                ('operator',    'job_view'),
                ('auditor',     'job_view')
        ) AS p(role_name, op) ON p.role_name = r.name
        WHERE r.is_system = TRUE
        ON CONFLICT (role_id, asset_group_id, operation_type) DO NOTHING;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DELETE FROM role_asset_group_permissions
        WHERE asset_group_id IS NULL
          AND operation_type IN ('asset_view','group_view','script_view','rule_view','schedule_view','job_view')
        """
    )
