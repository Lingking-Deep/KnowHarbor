"""与后端 A 的归档交接客户端（`target=space` 时必须真实调用 A）。

契约（见 `docs/INTEGRATION_B.md` 的时序图）：

1. `POST {A_BASE}/api/v1/spaces/{space_id}/documents?name=<名字>&doc_type=文书`
   body = 文书 UTF-8 字节，`Content-Type: application/octet-stream`，沿用调用方的 Bearer；
2. A 返回 `201` → 从 `data.document.document_id` 取 `document_id`；
   A 返回 `409`（内容指纹重复）→ 从 `detail.document_id` 取已存在 id，按“已归档”处理；
3. 失败时按 A 的错误模型返回 503（1008 服务不可用）/ 504（1009 超时）。

客户端支持注入 `httpx.AsyncBaseTransport`（测试里用 ASGITransport 挂一个假 A）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.errors import service_unavailable, timeout_error


def _sid(space_id: int | str) -> str:
    """知识空间 id 安全拼进 URL。

    2026-12-07 修复：A 侧真实空间 id 是字符串（如 `kb_law_demo`），
    原实现 `int(space_id)` 会直接抛 ValueError，导致「归档到知识空间」不可用。
    """
    from urllib.parse import quote

    return quote(str(space_id), safe="")


@dataclass
class AResponse:
    """A 侧响应（只保留归档需要的部分）。"""

    status_code: int
    body: dict[str, Any] | None
    text: str

    def document_id(self) -> str | None:
        """201 情况下的 document_id（兼容 `data.document.document_id` 与扁平形态）。"""
        data = (self.body or {}).get("data") or {}
        if isinstance(data, dict):
            document = data.get("document")
            if isinstance(document, dict) and document.get("document_id"):
                return str(document["document_id"])
            if data.get("document_id"):
                return str(data["document_id"])
        return None

    def conflict_document_id(self) -> str | None:
        """409 情况下 A 在 detail 里回带的已有 document_id。"""
        detail = (self.body or {}).get("detail")
        if isinstance(detail, dict):
            if detail.get("document_id"):
                return str(detail["document_id"])
            nested = detail.get("document")
            if isinstance(nested, dict) and nested.get("document_id"):
                return str(nested["document_id"])
        return None

    def document_names(self) -> list[dict[str, str]]:
        """空间详情里的文档清单（409 未带 id 时按文件名回查）。"""
        data = (self.body or {}).get("data") or {}
        documents = data.get("documents") if isinstance(data, dict) else None
        if not isinstance(documents, list):
            return []
        return [
            {
                "document_id": str(item.get("document_id")),
                "name": str(item.get("name")),
                "doc_type": str(item.get("doc_type", "")),
            }
            for item in documents
            if isinstance(item, dict) and item.get("document_id")
        ]


class AArchiveClient:
    """A 侧接收接口的薄客户端（一个进程一个实例，挂在 `app.state.a_client`）。"""

    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.transport = transport
        self.timeout = timeout

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            transport=self.transport,
            timeout=self.timeout,
            # 本机演示必须绕开系统代理：环境里的 NO_PROXY 含 `[::1]`，httpx 解析会抛
            # InvalidURL("Invalid port: ':1]'")，导致归档调用 500。
            trust_env=False,
        )

    async def upload_document(
        self,
        *,
        space_id: int | str,
        name: str,
        data: bytes,
        token: str,
    ) -> AResponse:
        """`POST /spaces/{space_id}/documents`（原始字节 + query name/doc_type=文书）。"""
        try:
            async with self._client() as client:
                response = await client.post(
                    f"/api/v1/spaces/{_sid(space_id)}/documents",
                    params={"name": name, "doc_type": "文书"},
                    content=data,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/octet-stream",
                    },
                )
        except httpx.TimeoutException as exc:
            raise timeout_error("归档到知识空间超时：后端 A 未在约定时间内响应") from exc
        except httpx.HTTPError as exc:
            raise service_unavailable(
                "归档到知识空间失败：无法连接后端 A", details={"reason": type(exc).__name__}
            ) from exc
        return _parse(response)

    async def space_documents(self, *, space_id: int | str, token: str) -> AResponse:
        """`GET /spaces/{space_id}`（409 未带 document_id 时按文件名回查）。"""
        try:
            async with self._client() as client:
                response = await client.get(
                    f"/api/v1/spaces/{_sid(space_id)}",
                    headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.TimeoutException as exc:
            raise timeout_error("查询知识空间超时：后端 A 未在约定时间内响应") from exc
        except httpx.HTTPError as exc:
            raise service_unavailable(
                "查询知识空间失败：无法连接后端 A", details={"reason": type(exc).__name__}
            ) from exc
        return _parse(response)


def _parse(response: httpx.Response) -> AResponse:
    try:
        body = response.json()
    except ValueError:
        body = None
    text = response.text if isinstance(response.text, str) else ""
    return AResponse(status_code=response.status_code, body=body, text=text[:500])


__all__ = ["AArchiveClient", "AResponse"]
