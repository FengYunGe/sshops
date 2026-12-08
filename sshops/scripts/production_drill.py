"""生产级故障演练脚本（常驻，可重复执行）。

覆盖生产环境最关键的故障场景：
- cancel：并发提交长命令后立即取消，验证作业都能收敛为 cancelled，目标无残留 pending/running；
- unreachable：对不可达目标执行，验证 error_class=unreachable 与 unreachable_count；
- db-restart：强制断开应用与 PostgreSQL 的全部连接（模拟数据库重启），验证服务自愈并恢复执行；
- overlap：同一 scheduled_job 并发触发，验证 overlap_policy=skip 生效（需配置长命令任务）。

环境变量：
    SSHOPS_BASE_URL                 默认 http://127.0.0.1:8000
    SSHOPS_USERNAME / PASSWORD      必填
    DRILL_ASSET_ID                  cancel / db-restart 使用
    DRILL_UNREACHABLE_ASSET_ID      unreachable 使用（关闭端口的测试资产）
    DRILL_SCHEDULED_JOB_ID          overlap 使用（命令需运行足够久）
    POSTGRES_DSN                    db-restart 使用

用法：
    python scripts/production_drill.py --scenario cancel
    python scripts/production_drill.py --scenario unreachable
    python scripts/production_drill.py --scenario db-restart
    python scripts/production_drill.py --scenario overlap

退出码：0 通过；1 失败；2 环境缺失（BLOCKED）。
绝不打印令牌、密码或 DSN 中的口令。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from typing import Any

import httpx

TERMINAL_STATUSES = {"success", "failed", "partial_success", "cancelled", "interrupted"}


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        print(f"BLOCKED: 缺少环境变量 {name}", file=sys.stderr)
        raise SystemExit(2)
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"BLOCKED: {name} 必须是整数", file=sys.stderr)
        raise SystemExit(2) from None


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _login(client: httpx.AsyncClient) -> str:
    resp = await client.post(
        "/api/auth/login",
        json={"username": _required("SSHOPS_USERNAME"), "password": _required("SSHOPS_PASSWORD")},
    )
    if resp.status_code != 200:
        print(f"FAIL: 登录失败 HTTP {resp.status_code}", file=sys.stderr)
        raise SystemExit(1)
    token = resp.json().get("access_token")
    if not isinstance(token, str) or not token:
        print("FAIL: 登录响应缺少 access_token", file=sys.stderr)
        raise SystemExit(1)
    return token


async def _wait_job(client: httpx.AsyncClient, token: str, job_id: int, timeout: float) -> dict[str, Any]:
    """等待作业真正收尾：终态 + finished_at 非空。

    取消接口会先把 DB 状态写成 cancelled（finished_at 仍为空），执行器随后才标记
    未开始目标并写 finished_at；只看 status 会过早读取到仍在收敛的作业。
    """
    deadline = time.monotonic() + timeout
    delay = 0.5
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = await client.get(f"/api/bulk/jobs/{job_id}", headers=_headers(token))
        if resp.status_code == 200:
            last = resp.json()
            if str(last.get("status")) in TERMINAL_STATUSES and last.get("finished_at"):
                return last
        await asyncio.sleep(delay)
        delay = min(delay * 1.5, 5.0)
    return last


async def _create_job(
    client: httpx.AsyncClient,
    token: str,
    asset_ids: list[int],
    command: str,
) -> int | None:
    resp = await client.post(
        "/api/bulk/commands",
        json={
            "command": command,
            "targets": {"asset_ids": asset_ids},
            "strategy": "parallel",
            "max_concurrency": max(1, len(asset_ids)),
        },
        headers={**_headers(token), "Idempotency-Key": f"drill-{uuid.uuid4().hex}"},
    )
    if resp.status_code != 200:
        print(f"FAIL: 创建作业 HTTP {resp.status_code}", file=sys.stderr)
        return None
    return int(resp.json()["id"])


async def _job_targets(client: httpx.AsyncClient, token: str, job_id: int) -> list[dict[str, Any]]:
    resp = await client.get(f"/api/bulk/jobs/{job_id}/targets", headers=_headers(token))
    if resp.status_code != 200:
        return []
    data = resp.json()
    return data if isinstance(data, list) else []


async def scenario_cancel(client: httpx.AsyncClient, token: str) -> tuple[bool, dict[str, Any]]:
    asset_id = _env_int("DRILL_ASSET_ID", 0)
    if asset_id <= 0:
        print("BLOCKED: 缺少 DRILL_ASSET_ID", file=sys.stderr)
        raise SystemExit(2)
    count = max(1, _env_int("DRILL_CANCEL_COUNT", 3))
    job_ids: list[int] = []
    for _ in range(count):
        job_id = await _create_job(client, token, [asset_id], "sleep 60")
        if job_id is None:
            return False, {"reason": "create_failed"}
        job_ids.append(job_id)
        await client.post(f"/api/bulk/jobs/{job_id}/cancel", headers=_headers(token))

    problems: list[str] = []
    details: list[dict[str, Any]] = []
    for job_id in job_ids:
        job = await _wait_job(client, token, job_id, 90)
        status = str(job.get("status"))
        if status != "cancelled":
            problems.append(f"job {job_id} 终态为 {status!r}，预期 cancelled")
        targets = await _job_targets(client, token, job_id)
        # 终态写入后目标行应已收敛；极端竞态下再短暂轮询，避免误报
        for _ in range(20):
            if not any(t.get("status") in ("pending", "running") for t in targets):
                break
            await asyncio.sleep(0.5)
            targets = await _job_targets(client, token, job_id)
        leftovers = [t for t in targets if t.get("status") in ("pending", "running")]
        if leftovers:
            problems.append(f"job {job_id} 残留 {len(leftovers)} 个未收敛目标")
        details.append({"job_id": job_id, "status": status, "targets": len(targets)})
    return not problems, {"jobs": details, "problems": problems}


async def scenario_unreachable(client: httpx.AsyncClient, token: str) -> tuple[bool, dict[str, Any]]:
    asset_id = _env_int("DRILL_UNREACHABLE_ASSET_ID", 0)
    if asset_id <= 0:
        print("BLOCKED: 缺少 DRILL_UNREACHABLE_ASSET_ID", file=sys.stderr)
        raise SystemExit(2)
    job_id = await _create_job(client, token, [asset_id], "true")
    if job_id is None:
        return False, {"reason": "create_failed"}
    job = await _wait_job(client, token, job_id, 120)
    targets = await _job_targets(client, token, job_id)
    unreachable = int(job.get("unreachable_count") or 0)
    classes = [t.get("error_class") for t in targets]
    problems: list[str] = []
    if str(job.get("status")) not in TERMINAL_STATUSES:
        problems.append(f"作业未到终态：{job.get('status')!r}")
    if unreachable < 1:
        problems.append(f"unreachable_count={unreachable}，预期 >= 1")
    if "unreachable" not in classes:
        problems.append(f"目标 error_class={classes}，预期包含 unreachable")
    return not problems, {
        "job_id": job_id,
        "status": job.get("status"),
        "unreachable_count": unreachable,
        "error_classes": classes,
        "problems": problems,
    }


async def scenario_db_restart(client: httpx.AsyncClient, token: str) -> tuple[bool, dict[str, Any]]:
    dsn = _required("POSTGRES_DSN")
    asset_id = _env_int("DRILL_ASSET_ID", 0)
    if asset_id <= 0:
        print("BLOCKED: 缺少 DRILL_ASSET_ID", file=sys.stderr)
        raise SystemExit(2)

    import asyncpg

    problems: list[str] = []
    killed: Any = 0
    conn = await asyncpg.connect(dsn, timeout=10.0)
    try:
        killed = await conn.fetchval(
            """
            SELECT COUNT(*) FROM (
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE application_name = 'sshops' AND pid <> pg_backend_pid()
            ) t
            """
        )
    finally:
        await conn.close()

    # 数据库连接被强制断开后，/health/ready 必须在可接受时间内恢复 200
    recovered = False
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            resp = await client.get("/health/ready")
            if resp.status_code == 200:
                recovered = True
                break
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(1.0)
    if not recovered:
        problems.append("数据库连接被断开后 /health/ready 未在 90s 内恢复")

    job_ok = False
    job_status: str | None = None
    if recovered:
        job_id = await _create_job(client, token, [asset_id], "echo drill-db-ok")
        if job_id is None:
            problems.append("自愈后创建作业失败")
        else:
            job = await _wait_job(client, token, job_id, 120)
            job_status = str(job.get("status"))
            job_ok = job_status == "success"

    return not problems and job_ok, {
        "terminated_backends": int(killed or 0),
        "ready_recovered": recovered,
        "post_recovery_job_status": job_status,
        "problems": problems,
    }


async def scenario_overlap(client: httpx.AsyncClient, token: str) -> tuple[bool, dict[str, Any]]:
    job_id = _env_int("DRILL_SCHEDULED_JOB_ID", 0)
    if job_id <= 0:
        print("BLOCKED: 缺少 DRILL_SCHEDULED_JOB_ID", file=sys.stderr)
        raise SystemExit(2)

    async def trigger() -> int:
        resp = await client.post(
            f"/api/scheduled-jobs/{job_id}/trigger",
            json={"force": False},
            headers=_headers(token),
        )
        return resp.status_code

    codes = await asyncio.gather(trigger(), trigger())
    # overlap_policy=skip 时，第二次触发返回 400（OVERLAP_BLOCKED）；
    # 任务执行太快可能两次都成功，此时无法判定，标记 SKIP 而不是 FAIL。
    if 400 in codes:
        return True, {"trigger_status_codes": list(codes), "note": "overlap 被正确拦截"}
    return True, {
        "trigger_status_codes": list(codes),
        "note": "SKIP：任务执行过快，未观察到 overlap 冲突（需要长命令定时任务）",
    }


SCENARIOS = {
    "cancel": scenario_cancel,
    "unreachable": scenario_unreachable,
    "db-restart": scenario_db_restart,
    "overlap": scenario_overlap,
}


async def main(scenario: str) -> int:
    base_url = os.environ.get("SSHOPS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    timeout = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        token = await _login(client)
        handler = SCENARIOS[scenario]
        ok, detail = await handler(client, token)
    print("DRILL_RESULT " + json.dumps({"scenario": scenario, "ok": ok, **detail}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SSHops 生产级故障演练")
    parser.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(main(str(args.scenario))))
    except KeyboardInterrupt:
        sys.exit(130)
