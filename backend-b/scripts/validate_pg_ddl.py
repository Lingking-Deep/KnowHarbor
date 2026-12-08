#!/usr/bin/env python
"""校验 `sql/pg_ddl.sql`（本机无 PostgreSQL 也能跑）。

① 静态校验（默认，离线必过）
   - CREATE TABLE 数量 ≥ 8，且契约要求的 8 张表全部存在
   - 每张表恰好一个主键（行内 PRIMARY KEY 或表级 PRIMARY KEY (...)）
   - 外键 `REFERENCES t (c)` 的引用表与引用列都存在
   - 列类型在常见 PostgreSQL 类型白名单内
   - 每张表的列集合与 SQLite 参考实现（`app/db.py::SCHEMA`）一致
   - 索引名集合与 SQLite 参考实现一致

② 真库校验（可选）
   - 环境变量 `KH_PG_DSN` 可用时，用 psycopg 在临时 schema 里执行 DDL，
     查 `information_schema.tables` 确认表建成，然后 `DROP SCHEMA ... CASCADE` 清理
   - `KH_PG_DSN` 未设置或连不上：打印跳过原因，静态校验结果依然有效

用法：
    python scripts/validate_pg_ddl.py
    python scripts/validate_pg_ddl.py --ddl sql/pg_ddl.sql --no-live
    $env:KH_PG_DSN = "postgresql://user:pass@127.0.0.1:5432/db"; python scripts/validate_pg_ddl.py
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import uuid
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

REQUIRED_TABLES: tuple[str, ...] = (
    "contracts",
    "contract_clauses",
    "drafts",
    "cases",
    "case_materials",
    "case_timeline",
    "archive_links",
    "b_task_runs",
)
MIN_TABLES = 8

VALID_TYPES: frozenset[str] = frozenset(
    {
        "BIGINT",
        "BIGSERIAL",
        "INTEGER",
        "SMALLINT",
        "SERIAL",
        "TEXT",
        "VARCHAR",
        "CHAR",
        "CHARACTER",
        "NUMERIC",
        "DECIMAL",
        "REAL",
        "DOUBLE",
        "BOOLEAN",
        "BOOL",
        "DATE",
        "TIMESTAMP",
        "TIMESTAMPTZ",
        "TIME",
        "TIMETZ",
        "INTERVAL",
        "JSON",
        "JSONB",
        "UUID",
        "BYTEA",
        "INET",
    }
)

_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`]?([A-Za-z_][A-Za-z0-9_]*)[\"`]?\s*\(",
    re.IGNORECASE,
)
_INDEX_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`]?([A-Za-z_][A-Za-z0-9_]*)[\"`]?",
    re.IGNORECASE,
)
_COLUMN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z]+)(\s*\([^)]*\))?", re.ASCII)
_FK_RE = re.compile(
    r"REFERENCES\s+[\"`]?([A-Za-z_][A-Za-z0-9_]*)[\"`]?\s*\(\s*[\"`]?([A-Za-z_][A-Za-z0-9_]*)[\"`]?\s*\)",
    re.IGNORECASE,
)
_PK_TABLE_RE = re.compile(r"PRIMARY\s+KEY\s*\(", re.IGNORECASE)


# ---------------------------------------------------------------- 解析
def strip_comments(sql: str) -> str:
    lines = []
    for raw in sql.splitlines():
        line = re.sub(r"--.*$", "", raw)
        if line.strip():
            lines.append(line)
    return "\n".join(lines)


def _matching_paren(text: str, open_index: int) -> int:
    depth = 0
    for idx in range(open_index, len(text)):
        char = text[idx]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return idx
    raise ValueError("括号不匹配：DDL 片段未闭合")


def table_blocks(sql: str) -> dict[str, str]:
    """返回 {表名: 括号内列定义文本}。"""
    blocks: dict[str, str] = {}
    cleaned = strip_comments(sql)
    for match in _TABLE_RE.finditer(cleaned):
        name = match.group(1).lower()
        open_index = cleaned.find("(", match.start())
        close_index = _matching_paren(cleaned, open_index)
        blocks[name] = cleaned[open_index + 1 : close_index]
    return blocks


def index_names(sql: str) -> set[str]:
    return {m.group(1).lower() for m in _INDEX_RE.finditer(strip_comments(sql))}


def split_top_level(body: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in body:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    if "".join(current).strip():
        parts.append("".join(current).strip())
    return parts


def parse_columns(body: str) -> tuple[dict[str, str], list[str], list[tuple[str, str]]]:
    """返回 (列名→类型基名, 主键列名列表, [(引用表, 引用列)])。"""
    columns: dict[str, str] = {}
    pk_columns: list[str] = []
    foreign_keys: list[tuple[str, str]] = []
    for part in split_top_level(body):
        flat = " ".join(part.split())
        upper = flat.upper()
        if upper.startswith(("CONSTRAINT", "PRIMARY KEY", "UNIQUE", "FOREIGN KEY", "CHECK")):
            if upper.startswith("PRIMARY KEY"):
                pk_columns.extend(_identifiers_inside(flat))
            foreign_keys.extend(
                (m.group(1).lower(), m.group(2).lower()) for m in _FK_RE.finditer(flat)
            )
            continue
        match = _COLUMN_RE.match(flat)
        if not match:
            continue
        column = match.group(1).lower()
        base_type = match.group(2).upper()
        suffix = flat[match.end(2) :].upper()
        columns[column] = base_type
        if "PRIMARY KEY" in suffix:
            pk_columns.append(column)
        foreign_keys.extend(
            (m.group(1).lower(), m.group(2).lower()) for m in _FK_RE.finditer(flat)
        )
    return columns, pk_columns, foreign_keys


def _identifiers_inside(text: str) -> list[str]:
    inside = text[text.find("(") + 1 : text.rfind(")")]
    return [token.strip().strip('"`').lower() for token in inside.split(",") if token.strip()]


# ---------------------------------------------------------------- 静态校验
def static_checks(ddl_sql: str, *, sqlite_sql: str | None) -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []
    blocks = table_blocks(ddl_sql)
    names = sorted(blocks)

    missing = [t for t in REQUIRED_TABLES if t not in blocks]
    checks.append(
        (
            "表数量 ≥ 8 且契约 8 张表齐全",
            len(blocks) >= MIN_TABLES and not missing,
            f"共 {len(blocks)} 张：{', '.join(names)}"
            + (f"；缺少 {missing}" if missing else ""),
        )
    )

    parsed = {name: parse_columns(body) for name, body in blocks.items()}

    # 主键
    pk_issues = []
    for name, (_cols, pks, _fks) in parsed.items():
        if len(pks) != 1:
            pk_issues.append(f"{name}({len(pks)}个)")
    checks.append(("每表恰好 1 个主键", not pk_issues, f"{len(parsed)} 张表检查完毕" + (f"；异常：{pk_issues}" if pk_issues else "")))

    # 外键
    fk_issues = []
    fk_total = 0
    for name, (_cols, _pks, fks) in parsed.items():
        for ref_table, ref_column in fks:
            fk_total += 1
            if ref_table not in parsed:
                fk_issues.append(f"{name} → {ref_table}(表不存在)")
                continue
            if ref_column not in parsed[ref_table][0]:
                fk_issues.append(f"{name} → {ref_table}.{ref_column}(列不存在)")
    checks.append((f"外键引用可解析（{fk_total} 条）", not fk_issues, "；".join(fk_issues) or "全部引用目标与列均存在"))

    # 类型
    bad_types = [
        f"{name}.{column}:{base}"
        for name, (cols, _pks, _fks) in parsed.items()
        for column, base in cols.items()
        if base not in VALID_TYPES
    ]
    checks.append(("列类型在合法白名单内", not bad_types, "；".join(bad_types) or "全部为常见 PostgreSQL 类型"))

    # 与 SQLite 列一致
    if sqlite_sql is None:
        checks.append(("列与 SQLite 实现一致", False, "无法读取 SQLite SCHEMA（app.db 导入失败）"))
    else:
        sqlite_blocks = table_blocks(sqlite_sql)
        sqlite_parsed = {
            name: parse_columns(body)[0] for name, body in sqlite_blocks.items()
        }
        diffs: list[str] = []
        for name in sorted(set(sqlite_parsed) | set(parsed)):
            left = set(sqlite_parsed.get(name, {}))
            right = set(parsed[name][0]) if name in parsed else set()
            if name not in parsed:
                diffs.append(f"{name}: PostgreSQL DDL 缺表")
            elif name not in sqlite_parsed:
                diffs.append(f"{name}: SQLite 无此表")
            elif left != right:
                extra = sorted(right - left)
                lost = sorted(left - right)
                diffs.append(f"{name}: 多 {extra} / 少 {lost}")
        checks.append(
            (
                "列名与 SQLite 参考实现一致",
                not diffs,
                "；".join(diffs) or f"{len(sqlite_parsed)} 张表列集合完全一致",
            )
        )

        # 索引一致
        sqlite_idx = index_names(sqlite_sql)
        pg_idx = index_names(ddl_sql)
        idx_diff = sorted(sqlite_idx ^ pg_idx)
        checks.append(
            (
                "索引名与 SQLite 参考实现一致",
                not idx_diff,
                f"两侧各 {len(sqlite_idx)} / {len(pg_idx)} 个"
                + (f"；差异 {idx_diff}" if idx_diff else ""),
            )
        )
    return checks


# ---------------------------------------------------------------- 真库校验
def statements_of(sql: str) -> list[str]:
    cleaned = strip_comments(sql)
    parts = [part.strip() for part in cleaned.split(";")]
    return [part for part in parts if part]


def live_check(dsn: str, sql: str) -> tuple[bool, str]:
    try:
        import psycopg  # noqa: PLC0415 - 可选依赖
    except ImportError as exc:  # pragma: no cover - venv 里已装
        return False, f"psycopg 不可用：{exc}"

    schema = f"kh_b_ddl_check_{uuid.uuid4().hex[:8]}"
    try:
        connection = psycopg.connect(dsn, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 连接失败不影响静态结论
        return False, f"连接 KH_PG_DSN 失败：{type(exc).__name__}: {exc}"

    try:
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
            cursor.execute(f'SET search_path TO "{schema}"')
            for statement in statements_of(sql):
                cursor.execute(statement)
            cursor.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
                (schema,),
            )
            tables = sorted(row[0] for row in cursor.fetchall())
        connection.commit()
        ok = all(table in tables for table in REQUIRED_TABLES)
        return ok, f"临时 schema {schema} 建表成功：{len(tables)} 张（{', '.join(tables)}）"
    except Exception as exc:  # noqa: BLE001 - 打印原因即可
        try:
            connection.rollback()
        except Exception:  # noqa: BLE001,S110 - 清理失败无需处理
            pass
        return False, f"执行 DDL 失败：{type(exc).__name__}: {exc}"
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.commit()
        except Exception:  # noqa: BLE001,S110 - 清理失败无需处理
            pass
        connection.close()


# ---------------------------------------------------------------- 入口
def load_sqlite_schema() -> str | None:
    try:
        from app.db import SCHEMA  # noqa: PLC0415 - 只在脚本里导入
    except Exception:  # noqa: BLE001 - 导入失败时降级为“跳过一致性检查”
        return None
    return "\n".join(SCHEMA)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 backend-b 的 PostgreSQL DDL")
    parser.add_argument(
        "--ddl",
        default=str(BACKEND_ROOT / "sql" / "pg_ddl.sql"),
        help="DDL 文件路径（默认 sql/pg_ddl.sql）",
    )
    parser.add_argument("--no-live", action="store_true", help="只跑静态校验")
    args = parser.parse_args(argv)

    ddl_path = Path(args.ddl)
    if not ddl_path.is_file():
        print(f"[static] 找不到 DDL 文件：{ddl_path}")
        return 1
    ddl_sql = ddl_path.read_text(encoding="utf-8")

    print("== 静态校验（离线）==")
    checks = static_checks(ddl_sql, sqlite_sql=load_sqlite_schema())
    failed = 0
    for label, ok, detail in checks:
        mark = "PASS" if ok else "FAIL"
        if not ok:
            failed += 1
        print(f"[static] {mark} {label} —— {detail}")

    print()
    print("== 真库校验（可选）==")
    dsn = os.environ.get("KH_PG_DSN", "").strip()
    if args.no_live or not dsn:
        reason = "--no-live" if args.no_live else "环境变量 KH_PG_DSN 未设置（本机 5432 未开）"
        print(f"[live] SKIP {reason} —— 静态校验结论有效")
        live_ok = True
    else:
        live_ok, detail = live_check(dsn, ddl_sql)
        print(f"[live] {'PASS' if live_ok else 'FAIL'} {detail}")

    passed = sum(1 for _label, ok, _detail in checks if ok)
    status = "PASS" if failed == 0 and live_ok else "FAIL"
    print()
    print(f"结果: {status}（静态 {passed}/{len(checks)} 项通过；真库 {'通过' if live_ok else '未通过/跳过'}）")
    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
