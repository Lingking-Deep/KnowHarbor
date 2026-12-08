# -*- coding: utf-8 -*-
"""比较参考 HTML 的 <style> 与 frontend-vue 三份 CSS 的规则差异（只读分析）。"""
from __future__ import annotations

import re
from pathlib import Path

REF = Path(r"F:\WorkBuddy_Data\2026-12-02-21-04-09\知港KnowHarbor_修复版.html")
VUE = Path(r"D:\知港系统\frontend-vue\src\styles")
OUT = Path(r"D:\知港系统\docs\parity")
OUT.mkdir(parents=True, exist_ok=True)


def strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def parse(css: str):
    """极简 CSS 解析：只处理顶层规则（媒体查询整体当一个选择器块）。"""
    css = strip_comments(css)
    rules: dict[str, str] = {}
    i, n = 0, len(css)
    buf = ""
    while i < n:
        ch = css[i]
        if ch == "{":
            # 找匹配的 }
            depth, j = 1, i + 1
            while j < n and depth:
                if css[j] == "{":
                    depth += 1
                elif css[j] == "}":
                    depth -= 1
                j += 1
            sel = " ".join(buf.split())
            body = " ".join(css[i + 1 : j - 1].split())
            if sel:
                rules[sel] = body
            buf = ""
            i = j
        elif ch == "}":
            buf = ""
            i += 1
        else:
            buf += ch
            i += 1
    return rules


def normalize(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in body.split(";"):
        if ":" not in part:
            continue
        k, v = part.split(":", 1)
        k = k.strip().lower()
        v = re.sub(r"\s+", "", v.strip().lower())
        if k:
            out[k] = v
    return out


def main() -> None:
    html = REF.read_text(encoding="utf-8", errors="replace")
    styles = re.findall(r"<style[^>]*>(.*?)</style>", html, flags=re.S)
    ref_rules = parse("\n".join(styles))

    vue_css = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sorted(VUE.glob("*.css")))
    vue_rules = parse(vue_css)

    ref_n = {k: normalize(v) for k, v in ref_rules.items()}
    vue_n = {k: normalize(v) for k, v in vue_rules.items()}

    only_ref = [k for k in ref_n if k not in vue_n]
    only_vue = [k for k in vue_n if k not in ref_n]
    diff = {}
    for k in ref_n:
        if k in vue_n and ref_n[k] != vue_n[k]:
            d = {}
            for prop in set(ref_n[k]) | set(vue_n[k]):
                a, b = ref_n[k].get(prop), vue_n[k].get(prop)
                if a != b:
                    d[prop] = (a, b)
            if d:
                diff[k] = d

    lines = [
        f"# CSS 对账（参考 HTML vs frontend-vue/src/styles）",
        f"- 参考规则数：{len(ref_n)}（style 块 {len(styles)} 个）",
        f"- Vue 规则数：{len(vue_n)}",
        f"- 仅参考有（Vue 缺）：{len(only_ref)}",
        f"- 仅 Vue 有：{len(only_vue)}",
        f"- 两边都有但声明不同：{len(diff)}",
        "",
        "## A. 仅参考 HTML 有（= Vue 缺的规则，最可能是偏移源）",
    ]
    for k in sorted(only_ref):
        lines.append(f"- `{k}`  →  {ref_n[k]}")
    lines += ["", "## B. 两边都有但声明不同（按属性列出 参考 → Vue）"]
    for k in sorted(diff):
        lines.append(f"- `{k}`")
        for prop, (a, b) in sorted(diff[k].items()):
            lines.append(f"    - {prop}: 参考 `{a}` → Vue `{b}`")
    lines += ["", "## C. 仅 Vue 有（参考里没有，可能是实现自加，也要核对）"]
    for k in sorted(only_vue):
        lines.append(f"- `{k}`  →  {vue_n[k]}")

    (OUT / "css_diff.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"ref={len(ref_n)} vue={len(vue_n)} only_ref={len(only_ref)} only_vue={len(only_vue)} diff={len(diff)}")
    print("wrote", OUT / "css_diff.md")


if __name__ == "__main__":
    main()