# -*- coding: utf-8 -*-
"""S1：重新生成前端零改动基线（BASELINE_HASHES.json）。

规则严格按任务书：
- root = D:\\知港系统\\frontend-vue\\src
- 收录 .vue / .ts / .css（*.d.ts 也收，因为后缀是 .ts）
- 排除 views/settings/** 与 api/settings.ts（设置中心是自由改动区）
- 路径用 / 分隔、相对 src
- files[rel] = sha256(原始字节)
"""

import hashlib
import json
from pathlib import Path

SRC = Path(r"D:\知港系统\frontend-vue\src")
OUT = Path(r"D:\知港系统\BASELINE_HASHES.json")
EXCLUDED = ["views/settings/**", "api/settings.ts"]
EXTS = {".vue", ".ts", ".css"}


def excluded(rel: str) -> bool:
    for p in EXCLUDED:
        if p.endswith("/**"):
            pre = p[:-3]
            if rel == pre or rel.startswith(pre + "/"):
                return True
        elif rel == p:
            return True
    return False


files: dict[str, str] = {}
skipped: list[str] = []
for fp in sorted(SRC.rglob("*")):
    if not fp.is_file() or fp.suffix not in EXTS:
        continue
    rel = fp.relative_to(SRC).as_posix()
    if excluded(rel):
        skipped.append(rel)
        continue
    files[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()

payload = {
    "created_at": "2026-12-08 11:40:00",
    "purpose": "8 个业务页面 + i18n/工具层 + 全局样式的零改动基线（2026-12-08 更新，含 i18n 与 SpaceDetailView）",
    "root": r"D:\知港系统\frontend-vue\src",
    "excluded_editable": EXCLUDED,
    "files": files,
}

prev = {}
if OUT.exists():
    prev = json.loads(OUT.read_text(encoding="utf-8")).get("files", {}) or {}

OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

added = sorted(set(files) - set(prev))
removed = sorted(set(prev) - set(files))
changed = sorted(k for k in files if k in prev and files[k] != prev[k])

print(f"files: {len(files)}（旧 {len(prev)}）")
print(f"排除（自由改动区）：{len(skipped)} 个")
for s in skipped:
    print("  skip:", s)
print(f"新增 {len(added)}：{added}")
print(f"移除 {len(removed)}：{removed}")
print(f"内容变化 {len(changed)} 个")
for c in changed:
    print("  changed:", c)

for must in (
    "i18n/index.ts",
    "i18n/runtime.ts",
    "styles/parity.css",
    "utils/highlight.ts",
    "views/SpaceDetailView.vue",
):
    print(("OK  " if must in files else "MISS") + " " + must)