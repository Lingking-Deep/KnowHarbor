import pathlib
p = pathlib.Path(r"D:\知港系统\backend-python\app\api\v1\endpoints\retrieval.py")
s = p.read_text(encoding="utf-8")

# 1) 增加进程内缓存：分片向量按 id 缓存，查询向量按文本缓存
s = s.replace('''MAX_TOP_K = 50
SNIPPET_CHARS = 220''', '''MAX_TOP_K = 50
SNIPPET_CHARS = 220

# 进程内缓存（演示规模足够）：分片向量解析一次就够，查询向量同一问题复用
_EMB_CACHE: dict[str, list[float]] = {}
_QUERY_CACHE: dict[str, list[float]] = {}
_QUERY_CACHE_MAX = 32''')

# 2) 候选集只取需要的最小列（不再 select 整段 content）
s = s.replace('''        "SELECT c.id, c.content, c.knowledge_id, c.knowledge_base_id, c.chunk_index, "''',
              '''        "SELECT c.id, left(c.content, 400) AS content, c.knowledge_id, c.knowledge_base_id, c.chunk_index, "''')

# 3) 向量解析走缓存
s = s.replace('''            for c in candidates:
                emb = c.get("embedding")
                if isinstance(emb, str):
                    try:
                        emb = json.loads(emb)
                    except Exception:  # noqa: BLE001
                        emb = None
                c["_score"] = embedding_service.cosine(qv, list(emb) if isinstance(emb, (list, tuple)) else None)''',
'''            for c in candidates:
                cid = str(c.get("id") or "")
                vec = _EMB_CACHE.get(cid)
                if vec is None:
                    raw = c.get("embedding")
                    if isinstance(raw, str):
                        try:
                            raw = json.loads(raw)
                        except Exception:  # noqa: BLE001
                            raw = None
                    vec = list(raw) if isinstance(raw, (list, tuple)) else []
                    if vec:
                        _EMB_CACHE[cid] = vec
                c["_score"] = embedding_service.cosine(qv, vec or None)''')

# 4) 查询向量缓存
s = s.replace('''        query_vec = (await embedding_service.embed_texts([query]))[:1]
        qv = query_vec[0] if query_vec else None''',
'''        qv = _QUERY_CACHE.get(query)
        if qv is None:
            query_vec = (await embedding_service.embed_texts([query]))[:1]
            qv = query_vec[0] if query_vec else None
            if qv:
                if len(_QUERY_CACHE) >= _QUERY_CACHE_MAX:
                    _QUERY_CACHE.clear()
                _QUERY_CACHE[query] = qv''')

p.write_text(s, encoding="utf-8")
print("patched retrieval cache")
