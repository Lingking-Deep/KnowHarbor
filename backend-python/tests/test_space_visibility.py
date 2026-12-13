# -*- coding: utf-8 -*-
"""H4 空间可见性判定单测（纯函数 + 不连库的 space_grants）。

运行：在 backend-python 目录下 `python -m pytest tests/test_space_visibility.py -q`
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

import pytest

from app.services import space_visibility as sv

SPACES = [f"kb_{i:02d}" for i in range(16)]


def _principal(role, user_id="u1"):
    return NS(role=role, user={"id": user_id} if user_id else None, tenant_id=10000)


def _a02_rows(grants):
    """复刻 A-02 的取舍：grants=None 不过滤；否则只保留授权内且角色合法的空间。"""
    ids = SPACES if grants is None else [s for s in SPACES if s in grants]
    out = []
    for kb_id in ids:
        role = sv.space_role(grants, kb_id)
        if role is not None:
            out.append((kb_id, role))
    return out


# ------------------------------------------------------------------ 角色映射
def test_principal_role_normalizes_enum_and_case():
    assert sv.principal_role(NS(role=NS(value="OWNER"))) == "owner"
    assert sv.principal_role(NS(role=" Viewer ")) == "viewer"
    assert sv.principal_role(NS(role=None)) == ""
    assert sv.principal_role(NS()) == ""


def test_only_workspace_owner_is_unrestricted():
    assert sv.is_workspace_owner("owner")
    for role in ("admin", "contributor", "viewer", "editor", "manager", "", None):
        assert not sv.is_workspace_owner(role)


def test_sanitize_grants_exact_vocabulary_no_mapping():
    valid, invalid = sv.sanitize_grants(
        {"a": "viewer", "b": "editor", "c": "manager", "d": "owner", "e": "Editor", "f": None}
    )
    assert valid == {"a": "viewer", "b": "editor", "c": "manager"}
    assert sorted(invalid) == ["d", "e", "f"]
    assert sv.sanitize_grants(None) == ({}, [])


def test_space_role_owner_grant_and_none():
    assert sv.space_role(None, "x") == "owner"
    assert sv.space_role({"a": "editor"}, "a") == "editor"
    assert sv.space_role({"a": "editor"}, "b") is None
    assert sv.space_role({"a": "owner"}, "a") is None  # 词表外不放行


def test_a02_matrix_after_backfill():
    """对应回填后的真实矩阵：四个账号都是 16/16，role 不再硬编码 owner。"""
    owner_rows = _a02_rows(None)
    editor_rows = _a02_rows({s: "editor" for s in SPACES})
    viewer_rows = _a02_rows({s: "viewer" for s in SPACES})
    assert len(owner_rows) == len(editor_rows) == len(viewer_rows) == 16
    assert {r for _, r in owner_rows} == {"owner"}
    assert {r for _, r in editor_rows} == {"editor"}
    assert {r for _, r in viewer_rows} == {"viewer"}


def test_a02_non_owner_without_grants_sees_nothing():
    assert _a02_rows({}) == []
    assert _a02_rows({"kb_00": "manager", "kb_99": "viewer"}) == [("kb_00", "manager")]


# ------------------------------------------------------------------ 范围收窄
def test_narrow_unrestricted():
    assert sv.narrow_space_ids([], None) == (None, [])
    assert sv.narrow_space_ids(["a", " a ", "", None, "b"], None, None) == (["a", "b"], [])
    assert sv.narrow_space_ids("not-a-list") == (None, [])


def test_narrow_restricted_empty_request_uses_allowed_set():
    assert sv.narrow_space_ids([], ["b", "a"]) == (["a", "b"], [])
    assert sv.narrow_space_ids(None, {"a": "viewer"}.keys()) == (["a"], [])


def test_narrow_restricted_empty_pool_never_widens():
    kept, dropped = sv.narrow_space_ids([], [])
    assert kept == [] and dropped == []
    kept, dropped = sv.narrow_space_ids(["a"], [])
    assert kept == [] and dropped == ["a"]


def test_narrow_intersects_scope_and_visibility():
    scope = ["law1", "law2", "case1"]
    visible = {"law1": "viewer", "case1": "editor"}.keys()
    assert sv.narrow_space_ids([], scope, visible) == (["case1", "law1"], [])
    assert sv.narrow_space_ids(["law2", "law1", "x"], scope, visible) == (["law1"], ["law2", "x"])
    # scope=any（scope 池为 None）时只按可见性过滤
    assert sv.narrow_space_ids(["law2", "law1"], None, visible) == (["law1"], ["law2"])


# ------------------------------------------------------------------ space_grants（不连库）
class _FakeSession:
    def __init__(self):
        self.rolled_back = False

    async def rollback(self):
        self.rolled_back = True


def test_space_grants_owner_skips_db():
    assert asyncio.run(sv.space_grants(None, _principal("owner"))) is None


def test_space_grants_missing_user_is_empty():
    assert asyncio.run(sv.space_grants(None, _principal("admin", user_id=None))) == {}


def test_space_grants_filters_invalid_roles(monkeypatch: pytest.MonkeyPatch):
    async def fake(session, user_id):
        assert user_id == "u1"
        return {"a": "viewer", "b": "owner", "c": "manager"}

    monkeypatch.setattr(sv, "list_kb_roles_by_user", fake)
    assert asyncio.run(sv.space_grants(_FakeSession(), _principal("admin"))) == {
        "a": "viewer",
        "c": "manager",
    }


def test_space_grants_lookup_failure_is_fail_closed(monkeypatch: pytest.MonkeyPatch):
    async def boom(session, user_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(sv, "list_kb_roles_by_user", boom)
    session = _FakeSession()
    assert asyncio.run(sv.space_grants(session, _principal("contributor"))) == {}
    assert session.rolled_back
