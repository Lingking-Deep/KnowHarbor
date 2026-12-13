# -*- coding: utf-8 -*-
"""kb_members 授权回填与角色规范化（2026-12-12 · H4 批次）。

背景
----
H4 把空间可见性收紧为：工作空间 owner 可见本租户全部空间；其余账号只认
kb_members 的 live 行，且角色必须是 viewer / editor / manager。上线前要做两件事：

1. ``--grant USER=ROLE``：给演示账号补显式授权；
2. ``--normalize-roles``：把绕过授权接口写入的非法角色（如 role='owner'）规范化。

用法（在 backend-python 目录下）
--------------------------------
    python scripts/backfill_kb_members.py --normalize-roles --grant editor=editor --grant viewer=viewer
    python scripts/backfill_kb_members.py --normalize-roles --grant editor=editor --grant viewer=viewer --apply

默认 dry-run：只读事务（READ ONLY），不写任何行。
``--apply``：单个事务内写入，任一校验失败整批回滚。

数据边界
--------
- 只写 kb_members；不物理删除、不复活软删行、不改表结构。
- 输出不含连接串、口令、邮箱；账号显示为 username(user_id 前 8 位)。
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _local_config import DSN  # noqa: E402

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

VALID_ROLES = ("viewer", "editor", "manager")
NORMALIZE_FROM = "owner"
NORMALIZE_TO = "manager"
NORMALIZE_WS_ROLES = ("owner", "admin")

EXIT_OK = 0
EXIT_DB_ERROR = 1
EXIT_ABORT = 2


class Abort(Exception):
    """校验失败：整批中止，不写任何行。"""


# ------------------------------------------------------------------ 展示工具
def uid8(user_id: Any) -> str:
    return str(user_id or "")[:8]


def show_token(token: str) -> str:
    """回显操作者输入的账号时不暴露邮箱。"""
    return "<email>" if "@" in token else token


def _redact(msg: str) -> str:
    msg = re.sub(r"://\S+", "://<redacted>", msg)
    return re.sub(r"(?i)(password\s*=\s*)\S+", r"\1<redacted>", msg)


def uname(data: dict[str, Any], user_id: Any) -> str:
    u = data["users"].get(str(user_id))
    return str(u["username"]) if u else "<用户不存在>"


def who(u: dict[str, Any]) -> str:
    return f"{u['username']}({uid8(u['id'])})"


def kb_name(data: dict[str, Any], kb_id: Any) -> str:
    kb = data["kbs"].get(str(kb_id))
    return str(kb["name"]) if kb else "<空间不存在>"


def _sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


# ------------------------------------------------------------------ 参数
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="kb_members 授权回填 / 角色规范化（默认 dry-run）")
    p.add_argument(
        "--grant",
        action="append",
        default=[],
        metavar="USER=ROLE",
        help="USER 为 username 或 email（精确匹配）；ROLE 只允许 viewer/editor/manager；可重复",
    )
    p.add_argument(
        "--spaces",
        default="",
        metavar="ID1,ID2",
        help="只作用于 --grant：只给这些空间授权；不传 = 该租户全部未删除空间",
    )
    p.add_argument("--normalize-roles", action="store_true", help="规范化 live 行中的非法 KB 角色")
    p.add_argument("--apply", action="store_true", help="真正写入（不带则为 dry-run）")
    return p.parse_args(argv)


def parse_grants(raw: list[str]) -> list[tuple[str, str]]:
    grants: list[tuple[str, str]] = []
    for item in raw:
        if "=" not in item:
            raise Abort(f"--grant 格式应为 USER=ROLE：{show_token(item)}")
        user, _, role = item.partition("=")
        user, role = user.strip(), role.strip().lower()
        if not user:
            raise Abort("--grant 缺少 USER")
        if role not in VALID_ROLES:
            raise Abort(f"--grant 角色只允许 {'/'.join(VALID_ROLES)}：{show_token(user)}={role}")
        grants.append((user, role))
    return grants


# ------------------------------------------------------------------ 读数据
def load(cur: Any) -> dict[str, Any]:
    cur.execute(
        "SELECT id, username, email, tenant_id, deleted_at IS NOT NULL AS deleted FROM users"
    )
    users = {str(r["id"]): r for r in cur.fetchall()}
    cur.execute(
        "SELECT user_id, tenant_id, role, status FROM tenant_members WHERE deleted_at IS NULL"
    )
    tms = cur.fetchall()
    cur.execute(
        "SELECT id, name, tenant_id, deleted_at IS NOT NULL AS deleted FROM knowledge_bases"
    )
    kbs = {str(r["id"]): r for r in cur.fetchall()}
    cur.execute(
        "SELECT id, kb_id, user_id, role FROM kb_members WHERE deleted_at IS NULL ORDER BY id"
    )
    members = cur.fetchall()
    return {"users": users, "tms": tms, "kbs": kbs, "members": members}


def ws_role(data: dict[str, Any], user_id: Any, tenant_id: Any) -> str | None:
    """用户在该租户的 active 工作空间角色；没有 active 行返回 None。"""
    for tm in data["tms"]:
        if (
            str(tm["user_id"]) == str(user_id)
            and tm["tenant_id"] == tenant_id
            and tm["status"] == "active"
        ):
            return str(tm["role"] or "")
    return None


def active_tenants(data: dict[str, Any], user_id: Any) -> set[Any]:
    return {
        tm["tenant_id"]
        for tm in data["tms"]
        if str(tm["user_id"]) == str(user_id) and tm["status"] == "active"
    }


# ------------------------------------------------------------------ 计划
def resolve_user(data: dict[str, Any], token: str) -> dict[str, Any]:
    hits = {
        uid: u
        for uid, u in data["users"].items()
        if u["username"] == token or (u["email"] or "") == token
    }
    if not hits:
        raise Abort(f"--grant 账号不存在：{show_token(token)}")
    if len(hits) > 1:
        raise Abort(f"--grant 账号匹配到多个用户：{show_token(token)}")
    u = next(iter(hits.values()))
    if u["deleted"]:
        raise Abort(f"--grant 账号已软删：{who(u)}")
    if not active_tenants(data, u["id"]):
        raise Abort(f"--grant 账号没有任何 active tenant_members 行：{who(u)}")
    return u


def resolve_targets(
    data: dict[str, Any], resolved: list[tuple[dict[str, Any], str]], space_ids: list[str]
) -> tuple[Any, list[str]]:
    kbs = data["kbs"]
    if space_ids:
        for s in space_ids:
            kb = kbs.get(s)
            if kb is None:
                raise Abort(f"--spaces 空间不存在：{s}")
            if kb["deleted"]:
                raise Abort(f"--spaces 空间已软删：{s}")
        tenants = {kbs[s]["tenant_id"] for s in space_ids}
        if len(tenants) != 1:
            raise Abort("--spaces 跨多个租户")
        tenant = tenants.pop()
    else:
        common: set[Any] | None = None
        for u, _ in resolved:
            act = active_tenants(data, u["id"])
            common = act if common is None else common & act
        if not common:
            raise Abort("目标账号没有共同的 active 工作空间")
        if len(common) > 1:
            raise Abort("目标账号同时属于多个工作空间，请用 --spaces 指定空间以确定租户")
        tenant = common.pop()
    for u, _ in resolved:
        if ws_role(data, u["id"], tenant) is None:
            raise Abort(f"目标账号在租户 {tenant} 没有 active tenant_members 行：{who(u)}")
    if space_ids:
        targets = list(dict.fromkeys(space_ids))
    else:
        targets = sorted(
            (k for k, v in kbs.items() if v["tenant_id"] == tenant and not v["deleted"]),
            key=lambda k: (str(kbs[k]["name"] or ""), k),
        )
    if not targets:
        raise Abort(f"租户 {tenant} 没有未删除的空间")
    return tenant, targets


def build_plan(
    data: dict[str, Any], grants: list[tuple[str, str]], space_ids: list[str], normalize: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], Any, list[str]]:
    kbs, members = data["kbs"], data["members"]
    updates: dict[Any, dict[str, Any]] = {}
    inserts: list[dict[str, Any]] = []
    abnormal: list[dict[str, Any]] = []

    if normalize:
        for m in members:
            role = str(m["role"] or "")
            if role in VALID_ROLES:
                continue
            kb = kbs.get(str(m["kb_id"]))
            wr = ws_role(data, m["user_id"], kb["tenant_id"]) if kb else None
            if role == NORMALIZE_FROM and wr in NORMALIZE_WS_ROLES:
                updates[m["id"]] = {
                    "row_id": m["id"],
                    "user_id": str(m["user_id"]),
                    "kb_id": str(m["kb_id"]),
                    "old": role,
                    "new": NORMALIZE_TO,
                    "source": "normalize",
                }
            else:
                where = "空间不存在" if kb is None else f"工作空间角色={wr or '无 active 行'}"
                abnormal.append(
                    {
                        "row_id": m["id"],
                        "user_id": str(m["user_id"]),
                        "kb_id": str(m["kb_id"]),
                        "role": role,
                        "reason": f"非法角色 {role!r}；{where}",
                    }
                )

    tenant: Any = None
    targets: list[str] = []
    if grants:
        resolved: list[tuple[dict[str, Any], str]] = []
        seen: set[str] = set()
        for token, role in grants:
            u = resolve_user(data, token)
            if str(u["id"]) in seen:
                raise Abort(f"同一账号在 --grant 中重复出现：{who(u)}")
            seen.add(str(u["id"]))
            resolved.append((u, role))
        tenant, targets = resolve_targets(data, resolved, space_ids)

        by_pair: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for m in members:
            by_pair[(str(m["user_id"]), str(m["kb_id"]))].append(m)

        for u, role in resolved:
            uid = str(u["id"])
            for kb_id in targets:
                rows = by_pair.get((uid, kb_id), [])
                if len(rows) > 1:
                    ids = ",".join(str(r["id"]) for r in rows)
                    raise Abort(f"{who(u)} 在空间 {kb_id} 有多条 live 授权行（id={ids}），需人工处理")
                if not rows:
                    inserts.append(
                        {"row_id": None, "user_id": uid, "kb_id": kb_id, "old": None,
                         "new": role, "source": "grant"}
                    )
                    continue
                r = rows[0]
                pending = updates.get(r["id"])
                current = pending["new"] if pending else str(r["role"] or "")
                if current == role:
                    continue
                if pending:
                    pending["new"] = role
                    pending["source"] = "normalize+grant"
                else:
                    updates[r["id"]] = {
                        "row_id": r["id"], "user_id": uid, "kb_id": kb_id,
                        "old": str(r["role"] or ""), "new": role, "source": "grant",
                    }

    return list(updates.values()), inserts, abnormal, tenant, targets


def effective(
    data: dict[str, Any], updates: list[dict[str, Any]] = (), inserts: list[dict[str, Any]] = ()  # type: ignore[assignment]
) -> list[tuple[str, str, str]]:
    rows = {m["id"]: [str(m["user_id"]), str(m["kb_id"]), str(m["role"] or "")] for m in data["members"]}
    for p in updates:
        rows[p["row_id"]][2] = p["new"]
    out = [(v[0], v[1], v[2]) for v in rows.values()]
    out += [(p["user_id"], p["kb_id"], p["new"]) for p in inserts]
    return out


# ------------------------------------------------------------------ 输出
def print_isolated(data: dict[str, Any]) -> None:
    print("\n## 孤立 / 可疑授权行（live）")
    rows = []
    for m in data["members"]:
        kb = data["kbs"].get(str(m["kb_id"]))
        u = data["users"].get(str(m["user_id"]))
        reasons = []
        if kb is None:
            status = "不存在"
            reasons.append("空间不存在")
        elif kb["deleted"]:
            status = "已软删"
            reasons.append("空间已软删")
        else:
            status = "正常"
        if u is None:
            reasons.append("用户不存在")
        elif u["deleted"]:
            reasons.append("用户已软删")
        if kb is not None and u is not None and ws_role(data, m["user_id"], kb["tenant_id"]) is None:
            reasons.append("用户在该空间租户无 active 成员行")
        if reasons:
            rows.append((m, status, "；".join(reasons)))
    if not rows:
        print("（无）")
        return
    print("| 行 id | username | user_id前8 | 空间 id | 空间名 | 空间状态 | role | 原因 |")
    print("|---|---|---|---|---|---|---|---|")
    for m, status, reason in rows:
        print(
            f"| {m['id']} | {uname(data, m['user_id'])} | {uid8(m['user_id'])} | {m['kb_id']} | "
            f"{kb_name(data, m['kb_id'])} | {status} | {m['role']} | {reason} |"
        )


def print_matrix(title: str, data: dict[str, Any], tenants: set[Any], eff: list[tuple[str, str, str]]) -> None:
    print(f"\n## {title}")
    print("| 账号 | user_id前8 | 租户 | 工作空间角色 | 可见数 / 总数 | 各空间 kb 角色 |")
    print("|---|---|---|---|---|---|")
    for tid in sorted(tenants, key=str):
        spaces = {k for k, v in data["kbs"].items() if v["tenant_id"] == tid and not v["deleted"]}
        grants: dict[str, dict[str, str]] = defaultdict(dict)
        for uid, kb_id, role in eff:
            if kb_id in spaces and role in VALID_ROLES:
                grants[uid][kb_id] = role
        seen: set[str] = set()
        tms = sorted(
            (tm for tm in data["tms"] if tm["tenant_id"] == tid and tm["status"] == "active"),
            key=lambda tm: uname(data, tm["user_id"]),
        )
        for tm in tms:
            uid = str(tm["user_id"])
            if uid in seen:
                continue
            seen.add(uid)
            role = str(tm["role"] or "")
            if role == "owner":
                vis, detail = len(spaces), "全部（owner 规则）"
            else:
                mine = grants.get(uid, {})
                vis = len(mine)
                detail = ", ".join(f"{r}×{n}" for r, n in sorted(Counter(mine.values()).items())) or "—"
            print(f"| {uname(data, uid)} | {uid8(uid)} | {tid} | {role} | {vis} / {len(spaces)} | {detail} |")


def print_plan(data: dict[str, Any], updates: list[dict[str, Any]], inserts: list[dict[str, Any]]) -> None:
    print("\n## 变更清单")
    if not updates and not inserts:
        print("（无变更）")
        return
    print("| 动作 | username | user_id前8 | 空间 id | 空间名 | old → new | 来源 | 行 id |")
    print("|---|---|---|---|---|---|---|---|")
    for p in sorted(updates, key=lambda x: x["row_id"]):
        print(
            f"| UPDATE | {uname(data, p['user_id'])} | {uid8(p['user_id'])} | {p['kb_id']} | "
            f"{kb_name(data, p['kb_id'])} | {p['old']} → {p['new']} | {p['source']} | {p['row_id']} |"
        )
    for p in inserts:
        print(
            f"| INSERT | {uname(data, p['user_id'])} | {uid8(p['user_id'])} | {p['kb_id']} | "
            f"{kb_name(data, p['kb_id'])} | — → {p['new']} | {p['source']} | (新) |"
        )


def print_abnormal(data: dict[str, Any], abnormal: list[dict[str, Any]]) -> None:
    print("\n## 异常行（不改动，需人工判断）")
    if not abnormal:
        print("（无）")
        return
    print("| 行 id | username | user_id前8 | 空间 id | 空间名 | role | 原因 |")
    print("|---|---|---|---|---|---|---|")
    for a in abnormal:
        print(
            f"| {a['row_id']} | {uname(data, a['user_id'])} | {uid8(a['user_id'])} | {a['kb_id']} | "
            f"{kb_name(data, a['kb_id'])} | {a['role']} | {a['reason']} |"
        )


# ------------------------------------------------------------------ 写入
def do_apply(
    cur: Any, updates: list[dict[str, Any]], inserts: list[dict[str, Any]]
) -> tuple[list[Any], dict[str, list[Any]]]:
    inserted: list[Any] = []
    for p in inserts:
        cur.execute(
            "INSERT INTO kb_members (kb_id, user_id, role, created_at, updated_at) "
            "VALUES (%s, %s, %s, now(), now()) RETURNING id",
            (p["kb_id"], p["user_id"], p["new"]),
        )
        inserted.append(cur.fetchone()["id"])
    restore: dict[str, list[Any]] = defaultdict(list)
    for p in updates:
        cur.execute(
            "UPDATE kb_members SET role = %s, updated_at = now() "
            "WHERE id = %s AND deleted_at IS NULL AND role = %s",
            (p["new"], p["row_id"], p["old"]),
        )
        if cur.rowcount != 1:
            raise Abort(f"行 {p['row_id']} 更新影响 {cur.rowcount} 行（期望 1），整批回滚")
        restore[p["old"]].append(p["row_id"])
    return inserted, restore


def print_rollback(inserted: list[Any], restore: dict[str, list[Any]]) -> None:
    print("\n## 已写入的行 id")
    print("INSERT 行 id：", ", ".join(str(i) for i in inserted) or "（无）")
    for old, ids in restore.items():
        print(f"UPDATE 行 id（原角色 {old}）：", ", ".join(str(i) for i in ids))
    print("\n## 回滚语句（如需撤销，按此执行）")
    if inserted:
        ids = ", ".join(str(i) for i in inserted)
        print(f"UPDATE kb_members SET deleted_at=now(), updated_at=now() WHERE id IN ({ids});")
    for old, row_ids in restore.items():
        ids = ", ".join(str(i) for i in row_ids)
        print(f"UPDATE kb_members SET role={_sql_literal(old)}, updated_at=now() WHERE id IN ({ids});")
    if not inserted and not restore:
        print("（无写入，无需回滚）")


# ------------------------------------------------------------------ 入口
def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    mode = "APPLY" if args.apply else "DRY-RUN（只读事务，不写任何行）"
    print(f"# backfill_kb_members  模式：{mode}")
    try:
        grants = parse_grants(args.grant)
        space_ids = [s.strip() for s in args.spaces.split(",") if s.strip()]
        if not grants and not args.normalize_roles:
            raise Abort("未指定任何操作：至少需要 --grant 或 --normalize-roles")
        if space_ids and not grants:
            print("提示：--spaces 只作用于 --grant，本次未指定 --grant，已忽略")

        with psycopg.connect(DSN, connect_timeout=5, autocommit=True, row_factory=dict_row) as conn:
            inserted: list[Any] = []
            restore: dict[str, list[Any]] = {}
            with conn.transaction():
                cur = conn.cursor()
                if args.apply:
                    # 计划与写入在同一事务内，期间阻止并发写 kb_members，保证清单即实际写入
                    cur.execute("LOCK TABLE kb_members IN SHARE ROW EXCLUSIVE MODE")
                else:
                    cur.execute("SET TRANSACTION READ ONLY")
                data = load(cur)
                updates, inserts, abnormal, tenant, targets = build_plan(
                    data, grants, space_ids, args.normalize_roles
                )
                if tenant is not None:
                    tenants = {tenant}
                    print(f"目标租户：{tenant}；目标空间数：{len(targets)}")
                else:
                    tenants = {v["tenant_id"] for v in data["kbs"].values() if not v["deleted"]}

                print_isolated(data)
                print_matrix("应用前矩阵（按新规则计算可见数）", data, tenants, effective(data))
                print_plan(data, updates, inserts)
                print_abnormal(data, abnormal)
                n_norm = sum(1 for p in updates if p["source"].startswith("normalize"))
                print(
                    f"\n## 汇总\n将插入 {len(inserts)} 行、将修改 {len(updates)} 行"
                    f"（其中规范化 {n_norm}、授权改角色 {len(updates) - n_norm}）、异常行 {len(abnormal)} 行"
                )
                print_matrix("变更后矩阵（预测）", data, tenants, effective(data, updates, inserts))

                if args.apply:
                    inserted, restore = do_apply(cur, updates, inserts)
            # 事务块正常退出 = 已提交
            if args.apply:
                print("\n事务已提交。")
                print_rollback(inserted, restore)
                with conn.transaction():
                    cur = conn.cursor()
                    cur.execute("SET TRANSACTION READ ONLY")
                    after = load(cur)
                print_matrix("写入后矩阵（重新读库）", after, tenants, effective(after))
    except Abort as exc:
        print(f"\n中止（未写入任何行）：{exc}")
        return EXIT_ABORT
    except psycopg.Error as exc:
        first = (str(exc).splitlines() or [""])[0]
        print(f"\n数据库错误（事务已回滚）：{type(exc).__name__}: {_redact(first)[:300]}")
        return EXIT_DB_ERROR
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
