"""
从合并稿 openapi.yaml 抽取后端 B 契约片段，生成 openapi_b_fragment.yaml。

做四件任务书要求的事：
  1. 只保留 x-kh-op-id 以 B 开头的 20 个操作 / 15 条路径；
  2. 每条操作补齐 operationId / x-kh-id / x-kh-owned-by（合并稿用的是 x-kh-op-id / x-kh-owner，
     这里按任务书口径补上别名，不覆盖原有标记）；
  3. 只保留 B 侧实际引用的 schema（含传递闭包），去掉 A 侧冗余；
  4. 统一版本号为合并稿版本（1.0.0-demo），并把 ErrorEnvelope.code 补成显式 1000-1010 枚举。

用法：
    python build_b_fragment.py <合并稿路径> <输出路径>
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import yaml

METHODS = ("get", "post", "put", "delete", "patch")

# 后端 B 实现（app/errors.py ErrorCode）真实枚举，用于把描述性定义补成显式枚举
ERROR_CODES = {
    1000: "BAD_REQUEST",
    1001: "UNAUTHORIZED",
    1002: "FORBIDDEN",
    1003: "NOT_FOUND",
    1004: "METHOD_NOT_ALLOWED",
    1005: "CONFLICT",
    1006: "TOO_MANY_REQUESTS",
    1007: "INTERNAL_SERVER",
    1008: "SERVICE_UNAVAILABLE",
    1009: "TIMEOUT",
    1010: "VALIDATION",
}

# 只保留 B 操作实际用到的公共 responses
KEEP_RESPONSES = {
    "Unauthorized",
    "Forbidden",
    "NotFound",
    "ValidationError",
    "Conflict",
}

# 统一错误矩阵：20 个操作逐条声明 401/403/404/409/422/500，全部 $ref 到 ErrorEnvelope。
# 合并稿的 components.responses 里只有前 5 个，500 没有定义 —— 由本脚本补一个
# `ServerError` 组件（B 的 `unhandled_exception_handler` 确实会产出 500/1007）。
ERROR_MATRIX: dict[str, str] = {
    "401": "Unauthorized",
    "403": "Forbidden",
    "404": "NotFound",
    "409": "Conflict",
    "422": "ValidationError",
    "500": "ServerError",
}

# 合并稿没定义 500，这里按 v2 信封补出（与其余错误响应同构，共享 ErrorEnvelope）
SYNTHESIZED_RESPONSES: dict[str, dict[str, Any]] = {
    "ServerError": {
        "description": "服务器内部错误（堆栈只进日志，响应体不泄露内部细节）",
        "content": {
            "application/json": {"schema": {"$ref": "#/components/schemas/ErrorEnvelope"}}
        },
    }
}


def collect_refs(node: Any, acc: set[str]) -> None:
    """递归收集 $ref 里引用的 schema 名。"""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "$ref" and isinstance(v, str):
                m = re.match(r"#/components/schemas/(.+)$", v)
                if m:
                    acc.add(m.group(1))
            else:
                collect_refs(v, acc)
    elif isinstance(node, list):
        for item in node:
            collect_refs(item, acc)


def collect_all_refs(node: Any, acc: list[str]) -> None:
    """递归收集**所有**本地 $ref（schema / response / securityScheme 都算）。"""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "$ref" and isinstance(v, str):
                acc.append(v)
            else:
                collect_all_refs(v, acc)
    elif isinstance(node, list):
        for item in node:
            collect_all_refs(item, acc)


def assert_no_dangling_refs(doc: dict[str, Any]) -> int:
    """断言所有本地 $ref 都能在文件内解析；返回被检查的引用总数。"""
    refs: list[str] = []
    collect_all_refs(doc, refs)
    dangling: list[str] = []
    for ref in set(refs):
        if not ref.startswith("#/"):
            dangling.append(f"{ref}（非本地引用）")
            continue
        target: Any = doc
        for token in ref[2:].split("/"):
            if not isinstance(target, dict) or token not in target:
                dangling.append(ref)
                break
            target = target[token]
    if dangling:
        raise SystemExit("存在悬空 $ref：" + "、".join(sorted(dangling)))
    return len(refs)


def normalize_error_responses(b_paths: dict[str, dict[str, Any]]) -> None:
    """给每条操作补齐统一错误矩阵（已声明的不覆盖，保留合并稿文案）。"""
    for _path, ops in b_paths.items():
        for _method, op in ops.items():
            responses = op.setdefault("responses", {})
            for status, name in ERROR_MATRIX.items():
                responses.setdefault(status, {"$ref": f"#/components/responses/{name}"})


def main() -> int:
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2])

    doc = yaml.safe_load(src.read_text(encoding="utf-8"))

    # ---------- 1. 抽取 B 侧路径 ----------
    b_paths: dict[str, dict[str, Any]] = {}
    for path, ops in doc["paths"].items():
        keep: dict[str, Any] = {}
        for method, op in ops.items():
            if method not in METHODS:
                continue
            if not str(op.get("x-kh-op-id", "")).startswith("B"):
                continue
            # ---------- 2. 补齐标记 ----------
            op_id = op["x-kh-op-id"]
            op.setdefault("operationId", op_id)
            # 任务书口径：x-kh-id + x-kh-owned-by；保留原有的 x-kh-op-id / x-kh-owner
            op.setdefault("x-kh-id", op_id)
            op.setdefault("x-kh-owned-by", "B")
            keep[method] = op
        if keep:
            b_paths[path] = keep

    if sum(len(v) for v in b_paths.values()) != 21:
        raise SystemExit(f"B 侧操作数不是 21：{sum(len(v) for v in b_paths.values())}")
    if len(b_paths) != 16:
        raise SystemExit(f"B 侧路径数不是 16：{len(b_paths)}")

    # 统一错误矩阵：每条操作 401/403/404/409/422/500 全部指向 ErrorEnvelope
    normalize_error_responses(b_paths)
    for path, ops in b_paths.items():
        for method, op in ops.items():
            missing = set(ERROR_MATRIX) - set(op["responses"])
            if missing:
                raise SystemExit(f"{op.get('x-kh-op-id')} {method.upper()} {path} 缺错误响应 {sorted(missing)}")

    # ---------- 3. 抽取被引用的 schema（传递闭包） ----------
    all_schemas = doc["components"]["schemas"]
    all_responses = doc["components"].get("responses") or {}
    # 保留的公共 responses 先筛出来，它们内部引用的 schema 同样要纳入闭包
    b_responses = {k: v for k, v in all_responses.items() if k in KEEP_RESPONSES}
    # 合并稿没有 500 定义 → 按 v2 信封补出 ServerError
    for name, node in SYNTHESIZED_RESPONSES.items():
        b_responses.setdefault(name, node)

    needed: set[str] = set()
    collect_refs(b_paths, needed)
    collect_refs(b_responses, needed)
    pending = list(needed)
    while pending:
        name = pending.pop()
        if name not in all_schemas:
            raise SystemExit(f"引用的 schema 不存在：{name}")
        before = len(needed)
        collect_refs(all_schemas[name], needed)
        if len(needed) > before:
            pending.extend(needed - set(pending))

    b_schemas = {n: all_schemas[n] for n in sorted(needed)}

    # ---------- 4. ErrorEnvelope 补显式枚举 ----------
    if "ErrorEnvelope" in b_schemas:
        code_prop = b_schemas["ErrorEnvelope"]["properties"]["code"]
        code_prop["description"] = "1000-1010，与后端 B app/errors.py ErrorCode 逐项一致"
        code_prop["enum"] = sorted(ERROR_CODES)
        code_prop["x-kh-code-map"] = {str(k): v for k, v in sorted(ERROR_CODES.items())}

    # 补齐 responses（已在上面筛出，这里直接用）
    security_schemes = doc["components"].get("securitySchemes") or {}

    # ---------- 组装 ----------
    info = doc["info"]
    out = {
        "openapi": doc["openapi"],
        "info": {
            "title": "KnowHarbor 知港 Demo · 后端 B 契约片段（B-01..B-21）",
            "version": info["version"],  # 统一为合并稿版本
            "description": (
                "本文件由合并稿 openapi.yaml 机械抽取生成，是后端 B（合同审查 / 文书起草 / 案件管理）"
                "的唯一契约基准。\n\n"
                f"范围：21 操作 / 16 路径，全部 x-kh-owned-by: B。\n"
                f"基准版本：{info['version']}（与合并稿一致）。\n\n"
                "标记口径：\n"
                "  - operationId / x-kh-id = B-01..B-21（操作编号）\n"
                "  - x-kh-owned-by = B（归属后端 B）\n"
                "  - x-kh-op-id / x-kh-owner 为合并稿原有标记，一并保留\n\n"
                "生成方式：backend-b/scripts/build_b_fragment.py，不手工编辑本文件。"
            ),
        },
        "servers": [
            {"url": "http://127.0.0.1:8001", "description": "后端 B 本地演示（独立服务端口 8001）"},
            {"url": "http://localhost:8001", "description": "后端 B 本机别名"},
        ],
        "tags": [
            t for t in doc.get("tags", []) if t["name"] in ("合同审查", "文书起草", "案件管理", "总览")
        ],
        "security": doc.get("security") or [],
        "paths": b_paths,
        "components": {
            "schemas": b_schemas,
            "responses": b_responses,
            "securitySchemes": security_schemes,
        },
        "x-kh-owned-by": {"B": sorted(b_paths)},
        "x-kh-op-index": [
            {
                "op_id": op["x-kh-op-id"],
                "method": m.upper(),
                "path": p,
            }
            for p, ops in sorted(b_paths.items())
            for m, op in sorted(ops.items())
        ],
    }

    dst.parent.mkdir(parents=True, exist_ok=True)
    # 产物落盘前先断言：整份片段的 $ref 必须全部可解析（0 悬空）
    ref_total = assert_no_dangling_refs(out)
    header = (
        "# 由 build_b_fragment.py 从合并稿 openapi.yaml 机械生成，请勿手工编辑。\n"
        f"# 源：{src.name}  version={info['version']}\n"
    )
    dst.write_text(
        header + yaml.dump(out, allow_unicode=True, sort_keys=False, width=120),
        encoding="utf-8",
    )

    print(f"OK  路径={len(b_paths)}  操作={sum(len(v) for v in b_paths.values())}")
    print(f"    schema={len(b_schemas)}  responses={len(b_responses)}")
    print(f"    错误矩阵={sorted(ERROR_MATRIX)}（每条操作均声明）")
    print(f"    $ref={ref_total} 处，悬空=0")
    print(f"    输出={dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
