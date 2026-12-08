"""assets 端点唯一约束（软删除感知）

问题：assets 表此前没有任何唯一约束，同一 host:port 可以被重复录入。
批量执行按资产展开，重复资产会导致同一台主机被重复执行命令，
计数与审计结果都会失真（对标 Ansible inventory 的 host 唯一语义）。

约束：活跃资产（deleted_at IS NULL）的 (hostname 或 ip, port) 组合唯一。
- 使用表达式索引，空主机名回退到 ip；
- 软删除行不参与唯一性，允许"删除后重新录入"；
- 若历史库存在重复端点，升级会失败。升级前先执行：
    SELECT lower(coalesce(nullif(hostname,''), host(ip))), port, count(*)
    FROM assets WHERE deleted_at IS NULL
    GROUP BY 1, 2 HAVING count(*) > 1;
  人工合并重复资产后再执行迁移（不自动删除用户数据）。

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_assets_endpoint_active
        ON assets (lower(coalesce(nullif(hostname, ''), host(ip))), port)
        WHERE deleted_at IS NULL
          AND coalesce(nullif(hostname, ''), host(ip)) IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_assets_endpoint_active")
