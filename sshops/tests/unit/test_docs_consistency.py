"""文档一致性校验测试：确保文档命令/配置不会与实现漂移。"""

from __future__ import annotations

import importlib.util
from pathlib import Path


def test_docs_consistency_passes() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "verify_docs_consistency.py"
    spec = importlib.util.spec_from_file_location("verify_docs_consistency", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main() == 0
