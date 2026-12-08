"""文档与实现一致性校验（常驻，可在回归脚本/CI 中执行）。

文档漂移会让运维按错误命令操作，比代码缺陷更危险。本脚本校验：
1. `docs/OPERATIONS.md`「配置参考」中记录的每个运行参数都真的被 `app/config.py` 读取；
2. 代码中新增的运维参数（BULK_/SFTP_/RETENTION_/SCHEDULER_/TERMINAL_/SSH_/DB_/HTTP_/WS_ 前缀）
   都已在配置参考中记录；
3. 文档中引用的 `scripts/*.py` 文件真实存在；
4. 文档中的 `make <target>` 目标在 Makefile 中存在；
5. 必需环境变量（MASTER_KEY / JWT_SECRET / POSTGRES_DSN / APP_ROLE）都被读取。

退出码：0 通过；1 存在不一致。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECT_ROOT = REPO_ROOT.parent
OPS_DOC = PROJECT_ROOT / "docs" / "OPERATIONS.md"
README = REPO_ROOT / "README.md"
CONFIG_PY = REPO_ROOT / "app" / "config.py"
MAIN_PY = REPO_ROOT / "app" / "main.py"
MAKEFILE = REPO_ROOT / "Makefile"

# 这些前缀属于运维可调参数：代码里存在就必须在文档配置参考中出现
ENFORCED_PREFIXES = (
    "BULK_",
    "SFTP_",
    "RETENTION_",
    "SCHEDULER_",
    "TERMINAL_",
    "SSH_",
    "DB_",
    "HTTP_",
    "WS_",
    "LOGIN_",
)
REQUIRED_ENVS = {"MASTER_KEY", "JWT_SECRET", "POSTGRES_DSN", "APP_ROLE"}

_ENV_NAME_RE = re.compile(r"`([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)`")


def _extract_config_section(text: str) -> str:
    """截取 OPERATIONS.md 的「配置参考」章节。"""
    start = text.find("## 5. 配置参考")
    if start < 0:
        return text
    end = text.find("## 6.", start)
    return text[start:end] if end > 0 else text[start:]


def _implemented_envs() -> set[str]:
    """从 config.py / main.py 提取实际读取的环境变量名。"""
    config_text = CONFIG_PY.read_text(encoding="utf-8")
    names = set(re.findall(r'_getenv(?:_int|_bool)?\(\s*"([A-Z][A-Z0-9_]+)"', config_text))
    # 默认参数形式声明的变量
    if '_parse_master_key(name: str = "MASTER_KEY")' in config_text:
        names.add("MASTER_KEY")
    if '_parse_cors_origins(name: str = "CORS_ORIGINS")' in config_text:
        names.add("CORS_ORIGINS")
    main_text = MAIN_PY.read_text(encoding="utf-8")
    names |= set(re.findall(r'os\.environ\.get\(\s*"([A-Z][A-Z0-9_]+)"', main_text))
    return names


def _documented_envs(text: str) -> set[str]:
    return set(_ENV_NAME_RE.findall(_extract_config_section(text)))


def _makefile_targets() -> set[str]:
    targets: set[str] = set()
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([a-zA-Z0-9_-]+):", line)
        if match:
            targets.add(match.group(1))
    return targets


def main() -> int:
    problems: list[str] = []
    warnings: list[str] = []

    if not OPS_DOC.is_file():
        print(f"FAIL: 找不到 {OPS_DOC}", file=sys.stderr)
        return 1

    ops_text = OPS_DOC.read_text(encoding="utf-8")
    implemented = _implemented_envs()
    documented = _documented_envs(ops_text)

    for name in sorted(documented - implemented):
        problems.append(f"文档记录了 {name}，但 config.py/main.py 未读取该变量")

    enforced = {name for name in implemented if name in REQUIRED_ENVS or name.startswith(ENFORCED_PREFIXES)}
    for name in sorted(enforced - documented):
        problems.append(f"代码读取了 {name}，但 OPERATIONS.md 配置参考未记录")

    for name in sorted(REQUIRED_ENVS - implemented):
        problems.append(f"必需环境变量 {name} 未被读取")

    # 文档中的脚本路径 / make 目标
    docs_to_scan = [OPS_DOC, README]
    make_targets = _makefile_targets()
    for doc in docs_to_scan:
        if not doc.is_file():
            warnings.append(f"跳过不存在的文档 {doc}")
            continue
        text = doc.read_text(encoding="utf-8")
        for line in text.splitlines():
            # 文档可能在"尚未实现/不存在"的语境中提及脚本名，这类引用不要求文件存在
            if "不存在" in line or "未提供" in line or "未实现" in line:
                continue
            for ref in sorted(set(re.findall(r"scripts/([A-Za-z0-9_]+\.py)", line))):
                if not (REPO_ROOT / "scripts" / ref).is_file():
                    problems.append(f"{doc.name} 引用了不存在的 scripts/{ref}")

    for match in sorted(set(re.findall(r"\bmake\s+([a-zA-Z0-9_-]+)", ops_text))):
        if match not in make_targets and match not in {"-C"}:
            problems.append(f"OPERATIONS.md 引用了不存在的 make 目标：{match}")

    # 新增脚本必须在文档中有入口（避免"常驻脚本没人知道怎么用"）
    for script in ("run_soak.py", "production_drill.py", "verify_docs_consistency.py"):
        if (REPO_ROOT / "scripts" / script).is_file() and script not in ops_text:
            problems.append(f"OPERATIONS.md 未记录 scripts/{script} 的使用方式")

    result = {
        "implemented_env_count": len(implemented),
        "documented_env_count": len(documented),
        "problems": problems,
        "warnings": warnings,
    }
    print("DOCS_CHECK_RESULT " + json.dumps(result, ensure_ascii=False))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
