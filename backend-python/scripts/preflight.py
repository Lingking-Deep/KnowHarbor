# -*- coding: utf-8 -*-
"""演示前自检（WORKBUDDY_NEXT_R3 T2）。

一句话回答「现在能不能演」。**全程只读**：
- 不写任何表、不改任何设置；
- embedding 接口**只调用 1 次**（省额度）；
- 8010 没起时**不会自己拉起服务**（那样会踩 `start_all.cmd` 的 GBK 路径坑），
  只告诉你双击哪个文件。

用法：
    cd D:\\知港系统\\backend-python
    .venv\\Scripts\\python.exe scripts\\preflight.py

退出码：6 项全过 = 0，否则 1。总耗时通常 3-5 秒。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
import time
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services import embedding_service  # noqa: E402
from _local_config import DSN, EMAIL, PASSWORD, BASE_A, require  # noqa: E402

BASE = BASE_A
require(("KH_PG_PASSWORD", DSN.split("@")[0].split(":")[-1] if "@" in DSN else ""),
        ("KH_DEMO_PASSWORD", PASSWORD))

def _sync_embedding_env_from_db() -> None:
    """把门禁进程的 embedding 配置对齐到库里「当前默认 embedding 模型」。

    否则 DashScope 算的查询向量和库里 bge-m3 向量不在同一空间，召回判据失真。
    """
    import os

    if os.environ.get("KH_EMBEDDING_PROVIDER"):
        return  # 已显式指定，尊重调用方
    try:
        import psycopg

        with psycopg.connect(DSN) as conn:
            row = conn.execute(
                "select name, parameters from models "
                "where type = 'embedding' and is_default and deleted_at is null "
                "limit 1"
            ).fetchone()
        if not row:
            return
        name, params = row
        params = params if isinstance(params, dict) else {}
        provider = str(params.get("provider") or "").strip()
        base = str(params.get("base_url") or "").strip()
        if provider:
            os.environ["KH_EMBEDDING_PROVIDER"] = provider
        if name:
            os.environ["KH_EMBEDDING_MODEL"] = str(name)
        if base:
            os.environ["OLLAMA_BASE_URL"] = base
            os.environ["KH_EMBEDDING_BASE_URL"] = base
        dim = params.get("dim")
        if dim:
            os.environ["KH_EMBEDDING_DIM"] = str(dim)
        print(f"[INFO] embedding 配置已对齐库内默认模型：{provider} / {name}")
    except Exception as exc:  # noqa: BLE001 - 对齐失败不阻断，按原逻辑跑
        print(f"[WARN] 无法从库读取 embedding 配置：{type(exc).__name__}")

_sync_embedding_env_from_db()



QUESTION = "合同一方违约时应当承担什么责任"
HIT = ("第577条", "第584条")
PORTS = (8010, 8001, 8080, 5173)

results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str) -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}  {detail}")
    return ok


def _ensure_embedding_key() -> str:
    """确保本进程有模型密钥，返回来源描述（绝不打印密钥本身）。

    为什么需要：`start_all.cmd` 拉起的服务会继承 **机器级** 环境变量，
    但某些终端（例如被裁剪过环境的 shell）进程内并没有 `DASHSCOPE_API_KEY`。
    本脚本要能在任何终端跑出真实结论，所以在进程变量为空时回退读取机器级变量。
    只读，不写文件、不改环境持久化。
    """
    if embedding_service.available():
        return "进程环境变量"
    if sys.platform != "win32":
        return "未配置"
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        )
        value = str(winreg.QueryValueEx(key, "DASHSCOPE_API_KEY")[0]).strip()
        if value:
            import os

            os.environ["DASHSCOPE_API_KEY"] = value
            return "机器级环境变量（本进程回退读取）"
    except Exception:
        return "未配置"
    return "未配置"


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.6)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def check_ports() -> bool:
    states = {p: port_open(p) for p in PORTS}
    detail = " ".join(f"{p}={'up' if ok else 'DOWN'}" for p, ok in states.items())
    return record("端口", all(states.values()), detail)


def check_health() -> bool:
    try:
        resp = httpx.get(f"{BASE}/api/v1/health/ready", timeout=8, trust_env=False)
    except Exception as exc:  # noqa: BLE001
        return record("健康检查", False, f"连接失败：{str(exc)[:60]}")
    if resp.status_code != 200:
        return record("健康检查", False, f"HTTP {resp.status_code}")
    data = (resp.json() or {}).get("data") or {}
    pg = next((d for d in data.get("dependencies") or [] if d.get("name") == "postgresql"), {})
    ok = pg.get("status") == "ok"
    return record("健康检查", ok, f"HTTP 200 · postgresql={pg.get('status')} {pg.get('latency_ms')}ms")


def check_frontend() -> bool:
    """前端真能渲染（不只是端口开着）：200 + HTML 里有 `id="app"` 挂载点。"""
    try:
        resp = httpx.get("http://127.0.0.1:5173/", timeout=8, trust_env=False)
    except Exception as exc:  # noqa: BLE001
        return record("前端", False, f"5173 连接失败：{str(exc)[:60]}")
    html = resp.text or ""
    has_mount = 'id="app"' in html or "id='app'" in html
    has_title = "知港" in html
    ok = resp.status_code == 200 and has_mount
    detail = f"5173 返回 {resp.status_code} · " + (
        "title 含「知港」" if has_title else "title 未含「知港」"
    ) + (" · 挂载点 id=app 存在" if has_mount else " · 缺 id=app 挂载点")
    return record("前端", ok, detail)


def check_login() -> tuple[bool, str]:
    try:
        resp = httpx.post(
            f"{BASE}/api/v1/auth/login",
            json={"email": EMAIL, "password": PASSWORD},
            timeout=10,
            trust_env=False,
        )
    except Exception as exc:  # noqa: BLE001
        return record("登录", False, f"连接失败：{str(exc)[:60]}"), ""
    token = (resp.json() or {}).get("token") or ""
    ok = resp.status_code == 200 and bool(token)
    return record("登录", ok, f"HTTP {resp.status_code} · token 长度 {len(token)}"), token


def check_embedding_coverage() -> tuple[bool, int, int]:
    """向量覆盖率：**所有**分片都必须有向量（不硬编码 7）。

    为什么不再写死 `==7`：演示前若有人正常上传了几篇文档，分片数就会增长；
    死判据会把"功能正常"误报成故障。真正要守的是两条：
    ① 基线不丢（总数 ≥7）；② 覆盖率 100%（`embedding IS NULL` 必须为 0）。
    """
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("select count(*), count(embedding) from chunks")
            total, with_emb = cur.fetchone()
    ok = total >= 7 and with_emb == total
    return (
        record("向量覆盖", ok, f"embedding 非空 {with_emb}/{total}（要求 100%，基线 ≥7）"),
        with_emb,
        total,
    )


def check_recall() -> bool:
    """离线余弦：只调 1 次 embedding，命中判据与 verify_recall --rank 一致。"""
    source = _ensure_embedding_key()
    if not embedding_service.available():
        return record("语义召回", False, "模型密钥未配置（进程与机器级都没有）")
    print(f"[INFO] 密钥来源：{source}")
    query = asyncio.run(embedding_service.embed_texts([QUESTION], dim=1024))[0]
    if not query:
        return record("语义召回", False, "查询向量为空（密钥或接口不可用）")

    with psycopg.connect(DSN) as conn:
        rows = conn.execute(
            "select chunk_index, embedding, left(content, 40) from chunks "
            "where embedding is not null order by knowledge_id, chunk_index"
        ).fetchall()

    scored = []
    for row in rows:
        vec = row[1]
        if not isinstance(vec, (list, tuple)):
            try:
                vec = json.loads(vec)
            except Exception:
                continue
        scored.append((embedding_service.cosine(query, list(vec)), row))
    if not scored:
        return record("语义召回", False, "库里没有可用向量")
    scored.sort(key=lambda t: t[0], reverse=True)
    best_score, best = scored[0]
    snippet = str(best[2]).strip().replace("\n", " ")[:24]
    ok = any(hit in str(best[2]) for hit in HIT)
    return record("语义召回", ok, f"首位 {best_score:.4f} 「{snippet}」")


def check_residue() -> bool:
    """残留与基线：不留测试 Key、引擎仍 2 个、**演示 3 篇文档的 7 条分片一条不能少**。

    同样不硬编码"总分片数"——只看基线文档的分片是否还在（4/2/1），
    以及有没有"空向量却说已索引"的脏数据。
    """
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("select count(*) from settings_api_keys")
            keys = cur.fetchone()[0]
            cur.execute("select count(*) from settings_parsers")
            parsers = cur.fetchone()[0]
            cur.execute(
                "select k.id, count(c.id) from knowledges k "
                "left join chunks c on c.knowledge_id = k.id "
                "where k.id in ('kn_demo_001','kn_demo_002','kn_demo_003') "
                "group by k.id order by k.id"
            )
            demo = dict(cur.fetchall())
            cur.execute("select count(*) from chunks where embedding is null and index_status = 'indexed'")
            lying = cur.fetchone()[0]
            cur.execute("select count(*) from chunks")
            total = cur.fetchone()[0]
            cur.execute("select count(*) from knowledges")
            knows = cur.fetchone()[0]

    demo_ok = demo == {"kn_demo_001": 4, "kn_demo_002": 2, "kn_demo_003": 1}
    ok = keys == 0 and parsers == 2 and demo_ok and lying == 0
    return record(
        "残留检查", ok,
        f"api_keys={keys}(期望0) parsers={parsers}(期望2) "
        f"演示文档分片 {demo.get('kn_demo_001')}/{demo.get('kn_demo_002')}/{demo.get('kn_demo_003')}(期望4/2/1) "
        f"lying={lying}(期望0) 当前共 {total} 分片/{knows} 文档",
    )


def check_recall_api(token: str) -> bool:
    """第 8 项：走**真链路**（POST /qa/ask）确认首位命中 577/584。

    为什么必须单列：第 6 项「语义召回」是 DB 全表离线算余弦，绕过了 `_retrieve`
    的取数范围与排序分支——P0 那次「演示分片在 SQL 层被 LIMIT 切掉」正是被它漏掉的。
    这一项用三个空间的全部 id（模拟 UI 默认全选），失败即说明真链路坏了。
    """
    started = time.monotonic()
    headers = {"Authorization": "Bearer " + token}
    try:
        spaces = httpx.get(
            f"{BASE}/api/v1/spaces", timeout=10, trust_env=False, headers=headers
        ).json()
        space_ids = [str(i["space_id"]) for i in (spaces.get("data", {}).get("items") or [])]
    except Exception as exc:  # noqa: BLE001
        return record("召回(API)", False, f"取空间列表失败：{str(exc)[:60]}")

    items, meta, sse_error = None, None, None
    current = ""
    try:
        with httpx.Client(timeout=180, trust_env=False) as client:
            with client.stream(
                "POST",
                f"{BASE}/api/v1/qa/ask",
                json={"question": QUESTION, "space_ids": space_ids, "top_k": 5, "persist": False},
                headers=headers,
            ) as resp:
                if resp.status_code != 200:
                    return record("召回(API)", False, f"HTTP {resp.status_code}")
                for line in resp.iter_lines():
                    if line.startswith("event:"):
                        current = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        payload = line[5:].strip()
                        if current == "citations":
                            items = json.loads(payload).get("items")
                        elif current == "meta":
                            meta = json.loads(payload)
                        elif current == "error":
                            sse_error = payload[:160]
    except Exception as exc:  # noqa: BLE001
        return record("召回(API)", False, f"请求失败：{str(exc)[:80]}")

    elapsed = time.monotonic() - started
    first = (items or [{}])[0]
    text = (first.get("snippet") or "") + (first.get("document_name") or "")
    ok = any(hit in text for hit in HIT)
    if not ok and sse_error:
        return record("召回(API)", False, f"SSE 错误：{sse_error}")
    return record(
        "召回(API)", ok,
        f"首位 {first.get('document_name') or '（无引用）'} · 片段{first.get('seq')} · "
        f"检索 {len(items or [])} 条 · {elapsed:.1f}s",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="演示前自检")
    parser.add_argument("--fast", action="store_true", help="跳过第 8 项召回(API)，共 7 项")
    args = parser.parse_args()
    full = not args.fast
    total = 8 if full else 7

    started = time.monotonic()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    print("=" * 68)
    print(f"知港 · 演示前自检（只读，不改任何数据{'，--fast' if args.fast else ''}）")
    print("=" * 68)

    ports_ok = check_ports()
    frontend_ok = check_frontend()
    a_up = port_open(8010)

    if not a_up:
        # 绝不自己起服务：拉起命令只能在 cmd 里执行，这里起会踩 GBK 路径坑
        record("健康检查", False, "已跳过：A 未启动")
        record("登录", False, "已跳过：A 未启动")
        record("语义召回", False, "已跳过：A 未启动（省 embedding 额度）")
        if full:
            record("召回(API)", False, "已跳过：A 未启动")
        try:
            check_embedding_coverage()
            check_residue()
        except Exception as exc:  # noqa: BLE001
            record("数据库", False, f"连接失败：{str(exc)[:80]}")
        print("-" * 68)
        print("[FAIL] A 未启动 → 请双击 D:\\知港系统\\start_all.cmd，等 12 秒后重跑本脚本。")
        passed = sum(1 for _n, ok, _d in results if ok)
        print(f"PREFLIGHT: {passed}/{total}，先修复再演示")
        return 1

    health_ok = check_health()
    login_ok, token = check_login()
    db_ok = True
    try:
        cov_ok, _with_emb, _total = check_embedding_coverage()
        db_ok = cov_ok
    except Exception as exc:  # noqa: BLE001
        db_ok = record("向量覆盖", False, f"数据库连接失败：{str(exc)[:80]}")
    recall_ok = check_recall() if (health_ok and db_ok) else record(
        "语义召回", False, "已跳过：前置检查未通过（省 embedding 额度）"
    )
    try:
        residue_ok = check_residue()
    except Exception as exc:  # noqa: BLE001
        residue_ok = record("残留检查", False, f"数据库连接失败：{str(exc)[:80]}")

    api_ok = True
    if full:
        api_ok = (
            check_recall_api(token)
            if (health_ok and login_ok and token)
            else record("召回(API)", False, "已跳过：登录未通过")
        )
    else:
        # --fast 不计入总数（total=7），但仍打印 SKIP，让操作者知道漏了什么
        print("[SKIP] 召回(API)  --fast 已跳过（上台前请跑不带参数的 8/8）")

    elapsed = time.monotonic() - started
    passed = sum(1 for _n, ok, _d in results if ok)
    print("-" * 68)
    if (
        passed == total
        and ports_ok
        and frontend_ok
        and health_ok
        and login_ok
        and db_ok
        and recall_ok
        and residue_ok
        and api_ok
    ):
        print(f"PREFLIGHT: {total}/{total} PASS，可以演示（耗时 {elapsed:.1f}s）")
        return 0
    print(f"PREFLIGHT: {passed}/{total}，先修复再演示（耗时 {elapsed:.1f}s）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
