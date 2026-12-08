#!/usr/bin/env python
"""28 条真 A 回归：复用 A 的 Checker，但直连一个真实 uvicorn A（不启动本地替身）。

用法：
    python scripts/real_regression_28.py --a http://127.0.0.1:18010
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

A_SCRIPT = Path(
    r"F:\DSH数据\workspace\knowharbor-demo-3d-a\backend-a\scripts\self_check_chain.py"
)


def load_checker():
    spec = importlib.util.spec_from_file_location("a_self_check_chain", A_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module.Checker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor 28 条真 A 回归")
    parser.add_argument("--a", default="http://127.0.0.1:18010")
    args = parser.parse_args(argv)

    checker = load_checker()(args.a)
    result = checker.run()
    steps = getattr(checker, "steps", [])
    errors = getattr(checker, "errors", [])
    ok = sum(1 for step in steps if step.get("ok"))
    print(f"\n结果：{ok}/{len(steps)} PASS；FAIL={len(errors)}")
    for error in errors:
        print(" -", error)
    # 兼容 A 脚本返回值（dict 或 int）
    if isinstance(result, dict):
        return 0 if not errors and len(steps) >= 28 else 1
    return 0 if not errors and len(steps) >= 28 else 1


if __name__ == "__main__":
    sys.exit(main())
