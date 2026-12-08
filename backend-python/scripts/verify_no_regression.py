# -*- coding: utf-8 -*-
"""前端零改动基线校验（SETTINGS_FULL_TASK 验收）。

做什么
------
1. 读取 ``BASELINE_HASHES.json``（``{"root": ..., "files": {相对路径: sha256},
   "excluded_editable": [...]}``），逐文件算 sha256 与基线比对。
2. 扫描 ``frontend-vue/src`` 下**基线之外的新增文件**：只允许出现在
   ``views/settings/**`` 与 ``api/settings.ts``；其它任何新增文件都算违规。
3. 基线文件缺失（被删）也算违规。

运行方式
--------
    cd D:\\知港系统\\backend-python
    .venv\\Scripts\\python.exe scripts\\verify_no_regression.py

退出码：全部通过 0，否则 1。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

BASELINE_PATH = Path(__file__).resolve().parents[2] / "BASELINE_HASHES.json"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def is_allowed_new(rel: str, excluded_editable: list[str]) -> bool:
    """新增文件是否落在允许编辑区（views/settings/** 与 api/settings.ts）。"""
    for pattern in excluded_editable:
        if pattern.endswith("/**"):
            prefix = pattern[: -len("/**")]
            if rel == prefix or rel.startswith(prefix + "/"):
                return True
        elif rel == pattern:
            return True
    return False


def main() -> int:
    if not BASELINE_PATH.exists():
        print(f"[FAIL] 找不到基线文件：{BASELINE_PATH}")
        return 1

    try:
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 基线文件解析失败：{exc}")
        return 1

    root = Path(baseline["root"])
    files: dict[str, str] = baseline.get("files", {})
    excluded: list[str] = baseline.get("excluded_editable", [])

    if not root.exists():
        print(f"[FAIL] 前端源码根目录不存在：{root}")
        return 1

    mismatched: list[tuple[str, str, str]] = []  # (rel, expected, actual)
    missing: list[str] = []
    for rel, expected in sorted(files.items()):
        target = root / rel
        if not target.exists():
            missing.append(rel)
            continue
        actual = sha256_of(target)
        if actual != expected:
            mismatched.append((rel, expected, actual))

    # 扫描基线之外的新文件
    baseline_set = set(files.keys())
    extra: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in baseline_set:
            continue
        if is_allowed_new(rel, excluded):
            continue
        extra.append(rel)

    total = len(files)
    ok = not mismatched and not missing and not extra

    if ok:
        print(f"[OK]   {total}/{total} frontend 源码与基线一致")
        return 0

    print("[FAIL] frontend 源码与基线不一致")
    if missing:
        print(f"  —— 基线文件缺失（被删除）{len(missing)} 个 ——")
        for rel in missing:
            print(f"  [缺失] {rel}")
    if mismatched:
        print(f"  —— 哈希不一致 {len(mismatched)} 个 ——")
        for rel, expected, actual in mismatched:
            print(f"  [改动] {rel}")
            print(f"         期望 sha256: {expected}")
            print(f"         实际 sha256: {actual}")
    if extra:
        print(f"  —— 基线之外的新增文件 {len(extra)} 个（仅允许 views/settings/** 与 api/settings.ts）——")
        for rel in extra:
            print(f"  [新增] {rel}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
