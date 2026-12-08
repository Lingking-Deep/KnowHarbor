"""文书生成的可选 DashScope 单次调用（模型走 KH_REVIEW_MODEL）。

在模板骨架上生成完整文书；强制保留依据与 [待补充] 占位。
失败返回 None，由 DraftService 在正文中显式写入失败/未配置标记，不悄悄回落。
"""

from __future__ import annotations

from typing import Any

import httpx

from app.settings import Settings

SYSTEM_PROMPT = (
    "你是法律文书起草助手。基于给定模板、事实和依据生成完整中文法律文书。"
    "不得编造案号、法条、当事人或事实；无法确定的内容必须保留 [待补充] 占位。"
    "必须逐条带入给定的法律依据。只输出文书正文，不要解释。"
)


async def generate_draft_with_dashscope(
    *,
    doc_type: str,
    title: str,
    facts: str,
    basis: list[str],
    template: str,
    case_name: str,
    settings: Settings,
) -> str | None:
    key = settings.dashscope_api_key.strip()
    if not key:
        return None
    basis_text = "\n".join(f"{idx}. {item}" for idx, item in enumerate(basis, start=1)) or "[待补充]（法律依据）"
    facts_text = facts.strip() or "[待补充]（经核实的案件事实）"
    prompt = (
        f"文书类型：{doc_type}\n标题：{title}\n关联案件：{case_name or '[待补充]'}\n\n"
        f"模板骨架：\n{template[:8000]}\n\n"
        f"案件事实：\n{facts_text}\n\n"
        f"法律依据（必须逐条保留）：\n{basis_text}\n"
    )
    url = f"{settings.dashscope_base_url.rstrip('/')}/chat/completions"
    try:
        async with httpx.AsyncClient(
            timeout=settings.request_timeout_seconds, trust_env=False
        ) as client:
            response = await client.post(
                url,
                json={
                    "model": settings.review_model,
                    "temperature": 0.2,
                    "max_tokens": 2200,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                },
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            if response.status_code != 200:
                return None
            body: dict[str, Any] = response.json()
            content = (
                (((body.get("choices") or [{}])[0].get("message") or {}).get("content"))
                or ""
            )
            content = str(content).strip()
            return content or None
    except Exception:  # noqa: BLE001 - 失败由调用方显式记录
        return None


__all__ = ["generate_draft_with_dashscope"]
