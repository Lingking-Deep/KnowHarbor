# -*- coding: utf-8 -*-
"""设置中心自测脚本（SETTINGS_FULL_TASK §3.1 ～ §3.9）。

设计原则
--------
1. **每个模块都是「写 → 读回 → 断言」**，绝不只看状态码。
2. **幂等**：所有新建资源都带时间戳后缀，重复运行不冲突；写过的设置项一律
   在 ``finally`` 里复原，测试新建的文档 / chunk / 成员 / 模型 / Key 全部清理。
3. **失败必带真相**：断言失败时打印真实的 HTTP 状态与响应体片段，不做静默降级。
4. **只依赖已装库**：httpx（同步）、psycopg（同步）、python-docx。不引入新依赖，
   不用 asyncio，避免 Windows 事件循环坑。

运行方式
--------
    cd <仓库根>\\backend-python
    .venv\\Scripts\\python.exe scripts\\verify_settings.py

退出码：全部通过 0，任一失败 1。
"""

from __future__ import annotations

import io
import json
import sys
import time
import uuid
from typing import Any, Callable

import docx  # python-docx
import sys
from pathlib import Path as _Path

sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(_Path(__file__).resolve().parent))

import httpx
import psycopg

from _local_config import DSN, EMAIL, PASSWORD, BASE_A  # noqa: E402

BASE = BASE_A
ADMIN_EMAIL = EMAIL
ADMIN_PASSWORD = PASSWORD
SPACE_ID = "kb_law_demo"
TS = int(time.time())  # 唯一后缀，保证幂等

client: httpx.Client


# --------------------------------------------------------------------- 基础设施
def _login(password: str) -> str:
    """用给定密码登录，返回 JWT。失败抛 RuntimeError（带状态码与响应片段）。"""
    resp = client.post(
        BASE + "/api/v1/auth/login",
        json={"email": ADMIN_EMAIL, "password": password},
    )
    if resp.status_code != 200:
        raise RuntimeError(f"登录 HTTP {resp.status_code}：{resp.text[:200]}")
    token = resp.json().get("token")
    if not token:
        raise RuntimeError(f"登录响应无 token：{resp.text[:200]}")
    return token


def api(
    method: str,
    path: str,
    *,
    token: str,
    expect: int | tuple[int, ...] = 200,
    json_body: Any = None,
    params: dict[str, Any] | None = None,
    content: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
) -> httpx.Response:
    """发请求并校验期望状态码；不符则抛 AssertionError（带真实状态 + 响应体）。"""
    headers = {"Authorization": "Bearer " + token}
    if extra_headers:
        headers.update(extra_headers)
    resp = client.request(
        method, BASE + path, headers=headers, json=json_body, params=params, content=content
    )
    expects = expect if isinstance(expect, tuple) else (expect,)
    if resp.status_code not in expects:
        raise AssertionError(
            f"{method} {path} 期望 HTTP {expects}，实际 {resp.status_code}；"
            f"请求体={json.dumps(json_body, ensure_ascii=False) if json_body is not None else None}；"
            f"响应体片段={resp.text[:300]!r}"
        )
    return resp


def data_of(resp: httpx.Response) -> Any:
    body = resp.json()
    if not body.get("success"):
        raise AssertionError(f"响应 success!=true：{resp.text[:300]!r}")
    return body.get("data")


def check(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)


def _fmt_reason(exc: Exception) -> str:
    text = str(exc).replace("\r", " ").replace("\n", " ").strip()
    return text[:400] or exc.__class__.__name__


# ------------------------------------------------------------------ 数据库直连助手
def _db_query(sql: str, params: tuple) -> list[tuple]:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _db_exec(sql: str, params: tuple) -> int:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        conn.commit()
        return cur.rowcount or 0


def _db_chunk_content(document_id: str) -> str:
    rows = _db_query(
        "SELECT content FROM chunks WHERE knowledge_id = %s AND deleted_at IS NULL "
        "ORDER BY chunk_index",
        (document_id,),
    )
    return "\n".join(str(r[0]) for r in rows if r[0] is not None)


def _db_delete_doc(document_id: str) -> None:
    """只按精确 document_id 删除本脚本创建的文档与分片，绝不触碰演示数据。"""
    _db_exec("DELETE FROM chunks WHERE knowledge_id = %s", (document_id,))
    _db_exec("DELETE FROM knowledges WHERE id = %s", (document_id,))


# ------------------------------------------------------------------------ 3.1 常规
def test_general(token: str) -> None:
    values = data_of(api("GET", "/api/v1/settings/general", token=token))["values"]
    orig = values["theme"]
    check(orig == "dark", f"常规设置原值 theme 期望 dark，实际 {orig!r}")
    target = "light" if orig != "light" else "dark"
    try:
        put = data_of(
            api("PUT", "/api/v1/settings/general", token=token, json_body={"theme": target})
        )["values"]
        check(put["theme"] == target, f"PUT 返回 theme 期望 {target}，实际 {put['theme']!r}")
        back = data_of(api("GET", "/api/v1/settings/general", token=token))["values"]
        check(back["theme"] == target, f"读回 theme 期望 {target}，实际 {back['theme']!r}")
    finally:
        api("PUT", "/api/v1/settings/general", token=token, json_body={"theme": orig})


# ------------------------------------------------------------------------ 3.2 用户
def test_profile(token: str) -> None:
    user = data_of(api("GET", "/api/v1/settings/profile", token=token))["user"]
    orig_name = user["name"]
    orig_avatar = user["avatar"]
    try:
        new_name = f"verify-name-{TS}"
        patched = data_of(
            api(
                "PATCH",
                "/api/v1/settings/profile",
                token=token,
                json_body={"display_name": new_name, "avatar": "#1fa06a"},
            )
        )["user"]
        check(patched["name"] == new_name, f"PATCH 后 name 期望 {new_name}，实际 {patched['name']!r}")
        check(patched["avatar"] == "#1fa06a", f"PATCH 后 avatar 期望 #1fa06a，实际 {patched['avatar']!r}")
        again = data_of(api("GET", "/api/v1/settings/profile", token=token))["user"]
        check(again["name"] == new_name and again["avatar"] == "#1fa06a", "读回资料未生效")

        # 复原显示名 / 头像（改密之前先恢复，减少 finally 的负担）
        api(
            "PATCH",
            "/api/v1/settings/profile",
            token=token,
            json_body={"display_name": orig_name, "avatar": orig_avatar or ""},
        )

        # 改密：演示口令 -> 临时口令 -> 用新口令登录 -> 改回演示口令 -> 用旧口令登录
        changed = data_of(
            api(
                "PATCH",
                "/api/v1/settings/profile",
                token=token,
                json_body={"old_password": ADMIN_PASSWORD, "new_password": "verify-pass-1234"},
            )
        )
        check(changed.get("password_changed") is True, "改密未返回 password_changed=true")
        new_token = _login("verify-pass-1234")
        check(bool(new_token), "用新密码登录失败")
        api(
            "PATCH",
            "/api/v1/settings/profile",
            token=new_token,
            json_body={"old_password": "verify-pass-1234", "new_password": ADMIN_PASSWORD},
        )
        check(bool(_login(ADMIN_PASSWORD)), "改回旧密码后无法登录")
    finally:
        # 两次尝试恢复密码：先试新密码改回，再确认旧密码可用
        token2: str | None = None
        try:
            token2 = _login(ADMIN_PASSWORD)
        except Exception:
            try:
                tk_new = _login("verify-pass-1234")
                api(
                    "PATCH",
                    "/api/v1/settings/profile",
                    token=tk_new,
                    json_body={"old_password": "verify-pass-1234", "new_password": ADMIN_PASSWORD},
                )
                token2 = _login(ADMIN_PASSWORD)
            except Exception:
                token2 = None
        if token2:
            try:
                api(
                    "PATCH",
                    "/api/v1/settings/profile",
                    token=token2,
                    json_body={"display_name": orig_name, "avatar": orig_avatar or ""},
                )
            except Exception:
                pass
        # 兜底：不管前面的 API 恢复成功与否，直接把演示密码写回库里。
        # 否则一次中途失败会把 admin 密码留在 verify-pass-1234，
        # 后续所有脚本（business_assertions / verify_recall）都会 401，
        # 看起来像"产品回归"，其实是测试脚本污染了共享状态。
        try:
            from app.core.security import hash_password  # 本地导入，避免顶部依赖

            with psycopg.connect(DSN, autocommit=True) as conn:
                conn.execute(
                    "UPDATE users SET password_hash=%s, updated_at=now() "
                    "WHERE lower(email)=lower(%s)",
                    (hash_password(ADMIN_PASSWORD), ADMIN_EMAIL),
                )
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 密码兜底恢复失败：{exc}")


# ------------------------------------------------------------------------ 3.3 成员
def test_members(token: str) -> None:
    email = f"verify-{TS}@example.com"
    uid: str | None = None
    try:
        created = data_of(
            api(
                "POST",
                "/api/v1/settings/members",
                token=token,
                json_body={"email": email, "role": "contributor"},
            )
        )
        member = created.get("member") or {}
        uid = member.get("user_id")
        check(bool(uid), "邀请成员未返回 member.user_id")
        check(member.get("status") == "invited", f"新成员 status 期望 invited，实际 {member.get('status')!r}")

        listing = data_of(api("GET", "/api/v1/settings/members", token=token))
        check(
            any(i["email"] == email for i in listing["items"]),
            "成员列表未出现刚邀请的邮箱",
        )
        self_id = listing["self_user_id"]

        data_of(
            api(
                "PATCH",
                f"/api/v1/settings/members/{uid}",
                token=token,
                json_body={"role": "viewer"},
            )
        )
        after_role = data_of(api("GET", "/api/v1/settings/members", token=token))["items"]
        row = next((i for i in after_role if i["user_id"] == uid), None)
        check(row is not None and row["role"] == "viewer", f"改角色后期望 viewer，实际 {row and row['role']}")

        data_of(api("DELETE", f"/api/v1/settings/members/{uid}", token=token))
        after_del = data_of(api("GET", "/api/v1/settings/members", token=token))["items"]
        check(
            not any(i["email"] == email for i in after_del),
            "移除成员后列表仍出现该邮箱",
        )

        # 额外：不能移除自己 -> 必须 4xx
        self_resp = api(
            "DELETE",
            f"/api/v1/settings/members/{self_id}",
            token=token,
            expect=(400, 401, 403, 404, 409, 422),
        )
        check(400 <= self_resp.status_code < 500, f"移除自己应 4xx，实际 {self_resp.status_code}")
    finally:
        if uid:
            try:
                _db_exec("DELETE FROM tenant_members WHERE user_id = %s", (uid,))
                _db_exec("DELETE FROM users WHERE id = %s", (uid,))
            except Exception:
                pass


# ------------------------------------------------------------------------ 3.4 默认
def test_defaults(token: str) -> None:
    payload = data_of(api("GET", "/api/v1/settings/defaults", token=token))
    chat_opts = payload["options"]["models"]["chat"]
    check(len(chat_opts) >= 2, f"chat 可选模型应 >=2，实际 {len(chat_opts)}")
    orig = payload["values"]["chat"]
    check(orig == "m_qwen_plus", f"默认 chat 原值期望 m_qwen_plus，实际 {orig!r}")
    other = next((o["value"] for o in chat_opts if o["value"] != orig), None)
    check(other is not None, "找不到另一个 chat 模型用于切换")
    try:
        data_of(api("PUT", "/api/v1/settings/defaults", token=token, json_body={"chat": other}))
        after = data_of(api("GET", "/api/v1/settings/defaults", token=token))["values"]
        check(after["chat"] == other, f"切换后 values.chat 期望 {other}，实际 {after['chat']!r}")
    finally:
        api("PUT", "/api/v1/settings/defaults", token=token, json_body={"chat": orig})


# ------------------------------------------------------------------------ 3.5 模型
def test_models(token: str) -> None:
    good_id: str | None = None
    bad_id: str | None = None
    try:
        good_id = data_of(
            api(
                "POST",
                "/api/v1/models",
                token=token,
                expect=201,
                json_body={
                    "name": f"verify-tmp-{TS}",
                    "display_name": "验证临时模型",
                    "type": "chat",
                    "provider": "dashscope",
                },
            )
        )["id"]
        listing = data_of(api("GET", "/api/v1/models", token=token))
        check(isinstance(listing, list), f"GET /models 应返回数组，实际 {type(listing).__name__}")
        check(any(m["id"] == good_id for m in listing), "新建模型未出现在列表")

        data_of(
            api(
                "PATCH",
                f"/api/v1/models/{good_id}",
                token=token,
                json_body={"display_name": "验证改名"},
            )
        )
        after = data_of(api("GET", "/api/v1/models", token=token))
        row = next((m for m in after if m["id"] == good_id), None)
        check(row is not None and row["display_name"] == "验证改名", "改名未生效")

        test_res = data_of(api("POST", f"/api/v1/models/{good_id}/test", token=token))
        check(isinstance(test_res.get("ok"), bool), f"test 响应缺布尔 ok：{test_res!r}")
        check(
            isinstance(test_res.get("reason"), str),
            f"test 响应缺字符串 reason：{test_res!r}",
        )

        # 连不上的模型：test 必须 HTTP 200 且 ok=false（不许 500）
        bad_id = data_of(
            api(
                "POST",
                "/api/v1/models",
                token=token,
                expect=201,
                json_body={
                    "name": f"verify-bad-{TS}",
                    "display_name": "验证坏模型",
                    "type": "chat",
                    "provider": "openai",
                    "base_url": "http://127.0.0.1:9/v1",
                },
            )
        )["id"]
        bad_resp = api("POST", f"/api/v1/models/{bad_id}/test", token=token)
        check(bad_resp.status_code == 200, f"坏模型 test 应 HTTP 200，实际 {bad_resp.status_code}")
        bad_test = data_of(bad_resp)
        check(bad_test.get("ok") is False, f"坏模型 test 应 ok=false，实际 {bad_test.get('ok')!r}")

        data_of(api("DELETE", f"/api/v1/models/{good_id}", token=token))
        gone = data_of(api("GET", "/api/v1/models", token=token))
        check(not any(m["id"] == good_id for m in gone), "删除后模型仍在列表")
        data_of(api("DELETE", f"/api/v1/models/{bad_id}", token=token))
    finally:
        for mid in (good_id, bad_id):
            if mid:
                try:
                    _db_exec("DELETE FROM models WHERE id = %s", (mid,))
                except Exception:
                    pass


# ------------------------------------------------------------- 3.6 向量 / 重排 / 视觉
def _ask_citation_count(token: str, question: str, top_k: int) -> int:
    """调 QA SSE，解析 event: citations 的 data.count。"""
    headers = {"Authorization": "Bearer " + token}
    count: int | None = None
    err: str | None = None
    current = None
    with client.stream(
        "POST", BASE + "/api/v1/qa/ask",
        json={"question": question, "top_k": top_k, "persist": False},
        headers=headers,
    ) as resp:
        if resp.status_code != 200:
            raise AssertionError(f"qa/ask HTTP {resp.status_code}：{resp.read()[:200]!r}")
        for line in resp.iter_lines():
            if not line:
                continue
            if line.startswith("event:"):
                current = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                payload = line[5:].strip()
                if current == "citations":
                    try:
                        count = json.loads(payload).get("count")
                    except Exception:
                        pass
                elif current == "error":
                    err = payload[:200]
    if count is None:
        raise AssertionError(f"QA 流未返回 citations 事件（SSE error={err}）")
    return int(count)


def test_vector(token: str) -> None:
    vector = data_of(api("GET", "/api/v1/settings/vector", token=token))["values"]
    orig_dim = vector["dim"]
    check(orig_dim == 1024, f"向量维度原值期望 1024，实际 {orig_dim}")
    try:
        data_of(
            api(
                "PUT",
                "/api/v1/settings/vector",
                token=token,
                json_body={"dim": 768, "metric": "cosine"},
            )
        )
        after = data_of(api("GET", "/api/v1/settings/vector", token=token))["values"]
        check(after["dim"] == 768, f"dim 期望 768，实际 {after['dim']}")
    finally:
        api(
            "PUT",
            "/api/v1/settings/vector",
            token=token,
            json_body={"dim": orig_dim, "metric": "cosine"},
        )

    # 重排真联动：final_top_k 变化必须反映到 citations.count
    try:
        data_of(
            api(
                "PUT",
                "/api/v1/settings/rerank",
                token=token,
                json_body={"enabled": True, "recall_top_n": 10, "final_top_k": 3},
            )
        )
        rr = data_of(api("GET", "/api/v1/settings/rerank", token=token))["values"]
        check(
            rr["enabled"] is True and rr["recall_top_n"] == 10 and rr["final_top_k"] == 3,
            f"重排参数读回不符：{rr!r}",
        )
        count3 = _ask_citation_count(token, "违约金如何计算", 5)
        check(count3 == 3, f"重排 final_top_k=3 时 citations.count 期望 3，实际 {count3}")

        data_of(
            api(
                "PUT",
                "/api/v1/settings/rerank",
                token=token,
                json_body={"enabled": True, "recall_top_n": 10, "final_top_k": 5},
            )
        )
        count5 = _ask_citation_count(token, "违约金如何计算", 5)
        check(count5 == 5, f"重排 final_top_k=5 时 citations.count 期望 5，实际 {count5}")
    finally:
        api(
            "PUT",
            "/api/v1/settings/rerank",
            token=token,
            json_body={"enabled": False, "recall_top_n": 10, "final_top_k": 5},
        )

    # 视觉解析参数
    try:
        data_of(
            api(
                "PUT",
                "/api/v1/settings/vision",
                token=token,
                json_body={"provider": "dashscope", "forbidden_families": ["doubao"]},
            )
        )
        vis = data_of(api("GET", "/api/v1/settings/vision", token=token))["values"]
        check(vis["provider"] == "dashscope", f"vision.provider 期望 dashscope，实际 {vis['provider']!r}")
        check(
            vis["forbidden_families"] == ["doubao"],
            f"vision.forbidden_families 期望 ['doubao']，实际 {vis['forbidden_families']!r}",
        )
    finally:
        api(
            "PUT",
            "/api/v1/settings/vision",
            token=token,
            json_body={"provider": "", "forbidden_families": []},
        )


# ----------------------------------------------------------- 3.7 解析引擎 + 存储引擎
PARSER_ID = "python-docx"


def _make_docx() -> bytes:
    """生成含 Heading1 / Heading2 / List Bullet 的临时 docx。"""
    document = docx.Document()
    document.add_heading("合同违约责任说明", level=1)
    document.add_heading("一、违约金计算方式", level=2)
    document.add_paragraph("当事人可以约定一方违约时应当根据违约情况向对方支付一定数额的违约金。")
    document.add_paragraph("违约金过高或者过低时，人民法院可以根据当事人请求予以适当调整。", style="List Bullet")
    document.add_paragraph("损失赔偿额应当相当于因违约所造成的损失。", style="List Bullet")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _set_default_parser(token: str, parser_id: str) -> None:
    data_of(
        api(
            "PATCH",
            f"/api/v1/settings/parsers/{parser_id}",
            token=token,
            json_body={"is_default": True},
        )
    )


def _upload_docx(token: str, filename: str, blob: bytes) -> dict[str, Any]:
    resp = client.post(
        BASE + f"/api/v1/spaces/{SPACE_ID}/documents",
        params={"name": filename},
        content=blob,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/octet-stream"},
    )
    if resp.status_code not in (200, 201):
        raise AssertionError(f"上传 {filename} 失败 HTTP {resp.status_code}：{resp.text[:200]!r}")
    data = data_of(resp)
    document = data["document"]
    task = data.get("task") or {}
    return {
        "document_id": document["document_id"],
        "status": document["status"],
        "chunk_count": int(task.get("chunk_count", document.get("chunk_count") or 0)),
    }


def test_parsers(token: str) -> None:
    created_docs: list[str] = []
    try:
        payload = data_of(api("GET", "/api/v1/settings/parsers", token=token))
        ids = [o["id"] for o in payload["options"]]
        check("simple" in ids and "markitdown" in ids, f"内置引擎缺失：{ids}")
        check(payload["selected"] == "simple", f"默认引擎期望 simple，实际 {payload['selected']!r}")

        # 新增 python-docx 引擎
        data_of(
            api(
                "POST",
                "/api/v1/settings/parsers",
                token=token,
                json_body={
                    "id": PARSER_ID,
                    "label": "python-docx 段落引擎",
                    "description": "按段落解析",
                    "priority": 30,
                },
            )
        )
        after_add = data_of(api("GET", "/api/v1/settings/parsers", token=token))
        check(any(o["id"] == PARSER_ID for o in after_add["options"]), "新增引擎未出现在列表")

        # 设为默认
        _set_default_parser(token, PARSER_ID)
        after_default = data_of(api("GET", "/api/v1/settings/parsers", token=token))
        check(
            after_default["selected"] == PARSER_ID,
            f"默认引擎期望 {PARSER_ID}，实际 {after_default['selected']!r}",
        )

        blob = _make_docx()

        # ① python-docx 引擎真实上传解析
        d1 = _upload_docx(token, f"verify-pydocx-{TS}.docx", blob)
        created_docs.append(d1["document_id"])
        check(d1["status"] == "parsed", f"python-docx 解析状态期望 parsed，实际 {d1['status']!r}")
        check(d1["chunk_count"] >= 1, f"python-docx chunk_count 期望 >=1，实际 {d1['chunk_count']}")
        content_pydocx = _db_chunk_content(d1["document_id"])
        check(bool(content_pydocx.strip()), "python-docx 版 chunks.content 为空")

        # ② simple 引擎：不含 # 与 "- "
        _set_default_parser(token, "simple")
        d2 = _upload_docx(token, f"verify-simple-{TS}.docx", blob)
        created_docs.append(d2["document_id"])
        check(d2["status"] == "parsed", f"simple 解析状态期望 parsed，实际 {d2['status']!r}")
        content_simple = _db_chunk_content(d2["document_id"])
        check("#" not in content_simple, f"simple 版不应含 '#'，实际片段：{content_simple[:120]!r}")
        check("- " not in content_simple, f"simple 版不应含 '- '，实际片段：{content_simple[:120]!r}")

        # ③ markitdown 引擎：含 #；且与 simple 版内容必须不同
        _set_default_parser(token, "markitdown")
        d3 = _upload_docx(token, f"verify-markitdown-{TS}.docx", blob)
        created_docs.append(d3["document_id"])
        content_markdown = _db_chunk_content(d3["document_id"])
        check("#" in content_markdown, f"markitdown 版应含 '#'，实际片段：{content_markdown[:120]!r}")
        check(
            content_simple != content_markdown,
            "simple 与 markitdown 版内容完全相同，引擎切换疑似造假",
        )

        # 删回默认引擎：先把默认切回 python-docx，再删除 -> selected 应回落 simple
        _set_default_parser(token, PARSER_ID)
        data_of(api("DELETE", f"/api/v1/settings/parsers/{PARSER_ID}", token=token))
        after_del = data_of(api("GET", "/api/v1/settings/parsers", token=token))
        check(
            not any(o["id"] == PARSER_ID for o in after_del["options"]),
            "删除后引擎仍在列表",
        )
        check(
            after_del["selected"] == "simple",
            f"删除默认引擎后 selected 期望回落 simple，实际 {after_del['selected']!r}",
        )

        # ④ 存储引擎：停用后上传必须 HTTP 400（含"存储"），不许 500
        storage = data_of(api("GET", "/api/v1/settings/storage", token=token))["values"]
        check(storage is not None and storage["status"] == "running",
              f"存储状态期望 running，实际 {storage and storage.get('status')!r}")
        provider = storage["provider"]
        root = storage["root"]
        try:
            data_of(
                api(
                    "PUT",
                    "/api/v1/settings/storage",
                    token=token,
                    json_body={"status": "disabled", "provider": provider, "root": root},
                )
            )
            blocked = client.post(
                BASE + f"/api/v1/spaces/{SPACE_ID}/documents",
                params={"name": f"verify-block-{TS}.txt"},
                content=b"blocked-by-storage",
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/octet-stream",
                },
            )
            check(
                blocked.status_code == 400,
                f"存储停用后上传应 HTTP 400，实际 {blocked.status_code}；响应片段：{blocked.text[:200]!r}",
            )
            try:
                body = blocked.json()
            except Exception:
                body = {}
            message = str(
                body.get("message")
                or (body.get("error") or {}).get("message")
                or blocked.text
            )
            check("存储" in message, f"上传错误信息应含'存储'，实际：{message[:150]!r}")
        finally:
            try:
                api(
                    "PUT",
                    "/api/v1/settings/storage",
                    token=token,
                    json_body={"status": "running", "provider": provider, "root": root},
                )
            except Exception:
                pass
    finally:
        # 清理：删除本脚本上传的测试文档（精确 document_id，绝不动演示数据）
        for doc_id in created_docs:
            try:
                _db_delete_doc(doc_id)
            except Exception:
                pass
        # 还原解析引擎：确保 python-docx 被移除且默认回到 simple
        try:
            current = data_of(api("GET", "/api/v1/settings/parsers", token=token))
            if any(o["id"] == PARSER_ID for o in current["options"]):
                try:
                    _set_default_parser(token, "simple")
                except Exception:
                    pass
                try:
                    api("DELETE", f"/api/v1/settings/parsers/{PARSER_ID}", token=token)
                except Exception:
                    pass
        except Exception:
            pass


# ------------------------------------------------------------------------ 3.8 系统
def test_system(token: str) -> None:
    values = data_of(api("GET", "/api/v1/settings/system", token=token))["values"]
    orig_mode = values["registration_mode"]
    orig_quota = values["space_quota"]
    check(orig_mode == "self_serve", f"注册模式原值期望 self_serve，实际 {orig_mode!r}")
    try:
        data_of(
            api(
                "PUT",
                "/api/v1/settings/system",
                token=token,
                json_body={"registration_mode": "closed", "space_quota": 20},
            )
        )
        after = data_of(api("GET", "/api/v1/settings/system", token=token))["values"]
        check(after["registration_mode"] == "closed", f"读回注册模式期望 closed，实际 {after['registration_mode']!r}")
        check(after["space_quota"] == 20, f"读回 space_quota 期望 20，实际 {after['space_quota']!r}")

        # 联动：/auth/config 无需 token，registration_mode 必须 closed
        auth_cfg = client.get(BASE + "/api/v1/auth/config")
        check(auth_cfg.status_code == 200, f"/auth/config HTTP {auth_cfg.status_code}")
        mode = auth_cfg.json().get("registration_mode")
        check(mode == "closed", f"/auth/config 联动期望 closed，实际 {mode!r}")
    finally:
        api(
            "PUT",
            "/api/v1/settings/system",
            token=token,
            json_body={"registration_mode": orig_mode, "space_quota": orig_quota},
        )


# -------------------------------------------------------------------- 3.9 API Key
def test_api_keys(token: str) -> None:
    kid: str | None = None
    try:
        created = data_of(
            api(
                "POST",
                "/api/v1/settings/api-keys",
                token=token,
                json_body={"name": f"verify-key-{TS}", "scopes": ["read"], "days": 7},
            )
        )
        plaintext = created["plaintext"]
        record = created["key"]
        kid = record["id"]
        check(plaintext.startswith("kh_"), f"明文期望以 kh_ 开头，实际 {plaintext[:10]!r}")
        check(len(plaintext) > 20, f"明文长度期望 >20，实际 {len(plaintext)}")
        masked = record["masked"]
        check(
            masked.startswith("kh_") and masked.count("*") == 4,
            f"掩码期望形如 kh_****xxxx（含 4 个星号），实际 {masked!r}",
        )

        listing_resp = api("GET", "/api/v1/settings/api-keys", token=token)
        check(plaintext not in listing_resp.text, "列表响应体出现明文，脱敏失败")
        items = data_of(listing_resp)["items"]
        row = next((i for i in items if i["id"] == kid), None)
        check(row is not None and bool(row.get("masked")), "列表缺少该 Key 的 masked 字段")

        data_of(api("DELETE", f"/api/v1/settings/api-keys/{kid}", token=token))
        after = data_of(api("GET", "/api/v1/settings/api-keys", token=token))["items"]
        revoked = next((i for i in after if i["id"] == kid), None)
        check(revoked is not None and revoked["revoked"] is True, "吊销后 revoked 应为 true")
    finally:
        if kid:
            try:
                _db_exec("DELETE FROM settings_api_keys WHERE id = %s", (kid,))
            except Exception:
                pass


# ------------------------------------------------------------------------- 运行器
TESTS: list[tuple[str, Callable[[str], None]]] = [
    ("3.1 常规设置", test_general),
    ("3.2 用户信息", test_profile),
    ("3.3 成员管理", test_members),
    ("3.4 默认配置", test_defaults),
    ("3.5 模型配置", test_models),
    ("3.6 向量引擎", test_vector),
    ("3.7 解析引擎", test_parsers),
    ("3.8 系统设置", test_system),
    ("3.9 平台 API Key", test_api_keys),
]


def main() -> int:
    global client
    client = httpx.Client(timeout=120.0, trust_env=False)
    passed = 0
    failed = 0
    try:
        try:
            token: str | None = _login(ADMIN_PASSWORD)
            login_error: str | None = None
        except Exception as exc:  # noqa: BLE001
            token = None
            login_error = _fmt_reason(exc)

        for name, func in TESTS:
            if token is None:
                print(f"[FAIL] {name}  原因：无法登录：{login_error}")
                failed += 1
                continue
            try:
                func(token)
                print(f"[PASS] {name}")
                passed += 1
            except Exception as exc:  # noqa: BLE001
                print(f"[FAIL] {name}  原因：{_fmt_reason(exc)}")
                failed += 1
    finally:
        client.close()

    total = len(TESTS)
    print(f"总计 {total} 项，通过 {passed}，失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
