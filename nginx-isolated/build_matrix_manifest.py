#!/usr/bin/env python3
"""生成 13-B 矩阵清单（附录 C 全量端点）——只读任务书，不发起网络请求。

用法（宿主侧执行，生成后可随配置一起交付）：

    python nginx-isolated/build_matrix_manifest.py \
        --taskbook "J:\\知港系统\\docs\\handover\\dsh\\M2-08\\M2_08_BATCH1_DSH_EXECUTION_TASKBOOK.md" \
        --out nginx-isolated/endpoints.matrix.json \
        --auth-enabled --kb-create off --kb-update off --kb-delete off --kb-delete-native off --kb-member off

输出结构：
  {
    "source": {...任务书路径/行号/校验...},
    "switches": {...隔离环境实际开关值（由调用方传入，脚本不猜）...},
    "p": [44 条：附录 C.1–C.5，含 enabled 与判定依据],
    "g": [235 条：附录 C.6.1–C.6.7，含 flag(^C/^F/G)、归一化路径、探针路径与期望上游],
    "counts": {...}
  }

说明：
- `path` 保留任务书原样（含 `:id` / `{kb_id}` / `*slug`）；
- `norm` = 参数槽归一化为 `{}` 的路径，用于 P/G 重叠判定；
- `probe` = 把参数槽替换为固定探针值 `13b-probe`（`*any` → `index.html`），
  仅用于 curl/HTTP 断言，不写入任何配置；
- 本脚本不做任何开关推断：开关值必须由调用方显式传入（缺失即视为关闭并记录）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

P_ROW = re.compile(r"^\|\s*(\d+)\s*\|\s*(GET|POST|PUT|PATCH|DELETE)\s*\|\s*`([^`]+)`\s*\|\s*([^|]*)\|")
G_ROW = re.compile(r"^\|\s*(GET|POST|PUT|PATCH|DELETE)\s*\|\s*`([^`]+)`\s*\|\s*([^|]*)\|")

# 附录 C 的行区间（任务书 V-3.3）
P_LINES = (663, 736)
G_LINES = (737, 1061)


def norm_path(path: str) -> str:
    p = re.sub(r"\{[^}]+\}", "{}", path)
    p = re.sub(r":[A-Za-z_][A-Za-z0-9_]*", "{}", p)
    p = re.sub(r"\*[A-Za-z_][A-Za-z0-9_]*", "{}", p)
    return p


def probe_path(path: str) -> str:
    p = path.replace("*any", "index.html")
    p = re.sub(r"\{[^}]+\}", "13b-probe", p)
    p = re.sub(r":[A-Za-z_][A-Za-z0-9_]*", "13b-probe", p)
    p = re.sub(r"\*[A-Za-z_][A-Za-z0-9_]*", "13b-probe", p)
    return p


def load_rows(taskbook: Path):
    lines = taskbook.read_text(encoding="utf-8").splitlines()

    p_rows = []
    for i in range(P_LINES[0], P_LINES[1] + 1):
        m = P_ROW.match(lines[i - 1])
        if m:
            p_rows.append(
                {
                    "id": int(m.group(1)),
                    "method": m.group(2),
                    "path": m.group(3).strip(),
                    "upstream_raw": m.group(4).strip(),
                    "line": i,
                }
            )

    g_rows = []
    section = None
    for i in range(G_LINES[0], G_LINES[1] + 1):
        line = lines[i - 1]
        sec = re.match(r"^#### C\.6\.(\d)", line)
        if sec:
            section = sec.group(1)
        m = G_ROW.match(line)
        if m:
            g_rows.append(
                {
                    "section": section,
                    "method": m.group(1),
                    "path": m.group(2).strip(),
                    "flag_raw": m.group(3).strip(),
                    "line": i,
                }
            )
    return p_rows, g_rows


def p_enabled(pid: int, sw: dict) -> tuple[bool, str]:
    if 1 <= pid <= 4:
        return True, "C.1 既有验收端点"
    if 5 <= pid <= 10:
        return bool(sw["auth"]), "C.2 auth_enabled"
    if 11 <= pid <= 31:
        return True, "C.3 M2-01 已验收"
    if pid in (32, 33):
        return True, "C.4 既有读取路径"
    if pid == 34:
        return bool(sw["kb_create"]), "C.4 kb_create_enabled"
    if pid == 35:
        return bool(sw["kb_update"]), "C.4 kb_update_enabled"
    if pid == 36:
        return bool(sw["kb_delete"] or sw["kb_delete_native"]), "C.4 kb_delete_enabled/kb_delete_native_enabled"
    if pid in (37, 38, 39):
        return bool(sw["kb_member"]), "C.4 kb_member_enabled"
    if 40 <= pid <= 44:
        return True, "C.5 13-A/13-D 后启用"
    return False, "未登记"


def g_flag(raw: str) -> str:
    for flag in ("G^C", "G^F"):
        if raw.startswith(flag):
            return flag
    return "G"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--taskbook", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--auth-enabled", action="store_true")
    for name in ("kb-create", "kb-update", "kb-delete", "kb-delete-native", "kb-member"):
        ap.add_argument(f"--{name}", choices=("on", "off"), default="off")
    args = ap.parse_args()

    taskbook = Path(args.taskbook)
    sw = {
        "auth": bool(args.auth_enabled),
        "kb_create": args.kb_create == "on",
        "kb_update": args.kb_update == "on",
        "kb_delete": args.kb_delete == "on",
        "kb_delete_native": args.kb_delete_native == "on",
        "kb_member": args.kb_member == "on",
    }

    p_rows, g_rows = load_rows(taskbook)

    p_out = []
    for row in p_rows:
        enabled, why = p_enabled(row["id"], sw)
        p_out.append({**row, "norm": norm_path(row["path"]), "probe": probe_path(row["path"]),
                      "enabled": enabled, "enabled_basis": why})

    p_active = {(r["method"], r["norm"]) for r in p_out if r["enabled"]}
    p_disabled = {(r["method"], r["norm"]) for r in p_out if not r["enabled"]}

    g_out = []
    for row in g_rows:
        flag = g_flag(row["flag_raw"])
        key = (row["method"], norm_path(row["path"]))
        if key in p_active:
            expect = "python"          # C.7：同路径同方法 P 优先（重叠）
            overlap = "active_p"
        elif key in p_disabled:
            expect = "go"              # 开关关闭：冻结"保持 Go"（C.8 明确不得路由到 Python）
            overlap = "disabled_p"
        else:
            expect = "go"
            overlap = "none"
        g_out.append(
            {
                **row,
                "flag": flag,
                "norm": key[1],
                "probe": probe_path(row["path"]),
                "expected_upstream": expect,
                "overlap": overlap,
                # ^F 在 KNOWHARBOR_SINGLE_WORKSPACE_MODE=true 下不注册（任务书 C.6 标注 + C.8.4）
                "runtime_unregistered_if_single_workspace": flag == "G^F",
            }
        )

    counts = {
        "p_total": len(p_out),
        "p_enabled": sum(1 for r in p_out if r["enabled"]),
        "p_disabled": sum(1 for r in p_out if not r["enabled"]),
        "g_total": len(g_out),
        "g_by_flag": {f: sum(1 for r in g_out if r["flag"] == f) for f in ("G", "G^C", "G^F")},
        "g_expect_python_overlap": sum(1 for r in g_out if r["expected_upstream"] == "python"),
        "g_expect_go": sum(1 for r in g_out if r["expected_upstream"] == "go"),
        "g_by_section": {s: sum(1 for r in g_out if r["section"] == s) for s in ("1", "2", "3", "7")},
    }

    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "taskbook": str(taskbook),
            "sha256": hashlib.sha256(taskbook.read_bytes()).hexdigest().upper(),
            "p_lines": list(P_LINES),
            "g_lines": list(G_LINES),
        },
        "switches": sw,
        "p": p_out,
        "g": g_out,
        "counts": counts,
    }
    out = Path(args.out)
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(counts, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())