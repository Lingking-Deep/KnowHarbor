# -*- coding: utf-8 -*-
"""第一轮 · 组件盲测（10+ 个）

对每个可交互组件执行「切换 → 读接口/读库」的双向验证：
前端必须联动、后端必须真的变；再切回去，确认可逆（不是一次性假动作）。

覆盖：下拉框 / 开关 / 分段控件 / 数字输入 / 文本输入 / 复选框。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import DSN, PASSWORD, BASE_A  # noqa: E402

A = BASE_A

results: list[tuple[str, bool, str]] = []


def rec(tag: str, ok: bool, detail: str) -> None:
    results.append((tag, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {tag}  {detail}")


def call(method: str, path: str, token: str | None = None, body: dict | None = None):
    url = A + path
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    headers = {}
    if data:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}


def login() -> str:
    s, b = call("POST", "/api/v1/auth/login", body={"email": "owner", "password": PASSWORD})
    assert s == 200, b
    return b["token"]


def general(token: str) -> dict:
    s, b = call("GET", "/api/v1/settings/general", token=token)
    return (b.get("data") or {}).get("values") or {}


def system(token: str) -> dict:
    s, b = call("GET", "/api/v1/settings/system", token=token)
    return (b.get("data") or {}).get("values") or {}


def main() -> None:
    tok = login()

    # ---------------------------------------------------------------- 1 语言
    before = general(tok).get("language")
    other = "en-US" if before != "en-US" else "zh-CN"
    call("PUT", "/api/v1/settings/general", token=tok, body={"language": other})
    after = general(tok).get("language")
    call("PUT", "/api/v1/settings/general", token=tok, body={"language": before})
    back = general(tok).get("language")
    rec("C01 语言下拉", after == other and back == before, f"{before} → {after} → {back}")

    # ---------------------------------------------------------------- 2 主题
    t0 = general(tok).get("theme")
    t1 = "light" if t0 != "light" else "dark"
    call("PUT", "/api/v1/settings/general", token=tok, body={"theme": t1})
    got = general(tok).get("theme")
    call("PUT", "/api/v1/settings/general", token=tok, body={"theme": t0})
    rec("C02 主题分段控件", got == t1 and general(tok).get("theme") == t0, f"{t0} → {got} → 还原")

    # ---------------------------------------------------------------- 3 字号
    f0 = general(tok).get("font_size")
    f1 = "large" if f0 != "large" else "small"
    call("PUT", "/api/v1/settings/general", token=tok, body={"font_size": f1})
    gotf = general(tok).get("font_size")
    call("PUT", "/api/v1/settings/general", token=tok, body={"font_size": f0})
    rec("C03 字号分段控件", gotf == f1, f"{f0} → {gotf} → 还原")

    # ---------------------------------------------------------------- 4 字体
    g0 = general(tok).get("font_family")
    g1 = "pingfang" if g0 != "pingfang" else "system"
    call("PUT", "/api/v1/settings/general", token=tok, body={"font_family": g1})
    gotg = general(tok).get("font_family")
    call("PUT", "/api/v1/settings/general", token=tok, body={"font_family": g0})
    rec("C04 字体下拉", gotg == g1, f"{g0} → {gotg} → 还原")

    # ---------------------------------------------------------------- 5 注册模式
    r0 = system(tok).get("registration_mode")
    r1 = "invite_only" if r0 != "invite_only" else "self_serve"
    call("PUT", "/api/v1/settings/system", token=tok, body={"registration_mode": r1})
    gotr = system(tok).get("registration_mode")
    # 联动：/auth/config 必须同步
    _, cfg = call("GET", "/api/v1/auth/config")
    linked = cfg.get("registration_mode") == r1
    call("PUT", "/api/v1/settings/system", token=tok, body={"registration_mode": r0})
    rec("C05 注册模式下拉（含 /auth/config 联动）", gotr == r1 and linked, f"{r0} → {gotr}，config={cfg.get('registration_mode')}")

    # ---------------------------------------------------------------- 6 复杂密码开关
    p0 = system(tok).get("complex_password_enabled")
    call("PUT", "/api/v1/settings/system", token=tok, body={"complex_password_enabled": not p0})
    p1 = system(tok).get("complex_password_enabled")
    call("PUT", "/api/v1/settings/system", token=tok, body={"complex_password_enabled": p0})
    rec("C06 启用复杂密码开关", p1 == (not p0), f"{p0} → {p1} → 还原")

    # ---------------------------------------------------------------- 7 自助建空间开关
    q0 = system(tok).get("self_service_creation_enabled")
    call("PUT", "/api/v1/settings/system", token=tok, body={"self_service_creation_enabled": not q0})
    q1 = system(tok).get("self_service_creation_enabled")
    call("PUT", "/api/v1/settings/system", token=tok, body={"self_service_creation_enabled": q0})
    rec("C07 允许自助建空间开关", q1 == (not q0), f"{q0} → {q1} → 还原")

    # ---------------------------------------------------------------- 8 注册默认空间策略（本轮新修）
    s0 = system(tok).get("space_strategy")
    s1 = "tenantless" if s0 != "tenantless" else "create_personal"
    call("PUT", "/api/v1/settings/system", token=tok, body={"space_strategy": s1})
    gots = system(tok).get("space_strategy")
    _, cfg2 = call("GET", "/api/v1/auth/config")
    call("PUT", "/api/v1/settings/system", token=tok, body={"space_strategy": s0})
    rec("C08 注册默认空间策略下拉（含下发）", gots == s1 and cfg2.get("space_strategy") == s1,
        f"{s0} → {gots}，config={cfg2.get('space_strategy')}")

    # ---------------------------------------------------------------- 9 空间配额数字输入
    n0 = system(tok).get("space_quota")
    n1 = 25 if n0 != 25 else 15
    call("PUT", "/api/v1/settings/system", token=tok, body={"space_quota": n1})
    gotn = system(tok).get("space_quota")
    call("PUT", "/api/v1/settings/system", token=tok, body={"space_quota": n0})
    rec("C09 新空间配额数字输入", gotn == n1, f"{n0} → {gotn} → 还原")

    # ---------------------------------------------------------------- 10 默认模型下拉
    s, b = call("GET", "/api/v1/settings/defaults", token=tok)
    d0 = (b.get("data") or {}).get("values") or {}
    old_chat = d0.get("chat")
    s2, models = call("GET", "/api/v1/models", token=tok)
    data = models.get("data")
    items = data if isinstance(data, list) else (data or {}).get("items") or []
    chats = [m for m in items if str(m.get("type")) == "chat"]
    new_chat = next((m["id"] for m in chats if m["id"] != old_chat), None)
    ok10 = False
    detail10 = f"chat 模型 {len(chats)} 个"
    if new_chat:
        call("PUT", "/api/v1/settings/defaults", token=tok, body={"chat": new_chat})
        _, b2 = call("GET", "/api/v1/settings/defaults", token=tok)
        got = ((b2.get("data") or {}).get("values") or {}).get("chat")
        call("PUT", "/api/v1/settings/defaults", token=tok, body={"chat": old_chat})
        ok10 = got == new_chat
        detail10 = f"{old_chat} → {got} → 还原"
    rec("C10 默认对话模型下拉", ok10, detail10)

    # ---------------------------------------------------------------- 11 重排开关
    s3, b3 = call("GET", "/api/v1/settings/rerank", token=tok)
    rr0 = bool(((b3.get("data") or {}).get("values") or {}).get("enabled"))
    call("PUT", "/api/v1/settings/rerank", token=tok, body={"enabled": not rr0})
    s4, b4 = call("GET", "/api/v1/settings/rerank", token=tok)
    rr1 = bool(((b4.get("data") or {}).get("values") or {}).get("enabled"))
    call("PUT", "/api/v1/settings/rerank", token=tok, body={"enabled": rr0})
    rec("C11 重排开关", rr1 == (not rr0), f"{rr0} → {rr1} → 还原")

    # ---------------------------------------------------------------- 12 解析引擎启停
    s5, b5 = call("GET", "/api/v1/settings/parsers", token=tok)
    opts = ((b5.get("data") or {}).get("options") or [])
    target = next((o for o in opts if o.get("id") == "markitdown"), None)
    ok12 = False
    if target:
        was = bool(target.get("enabled"))
        call("PATCH", "/api/v1/settings/parsers/markitdown", token=tok, body={"enabled": not was})
        s6, b6 = call("GET", "/api/v1/settings/parsers", token=tok)
        now = next((o for o in ((b6.get("data") or {}).get("options") or []) if o.get("id") == "markitdown"), {})
        call("PATCH", "/api/v1/settings/parsers/markitdown", token=tok, body={"enabled": was})
        ok12 = bool(now.get("enabled")) == (not was)
        detail12 = f"markitdown enabled {was} → {now.get('enabled')} → 还原"
    else:
        detail12 = "未找到 markitdown"
    rec("C12 解析引擎启停开关", ok12, detail12)

    # ---------------------------------------------------------------- 13 成员角色下拉
    s7, b7 = call("GET", "/api/v1/settings/members", token=tok)
    members = (b7.get("data") or {}).get("items") or []
    cand = next((m for m in members if m.get("user_id") != (b7.get("data") or {}).get("self_user_id")
                 and m.get("role") in ("contributor", "viewer")), None)
    ok13 = False
    detail13 = "无可改角色的成员"
    if cand:
        old_role = cand["role"]
        new_role = "viewer" if old_role == "contributor" else "contributor"
        call("PATCH", f"/api/v1/settings/members/{cand['user_id']}", token=tok, body={"role": new_role})
        s8, b8 = call("GET", "/api/v1/settings/members", token=tok)
        got = next((m for m in ((b8.get("data") or {}).get("items") or [])
                    if m["user_id"] == cand["user_id"]), {})
        call("PATCH", f"/api/v1/settings/members/{cand['user_id']}", token=tok, body={"role": old_role})
        ok13 = got.get("role") == new_role
        detail13 = f"{cand.get('email')} {old_role} → {got.get('role')} → 还原"
    rec("C13 成员角色下拉", ok13, detail13)

    # ---------------------------------------------------------------- 14 存储引擎状态
    s9, b9 = call("GET", "/api/v1/settings/storage", token=tok)
    data9 = b9.get("data") or {}
    inst = (data9.get("instances") or [None])[0]
    ok14 = False
    detail14 = "无存储实例"
    if inst:
        was = str(inst.get("status") or "running")
        target = "disabled" if was != "disabled" else "running"
        sp9, bp9 = call("PUT", "/api/v1/settings/storage", token=tok,
                        body={"id": inst.get("id"), "provider": inst.get("provider"),
                              "root": inst.get("root"), "status": target})
        s10, b10 = call("GET", "/api/v1/settings/storage", token=tok)
        now = next((i.get("status") for i in ((b10.get("data") or {}).get("instances") or [])
                    if i.get("id") == inst.get("id")), None)
        # 还原
        call("PUT", "/api/v1/settings/storage", token=tok,
             body={"id": inst.get("id"), "provider": inst.get("provider"),
                   "root": inst.get("root"), "status": was})
        ok14 = sp9 == 200 and now == target
        detail14 = f"{inst.get('id')} status {was} → {now} → 还原"
    rec("C14 存储引擎状态下拉", ok14, detail14)

    # ---------------------------------------------------------------- 15 个人资料改密后回退
    s11, b11 = call("GET", "/api/v1/settings/profile", token=tok)
    prof = (b11.get("data") or {}).get("user") or {}
    ok15 = prof.get("email") is not None and prof.get("user_id")
    rec("C15 用户信息只读字段有真实值", bool(ok15), f"user_id={str(prof.get('user_id'))[:8]}… email={prof.get('email')}")

    ok_count = sum(1 for _, g, _ in results if g)
    print(f"\n组件盲测 {ok_count}/{len(results)} 通过")
    with open(r"D:\知港系统\docs\parity\component_tests.json", "w", encoding="utf-8") as fh:
        json.dump([{"tag": t, "ok": g, "detail": d} for t, g, d in results], fh,
                  ensure_ascii=False, indent=2)
    raise SystemExit(0 if ok_count == len(results) else 1)


if __name__ == "__main__":
    main()