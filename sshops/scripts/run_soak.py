"""生产级 soak / 并发负载脚本（常驻，可重复执行）。

用途：对运行中的 SSHops 持续提交批量作业，验证在高并发下：
- 作业都能到达终态（不存在永久 pending/running）；
- 四类计数之和严格等于 total_targets；
- 准入上限生效（超限返回 429，而不是创建后卡死）；
- 指标端点可读且计数合理。

环境变量：
    SSHOPS_BASE_URL       默认 http://127.0.0.1:8000
    SSHOPS_USERNAME       必填，具备 bulk_command 权限
    SSHOPS_PASSWORD       必填
    SOAK_ASSET_IDS        必填，逗号分隔的资产 ID（建议使用可控测试主机）
    SOAK_COMMAND          默认 "echo soak-ok"
    SOAK_DURATION_SECONDS 默认 60
    SOAK_CONCURRENCY      默认 4
    SOAK_JOB_TIMEOUT      单作业等待终态的最长秒数，默认 120

退出码：0 = 全部不变量通过；1 = 存在违规或请求失败。

绝不打印令牌或密码。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

TERMINAL_STATUSES = {
    "success",
    "failed",
    "partial_success",
    "cancelled",
    "interrupted",
}
COUNT_KEYS = ("success_count", "failed_count", "skipped_count", "blocked_count")


@dataclass
class SoakStats:
    """单个 worker / 全局的统计。"""

    submitted: int = 0
    rejected_429: int = 0
    terminal: int = 0
    request_errors: int = 0
    invariant_violations: list[str] = field(default_factory=list)
    statuses: dict[str, int] = field(default_factory=dict)

    def record_status(self, status: str) -> None:
        self.statuses[status] = self.statuses.get(status, 0) + 1


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer") from None


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"缺少必需环境变量 {name}")
    return value


def _asset_ids() -> list[int]:
    raw = _required("SOAK_ASSET_IDS")
    try:
        ids = [int(part.strip()) for part in raw.split(",") if part.strip()]
    except ValueError:
        raise SystemExit("SOAK_ASSET_IDS 必须是逗号分隔的整数") from None
    if not ids:
        raise SystemExit("SOAK_ASSET_IDS 不能为空")
    return ids


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _login(client: httpx.AsyncClient, username: str, password: str) -> str:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    if resp.status_code != 200:
        raise SystemExit(f"登录失败：HTTP {resp.status_code}")
    payload = resp.json()
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise SystemExit("登录响应缺少 access_token")
    return token


async def _wait_job(
    client: httpx.AsyncClient,
    token: str,
    job_id: int,
    timeout: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    delay = 0.5
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = await client.get(f"/api/bulk/jobs/{job_id}", headers=_headers(token))
        if resp.status_code == 200:
            last = resp.json()
            if str(last.get("status")) in TERMINAL_STATUSES:
                return last
        await asyncio.sleep(delay)
        delay = min(delay * 1.5, 5.0)
    return last


def _check_invariants(job: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    job_id = job.get("id")
    total = int(job.get("total_targets") or 0)
    counted = sum(int(job.get(key) or 0) for key in COUNT_KEYS)
    if total != counted:
        problems.append(f"job {job_id}: total_targets={total} 但四类计数之和={counted}")
    if str(job.get("status")) not in TERMINAL_STATUSES:
        problems.append(f"job {job_id}: 超时仍处于 {job.get('status')!r}")
    return problems


async def _worker(
    client: httpx.AsyncClient,
    token: str,
    asset_ids: list[int],
    command: str,
    worker_id: int,
    stop_at: float,
    job_timeout: float,
    stats: SoakStats,
    lock: asyncio.Lock,
) -> None:
    seq = 0
    while time.monotonic() < stop_at:
        seq += 1
        key = f"soak-{uuid.uuid4().hex}-{worker_id}-{seq}"
        payload = {
            "command": command,
            "targets": {"asset_ids": asset_ids},
            "strategy": "parallel",
            "max_concurrency": min(5, len(asset_ids)),
        }
        try:
            resp = await client.post(
                "/api/bulk/commands",
                json=payload,
                headers={**_headers(token), "Idempotency-Key": key},
            )
        except Exception as exc:  # noqa: BLE001
            async with lock:
                stats.request_errors += 1
            print(f"[worker {worker_id}] submit error: {type(exc).__name__}", file=sys.stderr)
            await asyncio.sleep(1.0)
            continue

        async with lock:
            stats.submitted += 1
        if resp.status_code == 429:
            async with lock:
                stats.rejected_429 += 1
            await asyncio.sleep(0.5)
            continue
        if resp.status_code != 200:
            async with lock:
                stats.request_errors += 1
            print(f"[worker {worker_id}] submit HTTP {resp.status_code}", file=sys.stderr)
            await asyncio.sleep(0.5)
            continue

        job_id = int(resp.json()["id"])
        job = await _wait_job(client, token, job_id, job_timeout)
        problems = _check_invariants(job)
        async with lock:
            stats.terminal += 1
            stats.record_status(str(job.get("status")))
            stats.invariant_violations.extend(problems)


async def main() -> int:
    base_url = os.environ.get("SSHOPS_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    username = _required("SSHOPS_USERNAME")
    password = _required("SSHOPS_PASSWORD")
    asset_ids = _asset_ids()
    command = os.environ.get("SOAK_COMMAND", "echo soak-ok")
    duration = max(5, _env_int("SOAK_DURATION_SECONDS", 60))
    concurrency = max(1, _env_int("SOAK_CONCURRENCY", 4))
    job_timeout = max(10, _env_int("SOAK_JOB_TIMEOUT", 120))

    timeout = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
    limits = httpx.Limits(max_connections=concurrency + 4, max_keepalive_connections=concurrency + 4)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client:
        token = await _login(client, username, password)

        metrics_before: dict[str, Any] | None = None
        try:
            resp = await client.get("/api/ops/metrics", headers=_headers(token))
            if resp.status_code == 200:
                metrics_before = resp.json()
        except Exception:  # noqa: BLE001
            metrics_before = None

        stats = SoakStats()
        lock = asyncio.Lock()
        stop_at = time.monotonic() + duration
        print(
            f"soak start: workers={concurrency}, duration={duration}s, assets={asset_ids}",
            flush=True,
        )
        await asyncio.gather(
            *(
                _worker(
                    client,
                    token,
                    asset_ids,
                    command,
                    i,
                    stop_at,
                    job_timeout,
                    stats,
                    lock,
                )
                for i in range(concurrency)
            )
        )

        metrics_after: dict[str, Any] | None = None
        try:
            resp = await client.get("/api/ops/metrics", headers=_headers(token))
            if resp.status_code == 200:
                metrics_after = resp.json()
        except Exception:  # noqa: BLE001
            metrics_after = None

    summary: dict[str, Any] = {
        "submitted": stats.submitted,
        "terminal": stats.terminal,
        "rejected_429": stats.rejected_429,
        "request_errors": stats.request_errors,
        "statuses": stats.statuses,
        "invariant_violations": stats.invariant_violations[:50],
        "metrics_available": metrics_before is not None,
        "metrics_running_jobs_after": (
            metrics_after.get("bulk", {}).get("running_jobs") if metrics_after is not None else None
        ),
    }
    print("SOAK_RESULT " + json.dumps(summary, ensure_ascii=False))

    ok = (
        not stats.invariant_violations
        and stats.request_errors == 0
        and stats.terminal > 0
        and (metrics_after is None or metrics_after.get("bulk", {}).get("running_jobs", 0) == 0)
    )
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
