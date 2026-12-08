"""合同审查的可选 DashScope 单次调用（失败/无 Key 时由规则审查兜底）。

只做一次 chat/completions；返回结构化 clauses 时替换规则条款；
任何异常（超时、429、解析失败、空结果）都返回 None，由调用方保留规则结果。
绝不打印 Key。
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app.settings import Settings

SYSTEM_PROMPT = (
    "你是合同审查助手。只输出一个 JSON 对象，不要 Markdown 代码块，不要解释。"
    '格式：{"clauses":[{"location":"第X条","risk_level":"high|medium|low",'
    '"issue":"问题","suggestion":"修改建议"}]}。'
    "最多 4 条，按风险从高到低；location 无法确定时写“全文”。"
)


def _extract_json(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None


def _normalise(data: dict[str, Any]) -> list[dict[str, Any]] | None:
    rows = data.get("clauses")
    if not isinstance(rows, list):
        return None
    out: list[dict[str, Any]] = []
    for index, row in enumerate(rows[:4], start=1):
        if not isinstance(row, dict):
            continue
        level = str(row.get("risk_level") or "").lower()
        if level not in {"high", "medium", "low"}:
            continue
        issue = str(row.get("issue") or "").strip()
        suggestion = str(row.get("suggestion") or "").strip()
        if not issue or not suggestion:
            continue
        out.append(
            {
                "seq": index,
                "location": str(row.get("location") or "全文").strip() or "全文",
                "risk_level": level,
                "issue": issue,
                "suggestion": suggestion,
            }
        )
    return out or None


async def review_with_dashscope(text: str, settings: Settings) -> list[dict[str, Any]] | None:
    """调用一次 DashScope；成功返回 clauses，失败返回 None。"""
    key = settings.dashscope_api_key.strip()
    if not key:
        return None
    url = f"{settings.dashscope_base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": settings.review_model,
        "temperature": 0.2,
        "max_tokens": 1200,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"合同文本：\n{text[:12000]}"},
        ],
    }
    try:
        async with httpx.AsyncClient(
            timeout=settings.request_timeout_seconds, trust_env=False
        ) as client:
            response = await client.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            if response.status_code != 200:
                return None
            body = response.json()
            content = (
                (((body.get("choices") or [{}])[0].get("message") or {}).get("content"))
                or ""
            )
            data = _extract_json(str(content))
            return _normalise(data) if data else None
    except Exception:  # noqa: BLE001 - 远程失败一律规则兜底
        return None


__all__ = ["review_with_dashscope"]
