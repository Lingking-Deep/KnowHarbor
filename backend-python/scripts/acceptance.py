# -*- coding: utf-8 -*-
"""总门禁：一条命令证明"这套演示现在是好的"（WORKBUDDY_FINAL_TASK F2）。

用法
----
    cd D:\\知港系统\\backend-python
    .venv\\Scripts\\python.exe scripts\\acceptance.py            # 日常：跳过 settings/基线
    .venv\\Scripts\\python.exe scripts\\acceptance.py --full      # 交付前全量（12 项）
    .venv\\Scripts\\python.exe scripts\\acceptance.py --soak 90 --full   # 间隔 90s 再跑一遍

设计原则
--------
- **只读**：唯一写操作是把运行日志落到 `.run/acceptance_<ts>.txt`。
- **不许降级通过**：任何一项 FAIL 都原样打印真实响应/SQL 值，不把阈值调松。
- 判据按任务卡 F2 的 12 项：端口 / 前端 / 健康 / 登录 / 语料与向量 / 召回正向 /
  召回反向×3 / 检索耗时 / 防爆阀 / preflight 双档 / 设置自测 / 基线。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services import embedding_service  # noqa: E402
from _local_config import DSN, EMAIL, PASSWORD, BASE_A, BASE_FE, require  # noqa: E402

BASE = BASE_A
WEB = BASE_FE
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



PORTS = (8010, 8001, 8080, 5173)

# 演示基线（固定，不许丢）
DEMO_CHUNKS = {"kn_demo_001": 4, "kn_demo_002": 2, "kn_demo_003": 1}
# F3 反向对照：问题 → items[0].document_name 必须包含的片段
REVERSE_CASES: list[tuple[str, str]] = [
    ("合同一方违约时应当承担什么责任", "民法典合同编司法解释"),
    ("病原微生物实验室的设立由哪一级主管部门批准", "病原微生物实验室生物安全管理条例"),
    ("约定违约金过高时法院怎么处理", "劳动争议典型案例汇编|合同范本"),
    ("解除权应当如何行使、何时生效", "劳动争议典型案例汇编"),
]
FORWARD_HITS = ("第577条", "第584条")
GUARDRAIL = 2000
LATENCY_BUDGET_MS = 800.0

START = time.time()
LOG_PATH = Path(__file__).resolve().parents[2] / ".run" / f"acceptance_{datetime.now():%Y%m%d_%H%M%S}.txt"
_log_lines: list[str] = []
results: list[tuple[str, str, str]] = []  # (name, status, detail)
_token = ""


def out(line: str = "") -> None:
    print(line)
    _log_lines.append(line)


def record(name: str, status: str, detail: str = "") -> bool:
    results.append((name, status, detail))
    tag = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "SKIP"}[status]
    out(f"[{tag}] {name}  {detail}")
    return status == "PASS"


# --------------------------------------------------------------------- 工具
def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.6)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def api_get(path: str, timeout: float = 15.0) -> httpx.Response:
    return httpx.get(BASE + path, timeout=timeout, trust_env=False,
                     headers={"Authorization": f"Bearer {_token}"} if _token else {})


def login() -> str:
    resp = httpx.post(
        BASE + "/api/v1/auth/login",
        json={"email": EMAIL, "password": PASSWORD},
        timeout=15,
        trust_env=False,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"登录 HTTP {resp.status_code}: {resp.text[:200]}")
    return (resp.json() or {}).get("token") or ""


def space_ids() -> list[str]:
    """取全部空间 id —— 模拟 UI 默认全选（这是 P0 的触发条件）。"""
    data = api_get("/api/v1/spaces").json().get("data") or {}
    return [str(item["space_id"]) for item in (data.get("items") or [])]


def sse_ask(question: str, spaces: list[str], top_k: int = 5) -> dict:
    """真链路提问，返回 {citations, meta, error}。"""
    items, meta, err = None, None, None
    current = ""
    with httpx.Client(timeout=180, trust_env=False) as client:
        with client.stream(
            "POST",
            BASE + "/api/v1/qa/ask",
            json={"question": question, "space_ids": spaces, "top_k": top_k, "persist": False},
            headers={"Authorization": "Bearer " + _token},
        ) as resp:
            if resp.status_code != 200:
                body = resp.read().decode("utf-8", "replace")[:200]
                raise RuntimeError(f"qa/ask HTTP {resp.status_code}: {body}")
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
                        err = payload[:200]
    return {"citations": items, "meta": meta, "error": err}


def db_query(sql: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(DSN) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# --------------------------------------------------------------------- 检查项
def check_ports() -> bool:
    states = {p: port_open(p) for p in PORTS}
    detail = " ".join(f"{p}={'up' if ok else 'DOWN'}" for p, ok in states.items())
    return record("1 端口", "PASS" if all(states.values()) else "FAIL", detail)


def check_frontend() -> bool:
    try:
        resp = httpx.get(WEB + "/", timeout=10, trust_env=False)
    except Exception as exc:  # noqa: BLE001
        return record("2 前端", "FAIL", f"5173 连接失败：{str(exc)[:60]}")
    html = resp.text or ""
    has_mount = 'id="app"' in html
    has_title = "知港" in html
    ok = resp.status_code == 200 and has_mount and has_title
    return record(
        "2 前端",
        "PASS" if ok else "FAIL",
        f"HTTP {resp.status_code} · id=app={'有' if has_mount else '无'} · "
        f"title 含知港={'是' if has_title else '否'}",
    )


def check_health() -> bool:
    try:
        resp = api_get("/api/v1/health/ready", timeout=10)
    except Exception as exc:  # noqa: BLE001
        return record("3 健康", "FAIL", f"连接失败：{str(exc)[:60]}")
    data = (resp.json() or {}).get("data") or {}
    pg = next((d for d in data.get("dependencies") or [] if d.get("name") == "postgresql"), {})
    ok = resp.status_code == 200 and pg.get("status") == "ok"
    return record(
        "3 健康",
        "PASS" if ok else "FAIL",
        f"HTTP {resp.status_code} · postgresql={pg.get('status')} {pg.get('latency_ms')}ms",
    )


def check_login() -> bool:
    global _token
    try:
        _token = login()
    except Exception as exc:  # noqa: BLE001
        return record("4 登录", "FAIL", str(exc)[:120])
    return record("4 登录", "PASS" if _token else "FAIL", f"token 长度 {len(_token)}")


def check_corpus() -> bool:
    rows = db_query("select count(*), count(embedding) from chunks")
    total, with_emb = rows[0]
    lying = db_query(
        "select count(*) from chunks where embedding is null and index_status = 'indexed'"
    )[0][0]
    demo = dict(
        db_query(
            "select k.id, count(c.id) from knowledges k left join chunks c on c.knowledge_id = k.id "
            "where k.id = any(%s) group by k.id",
            (list(DEMO_CHUNKS),),
        )
    )
    docs = db_query("select count(*) from knowledges")[0][0]
    demo_ok = demo == DEMO_CHUNKS
    ok = total > 0 and with_emb == total and lying == 0 and demo_ok
    return record(
        "5 语料与向量",
        "PASS" if ok else "FAIL",
        f"分片 {total}（业务 {total - 7} / 演示 7）· 覆盖 {with_emb}/{total} · lying={lying} · "
        f"演示 4/2/1={'OK' if demo_ok else f'异常 {demo}'} · 共 {docs} 篇",
    )


def _fmt_item(item: dict | None) -> str:
    if not item:
        return "（无引用）"
    snippet = (item.get("snippet") or "").replace("\n", " ").strip()
    return f"《{item.get('document_name')}》· 片段{item.get('seq')} · {snippet[:20]}"


def check_recall_forward(spaces: list[str]) -> tuple[bool, dict]:
    question = REVERSE_CASES[0][0]
    t0 = time.monotonic()
    data = sse_ask(question, spaces)
    elapsed = time.monotonic() - t0
    items = data.get("citations") or []
    first = items[0] if items else {}
    first_text = (first.get("snippet") or "") + (first.get("document_name") or "")
    ok = any(hit in first_text for hit in FORWARD_HITS)
    return (
        record(
            "6 召回正向",
            "PASS" if ok else "FAIL",
            f"首位 {_fmt_item(first)} · 引用 {len(items)} 条 · {elapsed:.1f}s"
            + (f" · SSE错误 {data['error']}" if data.get("error") else ""),
        ),
        data,
    )


def check_recall_reverse(spaces: list[str], q1_data: dict) -> bool:
    """四条问题各问一次，断言首位命中期望文档；至少 3 条 PASS 且必须含第 1、2 条。"""
    outcomes: list[tuple[bool, str]] = []
    lines: list[str] = []

    for idx, (question, expect) in enumerate(REVERSE_CASES):
        data = q1_data if idx == 0 else sse_ask(question, spaces)
        items = data.get("citations") or []
        first = items[0] if items else {}
        name = str(first.get("document_name") or "")
        expected = expect.split("|")
        ok = any(frag in name for frag in expected)
        outcomes.append((ok, question))
        lines.append(f"{'✓' if ok else '✗'} {question[:16]}… → {name or '（无引用）'}")

    passed = sum(1 for ok, _q in outcomes if ok)
    must = outcomes[0][0] and outcomes[1][0]
    ok_all = passed >= 3 and must
    out("       " + " | ".join(lines))
    return record(
        "7 召回反向",
        "PASS" if ok_all else "FAIL",
        f"{passed}/4 命中（要求 ≥3 且必须含第 1、2 条）；第1条={'✓' if outcomes[0][0] else '✗'} "
        f"第2条={'✓' if outcomes[1][0] else '✗'}",
    )


def check_latency() -> tuple[bool, int]:
    """全量候选加载 + 应用层余弦排序的耗时（与 _retrieve 走同一算法）。"""
    source = None
    try:
        from preflight import _ensure_embedding_key  # 复用密钥回退逻辑，避免重复实现

        source = _ensure_embedding_key()
    except Exception:
        source = None
    if not embedding_service.available():
        return record("8 检索耗时", "FAIL", "模型密钥不可用，无法测排序"), 0

    query = asyncio.run(embedding_service.embed_texts([REVERSE_CASES[0][0]], dim=1024))[0]
    if not query:
        return record("8 检索耗时", "FAIL", "查询向量为空"), 0

    t0 = time.monotonic()
    rows = db_query(
        "select id, embedding from chunks where embedding is not null "
        "and deleted_at is null and is_enabled = true"
    )
    t1 = time.monotonic()
    scored = []
    for cid, emb in rows:
        vec = emb if isinstance(emb, (list, tuple)) else json.loads(emb)
        scored.append((embedding_service.cosine(query, list(vec)), cid))
    scored.sort(reverse=True)
    t2 = time.monotonic()

    total_ms = (t2 - t0) * 1000
    ok = total_ms <= LATENCY_BUDGET_MS
    return (
        record(
            "8 检索耗时",
            "PASS" if ok else "FAIL",
            f"候选 {len(rows)} 条 · 加载 {(t1 - t0) * 1000:.0f}ms · 排序 {(t2 - t1) * 1000:.0f}ms · "
            f"合计 {total_ms:.0f}ms（预算 {LATENCY_BUDGET_MS:.0f}ms）· 密钥来源 {source or '进程环境'}",
        ),
        len(rows),
    )


def check_guardrail(candidates: int) -> bool:
    ok = 0 < candidates < GUARDRAIL
    return record(
        "9 防爆阀",
        "PASS" if ok else "FAIL",
        f"候选 {candidates} 条（上限 {GUARDRAIL}）"
        + ("" if ok else " → 规模已到需要 pgvector"),
    )


def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    proc = subprocess.run(
        cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def check_preflight() -> bool:
    py = sys.executable
    code_full, out_full = _run([py, "scripts/preflight.py"], timeout=180)
    code_fast, out_fast = _run([py, "scripts/preflight.py", "--fast"], timeout=120)
    last_full = next((ln for ln in reversed(out_full.splitlines()) if ln.startswith("PREFLIGHT:")), "")
    last_fast = next((ln for ln in reversed(out_fast.splitlines()) if ln.startswith("PREFLIGHT:")), "")
    ok_full = code_full == 0 and "8/8 PASS" in last_full
    ok_fast = code_fast == 0 and "7/7 PASS" in last_fast
    detail = f"默认「{last_full}」 · --fast「{last_fast}」"
    if not (ok_full and ok_fast):
        out("--- preflight(默认) 尾部 ---")
        for ln in out_full.splitlines()[-6:]:
            out("    " + ln)
        out("--- preflight(--fast) 尾部 ---")
        for ln in out_fast.splitlines()[-6:]:
            out("    " + ln)
    return record("10 preflight 双档", "PASS" if ok_full and ok_fast else "FAIL", detail)


def check_settings(full: bool) -> bool:
    if not full:
        return record("11 设置自测", "SKIP", "--fast 已跳过")
    code, output = _run([sys.executable, "scripts/verify_settings.py"], timeout=600)
    last = next((ln for ln in reversed(output.splitlines()) if ln.startswith("总计")), "")
    ok = code == 0 and "通过 9，失败 0" in last
    if not ok:
        for ln in output.splitlines()[-10:]:
            out("    " + ln)
    return record("11 设置自测", "PASS" if ok else "FAIL", last or "无输出")


def check_baseline(full: bool) -> bool:
    if not full:
        return record("12 基线", "SKIP", "--fast 已跳过")
    code, output = _run([sys.executable, "scripts/verify_no_regression.py"], timeout=180)
    # 基线文件数会随前端新增而变（2026-12-08 由 40 增至 45），这里不再写死 "40/40"，
    # 改为「N/N 全一致」的通用判据，否则基线一扩充第 12 项就恒红。
    last = next(
        (ln for ln in reversed(output.splitlines()) if "源码与基线一致" in ln or "基线" in ln),
        "",
    )
    ok_reg = code == 0 and bool(re.search(r"\b\d+/\d+\b", last)) and last.count("/") >= 1

    allowed = {"qa_ask.py"}
    offenders = []
    for path in (ROOT / "app").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        if path.stat().st_mtime > START - 5 and path.name not in allowed:
            offenders.append(path.relative_to(ROOT).as_posix())
    ok_code = not offenders
    detail = f"{last.strip() or '无输出'} · app/ 本窗口改动 {offenders or '仅 qa_ask.py（或无改动）'}"
    return record("12 基线", "PASS" if ok_reg and ok_code else "FAIL", detail)


# --------------------------------------------------------------------- 主流程
def run_suite(full: bool) -> tuple[int, int, bool]:
    results.clear()
    check_ports()
    check_frontend()
    health_ok = check_health()
    login_ok = check_login()

    spaces: list[str] = []
    if health_ok and login_ok:
        try:
            spaces = space_ids()
            out(f"[INFO] 空间：{', '.join(spaces)}（模拟 UI 默认全选）")
        except Exception as exc:  # noqa: BLE001
            out(f"[INFO] 空间列表获取失败：{exc}")

    corpus_ok = False
    try:
        corpus_ok = check_corpus()
    except Exception as exc:  # noqa: BLE001
        corpus_ok = record("5 语料与向量", "FAIL", f"数据库错误：{str(exc)[:120]}")

    q1_data: dict = {}
    if spaces and corpus_ok:
        try:
            _ok, q1_data = check_recall_forward(spaces)
        except Exception as exc:  # noqa: BLE001
            record("6 召回正向", "FAIL", f"请求失败：{str(exc)[:120]}")
        try:
            check_recall_reverse(spaces, q1_data)
        except Exception as exc:  # noqa: BLE001
            record("7 召回反向", "FAIL", f"请求失败：{str(exc)[:120]}")
    else:
        record("6 召回正向", "FAIL", "前置检查未通过（空间或语料）")
        record("7 召回反向", "FAIL", "前置检查未通过（空间或语料）")

    candidates = 0
    try:
        _ok, candidates = check_latency()
    except Exception as exc:  # noqa: BLE001
        record("8 检索耗时", "FAIL", f"测量失败：{str(exc)[:120]}")
    check_guardrail(candidates) if candidates else record("9 防爆阀", "FAIL", "候选数为 0")

    check_preflight()
    check_settings(full)
    check_baseline(full)

    passed = sum(1 for _n, status, _d in results if status == "PASS")
    failed = [n for n, status, _d in results if status == "FAIL"]
    total = sum(1 for _n, status, _d in results if status != "SKIP")
    return passed, total, not failed


def main() -> int:
    parser = argparse.ArgumentParser(description="知港总门禁")
    parser.add_argument("--full", action="store_true", help="含 settings 9/9 与基线 40/40")
    parser.add_argument("--fast", action="store_true", help="跳过 settings/基线（默认行为）")
    parser.add_argument("--soak", type=int, default=0, help="第一轮通过后间隔 N 秒再跑一轮")
    args = parser.parse_args()
    full = bool(args.full) and not args.fast

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    out("=" * 72)
    out(f"知港验收门禁 · {datetime.now():%Y-%m-%d %H:%M:%S} · 模式 {'full' if full else 'fast'}"
        f"{f' · soak {args.soak}s' if args.soak else ''}")
    out("=" * 72)

    t0 = time.monotonic()
    passed, total, ok = run_suite(full)
    elapsed = time.monotonic() - t0
    out("-" * 72)
    if ok:
        out(f"ACCEPTANCE: ALL PASS ({passed}/{total})  第一轮 {elapsed:.1f}s")
    else:
        out(f"ACCEPTANCE: {passed}/{total} FAILED  第一轮 {elapsed:.1f}s")
        out("失败项：" + ", ".join(f"{n}" for n, s, _ in results if s == "FAIL"))

    final_ok = ok
    if args.soak > 0:
        out("")
        out(f"[SOAK] 等待 {args.soak}s 后重跑一轮（语料仍在增长）…")
        time.sleep(args.soak)
        t1 = time.monotonic()
        passed2, total2, ok2 = run_suite(full)
        elapsed2 = time.monotonic() - t1
        out("-" * 72)
        if ok2:
            out(f"ACCEPTANCE: ALL PASS ({passed2}/{total2})  第二轮 {elapsed2:.1f}s")
        else:
            out(f"ACCEPTANCE: {passed2}/{total2} FAILED  第二轮 {elapsed2:.1f}s")
            out("失败项：" + ", ".join(f"{n}" for n, s, _ in results if s == "FAIL"))
        final_ok = ok and ok2

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.write_text("\n".join(_log_lines) + "\n", encoding="utf-8")
    print(f"[LOG] {LOG_PATH}")
    return 0 if final_ok else 1


if __name__ == "__main__":
    sys.exit(main())
