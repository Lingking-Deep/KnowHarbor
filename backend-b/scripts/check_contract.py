#!/usr/bin/env python
"""机械核对合并稿 B 侧 21 方法 vs `openapi/openapi_b_fragment.yaml`。

只读比对，不修改任何契约。输出 Markdown（可重定向到报告）：
    python scripts/check_contract.py > var/contract_check.md

核对项：
1. 操作/路径计数与集合（B-01..B-21，16 路径）
2. operationId / x-kh-id / x-kh-owned-by 标记
3. 成功码（200/201）
4. query 参数名、请求体必填字段
5. 19 个命名 schema 的字段集合
6. $ref 悬空扫描
7. 内联 schema 计数（21 个成功信封 + 9 个请求体 = 30）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MERGED = ROOT / "openapi" / "openapi_41_frozen.yaml"
DEFAULT_FRAGMENT = ROOT / "openapi" / "openapi_b_fragment.yaml"
METHODS = {"get", "post", "put", "patch", "delete"}


def b_ops(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    rows: list[tuple[str, str, dict[str, Any]]] = []
    for path, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if method.lower() not in METHODS or not isinstance(op, dict):
                continue
            if op.get("x-kh-owner") == "backend-b" or op.get("x-kh-owned-by") == "B":
                rows.append((path, method.upper(), op))
    return sorted(rows, key=lambda row: str(row[2].get("x-kh-op-id") or row[2].get("operationId")))


def fragment_ops(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    rows: list[tuple[str, str, dict[str, Any]]] = []
    for path, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if method.lower() in METHODS and isinstance(op, dict):
                rows.append((path, method.upper(), op))
    return sorted(rows, key=lambda row: str(row[2].get("x-kh-op-id") or row[2].get("operationId")))


def success_code(op: dict[str, Any]) -> str:
    for code in ("200", "201"):
        if code in (op.get("responses") or {}):
            return code
    return "-"


def resolve(spec: dict[str, Any], ref: str) -> Any:
    if not ref.startswith("#/"):
        return None
    node: Any = spec
    for token in ref[2:].split("/"):
        if not isinstance(node, dict) or token not in node:
            return None
        node = node[token]
    return node


def flatten(spec: dict[str, Any], name: str) -> dict[str, Any]:
    node = (spec.get("components", {}).get("schemas") or {}).get(name) or {}
    if "allOf" not in node:
        return dict(node.get("properties") or {})
    merged: dict[str, Any] = {}
    for part in node["allOf"]:
        ref = part.get("$ref")
        if ref:
            target = resolve(spec, ref)
            if isinstance(target, dict):
                merged.update(target.get("properties") or {})
        else:
            merged.update(part.get("properties") or {})
    return merged


def collect_refs(node: Any, out: list[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            out.append(ref)
        for value in node.values():
            collect_refs(value, out)
    elif isinstance(node, list):
        for value in node:
            collect_refs(value, out)


def inline_schema_counts(spec: dict[str, Any]) -> tuple[int, int]:
    """返回（成功响应内联 schema 数，请求体内联 schema 数）。"""
    success_inline = 0
    body_inline = 0
    for _path, _method, op in fragment_ops(spec):
        responses = op.get("responses") or {}
        for code in ("200", "201"):
            schema = (
                ((responses.get(code) or {}).get("content") or {})
                .get("application/json", {})
                .get("schema")
            )
            if isinstance(schema, dict) and "$ref" not in schema:
                success_inline += 1
        body = op.get("requestBody") or {}
        content = body.get("content") or {}
        if content:
            schema = next(iter(content.values())).get("schema") or {}
            if isinstance(schema, dict) and "$ref" not in schema:
                body_inline += 1
    return success_inline, body_inline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KnowHarbor B 侧契约机械核对")
    parser.add_argument("--merged", default=str(DEFAULT_MERGED), help="合并总契约 openapi.yaml")
    parser.add_argument("--fragment", default=str(DEFAULT_FRAGMENT), help="B 契约片段")
    args = parser.parse_args(argv)

    merged = yaml.safe_load(Path(args.merged).read_text(encoding="utf-8"))
    fragment = yaml.safe_load(Path(args.fragment).read_text(encoding="utf-8"))
    m_ops = b_ops(merged)
    f_ops = fragment_ops(fragment)
    m_by_key = {(method, path): op for path, method, op in m_ops}
    f_by_key = {(method, path): op for path, method, op in f_ops}
    m_ids = {str(op.get("x-kh-op-id") or op.get("operationId")): (path, method, op) for path, method, op in m_ops}
    f_ids = {str(op.get("x-kh-op-id") or op.get("operationId")): (path, method, op) for path, method, op in f_ops}

    problems: list[str] = []
    missing = sorted(set(m_by_key) - set(f_by_key))
    extra = sorted(set(f_by_key) - set(m_by_key))
    if missing:
        problems.append(f"片段缺操作：{missing}")
    if extra:
        problems.append(f"片段多操作：{extra}")
    if len(m_ops) != 21 or len({path for path, _m, _op in m_ops}) != 16:
        problems.append(f"合并稿 B 侧计数异常：{len(m_ops)} 操作 / {len({p for p, _m, _o in m_ops})} 路径")
    if len(f_ops) != 21 or len({path for path, _m, _op in f_ops}) != 16:
        problems.append(f"片段计数异常：{len(f_ops)} 操作 / {len({p for p, _m, _o in f_ops})} 路径")

    id_problems: list[str] = []
    for op_id, (path, method, m_op) in sorted(m_ids.items()):
        row = f_ids.get(op_id)
        if row is None:
            id_problems.append(f"{op_id}: 片段无此编号")
            continue
        f_path, f_method, f_op = row
        if (f_path, f_method) != (path, method):
            id_problems.append(f"{op_id}: 路径/方法 {f_method} {f_path} != {method} {path}")
        if f_op.get("operationId") != op_id:
            id_problems.append(f"{op_id}: operationId={f_op.get('operationId')!r}")
        if f_op.get("x-kh-id") != op_id:
            id_problems.append(f"{op_id}: x-kh-id={f_op.get('x-kh-id')!r}")
        if f_op.get("x-kh-owned-by") != "B":
            id_problems.append(f"{op_id}: x-kh-owned-by={f_op.get('x-kh-owned-by')!r}")
    if id_problems:
        problems.extend(id_problems)
    if set(m_ids) != set(f_ids):
        problems.append(f"编号集合不一致：缺 {sorted(set(m_ids) - set(f_ids))}，多 {sorted(set(f_ids) - set(m_ids))}")

    # --- 继续 ---

    success_problems: list[str] = []
    for op_id, (path, method, m_op) in sorted(m_ids.items()):
        row = f_ids.get(op_id)
        if row is None:
            continue
        f_op = row[2]
        if success_code(m_op) != success_code(f_op):
            success_problems.append(f"{op_id}: 合并稿 {success_code(m_op)} / 片段 {success_code(f_op)}")
    if success_problems:
        problems.extend(success_problems)

    request_problems: list[str] = []
    for op_id, (path, method, m_op) in sorted(m_ids.items()):
        row = f_ids.get(op_id)
        if row is None:
            continue
        f_op = row[2]
        expected_query = {p.get("name") for p in (m_op.get("parameters") or []) if p.get("in") == "query"}
        actual_query = {p.get("name") for p in (f_op.get("parameters") or []) if p.get("in") == "query"}
        if not expected_query <= actual_query:
            request_problems.append(f"{op_id}: query 缺 {sorted(expected_query - actual_query)}")
        m_body = (m_op.get("requestBody") or {}).get("content") or {}
        f_body = (f_op.get("requestBody") or {}).get("content") or {}
        if m_body:
            if not f_body:
                request_problems.append(f"{op_id}: 片段缺请求体")
                continue
            m_schema = next(iter(m_body.values())).get("schema") or {}
            f_schema = next(iter(f_body.values())).get("schema") or {}
            m_required = set(m_schema.get("required") or [])
            f_required = set(f_schema.get("required") or [])
            if not m_required <= f_required:
                request_problems.append(f"{op_id}: 请求体必填缺 {sorted(m_required - f_required)}")
    if request_problems:
        problems.extend(request_problems)

    m_schemas = merged.get("components", {}).get("schemas") or {}
    f_schemas = fragment.get("components", {}).get("schemas") or {}
    schema_problems: list[str] = []
    for name in sorted(f_schemas):
        if name not in m_schemas:
            schema_problems.append(f"{name}: 合并稿无此 schema")
            continue
        expected_props = set(flatten(merged, name))
        actual_props = set(flatten(fragment, name))
        if expected_props != actual_props:
            schema_problems.append(
                f"{name}: 缺 {sorted(expected_props - actual_props)}，多 {sorted(actual_props - expected_props)}"
            )
    if schema_problems:
        problems.extend(schema_problems)

    refs: list[str] = []
    collect_refs(fragment, refs)
    dangling = sorted({ref for ref in refs if resolve(fragment, ref) is None})
    if dangling:
        problems.append(f"$ref 悬空：{dangling}")

    success_inline, body_inline = inline_schema_counts(fragment)
    inline_total = success_inline + body_inline
    if (success_inline, body_inline) != (21, 9):
        problems.append(f"内联 schema 计数异常：成功 {success_inline} / 请求体 {body_inline}")

    merged_error_codes = {
        code
        for _path, _method, op in m_ops
        for code in (op.get("responses") or {})
        if str(code).startswith(("4", "5"))
    }
    fragment_error_codes = {
        code
        for _path, _method, op in f_ops
        for code in (op.get("responses") or {})
        if str(code).startswith(("4", "5"))
    }
    extra_error_codes = sorted(fragment_error_codes - merged_error_codes)

    # --- 打印 ---

    print("# B 契约机械核对（自动生成）")
    print()
    print(f"- 合并稿：`{args.merged}`")
    print(f"- 片段：`{args.fragment}`")
    print(f"- 合并稿 B 侧：**{len(m_ops)} 操作 / {len({p for p, _m, _o in m_ops})} 路径**")
    print(f"- 片段：**{len(f_ops)} 操作 / {len({p for p, _m, _o in f_ops})} 路径**")
    print(f"- 命名 schema：{len(f_schemas)}；复用 responses：{len(fragment.get('components', {}).get('responses') or {})}")
    print(f"- 内联 schema：成功信封 {success_inline} + 请求体 {body_inline} = **{inline_total}**")
    print(f"- `$ref`：{len(refs)} 处，悬空 **{len(dangling)}**")
    print(f"- 结论：**{'PASS' if not problems else 'FAIL'}**")
    print()
    print("## 21 方法清单")
    print()
    print("| 编号 | 方法 | 路径 | 成功码 | 片段错误码 |")
    print("|---|---|---|---|---|")
    for op_id, (path, method, _m_op) in sorted(m_ids.items()):
        f_op = (f_ids.get(op_id) or (None, None, {}))[2]
        errors = ",".join(
            sorted(str(k) for k in (f_op.get("responses") or {}) if str(k).startswith(("4", "5")))
        )
        print(f"| {op_id} | {method} | `{path}` | {success_code(f_op)} | {errors} |")
    print()
    print("## 检查明细")
    print()
    print(f"- 缺失操作：{missing or '0'}")
    print(f"- 多出操作：{extra or '0'}")
    print(f"- 编号/标记问题：{len(id_problems)}")
    print(f"- 成功码问题：{len(success_problems)}")
    print(f"- 请求参数/请求体问题：{len(request_problems)}")
    print(f"- schema 字段问题：{len(schema_problems)}")
    print(f"- 片段额外声明的错误码（统一矩阵超集）：{extra_error_codes or '0'}")
    if problems:
        print()
        print("## 失败项")
        for item in problems:
            print(f"- {item}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())


