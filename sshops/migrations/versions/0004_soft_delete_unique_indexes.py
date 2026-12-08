"""将 users/script_library 的全量唯一约束改为部分唯一索引（软删除友好）

问题：users.username / users.email / script_library.name 为全量 UNIQUE 约束，
而删除操作为软删除（deleted_at = NOW()）。已删除行仍占用名称，导致同名重建
触发唯一冲突并返回 500。

修复：删除全量唯一约束，改用部分唯一索引 `WHERE deleted_at IS NULL`，
允许多个已删除行共享同名，但活动行仍保持唯一。

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # users.username
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_username_key")
    op.execute("CREATE UNIQUE INDEX uq_users_username_active ON users (username) WHERE deleted_at IS NULL")
    # users.email
    op.execute("ALTER TABLE users DROP CONSTRAINT IF EXISTS users_email_key")
    op.execute(
        "CREATE UNIQUE INDEX uq_users_email_active ON users (email) WHERE deleted_at IS NULL AND email IS NOT NULL"
    )
    # script_library.name
    op.execute("ALTER TABLE script_library DROP CONSTRAINT IF EXISTS script_library_name_key")
    op.execute("CREATE UNIQUE INDEX uq_script_library_name_active ON script_library (name) WHERE deleted_at IS NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_script_library_name_active")
    op.execute("ALTER TABLE script_library ADD CONSTRAINT script_library_name_key UNIQUE (name)")

    op.execute("DROP INDEX IF EXISTS uq_users_email_active")
    op.execute("ALTER TABLE users ADD CONSTRAINT users_email_key UNIQUE (email)")

    op.execute("DROP INDEX IF EXISTS uq_users_username_active")
    op.execute("ALTER TABLE users ADD CONSTRAINT users_username_key UNIQUE (username)")
