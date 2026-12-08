"""API v1 聚合路由（16 条路径 / 21 个方法，含 B-21 跨模块总览）。"""

from __future__ import annotations

from fastapi import APIRouter

from app.api import cases, contracts, drafts, overview

api_router = APIRouter()
api_router.include_router(contracts.router)
api_router.include_router(drafts.router)
api_router.include_router(cases.router)
api_router.include_router(overview.router)

__all__ = ["api_router"]