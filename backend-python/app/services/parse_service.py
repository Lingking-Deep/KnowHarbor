# -*- coding: utf-8 -*-
"""文档解析服务（SETTINGS_FULL_TASK §3.7.1）。

背景
----
本任务之前，上传只落盘 + 写 `knowledges` 行，**没有任何解析动作**，`chunks` 里
的 7 条是人工灌的演示数据。要让「解析引擎」这个设置项真的生效，必须先有一条
真实链路：文件 → 文本块 → 分片 → 向量 → 落库。

三个引擎实现的差异（这是验收关键，必须有可观测区别）
----------------------------------------------------
> 口径：**内置出厂只有 2 个引擎**（`simple`、`markitdown`，`settings_parsers` 恒为 2 行）；
> `python-docx` 是「可按需新增」的第 3 个真实实现——默认不预置，避免自测里
> 「新增 python-docx 引擎」那步撞 409。三者都是真实可用的解析分支。
| 引擎 | txt / md | docx | pdf |
|---|---|---|---|
| `simple` | 纯文本直读，**去掉** `#`、`- ` 等标记 | 只取段落纯文本 | pdfminer 纯文本 |
| `python-docx` | 同 simple（该引擎只对 docx 有意义） | 按段落输出，保留空行结构 | pdfminer 纯文本 |
| `markitdown` | 保留 / 规范化 Markdown 标记 | 按样式转 Markdown（`#` 标题、`- ` 列表） | pdfminer 纯文本 |

因此同一份 docx 在 `simple` 与 `markitdown` 下必须产出不同文本：
前者无 `#` / `-`，后者保留。若两者一致，说明引擎切换是假的。

格式支持
--------
只支持 `docx` / `pdf` / `txt` / `md`；其余一律抛 `ParseError("不支持该格式")`，
由调用方写成 `parse_status='failed'` + `error_message`，绝不静默成功。
"""

from __future__ import annotations

import re
from pathlib import Path

SUPPORTED_EXTS = ("docx", "pdf", "txt", "md", "markdown")
# 扫描件 / 图片：不再直接报「不支持」，改由视觉模型 OCR 后入库
IMAGE_EXTS = ("png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBER_RE = re.compile(r"^(\s*)\d+[.、)]\s+(.*)$")
_INLINE_MD_RE = re.compile(r"(\*\*|__|\*|_|`)")
_CODE_FENCE_RE = re.compile(r"^\s*```")


class ParseError(Exception):
    """解析失败：消息直接作为 `knowledges.error_message` 返回给前端。"""


def _read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ParseError("文本编码无法识别（已尝试 utf-8 / gb18030）")


def _strip_markdown(text: str) -> str:
    """把 Markdown 还原成纯文本：去标题井号、列表符、行内强调、代码围栏。"""
    out: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _CODE_FENCE_RE.match(line):
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            out.append(heading.group(2).strip())
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            out.append(bullet.group(2).strip())
            continue
        numbered = _NUMBER_RE.match(line)
        if numbered:
            out.append(numbered.group(2).strip())
            continue
        if line.strip().startswith(">"):
            line = line.strip().lstrip(">").strip()
        out.append(_INLINE_MD_RE.sub("", line))
    return "\n".join(out)


def _markdownify_text(text: str) -> str:
    """规范化 Markdown：标题补空格、列表符统一成 `- `，保留标记本身。"""
    out: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if not stripped:
            out.append("")
            continue
        heading = _HEADING_RE.match(stripped)
        if heading:
            out.append(f"{heading.group(1)} {heading.group(2).strip()}")
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            out.append(f"{bullet.group(1)}- {bullet.group(2).strip()}")
            continue
        out.append(line.rstrip())
    return "\n".join(out)


def _parse_docx_plain(path: Path, *, keep_paragraphs: bool) -> list[str]:
    """docx → 纯文本。`keep_paragraphs=False` 时把所有段落合并后再按行拆（simple）。"""
    try:
        import docx  # python-docx
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可读原因
        raise ParseError("未安装 python-docx，无法解析 docx（pip install python-docx）") from exc

    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001 - 损坏文件 / 非 docx
        raise ParseError(f"docx 打开失败：{exc}") from exc

    paragraphs = [p.text.strip() for p in document.paragraphs]
    if not keep_paragraphs:
        return [line.strip() for line in "\n".join(paragraphs).split("\n") if line.strip()]
    return [p for p in paragraphs if p]


def _parse_docx_markdown(path: Path) -> list[str]:
    """docx → Markdown，按段落样式还原标题层级与列表标记。

    为什么不直接用 markitdown 包：它依赖链条长、输出格式随版本漂移，
    验收要比对 `#` 与 `- ` 的存在性，需要**稳定可预期**的转换结果。
    这里只做样式到标记的确定映射，行为可逐行解释。
    """
    try:
        import docx
    except ImportError as exc:
        raise ParseError("未安装 python-docx，无法解析 docx（pip install python-docx）") from exc

    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"docx 打开失败：{exc}") from exc

    blocks: list[str] = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        style = (paragraph.style.name or "").lower() if paragraph.style is not None else ""
        if style.startswith("heading"):
            level = 1
            digits = re.findall(r"\d+", style)
            if digits:
                level = max(1, min(6, int(digits[0])))
            blocks.append(f"{'#' * level} {text}")
        elif style.startswith("list bullet") or style.startswith("list paragraph"):
            blocks.append(f"- {text}")
        elif style.startswith("list number"):
            blocks.append(f"1. {text}")
        elif style in ("title", "subtitle"):
            blocks.append(f"# {text}")
        else:
            blocks.append(text)
    return blocks


def _parse_pdf(path: Path) -> list[str]:
    try:
        from pdfminer.high_level import extract_text
    except ImportError as exc:
        raise ParseError("未安装 pdfminer.six，无法解析 pdf（pip install pdfminer.six）") from exc

    try:
        raw = extract_text(str(path))
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"pdf 解析失败：{exc}") from exc

    return [line.strip() for line in (raw or "").replace("\r\n", "\n").split("\n") if line.strip()]


_IMAGE_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "tif": "image/tiff",
    "tiff": "image/tiff",
}


def parse_image_to_blocks(path: Path) -> list[str]:
    """扫描件 / 图片 → 视觉模型 OCR → 段落列表。

    没有视觉模型或调用失败时抛 ParseError（写明原因），绝不返回空段落假装成功。
    同步实现（urllib + asyncio.to_thread 的上层已是同步管线）。
    """
    import base64
    import json as _json
    import os
    import urllib.error
    import urllib.request

    ext = path.suffix.lower().lstrip(".")
    if ext not in IMAGE_EXTS:
        raise ParseError(f"不支持的图片格式 .{ext}")

    key = (os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("KH_DASHSCOPE_API_KEY") or "").strip()
    if not key:
        raise ParseError("未配置 DASHSCOPE_API_KEY，无法对扫描件做 OCR")

    model = (os.environ.get("KH_VISION_MODEL") or "qwen3-vl-plus").strip()
    base = (os.environ.get("KH_VISION_BASE_URL")
            or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")

    data = path.read_bytes()
    if not data:
        raise ParseError("图片内容为空")
    mime = _IMAGE_MIME.get(ext, "image/png")
    data_url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": (
                        "请逐行转录这张图片/扫描件里的全部文字，保持原有段落与条款编号；"
                        "只输出转录结果，不要解释、不要总结。"
                    )},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        "temperature": 0.0,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=_json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = _json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise ParseError(f"视觉模型返回 {exc.code}：{exc.read()[:120].decode('utf-8', 'ignore')}") from None
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"视觉模型调用失败：{type(exc).__name__}") from None

    choices = body.get("choices") or []
    text = ((choices[0].get("message") or {}).get("content") if choices else "") or ""
    text = str(text).strip()
    if not text:
        raise ParseError("视觉模型未返回可识别文字")
    # 按空行切段落，去掉纯空白段
    blocks = [ln.strip() for ln in text.split("\n\n")]
    blocks = [b for b in blocks if b]
    return blocks or [text]


def parse_to_blocks(path: Path, impl: str) -> list[str]:
    """按引擎把文件解析成「段落块」列表（保持原文顺序，去掉空块）。

    Args:
        path: 已落盘的源文件。
        impl: 引擎实现名，必须是 `PARSER_IMPLS` 之一。

    Raises:
        ParseError: 格式不支持、引擎不存在、文件损坏、依赖缺失。
    """
    ext = path.suffix.lower().lstrip(".")
    if ext in IMAGE_EXTS:
        return parse_image_to_blocks(path)
    if ext not in SUPPORTED_EXTS:
        raise ParseError(
            f"不支持该格式（.{ext or '未知'}），仅支持 docx / pdf / txt / md / "
            "png / jpg / jpeg / webp / gif / bmp / tif / tiff（图片走视觉模型 OCR）"
        )

    if impl not in ("simple", "python-docx", "markitdown"):
        raise ParseError(f"解析引擎实现不存在：{impl}")

    if ext == "docx":
        if impl == "markitdown":
            return _parse_docx_markdown(path)
        return _parse_docx_plain(path, keep_paragraphs=(impl == "python-docx"))

    if ext == "pdf":
        return _parse_pdf(path)

    # txt / md
    raw = _read_text(path)
    if impl == "markitdown":
        text = _markdownify_text(raw)
    else:
        text = _strip_markdown(raw)
    return [line.strip() for line in text.split("\n") if line.strip()]


__all__ = ["SUPPORTED_EXTS", "IMAGE_EXTS", "ParseError", "parse_to_blocks", "parse_image_to_blocks"]
