"""作业可观测性增强：错误分类、尝试次数与请求幂等键

背景（对标 Ansible 的任务结果语义）：
- 原实现只记录 failed，无法区分"主机不可达"与"命令执行失败"，
  排障与统计会把网络类故障误判为业务失败；
- 重试次数不可见，无法判断失败是首次即失败还是重试耗尽；
- 批量提交缺少幂等保护，客户端超时重试会创建重复作业。

本次变更：
1. job_execution_targets.error_class：
   失败分类（unreachable/auth/host_key/rule/execution/internal/credential/other）。
   unreachable 仍保持 status='failed'，不新增状态，避免破坏既有 UI 与状态机。
2. job_execution_targets.attempts：实际尝试次数（1 表示未重试）。
3. job_executions.unreachable_count：
   不可达目标数，是 failed_count 的子集，不是额外一类；
   四类计数不变式 success+failed+skipped+blocked = total_targets 保持不变。
4. job_executions.idempotency_key + (user_id, idempotency_key) 部分唯一索引：
   同一用户同一 Idempotency-Key 重复提交返回既有作业，不重复执行。

兼容性：全部为可空列或带默认值的新列，旧数据无需回填；历史行的
attempts=0、unreachable_count=0、error_class=NULL，语义为"未记录"。

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE job_execution_targets
            ADD COLUMN IF NOT EXISTS error_class TEXT,
            ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0
        """
    )
    op.execute(
        """
        ALTER TABLE job_executions
            ADD COLUMN IF NOT EXISTS unreachable_count INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS idempotency_key TEXT
        """
    )
    # 部分唯一索引：仅对携带幂等键的作业生效；NULL 键（定时任务/普通提交）不参与唯一性。
    # 索引列顺序 (user_id, idempotency_key) 与 ON CONFLICT 推断一致。
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_job_exec_idempotency
        ON job_executions (user_id, idempotency_key)
        WHERE idempotency_key IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_job_exec_idempotency")
    op.execute(
        """
        ALTER TABLE job_executions
            DROP COLUMN IF EXISTS idempotency_key,
            DROP COLUMN IF EXISTS unreachable_count
        """
    )
    op.execute(
        """
        ALTER TABLE job_execution_targets
            DROP COLUMN IF EXISTS attempts,
            DROP COLUMN IF EXISTS error_class
        """
    )
