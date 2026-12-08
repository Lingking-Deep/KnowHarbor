#!/usr/bin/env python3
"""13-B 矩阵断言脚本（附录 C 全量端点 × 上游指纹）。

运行位置：**隔离网络内的 Python 容器**（`knowharbor-v1-test-pyapp`，已挂载
`/nginx-isolated`（只读）与 `/app`），因此可同时访问隔离 Nginx、测试库与
应用侧 JWT 配置；**不打印、不落盘任何 token/密钥**。

用法：
    docker exec -i knowharbor-v1-test-pyapp \
      python /nginx-isolated/run_matrix.py \
        --manifest /nginx-isolated/endpoints.matrix.json \
        --base http://knowharbor-v1-test-nginx13b:8080 \
        --out /tmp/13b_matrix_result.json

判定指纹（13-B-03，**不得仅凭状态码**）：
  - Python：`Content-Type: application/json`（无 `charset`）或 body 含 `"request_id"`；
            指标端点 `text/plain; version=0.0.4`。
  - Go：`Content-Type` 含 `charset=utf-8` 且 body 不含 `"request_id"`；或 Go 404 纯文本。
  - 其它 → unknown（计为失败，需人工定位）。

覆盖（13-B-03/04/05）：
  P 44（38 启用断言 Python + 6 未启用断言 Go）；G 235（226 断言 Go，9 条 P 重叠断言 Python）；
  `^F` 行记录为"单工作空间模式未注册（源码/任务书判定）"；
  附加：优先级、D1 带头一致、/metrics allow/deny、Go 停机、geo 对齐、静态红线。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path

import httpx

PY_CT = "application/json"
METRICS_CT = "text/plain; version=0.0.4"
RESULTS: list[dict] = []
FIX_ERROR: str | None = None


def classify(resp: httpx.Response) -> str:
    ct = (resp.headers.get("content-type") or "").lower()
    body = resp.text or ""
    if METRICS_CT in ct:
        return "python"
    if '"request_id"' in body:
        return "python"
    if "charset=utf-8" in ct and '"request_id"' not in body:
        return "go"
    if "404 page not found" in body:
        return "go"
    if ct.startswith("application/json") and "charset" not in ct:
        return "python"
    return "unknown"


def add(case: dict) -> None:
    RESULTS.append(case)


def probe(client: httpx.Client, base: str, method: str, path: str) -> tuple[httpx.Response | None, str]:
    try:
        r = client.request(method, base + path)
        return r, classify(r)
    except Exception as exc:  # noqa: BLE001
        return None, f"error:{type(exc).__name__}"


# ---------------------------------------------------------------------------
# 认证 fixture（隔离测试库；token 仅在内存生成，不打印/不落盘）
# ---------------------------------------------------------------------------
FIX_PREFIX = "13B-"
RUN = uuid.uuid4().hex[:8]
FIX_USER = f"{FIX_PREFIX}{RUN}-user"
FIX_EMAIL = f"{FIX_USER}@13b.local"
TENANT = 10000


def _dsn() -> str | None:
    url = os.environ.get("PYBACKEND_DATABASE_URL")
    if not url:
        return None
    return url.replace("postgresql+psycopg://", "postgresql://")


def setup_auth_fixture() -> str | None:
    """插入 fixture 用户/成员关系/overlay 成员，返回内存 token（失败返回 None）。

    仅写隔离测试库；`finally` 中清理。token 不打印、不写文件。
    """
    global FIX_ERROR
    dsn = _dsn()
    if not dsn:
        FIX_ERROR = "no_db_url"
        return None
    try:
        if "/app" not in sys.path:
            sys.path.insert(0, "/app")   # 容器内应用代码挂载点（含 app 包）
        import psycopg
        from app.core.config import Settings
        from app.core.security import create_access_token
    except Exception as exc:  # noqa: BLE001
        FIX_ERROR = f"import:{type(exc).__name__}:{str(exc)[:80]}"
        return None

    token, _exp = create_access_token(
        Settings(), user_id=FIX_USER, email=FIX_EMAIL, tenant_id=TENANT
    )
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM overlay_workspaces"
                    " WHERE tenant_id = %s AND deleted_at IS NULL LIMIT 1",
                    (TENANT,),
                )
                row = cur.fetchone()
                if not row:
                    FIX_ERROR = "no_workspace"
                    return None
                ws = row[0]
                cur.execute(
                    "INSERT INTO users (id, username, email, password_hash, tenant_id, is_active,"
                    " can_access_all_tenants, is_system_admin, preferences, created_at, updated_at)"
                    " VALUES (%s,%s,%s,'x',%s,true,false,false,'{}'::jsonb,now(),now())"
                    " ON CONFLICT (id) DO NOTHING",
                    (FIX_USER, FIX_USER, FIX_EMAIL, TENANT),
                )
                cur.execute(
                    "INSERT INTO tenant_members (user_id, tenant_id, role, status, created_at, updated_at)"
                    " SELECT %s,%s,'owner','active',now(),now()"
                    " WHERE NOT EXISTS (SELECT 1 FROM tenant_members WHERE user_id=%s AND tenant_id=%s)",
                    (FIX_USER, TENANT, FIX_USER, TENANT),
                )
                cur.execute(
                    "INSERT INTO overlay_workspace_members (workspace_id, user_id, role, status, created_at, updated_at)"
                    " SELECT %s,%s,'owner','active',now(),now()"
                    " WHERE NOT EXISTS (SELECT 1 FROM overlay_workspace_members"
                    " WHERE workspace_id=%s AND user_id=%s AND deleted_at IS NULL)",
                    (ws, FIX_USER, ws, FIX_USER),
                )
                cur.execute(
                    "INSERT INTO auth_tokens (id, user_id, token, token_type, expires_at, is_revoked,"
                    " created_at, updated_at)"
                    " VALUES (%s,%s,%s,'access_token', now() + interval '1 day', false, now(), now())",
                    (str(uuid.uuid4()), FIX_USER, token),
                )
    except Exception as exc:  # noqa: BLE001
        FIX_ERROR = f"db:{type(exc).__name__}:{str(exc)[:120]}"
        return None
    return token


def cleanup_auth_fixture() -> None:
    dsn = _dsn()
    if not dsn:
        return
    try:
        import psycopg
    except Exception:  # noqa: BLE001
        return
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM auth_tokens WHERE user_id LIKE %s", (f"{FIX_PREFIX}%",))
            cur.execute("DELETE FROM tenant_members WHERE user_id LIKE %s", (f"{FIX_PREFIX}%",))
            cur.execute("DELETE FROM overlay_workspace_members WHERE user_id LIKE %s", (f"{FIX_PREFIX}%",))
            cur.execute("DELETE FROM users WHERE id LIKE %s", (f"{FIX_PREFIX}%",))


# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--base", default="http://knowharbor-v1-test-nginx13b:8080")
    ap.add_argument("--godown-base", default="http://knowharbor-v1-test-nginx13b:8082")
    ap.add_argument("--go-base", default="http://knowharbor-v1-test-app:8080")
    ap.add_argument("--deny-base", default="http://knowharbor-v1-test-nginx13b:8081")
    ap.add_argument("--conf", default="/nginx-isolated/default.conf")
    ap.add_argument("--out", default="/tmp/13b_matrix_result.json")
    ap.add_argument("--with-auth", action="store_true")
    args = ap.parse_args()

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    p_rows, g_rows = manifest["p"], manifest["g"]
    token: str | None = None

    try:
        if args.with_auth:
            token = setup_auth_fixture()

        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            # ---------------- P 集合 ----------------
            for row in p_rows:
                resp, upstream = probe(client, args.base, row["method"], row["probe"])
                expected = "python" if row["enabled"] else "go"
                ok = upstream == expected
                add({
                    "case": f"P#{row['id']}",
                    "group": "P-active" if row["enabled"] else "P-not-enabled",
                    "method": row["method"],
                    "path": row["path"],
                    "probe": row["probe"],
                    "expected": expected,
                    "upstream": upstream,
                    "status": getattr(resp, "status_code", None),
                    "pass": ok,
                    "basis": row["enabled_basis"],
                })

            # ---------------- G 集合 ----------------
            for idx, row in enumerate(g_rows):
                resp, upstream = probe(client, args.base, row["method"], row["probe"])
                expected = row["expected_upstream"]
                ok = upstream == expected
                add({
                    "case": f"G#{idx}:C.6.{row['section']}:{row['line']}",
                    "group": "G",
                    "method": row["method"],
                    "path": row["path"],
                    "probe": row["probe"],
                    "flag": row["flag"],
                    "overlap": row["overlap"],
                    "runtime_unregistered_if_single_workspace": row["runtime_unregistered_if_single_workspace"],
                    "expected": expected,
                    "upstream": upstream,
                    "status": getattr(resp, "status_code", None),
                    "pass": ok,
                })

            # ---------------- 优先级（13-B-04） ----------------
            r_m, up_m = probe(client, args.base, "GET", "/api/v1/tasks/_metrics")
            r_t, up_t = probe(client, args.base, "GET", "/api/v1/tasks/13b-probe")
            add({
                "case": "PRIORITY.metrics_not_swallowed",
                "group": "priority",
                "method": "GET /api/v1/tasks/_metrics vs /api/v1/tasks/13b-probe",
                "expected": "python(401 envelope) ×2",
                "upstream": f"{up_m}/{up_t}",
                "status": f"{getattr(r_m,'status_code',None)}/{getattr(r_t,'status_code',None)}",
                "pass": up_m == "python" and up_t == "python"
                        and getattr(r_m, "status_code", 0) == 401 and getattr(r_t, "status_code", 0) == 401,
            })

            # ---------------- D1 边界（带头与不带头 data 全等） ----------------
            if token:
                hdr = {"Authorization": f"Bearer {token}"}
                r0 = client.get(args.base + "/api/v1/tasks", headers=hdr)
                r_foreign = client.get(args.base + "/api/v1/tasks", headers={**hdr, "X-Tenant-ID": "99999"})
                r_home = client.get(args.base + "/api/v1/tasks", headers={**hdr, "X-Tenant-ID": str(TENANT)})
                def data_of(r):
                    try:
                        return r.json().get("data")
                    except Exception:  # noqa: BLE001
                        return None
                d0, d_f, d_h = data_of(r0), data_of(r_foreign), data_of(r_home)
                add({
                    "case": "D1.tasks_header_ignored",
                    "group": "d1",
                    "method": "GET /api/v1/tasks (no header / X-Tenant-ID:99999 / X-Tenant-ID:10000)",
                    "expected": "data 全等",
                    "upstream": f"{classify(r0)}/{classify(r_foreign)}/{classify(r_home)}",
                    "status": f"{r0.status_code}/{r_foreign.status_code}/{r_home.status_code}",
                    "pass": r0.status_code == r_foreign.status_code == r_home.status_code == 200
                            and d0 is not None and d0 == d_f == d_h,
                })
                # Go 直连：r.Routes() 等价探针（带 token；GET 只读）
                go_targets = [
                    ("go-system-info", "GET", "/api/v1/system/info"),
                    ("go-system-capabilities", "GET", "/api/v1/system/capabilities"),
                    ("go-pin-f", "PUT", "/api/v1/knowledge-bases/13b-probe/pin"),
                    ("go-tenants-f", "GET", "/api/v1/tenants"),
                ]
                for name, gm, gp in go_targets:
                    try:
                        rr = client.request(gm, args.go_base + gp, headers=hdr)
                        up = classify(rr)
                        st = rr.status_code
                    except Exception as exc:  # noqa: BLE001
                        up, st = f"error:{type(exc).__name__}", None
                    add({
                        "case": f"GODIRECT.{name}",
                        "group": "go_direct",
                        "method": f"{gm} {gp}（直连 Go，不经过 Nginx）",
                        "expected": "runtime registration probe",
                        "upstream": up,
                        "status": st,
                        "note": "404/纯文本=未注册；2xx/401 JSON=已注册",
                        "observe": True,
                        "pass": None,
                    })

                # 带 token 的 _metrics 文本
                rm = client.get(args.base + "/api/v1/tasks/_metrics", headers=hdr)
                add({
                    "case": "PRIORITY.metrics_with_token",
                    "group": "metrics",
                    "method": "GET /api/v1/tasks/_metrics (owner token)",
                    "expected": f"200 {METRICS_CT} 含 py_tasks_",
                    "upstream": classify(rm),
                    "status": rm.status_code,
                    "pass": rm.status_code == 200 and METRICS_CT in (rm.headers.get("content-type") or "")
                            and "py_tasks_" in rm.text,
                })
            else:
                add({"case": "D1.tasks_header_ignored", "group": "d1", "pass": None,
                     "upstream": f"SKIPPED: {FIX_ERROR or 'no_token'}", "expected": "data 全等"})
                add({"case": "PRIORITY.metrics_with_token", "group": "metrics", "pass": None,
                     "upstream": f"SKIPPED: {FIX_ERROR or 'no_token'}", "expected": "200 text"})

            # ---------------- 指标 allow / deny（13-B-04/05） ----------------
            allow = client.get(args.base + "/metrics")
            add({
                "case": "METRICS.allow",
                "group": "metrics",
                "method": "GET /metrics（来自 docker 网段 172.16/12）",
                "expected": "200 文本含 py_tasks_",
                "upstream": classify(allow),
                "status": allow.status_code,
                "pass": allow.status_code == 200 and "py_tasks_" in allow.text,
            })
            deny = client.get(args.deny_base + "/metrics")
            add({
                "case": "METRICS.deny",
                "group": "metrics",
                "method": "GET :8081/metrics（geo 仅 10.99/16）",
                "expected": "404 且无指标内容",
                "upstream": classify(deny),
                "status": deny.status_code,
                "pass": deny.status_code == 404 and "py_tasks_" not in deny.text,
            })

            # ---------------- Go 停机（13-B-05） ----------------
            gh = client.get(args.godown_base + "/api/v1/health")
            gsi = client.get(args.godown_base + "/api/v1/system/info")
            gtask = client.get(args.godown_base + "/api/v1/tasks")
            gunreg = client.get(args.godown_base + "/api/v1/definitely-not-registered")
            add({
                "case": "GODOWN.python_ok",
                "group": "godown",
                "method": "GET :8082 /health + /system/info（P 端点，Go 停机）",
                "expected": "200 Python 信封",
                "upstream": f"{classify(gh)}/{classify(gsi)}",
                "status": f"{gh.status_code}/{gsi.status_code}",
                "pass": gh.status_code == 200 and gsi.status_code == 200
                        and classify(gh) == "python" and classify(gsi) == "python",
            })
            add({
                "case": "GODOWN.tasks_python_alive",
                "group": "godown",
                "method": "GET :8082 /api/v1/tasks（匿名）",
                "expected": "401 Python 信封（上游仍为 Python）",
                "upstream": classify(gtask),
                "status": gtask.status_code,
                "pass": gtask.status_code == 401 and classify(gtask) == "python",
            })
            add({
                "case": "GODOWN.unregistered_502",
                "group": "godown",
                "method": "GET :8082 /api/v1/definitely-not-registered",
                "expected": "502（Go 停机，未登记路径回 Go）",
                "upstream": classify(gunreg),
                "status": gunreg.status_code,
                "pass": gunreg.status_code == 502,
            })

            # ---------------- 静态红线与 geo 对齐（读配置） ----------------
            conf_text = Path(args.conf).read_text(encoding="utf-8")
            bare = re.findall(r"location\s+(\^~\s+)?/api/v1/knowledge-bases\b", conf_text)
            add({
                "case": "CONF.no_domain_bare_switch",
                "group": "config",
                "method": "grep 'location [^~ ] /api/v1/knowledge-bases'",
                "expected": "无域级裸切（0 条）",
                "upstream": f"prefix_location_hits={len(bare)}",
                "pass": len(bare) == 0,
            })
            idx_exact = conf_text.find("location = /api/v1/tasks/_metrics")
            idx_regex = conf_text.find("location ~* ^/api/v1/tasks/")
            add({
                "case": "CONF.metrics_before_task_id",
                "group": "config",
                "method": "配置内 _metrics 先于 /tasks 正则",
                "expected": "exact 先出现",
                "upstream": f"exact@{idx_exact} regex@{idx_regex}",
                "pass": idx_exact >= 0 and idx_regex >= 0 and idx_exact < idx_regex,
            })
            geo_block = re.search(r"geo \$metrics_allowed \{(.*?)\}", conf_text, re.S)
            geo_nets = set(re.findall(r"^\s*([0-9a-fA-F:./]+)\s+1;", geo_block.group(1), re.M)) if geo_block else set()
            expected_nets = {"127.0.0.1/32", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"}
            add({
                "case": "CONF.geo_aligned_with_app_defaults",
                "group": "config",
                "method": "geo $metrics_allowed vs Settings.metrics_allowed_networks 默认值",
                "expected": sorted(expected_nets),
                "upstream": sorted(geo_nets),
                "pass": geo_nets == expected_nets,
            })

    finally:
        if args.with_auth:
            cleanup_auth_fixture()

    counts = {}
    for r in RESULTS:
        key = r["group"] + ":" + ("PASS" if r.get("pass") is True else "FAIL" if r.get("pass") is False else "PENDING")
        counts[key] = counts.get(key, 0) + 1

    failed = [r for r in RESULTS if r.get("pass") is False]
    observed = [r for r in RESULTS if r.get("observe")]
    pending = [r for r in RESULTS if r.get("pass") is None and not r.get("observe")]
    result = {
        "base": args.base,
        "manifest_switches": manifest.get("switches"),
        "rows": RESULTS,
        "counts": {
            "total": len(RESULTS),
            "pass": sum(1 for r in RESULTS if r.get("pass") is True),
            "fail": len(failed),
            "pending": len(pending),
            "observed": len(observed),
            **counts,
        },
    }
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    print("=== MATRIX SUMMARY ===")
    print(json.dumps(result["counts"], ensure_ascii=False, indent=1))
    for r in failed:
        print(f"[FAIL] {r['case']} | {r.get('method')} {r.get('path') or r.get('probe')} | "
              f"expected={r.get('expected')} upstream={r.get('upstream')} status={r.get('status')}")
    for r in observed:
        print(f"[OBSERVE] {r['case']} | status={r.get('status')} upstream={r.get('upstream')}")
    for r in pending:
        print(f"[SKIP] {r['case']} | {r.get('upstream')}")
    print(f"RESULT_JSON={args.out}")
    return 0 if not failed and not pending else 1


if __name__ == "__main__":
    sys.exit(main())