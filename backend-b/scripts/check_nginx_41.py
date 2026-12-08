#!/usr/bin/env python
"""Nginx 41/41 分流核对（真 8080 配置，只读）。

按合并稿 41 操作 / 34 路径，模拟 Nginx 匹配顺序：
  = /api/v1/qa/ask            -> A（SSE 关缓冲）
  ~ ^/api/v1/(contracts|drafts|cases|overview/b)(/|$) -> B
  /api/                       -> A
  /health -> A，/health-b -> B，其余 404
不修改配置；用法：
    python scripts/check_nginx_41.py
    python scripts/check_nginx_41.py --conf C:\\kh-nginx\\kh-demo-routing.conf
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MERGED = ROOT / "openapi" / "openapi_41_frozen.yaml"
DEFAULT_CONF = Path(r"C:\kh-nginx\kh-demo-routing.conf")
METHODS = {"get", "post", "put", "patch", "delete"}
B_RE = re.compile(r"^/api/v1/(contracts|drafts|cases|overview/b)(/|$)")


def owner(operation: dict) -> str:
    value = operation.get("x-kh-owned-by") or operation.get("x-kh-owner") or ""
    if value in {"B", "backend-b"}:
        return "b"
    return "a"


def upstream_for(path: str) -> str:
    if path == "/health":
        return "a"
    if path == "/health-b":
        return "b"
    if path == "/api/v1/qa/ask":
        return "a"
    if B_RE.match(path):
        return "b"
    if path.startswith("/api/"):
        return "a"
    return "404"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nginx 41/41 分流核对")
    parser.add_argument("--conf", default=str(DEFAULT_CONF))
    parser.add_argument("--openapi", default=str(MERGED))
    args = parser.parse_args(argv)

    conf = Path(args.conf)
    text = conf.read_text(encoding="utf-8")
    spec = yaml.safe_load(Path(args.openapi).read_text(encoding="utf-8"))
    operations: list[tuple[str, str, str]] = []
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method.lower() in METHODS and isinstance(op, dict):
                operations.append((path, op.get("x-kh-op-id") or op.get("operationId"), owner(op)))

    problems: list[str] = []
    if not re.search(r"location\s+~\s+\^/api/v1/\(contracts\|drafts\|cases\|overview/b\)", text):
        problems.append("B 正则 location 未包含 overview/b")
    if not re.search(r"location\s+/api/\s*\{", text):
        problems.append("缺少 /api/ 普通前缀回落")
    if re.search(r"location\s+\^~\s+/api/", text):
        problems.append("/api/ 使用了 ^~，会压掉 B 正则")
    if not re.search(r"location\s+=\s+/api/v1/qa/ask\s*\{[^}]*proxy_buffering\s+off", text, re.S):
        problems.append("SSE /api/v1/qa/ask 未关闭 proxy_buffering")

    matched = 0
    for path, op_id, expected in operations:
        sample = re.sub(r"\{[^}]+\}", "x", path)
        actual = upstream_for(sample)
        if actual == expected:
            matched += 1
        else:
            problems.append(f"{op_id} {path}: 预期 {expected}，实际 {actual}")

    print(f"契约：{len(operations)} 操作；配置：{conf}")
    print(f"路由匹配：{matched}/{len(operations)}；问题 {len(problems)}")
    for item in problems:
        print(" -", item)
    return 0 if not problems and matched == 41 else 1


if __name__ == "__main__":
    sys.exit(main())
