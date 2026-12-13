# -*- coding: utf-8 -*-
"""问答附件接口（`POST /api/v1/qa/attach`）。

产品要求（12.docx 润色版 Page 3 图6）
------------------------------------
「智能问答」输入框的「上传附件」「粘贴图片」此前是纯静态展示，需要真实的
上传 / 解析 / 粘贴交互。本端点负责**服务端那一半**：

- 文本类（`.txt/.md/.docx/.pdf`）→ 复用 `parse_service` 真实解析，返回纯文本；
  前端把它作为本轮提问的附件上下文，随 `/qa/ask` 的 `attachments` 一起发回。
- 图片类（`.png/.jpg/.jpeg/.webp/.gif`）→ 调用设置里的**视觉模型**
  （`settings.defaults.vision → models.parameters.base_url`，缺省 qwen-vl-plus）
  生成一段客观描述，返回 `kind="image"` 的文本；前端按同样方式引用。

约束
----
- 只读：不落库、不写 chunks，不污染知识库。
- 单文件 ≤ 8 MB；不支持的格式返回 400 + 明确原因（不静默）。
- 没有密钥 / 视觉调用失败时**如实报错**，不伪造描述。
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import bad_request
from app.core.logging import get_logger
from app.core.responses import success_body
from app.db.session import get_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services import parse_service, settings_store as store

logger = get_logger(__name__)
router = APIRouter(tags=["问答"])

MAX_BYTES = 8 * 1024 * 1024
TEXT_EXTS = {"txt", "md", "markdown", "docx", "pdf"}
IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif"}
IMAGE_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}
# 附件解析结果上限（字符）。2026-12-10 提到 180000（与 prompt 附件预算对齐）：
# 实测 qwen-plus 窗口 128K tokens ≈ 22 万字符，其中 18 万给附件、
# 1.2 万给检索资料、余量给指令与输出。解析上限与 prompt 预算取同一值，
# 是为了让"被截断"这件事能如实标记（truncated=true），
# 而不是解析完整却在拼 prompt 时静默丢掉一截。
MAX_TEXT_CHARS = 180000
VISION_TIMEOUT = 90
DEFAULT_VISION_MODEL = "qwen3-vl-plus"
DEFAULT_VISION_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def _api_key() -> str:
    return (os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("KH_DASHSCOPE_API_KEY") or "").strip()


async def _vision_target(session: AsyncSession) -> tuple[str, str]:
    """解析「默认视觉模型」→ (模型名, 接口根地址)，取不到回落 qwen-vl-plus。"""
    try:
        cfg = await store.merged(session, store.KEY_DEFAULTS, store.DEFAULTS_DEFAULT)
        model_id = cfg.get("vision")
        if model_id:
            row = (
                await session.execute(
                    text(
                        "SELECT name, parameters FROM models "
                        "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": str(model_id)},
                )
            ).mappings().first()
            if row and row["name"]:
                params = row["parameters"] if isinstance(row["parameters"], dict) else {}
                base = str(params.get("base_url") or "").rstrip("/") or DEFAULT_VISION_URL
                return str(row["name"]), base
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_VISION_MODEL, DEFAULT_VISION_URL


async def _describe_image(data: bytes, ext: str, session: AsyncSession) -> tuple[str, str]:
    """调视觉模型生成图片描述，返回 (描述文本, 使用模型)。失败抛 RuntimeError。"""
    key = _api_key()
    if not key:
        raise RuntimeError("未配置 DASHSCOPE_API_KEY，无法解析图片")
    model, base = await _vision_target(session)
    mime = IMAGE_MIME.get(ext, "image/png")
    data_url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "请客观描述这张图片里与法律事务相关的信息：如果是文書/法条/合同截图，"
                            "请逐行转录关键文字；如果是照片，请描述可见事实要素。不要推测与推断。"
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        "temperature": 0.1,
    }
    try:
        # trust_env=False：本机系统代理是坏的（会报 Invalid port ':1]'）
        async with httpx.AsyncClient(timeout=VISION_TIMEOUT, trust_env=False) as client:
            resp = await client.post(
                f"{base}/chat/completions",
                json=payload,
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"视觉模型调用失败：{type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise RuntimeError(f"视觉模型 {resp.status_code}：{resp.text[:180]}")
    body = resp.json()
    choices = body.get("choices") or []
    content = ((choices[0].get("message") or {}).get("content") if choices else "") or ""
    if not str(content).strip():
        raise RuntimeError("视觉模型返回空描述")
    return str(content).strip()[:MAX_TEXT_CHARS], model


@router.post("/qa/attach", summary="问答附件解析（文本 / 图片）")
async def qa_attach(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    try:
        return await _attach_impl(request, session)
    except Exception as exc:  # noqa: BLE001 - 兜底：不把 500 抛给前端，也不掩盖原因
        if isinstance(exc, ParseFailure) or getattr(exc, "http_status", None):
            raise
        logger.exception("qa attach failed")
        raise bad_request(f"附件处理失败：{type(exc).__name__}: {str(exc)[:160]}") from None


class ParseFailure(Exception):
    """占位：让上面的 except 能识别"已是我方错误"的情况。"""


async def _attach_impl(request: Request, session: AsyncSession) -> dict[str, Any]:
    """原始字节 + query `name`（与上传文档同风格），返回可用于提问的文本。"""
    name = str(request.query_params.get("name") or "").strip()
    if not name:
        raise bad_request("缺少文件名（query name）")
    ext = Path(name).suffix.lower().lstrip(".")
    if ext == "markdown":
        ext = "md"
    if ext not in TEXT_EXTS and ext not in IMAGE_EXTS:
        raise bad_request(
            f"不支持的附件格式 .{ext or '?'}，可用：" + " / ".join(sorted(TEXT_EXTS | IMAGE_EXTS))
        )

    data = await request.body()
    if not data:
        raise bad_request("附件内容为空")
    if len(data) > MAX_BYTES:
        raise bad_request(f"附件超过 {MAX_BYTES // 1024 // 1024} MB 上限")

    if ext in IMAGE_EXTS:
        try:
            description, model = await _describe_image(data, ext, session)
        except RuntimeError as exc:
            raise bad_request(str(exc)) from None
        logger.info("qa attach image parsed", extra={"file_name": name, "vision_model": model, "chars": len(description)})
        return success_body(
            {
                "kind": "image",
                "name": name,
                "size": len(data),
                "model": model,
                "text": description,
                "truncated": False,
            }
        )

    # 文本类：写临时文件 → 真实解析（复用上传链路的同一个 parse_service）
    suffix = "." + ext
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as fh:
            fh.write(data)
            tmp_path = Path(fh.name)
        blocks = parse_service.parse_to_blocks(tmp_path, "simple")
        text_out = "\n".join(b for b in blocks if b).strip()
    except parse_service.ParseError as exc:
        raise bad_request(f"解析失败：{exc}") from None
    except Exception as exc:  # noqa: BLE001
        raise bad_request(f"解析异常：{type(exc).__name__}") from None
    finally:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    if not text_out:
        raise bad_request("解析结果为空（文件里没有可读文本）")
    truncated = len(text_out) > MAX_TEXT_CHARS
    logger.info(
        "qa attach text parsed",
        extra={"file_name": name, "chars": len(text_out), "truncated": truncated},
    )
    return success_body(
        {
            "kind": "text",
            "name": name,
            "size": len(data),
            "chars": len(text_out),
            "text": text_out[:MAX_TEXT_CHARS],
            "truncated": truncated,
        }
    )


__all__ = ["router"]
