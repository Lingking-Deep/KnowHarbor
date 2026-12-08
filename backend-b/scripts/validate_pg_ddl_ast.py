#!/usr/bin/env python
"""用**真实 PostgreSQL 解析器**校验 `sql/pg_ddl.sql`（升级版，替代正则法）。

与 `validate_pg_ddl.py` 的区别（为什么要这个脚本）：

    validate_pg_ddl.py    靠正则切字符串推断表/列/约束 → 只能证明「文本长得像 DDL」
    本脚本                用 pglast（libpg_query 的 Python 绑定，与 PostgreSQL 服务端
                          解析器同一份 C 代码）真正解析成 AST → 证明「PG 自己能吃这份 DDL」

同理，SQLite 侧不再正则比对，而是用 Python 内置 sqlite3 在内存库**真实建表**，
再读 `PRAGMA table_info` 取列集合。两侧结论都来自真实引擎，不是文本相似度。

校验项（全部基于 AST / 真实引擎）：
    1. 语法     整份 DDL 被 PG 解析器接受，零语法错误，语句计数与构成可枚举
    2. 表        ≥ 8 张，且契约要求的 8 张全部存在
    3. 主键      每表恰好 1 个主键（行内 PRIMARY KEY 或表级 PRIMARY KEY(...)）
    4. 外键      AST 里 pktable / fk_attrs / pk_attrs 可解析；目标表与目标列真实存在
    5. 类型      列类型取自 AST 的 typeName（pg_catalog 内部名），必须在白名单内
    6. 列一致    PG AST 列集合 == SQLite 实建表列集合（逐表逐列）
    7. 索引      PG IndexStmt 索引名集合 == SQLite 实建表索引名集合
    8. 幂等      每条 CREATE 均带 IF NOT EXISTS（AST 的 if_not_exists 位）

用法：
    python scripts/validate_pg_ddl_ast.py
    python scripts/validate_pg_ddl_ast.py --ddl sql/pg_ddl.sql --verbose
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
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

# PostgreSQL 内部类型名（pg_catalog 下的 canonical name，来自 AST 而非 DDL 原文）
VALID_PG_TYPES: frozenset[str] = frozenset(
    {
        "int2", "int4", "int8", "float4", "float8", "numeric", "money",
        "text", "varchar", "bpchar", "name", "char",
        "bool", "date", "time", "timetz", "timestamp", "timestamptz", "interval",
        "json", "jsonb", "uuid", "bytea", "inet", "cidr", "macaddr",
    }
)

# pg_constraint.contype 编码
CONSTR_NOTNULL = 1
CONSTR_DEFAULT = 2
CONSTR_IDENTITY = 3
CONSTR_GENERATED = 4
CONSTR_CHECK = 5
CONSTR_PRIMARY = 6
CONSTR_UNIQUE = 7
CONSTR_FOREIGN = 9


# ---------------------------------------------------------------- AST 抽取
def _relname(node) -> str:
    """RangeVar → 表名（去掉 schema 前缀，取 relname）。"""
    return str(node.relname).lower()


def _type_name(type_name_node) -> str:
    """TypeName.names 形如 ['pg_catalog', 'int8']；取最后一段作为 canonical 名。"""
    names = [str(part.sval) for part in (type_name_node.names or ())]
    if not names:
        return "?"
    # 数组类型以 arrayBounds 表达，不在此处展开（DDL 未使用数组）
    return names[-1].lower()


def _key_cols(keys) -> list[str]:
    return [str(k.sval).lower() for k in (keys or ())]


def extract_tables(stmts) -> dict[str, dict]:
    """从 CreateStmt 抽取 {表名: {columns, pk, fks, if_not_exists}}。"""
    tables: dict[str, dict] = {}
    for raw in stmts:
        stmt = raw.stmt
        if type(stmt).__name__ != "CreateStmt":
            continue
        name = _relname(stmt.relation)
        columns: dict[str, str] = {}
        pk: list[str] = []
        fks: list[dict] = []

        for elem in stmt.tableElts:
            kind = type(elem).__name__

            if kind == "ColumnDef":
                column = str(elem.colname).lower()
                columns[column] = _type_name(elem.typeName)
                for constraint in elem.constraints or ():
                    contype = int(constraint.contype)
                    if contype == CONSTR_PRIMARY:
                        pk.append(column)
                    elif contype == CONSTR_FOREIGN:
                        fks.append(
                            {
                                "from_cols": [column],
                                "to_table": _relname(constraint.pktable),
                                "to_cols": _key_cols(constraint.pk_attrs),
                            }
                        )
                continue

            if kind == "Constraint":
                contype = int(elem.contype)
                if contype == CONSTR_PRIMARY:
                    pk.extend(_key_cols(elem.keys))
                elif contype == CONSTR_FOREIGN:
                    fks.append(
                        {
                            "from_cols": _key_cols(elem.fk_attrs),
                            "to_table": _relname(elem.pktable),
                            "to_cols": _key_cols(elem.pk_attrs),
                        }
                    )

        tables[name] = {
            "columns": columns,
            "pk": pk,
            "fks": fks,
            "if_not_exists": bool(stmt.if_not_exists),
        }
    return tables


def extract_indexes(stmts) -> dict[str, dict]:
    """从 IndexStmt 抽取 {索引名: {table, unique, if_not_exists}}。"""
    indexes: dict[str, dict] = {}
    for raw in stmts:
        stmt = raw.stmt
        if type(stmt).__name__ != "IndexStmt":
            continue
        indexes[str(stmt.idxname).lower()] = {
            "table": _relname(stmt.relation),
            "unique": bool(stmt.unique),
            "if_not_exists": bool(stmt.if_not_exists),
        }
    return indexes


# ---------------------------------------------------------------- SQLite 真建表
def sqlite_real_schema(sqlite_statements: list[str]) -> tuple[dict[str, set[str]], set[str]]:
    """在内存 SQLite 里真实执行 SCHEMA，再读元数据取列/索引（不靠正则）。"""
    con = sqlite3.connect(":memory:")
    try:
        for statement in sqlite_statements:
            if statement.strip():
                con.execute(statement)
        con.commit()

        tables: dict[str, set[str]] = {}
        rows = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        for (table_name,) in rows:
            cols = con.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            tables[table_name.lower()] = {str(row[1]).lower() for row in cols}

        index_rows = con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        indexes = {str(row[0]).lower() for row in index_rows}
        return tables, indexes
    finally:
        con.close()


# ---------------------------------------------------------------- 校验
def run_checks(ddl_sql: str, sqlite_statements: list[str] | None) -> list[tuple[str, bool, str]]:
    from pglast import parse_sql  # noqa: PLC0415 - 可选依赖，缺失时由 main 报错
    from pglast import __version__ as pglast_version

    checks: list[tuple[str, bool, str]] = []

    # ---- 1 语法（PG 官方解析器）
    try:
        stmts = parse_sql(ddl_sql)
        kinds: dict[str, int] = {}
        for raw in stmts:
            key = type(raw.stmt).__name__
            kinds[key] = kinds.get(key, 0) + 1
        detail = f"libpg_query via pglast {pglast_version}；{len(stmts)} 条语句 " + ", ".join(
            f"{k}×{v}" for k, v in sorted(kinds.items())
        )
        checks.append(("DDL 被 PostgreSQL 解析器接受", True, detail))
    except Exception as exc:  # noqa: BLE001 - 解析失败即结论
        checks.append(("DDL 被 PostgreSQL 解析器接受", False, f"{type(exc).__name__}: {exc}"))
        return checks  # 语法不过，后续 AST 校验无意义

    tables = extract_tables(stmts)
    indexes = extract_indexes(stmts)

    # ---- 2 表齐全
    missing = [t for t in REQUIRED_TABLES if t not in tables]
    checks.append(
        (
            f"表数量 ≥ {MIN_TABLES} 且契约表齐全",
            len(tables) >= MIN_TABLES and not missing,
            f"共 {len(tables)} 张：{', '.join(sorted(tables))}"
            + (f"；缺少 {missing}" if missing else ""),
        )
    )

    # ---- 3 主键唯一
    pk_issues = [
        f"{name}({len(info['pk'])}个)" for name, info in tables.items() if len(info["pk"]) != 1
    ]
    checks.append(
        (
            "每表恰好 1 个主键",
            not pk_issues,
            f"{len(tables)} 张表检查完毕" + (f"；异常 {pk_issues}" if pk_issues else "") + "（AST contype=6）",
        )
    )

    # ---- 4 外键可解析
    fk_total = 0
    fk_issues: list[str] = []
    for table, info in tables.items():
        for fk in info["fks"]:
            fk_total += 1
            target = fk["to_table"]
            from_cols = fk["from_cols"]
            to_cols = fk["to_cols"]
            if target not in tables:
                fk_issues.append(f"{table} → {target}(表不存在)")
                continue
            if not to_cols:
                fk_issues.append(f"{table}.{from_cols} → {target}(AST 未给出目标列)")
                continue
            for to_col in to_cols:
                if to_col not in tables[target]["columns"]:
                    fk_issues.append(f"{table} → {target}.{to_col}(列不存在)")
            for from_col in from_cols:
                if from_col not in info["columns"]:
                    fk_issues.append(f"{table}.{from_col}(源列不存在)")
            if len(from_cols) != len(to_cols):
                fk_issues.append(f"{table} → {target}(列数不匹配 {from_cols}/{to_cols})")
    checks.append(
        (
            f"外键从 AST 可解析（{fk_total} 条）",
            not fk_issues,
            "；".join(fk_issues) or "全部引用表与引用列真实存在（AST contype=9）",
        )
    )

    # ---- 5 类型白名单（取 AST 的 pg_catalog canonical 名）
    bad_types = [
        f"{table}.{column}:{base}"
        for table, info in tables.items()
        for column, base in info["columns"].items()
        if base not in VALID_PG_TYPES
    ]
    checks.append(
        (
            "列类型为合法 PG 内部类型名",
            not bad_types,
            "；".join(bad_types)
            or f"全部命中白名单（AST typeName，非 DDL 原文）：{len(VALID_PG_TYPES)} 项白名单",
        )
    )

    # ---- 6 / 7 与 SQLite 真实引擎一致
    if sqlite_statements is None:
        checks.append(("列与 SQLite 实现一致", False, "app.db 导入失败，无法取 SQLite SCHEMA"))
        checks.append(("索引与 SQLite 实现一致", False, "同上"))
        return checks

    try:
        sqlite_tables, sqlite_indexes = sqlite_real_schema(sqlite_statements)
    except Exception as exc:  # noqa: BLE001 - SQLite SCHEMA 自身有问题
        checks.append(("列与 SQLite 实现一致", False, f"SQLite 建表失败 {type(exc).__name__}: {exc}"))
        checks.append(("索引与 SQLite 实现一致", False, "同上"))
        return checks

    diffs: list[str] = []
    for name in sorted(set(sqlite_tables) | set(tables)):
        if name not in tables:
            diffs.append(f"{name}: PG DDL 缺表")
        elif name not in sqlite_tables:
            diffs.append(f"{name}: SQLite 无此表")
        else:
            pg_cols = set(tables[name]["columns"])
            lite_cols = sqlite_tables[name]
            if pg_cols != lite_cols:
                diffs.append(
                    f"{name}: PG多{sorted(pg_cols - lite_cols)} PG少{sorted(lite_cols - pg_cols)}"
                )
    checks.append(
        (
            "列集合 PG AST == SQLite 实建表",
            not diffs,
            "；".join(diffs) or f"{len(sqlite_tables)} 张表列集合完全一致（两侧均真实引擎）",
        )
    )

    pg_indexes = set(indexes)
    idx_diff = sorted(pg_indexes ^ sqlite_indexes)
    checks.append(
        (
            "索引集合 PG AST == SQLite 实建表",
            not idx_diff,
            f"PG {len(pg_indexes)} / SQLite {len(sqlite_indexes)} 个"
            + (f"；差异 {idx_diff}" if idx_diff else ""),
        )
    )

    # ---- 8 幂等位
    not_idempotent = [name for name, info in tables.items() if not info["if_not_exists"]]
    not_idempotent += [f"idx:{name}" for name, info in indexes.items() if not info["if_not_exists"]]
    checks.append(
        (
            "全部 CREATE 带 IF NOT EXISTS（幂等可重放）",
            not not_idempotent,
            "全部幂等" if not not_idempotent else f"缺幂等位：{not_idempotent}",
        )
    )

    return checks


def load_sqlite_schema() -> list[str] | None:
    try:
        from app.db import SCHEMA  # noqa: PLC0415 - 仅在脚本内导入
    except Exception:  # noqa: BLE001 - 导入失败降级
        return None
    return list(SCHEMA)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="用真实 PG 解析器校验 backend-b DDL")
    parser.add_argument("--ddl", default=str(BACKEND_ROOT / "sql" / "pg_ddl.sql"))
    parser.add_argument("--verbose", action="store_true", help="打印每张表的 AST 摘要")
    args = parser.parse_args(argv)

    ddl_path = Path(args.ddl)
    if not ddl_path.is_file():
        print(f"[ast] 找不到 DDL 文件：{ddl_path}")
        return 2

    try:
        import pglast  # noqa: F401,PLC0415 - 可用性探测
    except ImportError:
        print("[ast] 缺少依赖 pglast（libpg_query 绑定）：pip install pglast")
        return 3

    ddl_sql = ddl_path.read_text(encoding="utf-8")
    checks = run_checks(ddl_sql, load_sqlite_schema())

    print("== 真实 PostgreSQL 解析器校验（pglast / libpg_query）==")
    failed = 0
    for label, ok, detail in checks:
        print(f"[ast] {'PASS' if ok else 'FAIL'} {label} —— {detail}")
        if not ok:
            failed += 1

    if args.verbose and len(checks) > 1:
        from pglast import parse_sql  # noqa: PLC0415

        tables = extract_tables(parse_sql(ddl_sql))
        print()
        print("== AST 摘要 ==")
        for name in sorted(tables):
            info = tables[name]
            print(
                f"  {name:<18} cols={len(info['columns']):<3} pk={info['pk']} fks={len(info['fks'])}"
            )

    passed = len(checks) - failed
    print()
    print(f"结果: {'PASS' if failed == 0 else 'FAIL'}（{passed}/{len(checks)} 项）")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
