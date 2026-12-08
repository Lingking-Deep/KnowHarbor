# -*- coding: utf-8 -*-
"""分片服务（SETTINGS_FULL_TASK §3.7.1）。

规则（任务卡硬性要求）
----------------------
- 按段落聚合，目标 **500 字**，相邻分片重叠 **100 字**；
- **保留原文顺序**，不重排、不摘要、不改写；
- 单段超过目标长度时按目标长度硬切（仍带重叠），避免整段直接变成一个超大 chunk。

为什么按字符偏移记录 `start_at` / `end_at`
-------------------------------------------
`chunks.start_at` / `end_at` 是既有列且 NOT NULL。用「在原文中的字符区间」填充，
前端引用定位可以据此回跳原文，比填 0/0 有意义（也便于自测核对顺序）。
"""

from __future__ import annotations

TARGET_CHARS = 500
OVERLAP_CHARS = 100


def _snap(text: str, start: int, limit: int) -> int:
    """把起点轻微前推到最近的换行后，避免从半句话开始（最多前推 60 字）。"""
    window = min(len(text), start + 60)
    idx = text.find("\n", start, window)
    return idx + 1 if idx != -1 else start


def split_blocks(
    blocks: list[str], target: int = TARGET_CHARS, overlap: int = OVERLAP_CHARS
) -> list[dict[str, object]]:
    """把段落块切成带偏移量的分片列表。

    Returns:
        `[{content, chunk_index, start_at, end_at}, ...]`，顺序与原文一致。
    """
    text = "\n".join(b for b in blocks if b)
    if not text.strip():
        return []

    # 段落边界（用于聚合时优先在段尾断开）
    para_ends: list[int] = []
    cursor = 0
    for block in blocks:
        if not block:
            continue
        cursor += len(block)
        para_ends.append(cursor)
        cursor += 1  # 换行

    chunks: list[dict[str, object]] = []
    length = len(text)
    start = 0
    index = 0

    while start < length:
        end = min(length, start + target)
        if end < length:
            # 在 [start, end] 内找最靠后的段落边界做断点，找不到就按目标长度硬切
            boundary = max((p for p in para_ends if start < p <= end), default=0)
            if boundary and end - boundary < target * 0.35:
                end = boundary
        content = text[start:end].strip()
        if content:
            chunks.append(
                {
                    "content": content,
                    "chunk_index": index,
                    "start_at": start,
                    "end_at": end,
                }
            )
            index += 1
        if end >= length:
            break
        next_start = max(end - overlap, start + 1)
        start = _snap(text, next_start, length)

    return chunks


__all__ = ["TARGET_CHARS", "OVERLAP_CHARS", "split_blocks"]
