"""Bulk Job Executions Repository —— job_executions + job_execution_targets。"""

from __future__ import annotations

import logging
from typing import Any

from ..db.pool import get_pool

logger = logging.getLogger("sshops.repositories.bulk_jobs")


# ===================================================================
# Job Executions
# ===================================================================


async def create_job_execution(
    *,
    user_id: int,
    job_type: str,
    command: str | None = None,
    script_id: int | None = None,
    script_version: int | None = None,
    parameters: dict[str, Any] | None = None,
    targets_selected: list[dict[str, Any]] | None = None,
    execution_strategy: str,
    max_concurrency: int = 20,
    batch_size: int | None = None,
    batch_delay_seconds: float | None = None,
    error_strategy: str = "continue_on_error",
    batch_failure_threshold: float | None = None,
    scheduled_job_id: int | None = None,
    executor_role: str | None = None,
    idempotency_key: str | None = None,
    connection: Any = None,
) -> Any:
    """创建 job_execution。携带 idempotency_key 且命中唯一索引时返回 None。

    ON CONFLICT 仅在 idempotency_key 非空时可能命中（部分唯一索引），
    普通提交/定时任务传 NULL 不受影响。调用方据此判断是否为重复提交。
    """
    sql = """
        INSERT INTO job_executions (
            user_id, job_type, command, script_id, script_version, parameters,
            targets_selected, execution_strategy, max_concurrency, batch_size,
            batch_delay_seconds, error_strategy, batch_failure_threshold,
            scheduled_job_id, executor_role, idempotency_key, status, total_targets
        )
        VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7::jsonb,$8,$9,$10,$11,$12,$13,$14,$15,$16,'pending',0)
        ON CONFLICT (user_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
        RETURNING id, user_id, job_type, command, script_id, script_version, parameters,
                  targets_selected, execution_strategy, max_concurrency, batch_size,
                  batch_delay_seconds, error_strategy, batch_failure_threshold,
                  scheduled_job_id, executor_role, idempotency_key, status,
                  total_targets, success_count, failed_count, skipped_count, blocked_count,
                  unreachable_count, started_at, finished_at, created_at
    """
    pool = get_pool()
    conn = connection or await pool.acquire()
    try:
        return await conn.fetchrow(
            sql,
            user_id,
            job_type,
            command,
            script_id,
            script_version,
            parameters or {},
            targets_selected or [],
            execution_strategy,
            max_concurrency,
            batch_size,
            batch_delay_seconds,
            error_strategy,
            batch_failure_threshold,
            scheduled_job_id,
            executor_role,
            idempotency_key,
        )
    finally:
        if connection is None:
            await pool.release(conn)


async def get_job_execution_by_idempotency_key(
    user_id: int,
    idempotency_key: str,
    *,
    connection: Any = None,
) -> Any:
    """按 (user_id, idempotency_key) 读取既有作业（幂等重复提交返回）。"""
    sql = """
        SELECT id, user_id, job_type, command, script_id, script_version, parameters,
               targets_selected, execution_strategy, max_concurrency, batch_size,
               batch_delay_seconds, error_strategy, batch_failure_threshold,
               scheduled_job_id, executor_role, idempotency_key, status,
               total_targets, success_count, failed_count, skipped_count, blocked_count,
               unreachable_count, started_at, finished_at, created_at
        FROM job_executions
        WHERE user_id = $1 AND idempotency_key = $2
    """
    if connection is not None:
        return await connection.fetchrow(sql, user_id, idempotency_key)
    return await get_pool().fetchrow(sql, user_id, idempotency_key)


async def get_job_execution(job_id: int) -> Any:
    return await get_pool().fetchrow(
        """
        SELECT id, user_id, job_type, command, script_id, script_version, parameters,
               targets_selected, execution_strategy, max_concurrency, batch_size,
               batch_delay_seconds, error_strategy, batch_failure_threshold, status,
               total_targets, success_count, failed_count, skipped_count, blocked_count,
               unreachable_count, idempotency_key, started_at, finished_at, created_at
        FROM job_executions WHERE id = $1
        """,
        job_id,
    )


# update_job_execution 允许更新的列白名单。
# 该函数把关键字参数名直接拼进 SQL 的 SET 子句；虽然当前调用方都是内部常量，
# 仍必须显式白名单，防止未来把请求字段透传进来形成 SQL 标识符注入。
_JOB_UPDATE_COLUMNS: frozenset[str] = frozenset(
    {
        "status",
        "started_at",
        "finished_at",
        "success_count",
        "failed_count",
        "blocked_count",
        "skipped_count",
        "unreachable_count",
    }
)


def validate_job_update_fields(fields: dict[str, Any]) -> None:
    """校验更新字段名，未知列直接拒绝（在触碰数据库之前失败）。"""
    unknown = set(fields) - _JOB_UPDATE_COLUMNS
    if unknown:
        raise ValueError(f"update_job_execution 不接受未知列：{sorted(unknown)}")


async def update_job_execution(
    job_id: int,
    **fields: Any,
) -> Any:
    if not fields:
        return await get_job_execution(job_id)
    validate_job_update_fields(fields)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields.keys(), start=1))
    args = list(fields.values()) + [job_id]
    sql = (
        f"UPDATE job_executions SET {set_clause} WHERE id = ${len(args)} "
        "RETURNING id, user_id, job_type, status, total_targets, success_count, failed_count, skipped_count, blocked_count, unreachable_count, started_at, finished_at"
    )
    conn = await get_pool().acquire()
    try:
        return await conn.fetchrow(sql, *args)
    finally:
        await get_pool().release(conn)


async def mark_unfinished_targets(job_id: int, *, status: str, error_reason: str) -> int:
    """把作业中尚未开始/仍在运行的目标统一置为终态。

    用于取消、进程中断、作业运行时限等场景：目标行不能永远停在 pending/running，
    否则 UI 和统计会失真。父 job 的计数由调用方用绝对值写入，避免重复累加。
    """
    conn = await get_pool().acquire()
    try:
        result = await conn.execute(
            """
            UPDATE job_execution_targets
            SET status = $2, error_reason = $3, finished_at = NOW()
            WHERE execution_id = $1 AND status IN ('pending', 'running')
            """,
            job_id,
            status,
            error_reason,
        )
        try:
            return int(result.split()[-1])
        except (IndexError, ValueError):
            return 0
    finally:
        await get_pool().release(conn)


async def finalize_stuck_job(job_id: int, *, status: str = "failed") -> bool:
    """把长时间 running/pending 且已无法正常收尾的作业强制写入终态。

    看门狗只标记目标行不足以保证作业可达终态：若执行器协程本身卡死，
    父作业会永远停在 running。此函数以目标行实时计数为准确认四类计数，
    并用 `WHERE status IN ('pending','running')` 条件更新，保证：
    - 不会覆盖已由执行器/取消接口写入的终态；
    - 重复调用幂等。
    """
    if status not in ("failed", "interrupted", "cancelled"):
        raise ValueError(f"finalize_stuck_job 不接受的状态：{status}")
    row = await get_pool().fetchrow(
        """
        UPDATE job_executions
        SET status = $2,
            success_count = (
                SELECT COUNT(*) FROM job_execution_targets WHERE execution_id = $1 AND status = 'success'
            ),
            failed_count = (
                SELECT COUNT(*) FROM job_execution_targets WHERE execution_id = $1 AND status = 'failed'
            ),
            blocked_count = (
                SELECT COUNT(*) FROM job_execution_targets WHERE execution_id = $1 AND status = 'blocked'
            ),
            skipped_count = (
                SELECT COUNT(*) FROM job_execution_targets WHERE execution_id = $1 AND status = 'skipped'
            ),
            unreachable_count = (
                SELECT COUNT(*) FROM job_execution_targets
                WHERE execution_id = $1 AND status = 'failed' AND error_class = 'unreachable'
            ),
            finished_at = NOW()
        WHERE id = $1 AND status IN ('pending', 'running')
        RETURNING id
        """,
        job_id,
        status,
    )
    return row is not None


async def recover_stale_running_jobs(*, executor_role: str | None = None) -> list[Any]:
    """启动对账：把遗留的 pending/running 作业标记为 interrupted 并写 finished_at。

    单进程模型下，进程重启时不可能有真正在执行的作业；这些行来自崩溃/kill。
    同时把对应的未完成目标置为 skipped(server_restarted)，避免详情页永远转圈。

    executor_role 非空时只对账该角色创建的作业（web / scheduler 拆分部署）：
    否则 web 进程重启会把 scheduler 正在执行的作业误标为中断，反之亦然。
    """
    condition = "status IN ('pending', 'running')"
    args: list[Any] = []
    if executor_role is not None:
        condition += " AND executor_role = $1"
        args.append(executor_role)
    pool = get_pool()
    conn = await pool.acquire()
    try:
        async with conn.transaction():
            rows = list(
                await conn.fetch(
                    f"""
                    UPDATE job_executions
                    SET status = 'interrupted',
                        finished_at = NOW()
                    WHERE {condition}
                    RETURNING id, user_id, job_type, status
                    """,
                    *args,
                )
            )
            ids = [int(r["id"]) for r in rows]
            if ids:
                await conn.execute(
                    """
                    UPDATE job_execution_targets
                    SET status = 'skipped', error_reason = 'server_restarted', finished_at = NOW()
                    WHERE execution_id = ANY($1) AND status IN ('pending', 'running')
                    """,
                    ids,
                )
                # 对账必须同时重算父作业计数：进程被 kill -9 时执行器来不及写入，
                # 只改状态会留下"interrupted 但四类计数全为 0"的不一致数据。
                await conn.execute(
                    """
                    UPDATE job_executions j
                    SET success_count = c.success_count,
                        failed_count = c.failed_count,
                        skipped_count = c.skipped_count,
                        blocked_count = c.blocked_count,
                        unreachable_count = c.unreachable_count
                    FROM (
                        SELECT execution_id,
                               COUNT(*) FILTER (WHERE status = 'success') AS success_count,
                               COUNT(*) FILTER (WHERE status = 'failed') AS failed_count,
                               COUNT(*) FILTER (WHERE status = 'skipped') AS skipped_count,
                               COUNT(*) FILTER (WHERE status = 'blocked') AS blocked_count,
                               COUNT(*) FILTER (WHERE status = 'failed' AND error_class = 'unreachable')
                                   AS unreachable_count
                        FROM job_execution_targets
                        WHERE execution_id = ANY($1)
                        GROUP BY execution_id
                    ) c
                    WHERE j.id = c.execution_id
                    """,
                    ids,
                )
            return rows
    finally:
        await pool.release(conn)


async def list_job_executions(
    *,
    status: str | None = None,
    user_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Any]:
    conditions: list[str] = []
    args: list[Any] = []
    idx = 1
    if status is not None:
        conditions.append(f"status = ${idx}")
        args.append(status)
        idx += 1
    if user_id is not None:
        conditions.append(f"user_id = ${idx}")
        args.append(user_id)
        idx += 1
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    args.extend([limit, offset])
    sql = f"""
        SELECT id, user_id, job_type, command, script_id, script_version, parameters,
               execution_strategy, status, total_targets, success_count, failed_count,
               skipped_count, blocked_count, unreachable_count, started_at, finished_at, created_at
        FROM job_executions
        {where}
        ORDER BY created_at DESC
        LIMIT ${idx} OFFSET ${idx + 1}
    """
    conn = await get_pool().acquire()
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await get_pool().release(conn)


# ===================================================================
# Job Execution Targets（逐目标持久化）
# ===================================================================


async def create_job_execution_targets(
    job_id: int,
    targets: list[dict[str, Any]],
    *,
    connection: Any = None,
) -> list[int]:
    """批量插入执行目标。返回插入的 ID 列表。"""
    if not targets:
        return []
    pool = get_pool()
    conn = connection or await pool.acquire()
    try:
        async with conn.transaction():
            # 单条语句批量插入：500 个目标从 500 次往返降为 1 次。
            # 对 Ansible 级别的大清单，逐行 INSERT 会显著拖慢作业创建并长期占用连接。
            asset_ids = [int(t["asset_id"]) for t in targets]
            asset_names = [t.get("asset_name") for t in targets]
            protocols = [str(t.get("protocol") or "ssh") for t in targets]
            insecure = [bool(t.get("allow_telnet", False)) for t in targets]
            rows = await conn.fetch(
                """
                INSERT INTO job_execution_targets (
                    execution_id, asset_id, asset_name, status, protocol_used, insecure_channel
                )
                SELECT $1, t.asset_id, t.asset_name, 'pending', t.protocol, t.insecure
                FROM unnest($2::bigint[], $3::text[], $4::text[], $5::boolean[])
                     AS t(asset_id, asset_name, protocol, insecure)
                RETURNING id
                """,
                job_id,
                asset_ids,
                asset_names,
                protocols,
                insecure,
            )
            ids = [int(row["id"]) for row in rows]
            # 更新 job 总目标数
            await conn.execute(
                "UPDATE job_executions SET total_targets = $1 WHERE id = $2",
                len(ids),
                job_id,
            )
            return ids
    finally:
        if connection is None:
            await pool.release(conn)


async def _create_job_execution_with_targets_impl(
    *,
    target_rows: list[dict[str, Any]],
    idempotency_key: str | None = None,
    **job_fields: Any,
) -> tuple[Any, bool]:
    """创建 job 与目标行的内部实现，返回 (作业行, 是否为新建)。

    幂等冲突时 ON CONFLICT 返回 NULL，再读取既有作业并明确标记 created=False，
    调用方据此跳过重复执行。冲突行与 SELECT 在同一事务内，避免读到不可见状态。
    """
    pool = get_pool()
    conn = await pool.acquire()
    try:
        async with conn.transaction():
            job = await create_job_execution(
                **job_fields,
                idempotency_key=idempotency_key,
                connection=conn,
            )
            if job is None:
                # 仅当 idempotency_key 非空时才可能命中；既有行必须存在
                existing = await get_job_execution_by_idempotency_key(
                    int(job_fields["user_id"]),
                    str(idempotency_key),
                    connection=conn,
                )
                if existing is None:  # pragma: no cover - 唯一索引冲突必然存在对应行
                    raise RuntimeError("idempotency conflict without an existing job row")
                return existing, False
            await create_job_execution_targets(int(job["id"]), target_rows, connection=conn)
            return job, True
    finally:
        await pool.release(conn)


async def create_job_execution_with_targets(
    *,
    target_rows: list[dict[str, Any]],
    **job_fields: Any,
) -> Any:
    """在单个事务中创建 job_execution 与其目标行。

    此前两次 INSERT 分属不同事务：进程在两者之间崩溃会留下 total_targets=0 的
    pending 孤儿作业，UI 永远转圈。原子化后要么完整创建，要么完全不创建。
    job_fields 与 create_job_execution 的参数一致。
    """
    job, _created = await _create_job_execution_with_targets_impl(
        target_rows=target_rows,
        **job_fields,
    )
    return job


async def create_job_execution_with_targets_idempotent(
    *,
    target_rows: list[dict[str, Any]],
    idempotency_key: str | None,
    **job_fields: Any,
) -> tuple[Any, bool]:
    """带幂等键的原子创建。返回 (作业行, 是否为新建)。

    新建时写入目标行并返回 created=True；同一用户同一键重复提交时返回既有作业，
    created=False，不重复写入目标行、不重复执行。
    """
    return await _create_job_execution_with_targets_impl(
        target_rows=target_rows,
        idempotency_key=idempotency_key,
        **job_fields,
    )


async def update_job_target_result(
    target_id: int,
    *,
    status: str,
    exit_code: int | None = None,
    error_reason: str | None = None,
    error_class: str | None = None,
    attempts: int | None = None,
    stdout: str | None = None,
    stderr: str | None = None,
    duration_ms: float | None = None,
) -> None:
    """持久化单个目标的执行结果 + 更新父 job 计数。

    幂等：仅当目标仍处于 pending/running 时才写入并累加计数。
    重复上报（重试、崩溃恢复后再次回调、取消与结果写入竞态）不会重复计数，
    否则父 job 的 success/failed 计数会超过 total_targets。

    错误分类：error_class='unreachable' 的目标仍按 failed 计数，同时额外累加
    unreachable_count（failed_count 的子集），四类计数不变式不受影响。
    """
    stdout_preview = stdout[:2048] if stdout else None
    stderr_preview = stderr[:2048] if stderr else None

    conn = await get_pool().acquire()
    try:
        async with conn.transaction():
            parent = await conn.fetchrow(
                """
                UPDATE job_execution_targets SET
                    status = $1, exit_code = $2, error_reason = $3, error_class = $4,
                    attempts = COALESCE($5, attempts),
                    stdout = $6, stderr = $7,
                    duration_ms = $8, finished_at = NOW()
                WHERE id = $9 AND status IN ('pending', 'running')
                RETURNING execution_id
                """,
                status,
                exit_code,
                error_reason,
                error_class,
                attempts,
                stdout_preview,
                stderr_preview,
                duration_ms,
                target_id,
            )
            if parent is None:
                # 已经是终态：保持首次结果，不重复累加
                logger.debug("Target %s already finalized, ignoring duplicate result (%s)", target_id, status)
                return

            col = {
                "success": "success_count",
                "failed": "failed_count",
                "blocked": "blocked_count",
                "skipped": "skipped_count",
            }.get(status)
            if col is None:
                # 内部只应传四类终态；未知状态按失败计数，避免静默丢失
                logger.warning("Unknown target status %r, counting as failed", status)
                col = "failed_count"
            if col == "failed_count" and error_class == "unreachable":
                # 不可达是失败的一个子集：failed_count 与 unreachable_count 同步累加
                await conn.execute(
                    f"UPDATE job_executions SET {col} = {col} + 1, unreachable_count = unreachable_count + 1 "
                    "WHERE id = $1",
                    int(parent["execution_id"]),
                )
            else:
                await conn.execute(
                    f"UPDATE job_executions SET {col} = {col} + 1 WHERE id = $1",
                    int(parent["execution_id"]),
                )
    finally:
        await get_pool().release(conn)


async def get_job_status(job_id: int) -> str | None:
    """轻量读取作业状态（取消轮询使用，不加载完整行）。"""
    value = await get_pool().fetchval("SELECT status FROM job_executions WHERE id = $1", job_id)
    return str(value) if value is not None else None


async def count_jobs_by_status() -> dict[str, int]:
    """按状态统计作业数（只读指标端点使用）。"""
    rows = await get_pool().fetch("SELECT status, COUNT(*) AS cnt FROM job_executions GROUP BY status")
    return {str(row["status"]): int(row["cnt"]) for row in rows}


async def count_unreachable_targets(*, hours: int = 24) -> int:
    """最近 N 小时内 error_class=unreachable 的目标数（网络类故障可观测性）。"""
    value = await get_pool().fetchval(
        """
        SELECT COUNT(*) FROM job_execution_targets
        WHERE error_class = 'unreachable'
          AND finished_at >= NOW() - make_interval(hours => $1::int)
        """,
        max(1, hours),
    )
    return int(value or 0)


async def get_job_target_counts(job_id: int) -> dict[str, int] | None:
    """从目标行实时汇总四类计数 + 不可达子集（写入终态前的对账）。

    unreachable 是 failed 的子集，不是第五类状态：
    success+failed+skipped+blocked 仍等于 total_targets。
    """
    row = await get_pool().fetchrow(
        """
        SELECT COUNT(*) FILTER (WHERE status = 'success') AS success,
               COUNT(*) FILTER (WHERE status = 'failed') AS failed,
               COUNT(*) FILTER (WHERE status = 'blocked') AS blocked,
               COUNT(*) FILTER (WHERE status = 'skipped') AS skipped,
               COUNT(*) FILTER (WHERE status = 'failed' AND error_class = 'unreachable')
                   AS unreachable
        FROM job_execution_targets
        WHERE execution_id = $1
        """,
        job_id,
    )
    if row is None:
        return None
    return {key: int(row[key]) for key in ("success", "failed", "blocked", "skipped", "unreachable")}


async def list_job_execution_targets(
    job_id: int,
    *,
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[Any]:
    conditions: list[str] = ["execution_id = $1"]
    args: list[Any] = [job_id]
    if status is not None:
        conditions.append(f"status = ${len(args) + 1}")
        args.append(status)
    where = "WHERE " + " AND ".join(conditions)
    sql = f"""
        SELECT id, execution_id AS job_id, asset_id, asset_name, status,
               protocol_used AS protocol, insecure_channel,
               exit_code, error_reason, error_class, attempts,
               stdout AS stdout_preview, stderr AS stderr_preview,
               duration_ms, started_at, finished_at
        FROM job_execution_targets
        {where}
        ORDER BY id ASC
        LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
    """
    args.extend([limit, offset])
    conn = await get_pool().acquire()
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await get_pool().release(conn)
