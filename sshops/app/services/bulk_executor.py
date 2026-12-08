"""Bulk Executor —— 三种执行策略 + 全局并发控制 + 逐目标持久化。

三种策略：
- parallel：所有目标在一个 Semaphore 下并发执行。适用于目标量不大（<20）时。
- serial：严格逐个执行。适用于目标量少但需要严格顺序保证。
- rolling：分 batch 执行，batch_size + batch_delay_seconds 间隔 + failure_threshold 熔断。
           适用于大量目标 + 避免瞬时打挂目标网络。

并发双层控制（对齐 Ansible forks 语义）：
- 全局 Semaphore：所有作业共享，上限 BULK_MAX_CONCURRENCY，防止多作业叠加打爆网络；
- 作业级 Semaphore：单作业内并发，任何情况下不能突破全局上限。

error_strategy:
- continue_on_error：失败继续下一个
- stop_on_error：首个失败后取消剩余（rolling 下只 stop 当前 batch）

熔断：
- rolling + batch_failure_threshold（0.0~1.0）—— 当前 batch 失败率超过阈值立即 stop 剩余 batch

取消：
- POST /jobs/{id}/cancel → request_cancel(job_id) 置位内存 stop_event；
  目标在下一个协作点检查 stop_event / deadline，未开始的目标标记 skipped。
  正在执行的单条命令无法中断（受 SSH exec 超时约束，最长 SSH_COMMAND_TIMEOUT）。

运行时限：
- 作业级 deadline = BULK_JOB_MAX_RUNTIME_SECONDS；超过后未开始的目标标记
  skipped(job_runtime_exceeded)，保证作业总能到达终态。

逐目标持久化：
- 每个目标完成后立即 update_job_target_result（含 stdout/stderr 前 2KB 预览）
- 父 job 的 success/failed/blocked/skipped 计数由 Repository 层事务内累加
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..config import get_settings
from ..connectors import AuthenticationError, ConnectionError, HostKeyMismatchError, build_connector_for_asset
from ..exceptions import InvalidArgumentException, PermissionDeniedException, RateLimitedException
from ..repositories import assets as asset_repo
from ..repositories import audit_logs as audit_repo
from ..repositories import bulk_jobs as job_repo
from . import auth as auth_service
from . import command_engine
from .credential_management import get_credential_for_connector

logger = logging.getLogger("sshops.services.bulk_executor")

# 瞬时网络类错误的重试语义（Ansible retries 对齐）：
# 认证失败 / host key 失败 / 规则拦截绝不重试；仅连接类错误至少重试一次。
_TRANSIENT_RETRY_ATTEMPTS = 2
_TRANSIENT_RETRY_BACKOFF_SECONDS = 1.5
# 单次重试等待上限，避免配置过大导致作业远超运行时限
_RETRY_MAX_DELAY_SECONDS = 60.0
# 作业级凭证缓存容量上限：超过后不再缓存新凭证（仍正常解密使用）
_CREDENTIAL_CACHE_MAX_ENTRIES = 64


@dataclass
class _ExecContext:
    """单次批量执行的共享上下文。"""

    job_id: int
    user_id: int
    command: str
    protocol: str
    targets: list[dict[str, Any]]  # 已解析的资产列表 [{asset_id, asset_name, credential_id, allow_telnet, ...}]
    semaphore: asyncio.Semaphore
    error_strategy: str  # continue_on_error / stop_on_error
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    # 作业级运行时限（time.monotonic() 基准）；None 表示不限制
    deadline: float | None = None
    # None 表示全局授权；否则仅这些资产组内的目标可执行（执行前二次校验）
    allowed_group_ids: frozenset[int] | None = None
    # 失败重试（对齐 Ansible retries/delay）：retry_count 为额外重试次数
    retry_count: int = 0
    retry_backoff_base: float = 1.0
    retry_jitter: float = 0.0
    # 看门狗判定：作业已超过运行时限 + 宽限仍未结束。置位后终态记为 failed。
    runtime_exceeded: bool = False
    # 规则快照：None=尚未加载；[]=已加载且无规则。整个作业复用，避免逐目标查库。
    rules: list[dict[str, Any]] | None = None
    rules_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # 凭证缓存：同一作业内相同 credential_id 只解密一次；作业结束随上下文释放。
    credential_cache: dict[int, dict[str, Any]] = field(default_factory=dict)
    credential_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _retry_delay_seconds(ctx: _ExecContext, attempt: int) -> float:
    """计算下一次重试前的等待时间。

    attempt 从 0 开始。配置了 retry_count 时按 backoff_base * 2^attempt 指数退避，
    并叠加 [0, retry_jitter] 比例的抖动；未配置时沿用连接错误的固定退避。
    结果按 _RETRY_MAX_DELAY_SECONDS 截断，防止单次等待失控。
    """
    delay: float
    if ctx.retry_count > 0:
        delay = max(0.1, ctx.retry_backoff_base) * (2**attempt)
        if ctx.retry_jitter > 0:
            delay *= 1.0 + random.uniform(0.0, min(1.0, ctx.retry_jitter))
    else:
        delay = _TRANSIENT_RETRY_BACKOFF_SECONDS * (attempt + 1)
    return min(delay, _RETRY_MAX_DELAY_SECONDS)


def _execution_should_stop(ctx: _ExecContext) -> bool:
    """取消信号或作业运行时限已到：不再发起新的重试。"""
    return ctx.stop_event.is_set() or (ctx.deadline is not None and time.monotonic() >= ctx.deadline)


async def _rules_for_job(ctx: _ExecContext) -> list[dict[str, Any]]:
    """读取并缓存本作业的命令规则快照（只查库一次）。

    规则在作业执行期间视为不变（与命令/目标是同一时刻的配置快照），
    与 Ansible "play 开始时解析一次" 的语义一致。加载失败向上抛出，
    由目标级错误处理按 internal_error 收敛（失败关闭，不跳过规则检查）。
    """
    if ctx.rules is not None:
        return ctx.rules
    async with ctx.rules_lock:
        if ctx.rules is None:
            ctx.rules = await command_engine.load_rules_for_scope("bulk")
    return ctx.rules


async def _credential_cached(ctx: _ExecContext, credential_id: int) -> dict[str, Any]:
    """同一作业内缓存解密后的凭证，避免 N 个目标重复查库 + 解密。

    缓存仅存在于单个作业的执行上下文，作业结束即释放；受限容量防止
    极端多凭证作业把明文长期留在内存。
    """
    async with ctx.credential_lock:
        cached = ctx.credential_cache.get(credential_id)
        if cached is not None:
            return cached
        cred = await get_credential_for_connector(credential_id)
        if len(ctx.credential_cache) < _CREDENTIAL_CACHE_MAX_ENTRIES:
            ctx.credential_cache[credential_id] = cred
        return cred


# 错误分类：把 error_reason 归并为稳定的 error_class，便于统计"不可达"与业务失败。
# unreachable 是 failed 的子集（网络层），不新增目标状态，避免破坏既有状态机。
_ERROR_CLASS_PREFIXES: tuple[tuple[str, str], ...] = (
    ("connection_error", "unreachable"),
    ("timeout", "unreachable"),
    ("command_exit_code_", "execution"),
    ("rule_blocked", "rule"),
    ("rule_confirm_not_confirmed", "rule"),
    ("internal_error", "internal"),
    ("unexpected_error", "internal"),
    ("credential_retrieval_failed", "credential"),
    ("no_credential_configured", "credential"),
)


def _classify_target_error(error_reason: str | None) -> str | None:
    """将 error_reason 映射为错误分类。

    - connection_error/timeout → unreachable（主机不可达，网络类故障）
    - auth_failed → auth
    - host_key_mismatch → host_key
    - rule_* / command_exit_code_* / internal_* / credential_* 各自分类
    - 成功（error_reason 为 None）返回 None
    """
    if not error_reason:
        return None
    if error_reason == "auth_failed":
        return "auth"
    if error_reason == "host_key_mismatch":
        return "host_key"
    for prefix, error_class in _ERROR_CLASS_PREFIXES:
        if error_reason.startswith(prefix):
            return error_class
    return "other"


# 取消状态轮询间隔：跨进程（web 取消 / scheduler 执行）只能通过 DB 传递取消意图
_CANCEL_POLL_INTERVAL_SECONDS = 2.0


async def _watch_db_cancel(job_id: int, stop_event: asyncio.Event) -> None:
    """轮询 DB 作业状态，实现跨进程/跨角色取消。

    POST /jobs/{id}/cancel 会先把 DB 状态写为 cancelled，再尝试置位进程内 stop_event。
    当执行器运行在另一进程（scheduler 角色）或另一个 worker 时，进程内信号无效；
    必须以 DB 为准：发现 cancelled/cancelling 就置位本地 stop_event。
    轮询失败（DB 瞬时不可用）只记 debug，不打断执行。
    """
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_CANCEL_POLL_INTERVAL_SECONDS)
            return  # 本地取消/停机信号已到
        except TimeoutError:
            pass
        try:
            status = await job_repo.get_job_status(job_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Cancel watcher poll failed for job %d", job_id, exc_info=True)
            continue
        if status in ("cancelled", "cancelling"):
            logger.info("Bulk job %d cancelled via DB state (cross-process)", job_id)
            stop_event.set()
            return


def _final_job_status(
    *,
    stop_requested: bool,
    db_status: str | None,
    status_counts: dict[str, int],
    has_execution_error: bool,
    result_count: int,
    runtime_exceeded: bool = False,
) -> str:
    """计算作业终态。取消优先，避免执行器把用户已取消的作业覆盖为 success。

    db_status 来自终态写入前的 DB 复查：跨进程取消时 stop_event 可能尚未轮询到，
    但 DB 已是 cancelled，此时必须保持 cancelled。
    runtime_exceeded 表示看门狗强制收尾：既非用户取消也非正常完成，记为 failed。
    """
    if db_status in ("cancelled", "cancelling"):
        return "cancelled"
    if runtime_exceeded:
        return "failed"
    if stop_requested:
        return "cancelled"
    if has_execution_error and result_count == 0:
        return "failed"
    # 全部目标成功才是 success；skipped（时限/提前停止）同样意味着作业未完整成功
    if status_counts["success"] == 0:
        return "failed"
    if status_counts["failed"] or status_counts["blocked"] or status_counts["skipped"]:
        return "partial_success"
    return "success"


# ===================================================================
# 全局并发 + 取消注册表 + 后台任务强引用
# ===================================================================

# 所有作业共享的全局并发上限（进程内单例；asyncio.Semaphore 必须在事件循环内创建）
_global_semaphore: asyncio.Semaphore | None = None

# 运行中作业的取消信号：job_id → stop_event。cancel 接口经 request_cancel 置位。
_cancel_events: dict[int, asyncio.Event] = {}

# 后台执行任务的强引用：防止 asyncio.create_task 返回值被丢弃后被 GC 中途取消。
# shutdown_running_jobs 停机时统一收尾。
_background_tasks: set[asyncio.Task[None]] = set()

# --- 运行中作业注册表（指标 + 看门狗）---
_running_job_ids: set[int] = set()
_job_contexts: dict[int, _ExecContext] = {}

# --- 准入槽位 ---
# 提交阶段先占位再创建作业，保证"超限立即拒绝"而不是创建后排队。
# 事件循环内 check+increment 之间没有 await，天然原子。
_running_slots = 0
# 槽位归属：job_id → 是否仍持有。看门狗强制作业终态时要能立即归还槽位，
# 否则客户端已看到终态却仍被 429 拒绝（终态必须先于槽位释放被观察到的逆序）。
_slot_holders: dict[int, None] = {}

# --- 慢任务看门狗 ---
_watchdog_task: asyncio.Task[None] | None = None
_watchdog_alerts_total = 0


def try_acquire_job_slot() -> bool:
    """尝试占用一个运行中作业槽位。返回 False 表示已达上限。

    BULK_MAX_RUNNING_JOBS=0 表示不限制（仍计数，便于指标展示）。
    """
    global _running_slots
    limit = get_settings().bulk_max_running_jobs
    if limit > 0 and _running_slots >= limit:
        return False
    _running_slots += 1
    return True


def release_job_slot() -> None:
    """释放一个未绑定作业 ID 的准入槽位（提交失败/幂等命中时使用）。"""
    global _running_slots
    _running_slots = max(0, _running_slots - 1)


def register_job_slot(job_id: int) -> None:
    """把已占用的准入槽位绑定到具体作业，使看门狗可以代为释放。"""
    _slot_holders[int(job_id)] = None


def release_job_slot_for(job_id: int) -> bool:
    """按作业释放槽位（幂等：同一作业只减一次）。"""
    global _running_slots
    if int(job_id) not in _slot_holders:
        # 不在归属表中：可能是 watchdog 已释放，或该作业从未绑定
        return False
    _slot_holders.pop(int(job_id), None)
    _running_slots = max(0, _running_slots - 1)
    return True


def has_job_capacity() -> bool:
    """只读判断当前是否还有作业准入余量（不占位）。"""
    limit = get_settings().bulk_max_running_jobs
    return limit <= 0 or _running_slots < limit


def running_job_count() -> int:
    """当前进程内真正在执行（已进入 execution）的作业数。"""
    return len(_running_job_ids)


def running_job_ids() -> list[int]:
    return sorted(_running_job_ids)


def admission_slots_used() -> int:
    """已占用的准入槽位（含已提交但尚未进入执行阶段的后台任务）。"""
    return _running_slots


def watchdog_alert_count() -> int:
    """累计看门狗强制收尾的作业数（进程内计数）。"""
    return _watchdog_alerts_total


def background_task_count() -> int:
    """当前进程内登记的批量后台任务数（含尚未进入执行阶段的提交任务）。"""
    return len(_background_tasks)


def _get_global_semaphore() -> asyncio.Semaphore:
    global _global_semaphore
    if _global_semaphore is None:
        _global_semaphore = asyncio.Semaphore(max(1, get_settings().bulk_max_concurrency))
    return _global_semaphore


def _on_background_task_done(task: asyncio.Task[None]) -> None:
    """任务结束后移除强引用，并显式取出异常。

    不取出异常会触发 asyncio "Task exception was never retrieved" 警告，
    异常也可能在 GC 时静默丢失；统一记录保证后台失败可见。
    """
    _background_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Background bulk task crashed: %s", exc, exc_info=exc)


def register_background_task(task: asyncio.Task[None]) -> None:
    """登记后台批量任务（强引用），进程存活期间不被 GC。"""
    _background_tasks.add(task)
    task.add_done_callback(_on_background_task_done)


async def shutdown_running_jobs(timeout: float = 25.0) -> int:
    """优雅停机：置位所有运行中作业的 stop_event，等待在途任务收尾。

    单条命令无法中断，最长等待 timeout 秒后取消残留任务（由 exec 超时兜底）。
    返回收尾的作业数。
    """
    events = list(_cancel_events.values())
    for ev in events:
        ev.set()
    tasks = [t for t in _background_tasks if not t.done()]
    if not tasks:
        _cancel_events.clear()
        return len(events)
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    # 停机收尾后清空取消注册表（进程即将退出，避免残留）
    _cancel_events.clear()
    logger.info("Bulk shutdown: %d job(s) finalized, %d cancelled", len(done), len(pending))
    return len(events)


def request_cancel(job_id: int) -> bool:
    """请求取消运行中的作业。返回是否找到运行中的作业（进程内）。"""
    ev = _cancel_events.get(job_id)
    if ev is None:
        return False
    ev.set()
    return True


# ---------------------------------------------------------------------------
# 慢任务看门狗
# ---------------------------------------------------------------------------


def _slow_job_candidates(now: float, grace: float) -> list[tuple[int, _ExecContext]]:
    """返回已超过运行时限 + 宽限、且尚未被看门狗处理的作业。"""
    candidates: list[tuple[int, _ExecContext]] = []
    for job_id, ctx in list(_job_contexts.items()):
        if ctx.runtime_exceeded or ctx.deadline is None:
            continue
        if now >= ctx.deadline + grace:
            candidates.append((job_id, ctx))
    return candidates


async def scan_slow_jobs() -> int:
    """扫描一次慢任务：告警并强制收敛。

    协作式 deadline 只能阻止"尚未开始的目标"；若作业卡在单条长命令或网络黑洞中，
    只有看门狗能把未完成目标落库，避免作业永久停在 running。
    已进入终态的目标不会被重复标记（update_job_target_result 有状态守卫）。

    Returns: 本次处理的作业数。
    """
    global _watchdog_alerts_total
    settings = get_settings()
    grace = float(max(0, settings.bulk_watchdog_grace_seconds))
    candidates = _slow_job_candidates(time.monotonic(), grace)
    for job_id, ctx in candidates:
        ctx.runtime_exceeded = True
        # 先置位停止信号：执行器不会发起新目标，并在协作点收敛
        ctx.stop_event.set()
        _watchdog_alerts_total += 1
        elapsed = time.monotonic() - (ctx.deadline - settings.bulk_job_max_runtime_seconds) if ctx.deadline else 0.0
        logger.error(
            "Bulk job %d exceeded runtime limit (%ss, grace=%ss, elapsed≈%.0fs); forcing terminal state",
            job_id,
            settings.bulk_job_max_runtime_seconds,
            settings.bulk_watchdog_grace_seconds,
            elapsed,
        )
        with contextlib.suppress(Exception):
            await job_repo.mark_unfinished_targets(job_id, status="skipped", error_reason="job_runtime_exceeded")
        # 目标行落库后必须把父作业也强制写入终态：若执行器协程本身卡死，
        # 仅标记目标会让作业永远停在 running。条件更新保证不覆盖正常终态。
        # 必须先归还准入槽位，再写终态：客户端观察到终态后立即提交新作业时，
        # 不能因为旧作业仍在等待长命令退出而被 429。
        release_job_slot_for(job_id)
        _running_job_ids.discard(job_id)
        parent_finalized = False
        with contextlib.suppress(Exception):
            parent_finalized = await job_repo.finalize_stuck_job(job_id, status="failed")
        with contextlib.suppress(Exception):
            await audit_repo.log_event(
                action="job.runtime_exceeded",
                object_type="bulk_job",
                object_id=str(job_id),
                result="blocked",
                user_id=ctx.user_id,
                risk_flags=["runtime_exceeded"],
                detail={
                    "max_runtime_seconds": settings.bulk_job_max_runtime_seconds,
                    "grace_seconds": settings.bulk_watchdog_grace_seconds,
                    "running_targets_marked_skipped": True,
                    "parent_forced_terminal": parent_finalized,
                },
            )
    return len(candidates)


async def _watchdog_loop() -> None:
    """后台看门狗主循环。单次扫描异常不得终止循环。"""
    while True:
        interval = max(5, get_settings().bulk_watchdog_interval_seconds)
        await asyncio.sleep(interval)
        try:
            await scan_slow_jobs()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Bulk watchdog scan failed")


def start_watchdog() -> None:
    """启动看门狗（幂等）。web/scheduler 角色都可能执行批量作业，统一启动。"""
    global _watchdog_task
    if _watchdog_task is not None and not _watchdog_task.done():
        return
    _watchdog_task = asyncio.create_task(_watchdog_loop())
    logger.info("Bulk watchdog started (interval=%ss)", get_settings().bulk_watchdog_interval_seconds)


async def stop_watchdog() -> None:
    global _watchdog_task
    task = _watchdog_task
    _watchdog_task = None
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


async def recover_orphan_jobs(*, executor_role: str | None = None) -> int:
    """启动对账：把上一次进程退出遗留的 pending/running 作业标记为 interrupted。

    单进程模型下启动时不可能有真正在跑的作业；这些行是崩溃/kill -9 残留，
    不清理会导致 UI 永远显示 running。定时任务产生的执行同样处理。

    web / scheduler 拆分部署时传入本进程角色：只对账本角色创建的作业，
    避免把另一进程正在执行的作业误标为中断。
    """
    rows = await job_repo.recover_stale_running_jobs(executor_role=executor_role)
    if rows:
        logger.warning(
            "Startup reconciliation: marked %d orphan job(s) as interrupted: %s",
            len(rows),
            [r["id"] for r in rows],
        )
    return len(rows)


# ===================================================================
# 目标解析
# ===================================================================


async def resolve_target_assets(
    *,
    asset_ids: list[int] | None = None,
    group_ids: list[int] | None = None,
    tags: list[str] | None = None,
    ci_type: str | None = None,
    user_id: int | None = None,
    operation_types: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """根据选择器条件解析最终要执行的资产列表。

    返回: [{asset_id, asset_name, group_id, hostname/ip, port, protocol_pref, allow_telnet, credential_id}]

    传入 user_id + operation_types 时，按资产组 scope 校验；存在无权目标时整体拒绝，
    不静默缩小执行范围。

    资产清单分页全量拉取：此前默认 LIMIT=100 会静默截断目标清单（选第 480 台
    资产报"不存在"），与 Ansible Inventory 的完整解析语义冲突。
    """
    if group_ids:
        # 选择父组时包含全部子组，与授权子树语义一致
        group_ids = await asset_repo.expand_group_ids(group_ids)

    settings = get_settings()
    max_targets = max(1, settings.bulk_target_preview_limit)

    # 所有过滤条件下推到 SQL，再分页拉取。绝不能"先 LIMIT 100 再 Python 过滤"：
    # 那会导致多组/多标签/指定 ID 场景下，后续页的匹配资产被静默丢弃。
    assets: list[Any] = []
    page_size = min(1000, max_targets + 1)
    offset = 0
    while True:
        rows = await asset_repo.list_assets(
            visible_group_ids=group_ids,
            asset_ids=asset_ids,
            tags=tags,
            ci_type=ci_type,
            limit=page_size,
            offset=offset,
        )
        assets.extend(rows)
        if len(assets) > max_targets:
            raise InvalidArgumentException(
                f"目标数量超过单作业上限 {max_targets}（BULK_TARGET_PREVIEW_LIMIT），请缩小选择范围"
            )
        if len(rows) < page_size:
            break
        offset += page_size

    if not assets:
        raise InvalidArgumentException("没有匹配目标选择器的资产")

    resolved: list[dict[str, Any]] = [
        {
            # 同时保留 id/name 与 asset_id/asset_name：connector 层读取 id/hostname，
            # 执行层读取 asset_id/asset_name，避免字段缺失导致错误信息为 None
            "id": int(a["id"]),
            "name": a.get("name"),
            "asset_id": int(a["id"]),
            "asset_name": a.get("name"),
            "group_id": int(a["group_id"]) if a.get("group_id") is not None else None,
            "host": a.get("hostname") or a.get("ip"),
            "port": int(a.get("port") or 22),
            "protocol_pref": a.get("protocol_pref") or "ssh",
            "allow_telnet": bool(a.get("allow_telnet")),
            "credential_id": int(a["credential_id"]) if a.get("credential_id") else None,
        }
        for a in assets
    ]

    if user_id is not None and operation_types:
        scope = await auth_service.resolve_scope(user_id, *operation_types)
        denied = sum(1 for t in resolved if not scope.allows(t.get("group_id")))
        if denied:
            raise PermissionDeniedException(f"{denied} 台目标资产在您的授权范围之外")
    return resolved


# ===================================================================
# 单目标执行
# ===================================================================


async def _execute_single_target(
    ctx: _ExecContext,
    target: dict[str, Any],
    target_db_id: int | None = None,
) -> dict[str, Any]:
    """执行单个目标的命令。返回结果字典 + 持久化。"""
    status = "failed"
    exit_code: int | None = None
    error_reason: str | None = None
    stdout: str | None = None
    stderr: str | None = None
    duration_ms: float | None = None
    # 实际发起的执行尝试次数（1 = 未重试；跳过/规则拦截/无凭据为 0）
    attempts_used = 0
    proceed = False  # 是否允许发起连接执行命令

    if ctx.stop_event.is_set():
        status = "skipped"
        error_reason = "job_cancelled"
    elif ctx.deadline is not None and time.monotonic() >= ctx.deadline:
        # 作业运行时限已到：不再发起新连接（协作式取消，不做强制中断）
        status = "skipped"
        error_reason = "job_runtime_exceeded"
    elif ctx.allowed_group_ids is not None and (
        target.get("group_id") is None or int(target["group_id"]) not in ctx.allowed_group_ids
    ):
        # 创建后权限被收回：目标在执行阶段标记 blocked，不发起连接
        status = "blocked"
        error_reason = "blocked_by_rbac"
        duration_ms = 0.0
    else:
        proceed = True

    if proceed:
        # 全局并发 → 作业级并发，双层限制
        async with _get_global_semaphore(), ctx.semaphore:
            start = time.perf_counter()
            # 0. 规则评估（Bulk 环境）：规则快照按作业缓存，避免逐目标查库
            hit = await command_engine.evaluate_command_with_rules(ctx.command, await _rules_for_job(ctx))
            if hit and hit.action == "block":
                status = "blocked"
                error_reason = f"rule_blocked:{hit.rule_name}"
            elif hit and hit.action == "confirm":
                # bulk 环境下 confirm 规则默认 block（需 UI 显式 confirmed 参数，bulk 不支持）
                status = "blocked"
                error_reason = f"rule_confirm_not_confirmed:{hit.rule_name}"
            else:
                # 1. 取凭据
                cred_id = target.get("credential_id")
                cred: dict[str, Any] | None = None
                if not cred_id:
                    status = "failed"
                    error_reason = "no_credential_configured"
                else:
                    try:
                        cred = await _credential_cached(ctx, int(cred_id))
                    except Exception as exc:
                        status = "failed"
                        error_reason = "credential_retrieval_failed"
                        logger.warning("Cred fetch failed for asset %s: %s", target.get("asset_id"), exc)

                # 2. 连接 + 执行
                # 重试语义对齐 Ansible retries/delay：
                # - 连接类错误至少重试一次（网络抖动不直接失败）
                # - 定时任务可配置 retry_count，对失败结果追加重试
                # - 认证 / host key / 规则拦截 / 取消 / 运行时限绝不重试
                if cred is not None:
                    max_attempts = max(_TRANSIENT_RETRY_ATTEMPTS, 1 + max(0, ctx.retry_count))
                    for attempt in range(max_attempts):
                        retry_allowed = False
                        attempts_used += 1
                        try:
                            connector = await build_connector_for_asset(
                                asset=target,
                                credential_decrypted=cred,
                                prefer_protocol=target.get("protocol_pref"),
                                allow_fallback=True,
                            )
                            async with connector as conn:
                                result = await conn.exec(ctx.command)
                                exit_code = result.exit_code
                                stdout = result.stdout
                                stderr = result.stderr
                                duration_ms = result.duration_ms
                                if result.exit_code == 0:
                                    status = "success"
                                    error_reason = None
                                else:
                                    status = "failed"
                                    error_reason = f"command_exit_code_{result.exit_code}"
                                    # 非零退出码仅在用户显式配置重试时重试（默认不改变既有语义）
                                    retry_allowed = ctx.retry_count > 0
                            if status == "success":
                                break
                        except AuthenticationError:
                            status = "failed"
                            error_reason = "auth_failed"
                            break
                        except HostKeyMismatchError:
                            status = "failed"
                            error_reason = "host_key_mismatch"
                            break
                        except ConnectionError as exc:
                            status = "failed"
                            error_reason = f"connection_error:{type(exc).__name__}"
                            retry_allowed = True
                            logger.warning(
                                "Connection failed for asset %s (attempt %d/%d): %s",
                                target.get("asset_id"),
                                attempt + 1,
                                max_attempts,
                                exc,
                            )
                        except Exception as exc:  # noqa: BLE001
                            status = "failed"
                            error_reason = f"unexpected_error:{type(exc).__name__}"
                            logger.exception("Unexpected exec error on asset %s", target.get("asset_id"))
                            break

                        if not retry_allowed or attempt + 1 >= max_attempts:
                            break
                        if _execution_should_stop(ctx):
                            break
                        delay = _retry_delay_seconds(ctx, attempt)
                        if ctx.deadline is not None:
                            remaining = ctx.deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            delay = min(delay, remaining)
                        logger.info(
                            "Retrying asset %s in %.1fs (attempt %d/%d, reason=%s)",
                            target.get("asset_id"),
                            delay,
                            attempt + 2,
                            max_attempts,
                            error_reason,
                        )
                        await asyncio.sleep(delay)

                if duration_ms is None:
                    duration_ms = (time.perf_counter() - start) * 1000

    # 3. 持久化
    if target_db_id is not None:
        try:
            await job_repo.update_job_target_result(
                target_db_id,
                status=status,
                exit_code=exit_code,
                error_reason=error_reason,
                error_class=_classify_target_error(error_reason),
                attempts=attempts_used,
                stdout=stdout,
                stderr=stderr,
                duration_ms=duration_ms,
            )
        except Exception as exc:
            logger.error("Failed to persist target result (non-fatal): %s", exc)

    return {
        "asset_id": target.get("asset_id"),
        "asset_name": target.get("asset_name"),
        "status": status,
        "exit_code": exit_code,
        "error_reason": error_reason,
        "error_class": _classify_target_error(error_reason),
        "attempts": attempts_used,
        "duration_ms": duration_ms,
    }


# ===================================================================
# 三种策略
# ===================================================================


async def _gather_safe(
    ctx: _ExecContext,
    targets: list[dict[str, Any]],
    target_db_ids: list[int | None],
) -> list[dict[str, Any]]:
    """并发执行一组目标，单个目标异常不拖垮整组。

    对齐 Ansible "单主机失败不影响其他主机"：返回异常统一转 failed 结果并尽力持久化。
    """
    tasks = [_execute_single_target(ctx, t, db_id) for t, db_id in zip(targets, target_db_ids, strict=False)]
    raw = await asyncio.gather(*tasks, return_exceptions=True)
    results: list[dict[str, Any]] = []
    for target, db_id, r in zip(targets, target_db_ids, raw, strict=False):
        if isinstance(r, BaseException):
            results.append(
                {
                    "asset_id": target.get("asset_id"),
                    "asset_name": target.get("asset_name"),
                    "status": "failed",
                    "exit_code": None,
                    "error_reason": f"internal_error:{type(r).__name__}",
                    "duration_ms": None,
                }
            )
            if db_id is not None:
                try:
                    await job_repo.update_job_target_result(
                        db_id,
                        status="failed",
                        error_reason=f"internal_error:{type(r).__name__}",
                        error_class="internal",
                        attempts=0,
                    )
                except Exception:
                    logger.exception("Failed to persist internal-error target result")
        else:
            results.append(r)
    return results


async def _run_parallel(ctx: _ExecContext, target_db_ids: list[int | None]) -> list[dict[str, Any]]:
    return await _gather_safe(ctx, ctx.targets, target_db_ids)


async def _run_serial(ctx: _ExecContext, target_db_ids: list[int | None]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for t, db_id in zip(ctx.targets, target_db_ids, strict=False):
        if ctx.stop_event.is_set():
            break
        try:
            result = await _execute_single_target(ctx, t, db_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # 单目标异常不得中断串行队列（对齐 Ansible 主机级失败隔离）
            logger.exception("Serial target %s raised unexpectedly", t.get("asset_id"))
            result = {
                "asset_id": t.get("asset_id"),
                "asset_name": t.get("asset_name"),
                "status": "failed",
                "exit_code": None,
                "error_reason": f"internal_error:{type(exc).__name__}",
                "duration_ms": None,
            }
            if db_id is not None:
                # 目标行不能停留在 pending：尽力写入终态（写失败由后续 mark_unfinished 兜底）
                try:
                    await job_repo.update_job_target_result(
                        db_id,
                        status="failed",
                        error_reason=f"internal_error:{type(exc).__name__}",
                        error_class="internal",
                        attempts=0,
                    )
                except Exception:
                    logger.exception("Failed to persist serial internal-error target result")
        results.append(result)
        if ctx.error_strategy == "stop_on_error" and result["status"] == "failed":
            break
    return results


async def _run_rolling(
    ctx: _ExecContext,
    target_db_ids: list[int | None],
    *,
    batch_size: int,
    batch_delay_seconds: float,
    batch_failure_threshold: float | None,
) -> list[dict[str, Any]]:
    all_results: list[dict[str, Any]] = []
    n = len(ctx.targets)
    batches = [list(range(i, min(i + batch_size, n))) for i in range(0, n, batch_size)]

    for bi, batch_indices in enumerate(batches):
        if ctx.stop_event.is_set():
            break

        batch_targets = [ctx.targets[i] for i in batch_indices]
        batch_db_ids = [target_db_ids[i] for i in batch_indices]
        batch_results = await _gather_safe(ctx, batch_targets, batch_db_ids)
        all_results.extend(batch_results)

        # 熔断检查
        if batch_failure_threshold is not None:
            failed_in_batch = sum(1 for r in batch_results if r["status"] in ("failed", "blocked"))
            batch_fail_rate = failed_in_batch / len(batch_results)
            if batch_fail_rate >= batch_failure_threshold:
                logger.warning(
                    "Rolling batch %d fail rate %.1f%% >= threshold %.1f%% — triggering熔断",
                    bi + 1,
                    batch_fail_rate * 100,
                    batch_failure_threshold * 100,
                )
                break

        # 下一批延迟（不是最后一批）
        if bi < len(batches) - 1 and batch_delay_seconds > 0:
            await asyncio.sleep(batch_delay_seconds)

        # 整批有失败就停止
        if ctx.error_strategy == "stop_on_error" and any(r["status"] == "failed" for r in batch_results):
            break

    return all_results


# ===================================================================
# 主入口
# ===================================================================


async def execute_bulk_job(
    *,
    job_id: int,
    user_id: int,
    command: str,
    targets: list[dict[str, Any]],
    strategy: str,
    max_concurrency: int = 20,
    batch_size: int | None = None,
    batch_delay_seconds: float | None = None,
    error_strategy: str = "continue_on_error",
    batch_failure_threshold: float | None = None,
    operation_type: str = "bulk_command",
    retry_count: int = 0,
    retry_backoff_base: float = 1.0,
    retry_jitter: float = 0.0,
    slot_acquired: bool = False,
) -> list[dict[str, Any]]:
    """执行批量作业。主入口，由 API route / 调度器调用。

    前置条件：job 已创建 + targets 已写入 job_execution_targets（由调用方先完成）。
    准入：BULK_MAX_RUNNING_JOBS 限制同时运行的作业数。API 提交路径会先调用
    try_acquire_job_slot() 并传 slot_acquired=True；定时任务路径在此处自行占位，
    超限时立即落 failed 终态并抛出 RateLimitedException。
    执行前按作业创建者的当前权限重新计算 scope，权限被收回的目标标记 blocked_by_rbac。
    取消：调用 request_cancel(job_id) 后，未开始的目标在下一个协作点标记 skipped。
    无论执行成功、失败还是内部异常，作业一定会被写入终态（try/finally 保证）。
    """
    slot_held = False

    def _release_slot_once() -> None:
        """提前归还准入槽位。

        必须在写入终态“之前”归还：客户端一旦观察到终态就会立即提交新作业，
        若槽位还等到 finally 才释放，会出现“作业已结束但仍被 429 拒绝”的竞态窗口。
        """
        nonlocal slot_held
        if slot_held:
            release_job_slot_for(job_id)
            slot_held = False

    if slot_acquired:
        slot_held = True
    else:
        if not try_acquire_job_slot():
            # 定时任务/内部调用没有提交阶段的预检查：必须在这里快速失败，
            # 且已创建的 job_execution 不能停留在 pending。
            with contextlib.suppress(Exception):
                await job_repo.mark_unfinished_targets(job_id, status="skipped", error_reason="too_many_running_jobs")
            with contextlib.suppress(Exception):
                await job_repo.update_job_execution(job_id, status="failed", finished_at=datetime.now(tz=UTC))
            raise RateLimitedException("批量作业并发数已达上限（BULK_MAX_RUNNING_JOBS），请稍后重试")
        slot_held = True

    # 绑定槽位归属：看门狗强制作业终态时可立即归还该槽位
    register_job_slot(job_id)

    # 配置/历史数据异常时 max_concurrency 可能为 0：Semaphore(0) 会让作业永久卡死
    semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))
    stop_event = asyncio.Event()
    _running_job_ids.add(job_id)

    settings = get_settings()
    max_runtime = settings.bulk_job_max_runtime_seconds
    deadline = (time.monotonic() + max_runtime) if max_runtime > 0 else None

    # 注册取消信号（cancel 接口经 request_cancel 置位）；注册后复查 DB 状态，
    # 覆盖"作业刚创建、后台任务尚未启动时就收到 cancel"的竞态窗口。
    _cancel_events[job_id] = stop_event
    current_task = asyncio.current_task()
    if current_task is not None:
        # 让优雅停机也能等到调度器触发的作业（它们不走 API 的 _spawn_job_task）
        _background_tasks.add(current_task)
    cancel_watcher: asyncio.Task[None] | None = None
    try:
        # 跨进程取消：轮询 DB 状态（web 角色取消 → scheduler 角色执行）
        cancel_watcher = asyncio.create_task(_watch_db_cancel(job_id, stop_event))
        # 预检（权限解析 / 目标行读取）失败也必须落终态：
        # 对齐 Ansible "每个任务必定产生结果"，否则作业会永远停在 pending。
        try:
            exec_scope = await auth_service.resolve_scope(user_id, operation_type)
            ctx = _ExecContext(
                job_id=job_id,
                user_id=user_id,
                command=command,
                protocol="ssh",  # 由 per-target 决定
                targets=targets,
                semaphore=semaphore,
                error_strategy=error_strategy,
                stop_event=stop_event,
                deadline=deadline,
                allowed_group_ids=None if exec_scope.has_global else exec_scope.group_ids,
                retry_count=max(0, retry_count),
                retry_backoff_base=retry_backoff_base,
                retry_jitter=retry_jitter,
            )
            # 注册到看门狗上下文表：超过 deadline + grace 仍存活时会被强制收尾
            _job_contexts[job_id] = ctx

            current = await job_repo.get_job_execution(job_id)
            if current is not None and current["status"] in ("cancelled", "cancelling"):
                stop_event.set()

            # 先把 pending 的 target DB ID 查出来（用于后续更新）
            all_db_rows = await job_repo.list_job_execution_targets(job_id, limit=len(targets) * 2 + 10)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Bulk job %d preflight failed; forcing terminal state", job_id)
            with contextlib.suppress(Exception):
                await job_repo.mark_unfinished_targets(
                    job_id, status="skipped", error_reason="executor_preflight_failed"
                )
            _release_slot_once()
            with contextlib.suppress(Exception):
                await job_repo.update_job_execution(job_id, status="failed", finished_at=datetime.now(tz=UTC))
            raise

        target_db_ids: list[int | None] = []
        asset_id_to_row: dict[int, Any] = {}
        for row in all_db_rows:
            asset_id_to_row[int(row["asset_id"])] = row
        for t in targets:
            row = asset_id_to_row.get(int(t["asset_id"]))
            target_db_ids.append(int(row["id"]) if row else None)

        # 启动前已被取消：不改写为 running，直接落终态并标记未开始目标
        if stop_event.is_set():
            await job_repo.mark_unfinished_targets(job_id, status="skipped", error_reason="job_cancelled")
            _release_slot_once()
            await job_repo.update_job_execution(
                job_id,
                status="cancelled",
                success_count=0,
                failed_count=0,
                blocked_count=0,
                skipped_count=len(targets),
                unreachable_count=0,
                finished_at=datetime.now(tz=UTC),
            )
            return []

        # 更新 job 状态 → running
        await job_repo.update_job_execution(
            job_id,
            status="running",
            started_at=datetime.now(tz=UTC),
        )

        execution_error: BaseException | None = None
        results: list[dict[str, Any]] = []
        try:
            if strategy == "parallel":
                results = await _run_parallel(ctx, target_db_ids)
            elif strategy == "serial":
                results = await _run_serial(ctx, target_db_ids)
            elif strategy == "rolling":
                if not batch_size or batch_size < 1:
                    raise InvalidArgumentException("滚动执行策略要求 batch_size >= 1")
                results = await _run_rolling(
                    ctx,
                    target_db_ids,
                    batch_size=batch_size,
                    batch_delay_seconds=batch_delay_seconds or 0.0,
                    batch_failure_threshold=batch_failure_threshold,
                )
            else:
                raise InvalidArgumentException(f"未知的执行策略：{strategy}")
        except asyncio.CancelledError:
            stop_event.set()
            # 作业被强行取消（优雅停机兜底）：必须尽力写入终态，避免永远停在 running。
            # 用 shield 防止当前任务已处于取消状态导致 DB 更新也被取消。
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    job_repo.mark_unfinished_targets(job_id, status="skipped", error_reason="job_interrupted")
                )
            counts = {"success": 0, "failed": 0, "blocked": 0, "skipped": 0, "unreachable": 0}
            for r in results:
                if r["status"] in counts:
                    counts[r["status"]] += 1
            # 未完成目标（被中断）计入 skipped，保证 4 类计数之和等于目标总数
            counts["skipped"] += max(0, len(targets) - len(results))
            # 以 DB 目标行为准确认计数（部分结果可能已落库但尚未进入 results）
            with contextlib.suppress(Exception):
                db_counts = await asyncio.shield(job_repo.get_job_target_counts(job_id))
                if db_counts is not None:
                    counts = db_counts
            _release_slot_once()
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    job_repo.update_job_execution(
                        job_id,
                        status="interrupted",
                        success_count=counts["success"],
                        failed_count=counts["failed"],
                        blocked_count=counts["blocked"],
                        skipped_count=counts["skipped"],
                        unreachable_count=counts.get("unreachable", 0),
                        finished_at=datetime.now(tz=UTC),
                    )
                )
            raise
        except Exception as exc:  # noqa: BLE001
            # 策略层异常（如参数错误）不吞掉：记录后作业仍要写入终态
            execution_error = exc
            logger.exception("Bulk job %d execution failed", job_id)

        # 汇总 → 更新最终状态
        status_counts: dict[str, int] = {"success": 0, "failed": 0, "blocked": 0, "skipped": 0, "unreachable": 0}
        for r in results:
            if r["status"] in status_counts:
                status_counts[r["status"]] += 1

        # 终态写入前复查 DB：跨进程取消可能尚未被轮询任务捕获，
        # 不能把用户已取消的作业覆盖成 success（取消优先）。
        try:
            db_status = await job_repo.get_job_status(job_id)
        except Exception:
            db_status = None
        if db_status in ("cancelled", "cancelling"):
            stop_event.set()

        # serial/rolling 在 stop_on_error/取消/熔断时会提前退出：剩余目标不能永远停在
        # pending（UI 会一直转圈），统一落 skipped 并计入统计。
        unfinished = max(0, len(targets) - len(results))
        if unfinished:
            reason = "job_cancelled" if stop_event.is_set() else "stopped_by_error"
            with contextlib.suppress(Exception):
                await job_repo.mark_unfinished_targets(job_id, status="skipped", error_reason=reason)
            status_counts["skipped"] += unfinished

        # 以 DB 目标行为准做最终对账：内存 results 与实际落库结果在取消/异常竞态下
        # 可能短暂不一致，父作业计数必须与目标行严格相符（4 类之和 = total_targets）。
        with contextlib.suppress(Exception):
            db_counts = await job_repo.get_job_target_counts(job_id)
            if db_counts is not None:
                status_counts = db_counts

        final_status = _final_job_status(
            stop_requested=stop_event.is_set(),
            db_status=db_status,
            status_counts=status_counts,
            has_execution_error=execution_error is not None,
            result_count=len(results),
            runtime_exceeded=ctx.runtime_exceeded,
        )

        _release_slot_once()
        await job_repo.update_job_execution(
            job_id,
            status=final_status,
            success_count=status_counts["success"],
            failed_count=status_counts["failed"],
            blocked_count=status_counts["blocked"],
            skipped_count=status_counts["skipped"],
            unreachable_count=status_counts.get("unreachable", 0),
            finished_at=datetime.now(tz=UTC),
        )

        if execution_error is not None:
            raise execution_error

        return results
    finally:
        # 停止取消轮询，避免作业结束后残留后台任务
        if cancel_watcher is not None:
            cancel_watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cancel_watcher
        # 无论成功失败都解除注册，避免 cancel 注册表/后台任务表/准入槽位泄漏
        _cancel_events.pop(job_id, None)
        _job_contexts.pop(job_id, None)
        _running_job_ids.discard(job_id)
        _release_slot_once()
        if current_task is not None:
            _background_tasks.discard(current_task)
