"""job_executions 增加 executor_role：多进程部署按角色对账

web / scheduler 拆分部署时两个进程都会创建执行记录。启动对账若不加区分，
会把另一进程正在执行的作业误标为 interrupted 并把目标置 skipped。
记录创建者角色后，各进程只对账本角色遗留的 pending/running 行。
单实例 APP_ROLE=all 仍然对账全部行。

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE job_executions ADD COLUMN IF NOT EXISTS executor_role TEXT")
    op.execute("CREATE INDEX IF NOT EXISTS idx_job_executions_executor_role ON job_executions (executor_role)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_job_executions_executor_role")
    op.execute("ALTER TABLE job_executions DROP COLUMN IF EXISTS executor_role")
