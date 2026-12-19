"""RAG 问答：多轮改写 → 混合检索（向量 + FTS 词法，RRF 融合，可选 rerank 精排）→ 拼装上下文 → 本地模型流式生成。

检索通道降级链：hybrid（向量+FTS 融合）→ vector / fts 单路 → keyword（LIKE 兜底）；
hybrid 之上可叠 rerank（设置页开关，默认关）——重排失败自动回退 RRF 原序。
FTS 词法通道不依赖任何模型：没装 Ollama 时「问答/检索」仍可按词法命中并引用原文。
带 history 的追问先用一次小模型调用把新问题改写成自包含检索词（失败一律回退原词）；
返回结果附 rewritten_query 与 cited（校验过的引用编号），sources 带所在标题与页码/工作表定位。
"""
import os
import re

from backend import db
from backend import llm
from backend.knowledge import reranker
from backend.ollama_client import OllamaNotRunning

SYSTEM_PROMPT = (
    "你是本地知识库问答助手。请只依据用户提供的「资料」回答问题，用中文回答。"
    "可以使用清晰的 Markdown 排版（如标题、列表、表格或代码块）。"
    "回答末尾列出你引用的资料编号，格式如：来源 [1][3]。"
    "如果资料不足以回答，直接说明知识库中没有相关内容，不要编造。"
)

SYSTEM_PROMPT_EN = (
    "You are a local knowledge base assistant. Answer ONLY based on the provided 'Materials' in English. "
    "Use clear Markdown formatting when helpful. "
    "At the end of your answer, list the cited material numbers in the format: Sources [1][3]. "
    "If the materials are insufficient, state honestly that the knowledge base lacks relevant information."
)

QA_TEMPLATE = """资料：
{context}

问题：{question}"""

QA_TEMPLATE_EN = """Materials:
{context}

Question: {question}"""

RRF_K = 60           # RRF 平滑常数：rank 差异对权重的区分度（成熟 RAG 通用值）
FUSE_CHANNEL_K = 24  # 每路召回条数；融合后取 top-k
RERANK_POOL = 50     # rerank 开启时融合后进入精排的候选数（精排完取 top-k）

REWRITE_MAX_CHARS = 100  # 改写结果超过该长度视为跑题输出，回退原 query

REWRITE_SYSTEM = (
    "你是检索查询改写器。结合对话上下文，把用户最新问题改写成一条自包含、"
    "不依赖上下文也能检索的查询：代词（它/这个/上面提到的）必须替换成具体对象。"
    "只输出改写后的查询文本，不要解释、引号或任何前缀。"
)

_CITE_RE = re.compile(r"\[(\d{1,3})\]")
_PAGE_RE = re.compile(r"\[第(\d+)页\]")
_SHEET_RE = re.compile(r"\[工作表\s+([^\]\n]+)\]")


def _rrf_fuse(channels, k):
    """多路检索结果 RRF 融合。channels 为有序 id 列表（各自按相关性降序），
    返回 [(id, score)] 按 score 降序、截前 k。"""
    scores = {}
    for ch in channels:
        for pos, cid in enumerate(ch):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + pos + 1)
    return sorted(scores.items(), key=lambda x: -x[1])[:k]


def rrf_merge_by_file(channels, k=RRF_K):
    """文件级多路结果 RRF 融合（global_search 的「全盘正文 FTS + 知识库块」
    两路用；旧逻辑是正文 FTS 恒排知识库前的拼接，知识库强命中永远被压住）。

    channels: 各路已按相关性排序的行列表，行需带 file_path。同文件在一路内
    只计最好名次（知识库一路可能同文件多块），代表行取该路先出现者——
    保留其展示形态（正文索引行带标记片段，知识库行带块原文）。"""
    scores, rep = {}, {}
    for ch in channels:
        rank, seen = 0, set()
        for r in ch:
            p = r.get("file_path")
            if not p or p in seen:
                continue
            seen.add(p)
            scores[p] = scores.get(p, 0.0) + 1.0 / (k + rank + 1)
            rep.setdefault(p, r)
            rank += 1
    return [rep[p] for p, _ in sorted(scores.items(), key=lambda x: -x[1])]


def _retrieve(query, k, scope=None):
    """混合检索：返回 (picked, mode, query_vec)。
    picked 为 [(chunk_id, score)]，score 仅用于展示排序（hybrid 时是 RRF 分，
    vector 单路时是余弦，fts 单路时为 0）；query_vec 供图片语义通道复用，
    嵌入不可用时为 None。mode ∈ hybrid / vector / fts / keyword。
    scope 限定库文件夹/单文件，None 即全库。"""
    allowed = db.chunk_ids_in_scope(scope)
    vec_hits = []
    query_vec = None
    if llm.embed_available():
        try:
            query_vec = llm.get_embed_client().embed_one(query)
            vec_hits = db.vec_index.search(query_vec, k=max(k, FUSE_CHANNEL_K),
                                           allowed=allowed)
        except Exception:
            vec_hits = []
    try:
        fts_ids = db.chunk_fts_search(query, k=max(k, FUSE_CHANNEL_K), scope=scope)
    except Exception:
        fts_ids = []

    if vec_hits and fts_ids:
        return _rrf_fuse([[h[0] for h in vec_hits], fts_ids], k), "hybrid", query_vec
    if vec_hits:
        return vec_hits[:k], "vector", query_vec
    if fts_ids:
        return [(cid, 0.0) for cid in fts_ids[:k]], "fts", query_vec
    return [], "keyword", query_vec


def _rows_in_order(picked):
    """chunk id 列表 → {id: row}，保持 picked 顺序。"""
    ids = [cid for cid, s in picked]
    rows = db.search_chunks_by_ids(ids) if ids else {}
    return rows


def _apply_rerank(query, picked, rows, k):
    """rerank 精排：RRF 名次 → 读原文内容打分重排取前 k。

    RRF 只看两路给的「名次」，rerank 读块原文——对「两路都排进了但先后
    不对」的题是最后一档收益。失败/不可用一律回退 RRF 原序，绝不中断。"""
    ids = [cid for cid, _ in picked if cid in rows]
    if len(ids) < 2:
        return picked[:k]
    scores = reranker.rerank_scores(query, [rows[cid]["text"] or "" for cid in ids])
    if not scores:
        return picked[:k]
    order = sorted(range(len(ids)), key=lambda i: -scores[i])[:k]
    return [(ids[i], scores[i]) for i in order]


MIN_IMG_VEC_SCORE = 0.55        # bge-m3 不相关中文图常在 0.40~0.48，低于 0.55 宁缺毋滥
MIN_IMG_VEC_SCORE_SHORT = 0.58  # 1~2 字极短查询（如「猫」）向量分布更宽，门槛略严


def _search_images(client, qv, k, query=""):
    """图片混合检索：描述/OCR 字面命中优先 + 高置信度向量语义命中，按路径去重。"""
    q_clean = (query or "").strip()
    min_sc = MIN_IMG_VEC_SCORE_SHORT if len(q_clean) <= 2 else MIN_IMG_VEC_SCORE

    out = []
    seen = set()

    # 1. 字面精确命中（描述或 OCR 中直接含关键词，零模型/纯 OCR 图片也能命中）
    if q_clean:
        for r in db.img_keyword_search(q_clean, k=k):
            p = r["path"]
            if p in seen:
                continue
            seen.add(p)
            text = (r.get("descr") or "") + (f"｜图中文字：{r['ocr']}" if r.get("ocr") else "")
            out.append({"type": "image", "file_path": p,
                        "text": text, "descr": r.get("descr") or "",
                        "ocr": r.get("ocr") or "", "score": 1.0})

    # 2. 高置信度向量语义命中（过滤低分伪相关噪音）
    hits = db.img_vec_index.search(qv, k=k)
    if hits:
        hits = [(rid, sc) for rid, sc in hits if sc >= min_sc]
        if hits:
            rows = db.img_rows_by_rowids([h[0] for h in hits])
            for rid, score in hits:
                r = rows.get(rid)
                if not r or r["path"] in seen:
                    continue
                seen.add(r["path"])
                text = (r.get("descr") or "") + (f"｜图中文字：{r['ocr']}" if r.get("ocr") else "")
                out.append({"type": "image", "file_path": r["path"],
                            "text": text, "descr": r.get("descr") or "",
                            "ocr": r.get("ocr") or "", "score": round(score, 4)})
    return out[:k]


def search(query, k=8, scope=None):
    """混合检索（文档 + 图片描述/OCR 融合）；模型与 FTS 全不可用时降级 LIKE。
    rerank 开启且可用时融合池扩到 50 精排回 top-k，结果附 reranked 标记。
    scope 限定库文件夹/单文件，None 即全库；图片语义通道不受 scope 约束。"""
    rerank_on = reranker.active()
    picked, mode, qv = _retrieve(query, RERANK_POOL if rerank_on else k, scope)
    results = []
    reranked = False
    if picked:
        rows = _rows_in_order(picked)
        if rerank_on:
            picked2 = _apply_rerank(query, picked, rows, k)
            reranked = picked2 != picked[:k]
            picked = picked2
        for cid, score in picked:
            r = rows.get(cid)
            if r:
                results.append({**r, "score": round(score, 4)})
    if mode == "keyword":
        results = db.keyword_search(query, k=k, scope=scope)

    images = []
    if qv is not None:
        try:
            images = _search_images(llm.get_embed_client(), qv, k=4, query=query)
        except Exception:
            images = []
    else:
        for r in db.img_keyword_search(query, k=4):
            d_txt = r.get("descr") or ""
            o_txt = r.get("ocr") or ""
            text = (f"{d_txt}｜图中文字：{o_txt}" if (d_txt and o_txt)
                    else (f"图中文字：{o_txt}" if o_txt else d_txt))
            images.append({"type": "image", "file_path": r["path"], "text": text,
                           "descr": d_txt, "ocr": o_txt, "score": 0})
    return {"mode": mode, "results": results, "images": images,
            "reranked": reranked}


def _rewrite_query(client, query, history):
    """多轮改写：最近对话 + 新问题 → 一条自包含检索 query（非流式小调用）。
    返回 None 表示改写失败，调用方回退原 query——任何异常、输出为空、
    超过 REWRITE_MAX_CHARS 都按失败处理，绝不让问答因此中断。"""
    msgs = [{"role": "system", "content": REWRITE_SYSTEM}]
    for h in (history or [])[-6:]:
        msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": query})
    try:
        # num_predict 60：改写产物是一条检索词（几十 token 内），给太多配额
        # 只会让跑偏的输出拖更久——本机 8B 模型这步省下的就是体感延迟
        out = client.chat(msgs, options={"temperature": 0, "num_predict": 60},
                          think=False)
    except Exception:
        return None
    out = (out or "").strip()
    if not out:
        return None
    # 模型偶尔裹引号或多行输出：取首行并剥掉包裹引号
    out = out.splitlines()[0].strip().strip("「」“”\"'").strip()
    if not out or len(out) > REWRITE_MAX_CHARS:
        return None
    return out


def _split_prefix(text):
    """块文本首行是 chunker 统一加的「文件名 · 所在标题」前缀行，
    返回 (所在标题, 去前缀正文)：标题取「 · 」后半段，无标题为空串。
    单行块视为无前缀，整体原样返回。"""
    first, nl, body = text.partition("\n")
    if not nl:
        return "", text
    return (first.partition(" · ")[2].strip() if " · " in first else ""), body


def _locator(text):
    """从块文本解析位置标记：[第N页] → "第N页"，[工作表 X] → "工作表 X"。
    页标记经 chunker 成为前缀标题的一部分，所以全文范围查找。无标记返回空串。"""
    m = _PAGE_RE.search(text)
    if m:
        return f"第{m.group(1)}页"
    m = _SHEET_RE.search(text)
    if m:
        return "工作表 " + m.group(1).strip()
    return ""


def _parse_citations(answer, max_index):
    """解析答案末尾「来源 [n]」或英文「Sources [n]」的引用编号：
    只认最后一个标记之后的部分，过滤越界编号并去重；没有来源标记视为无引用。"""
    txt = answer or ""
    pos = max(txt.rfind("来源"), txt.rfind("Sources"), txt.rfind("Source"))
    if pos < 0:
        return []
    out = []
    for m in _CITE_RE.finditer(txt[pos:]):
        n = int(m.group(1))
        if 1 <= n <= max_index and n not in out:
            out.append(n)
    return out


def _call_chat(client, messages, stream_cb=None, options=None, think=False,
               model=None, cancel_event=None):
    """兼容仅接受基础签名的测试 stub：仅当 cancel_event/model 非空时才传入关键字参数。"""
    kw = {}
    if options is not None:
        kw["options"] = options
    if think is not None:
        kw["think"] = think
    if model:
        kw["model"] = model
    if cancel_event is not None:
        kw["cancel_event"] = cancel_event
    return client.chat(messages, stream_cb=stream_cb, **kw)


def _is_en_ui():
    try:
        return (db.get_setting("ui_lang", "zh-CN") or "zh-CN").lower().startswith("en")
    except Exception:
        return False


def ask(query, k=8, stream_cb=None, history=None, scope=None, cancel_event=None):
    """
    知识库问答。stream_cb(token) 逐段回调；返回 {"answer", "sources", "mode",
    "rewritten_query", "cited", "facts_used"}。
    scope 限定库文件夹/单文件/多选路径/专题/标签，None 即全库。
    """
    client = llm.get_chat_client()
    if not llm.chat_available():
        raise OllamaNotRunning("对话模型不可用：" + llm.chat_status()["reason"])

    # list intent 最先判断：避免白白跑向量检索与 CPU Rerank 再丢弃
    if _is_list_intent(query):
        listing = _list_kb_files(limit=20, scope=scope)
        if listing:
            answer = "知识库里已有以下文件（前 20 个）：\n" + "\n".join(
                f"  - {p}" for p in listing)
        else:
            answer = "知识库里还没有任何文件（点「+ 添加文件夹」索引文档后即可问答）。"
        if stream_cb:
            stream_cb(answer)
        return {"answer": answer, "sources": [], "mode": "list",
                "rewritten_query": query, "cited": [], "facts_used": []}

    # 多轮检索改写：追问（"它作者是谁"）拿原词去检索必失败
    rewritten = ""
    if history and not (cancel_event is not None and cancel_event.is_set()):
        rewritten = _rewrite_query(client, query, history) or ""
    if cancel_event is not None and cancel_event.is_set():
        return {"answer": "", "sources": [], "mode": "cancelled",
                "rewritten_query": rewritten or query, "cited": [], "facts_used": []}
    search_query = rewritten or query

    picked, mode, _qv = _retrieve(search_query, RERANK_POOL if reranker.active() else k,
                                  scope)
    if cancel_event is not None and cancel_event.is_set():
        return {"answer": "", "sources": [], "mode": "cancelled",
                "rewritten_query": search_query, "cited": [], "facts_used": []}
    rows = _rows_in_order(picked) if picked else {}
    if reranker.active() and picked:
        picked = _apply_rerank(search_query, picked, rows, k)
    picked = [(score, rows[cid]) for cid, score in picked if cid in rows]

    # 知识库 2.0：检索活跃/置顶知识卡作为额外参考知识
    facts_used = []
    try:
        from backend.knowledge import kb_mind
        facts_used = kb_mind.search_facts(search_query, limit=4, include_pinned=True)
    except Exception:
        facts_used = []

    # 个人长期记忆轨（Shihai）：与文档知识卡双轨互补，关闭开关时返回空串
    user_mem_card = ""
    try:
        from backend.knowledge import user_memory
        if user_memory.is_enabled():
            user_mem_card = user_memory.get_card(cue=search_query, budget=400)
    except Exception:
        user_mem_card = ""

    sources = []
    if not picked and not facts_used:
        try:
            from backend.knowledge import user_memory
            if user_memory.is_enabled() and user_memory.extract_explicit_remember(query):
                res_mem = user_memory.on_qa_turn(query, "")
                is_en = _is_en_ui()
                if res_mem.get("ok"):
                    answer = (
                        f"Remembered: {res_mem.get('text', '')}"
                        if is_en else f"已记住：{res_mem.get('text', '')}"
                    )
                else:
                    reason = res_mem.get("reason") or ""
                    answer = (
                        f"Memory not saved ({reason or 'skipped'})."
                        if is_en else f"未写入个人记忆（{reason or '已跳过'}）。"
                    )
                if stream_cb:
                    stream_cb(answer)
                return {"answer": answer, "sources": [], "mode": mode,
                        "rewritten_query": search_query, "cited": [], "facts_used": []}
        except Exception:
            pass
        if scope:
            answer = ("在限定的范围内没有检索到相关内容。可以取消范围限制（切回「全部文档」）"
                      "或换个说法再问一次。")
        else:
            answer = "知识库中没有检索到与问题相关的内容。可以先确认相关文件已加入知识库并完成索引，或者换个说法再问一次。"
        if stream_cb:
            stream_cb(answer)
        return {"answer": answer, "sources": [], "mode": mode,
                "rewritten_query": search_query, "cited": [], "facts_used": []}

    # 按文件聚合：文件之间按最高分降序，同文件内按块序号 seq 升序还原本来段落顺序
    groups, best = {}, {}
    used_cids = set()
    for score, row in picked:
        p = row["file_path"]
        groups.setdefault(p, []).append((score, row))
        best[p] = max(best.get(p, 0.0), score)
        if row.get("id") is not None:
            used_cids.add(row["id"])
    ordered = []
    for p in sorted(groups, key=lambda x: -best[x]):
        items_p = sorted(groups[p], key=lambda x: x[1].get("seq", 0))
        ordered.extend(items_p)

    ctx_parts = []
    total_chars = 0
    for score, row in ordered:
        raw_text = row["text"] or ""
        snippet = raw_text[:1200]
        # 对真实库分块附带 ±1 相邻块上下文，减少跨块断句但不改变引用编号与 sources 数量
        fid = row.get("file_id")
        rseq = row.get("seq")
        if fid is not None and rseq is not None and total_chars + len(snippet) < 9200:
            try:
                adj = []
                for nr in db.neighbor_chunks(fid, [rseq - 1, rseq + 1]):
                    nid = nr.get("id")
                    ntext = (nr.get("text") or "").strip()
                    if nid is not None and nid not in used_cids and ntext:
                        used_cids.add(nid)
                        tag = "上文" if nr["seq"] < rseq else "下文"
                        adj.append(f"[{tag}] {ntext[:350]}")
                if adj:
                    snippet = snippet + "\n" + "\n".join(adj)
            except Exception:
                pass
        if total_chars + len(snippet) > 10000 and ctx_parts:
            break
        idx = len(sources) + 1
        ctx_parts.append(f"[{idx}] (来源: {row['file_path']})\n{snippet}")
        total_chars += len(snippet)
        title, body = _split_prefix(raw_text)
        sources.append({
            "index": idx,
            "file": row["file_path"],
            "score": round(score, 4),
            "title": title,
            "locator": _locator(raw_text),
            "snippet": body[:200],
        })

    if facts_used:
        fact_lines = []
        for f in facts_used:
            loc = f"（来源：{f['src_path']} {f['locator']}）".strip() if f.get("src_path") else ""
            fact_lines.append(f"- [{f.get('topic', '通用')}] {f['text']} {loc}".strip())
        ctx_parts.append("【知识卡（常驻置顶 / 关联结论）】\n" + "\n".join(fact_lines))

    is_en = _is_en_ui()
    if user_mem_card:
        try:
            from backend.knowledge import user_memory
            sec = user_memory.format_memory_section(user_mem_card, is_en=is_en)
            if sec:
                ctx_parts.append(sec)
        except Exception:
            pass

    sys_prompt = SYSTEM_PROMPT_EN if is_en else SYSTEM_PROMPT
    tpl = QA_TEMPLATE_EN if is_en else QA_TEMPLATE
    messages = [{"role": "system", "content": sys_prompt}]
    for h in (history or [])[-6:]:  # 保留最近 3 轮对话
        messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": tpl.format(
        context="\n\n".join(ctx_parts), question=query)})

    answer = _call_chat(
        client, messages, stream_cb=stream_cb,
        options={"temperature": 0.3, "num_predict": 1200},
        cancel_event=cancel_event,
    )
    if answer and not (cancel_event is not None and cancel_event.is_set()):
        try:
            import threading
            from backend.knowledge import user_memory
            if user_memory.is_enabled():
                threading.Thread(
                    target=user_memory.on_qa_turn,
                    args=(query, answer),
                    daemon=True,
                ).start()
        except Exception:
            pass
    return {"answer": answer, "sources": sources, "mode": mode,
            "rewritten_query": search_query,
            "cited": _parse_citations(answer, len(sources)),
            "facts_used": facts_used}


def run_action(action, scope=None, stream_cb=None, cancel_event=None):
    """NotebookLM 式多文档一键研读动作：overview(导读) | compare(横向对比) | extract(要点与待办)。"""
    client = llm.get_chat_client()
    if not llm.chat_available():
        raise OllamaNotRunning("对话模型不可用：" + llm.chat_status()["reason"])

    allowed = db.chunk_ids_in_scope(scope)
    conn = db.get_conn()
    try:
        if allowed is not None:
            if not allowed:
                msg = "当前选定范围内没有已索引的文档内容，请先勾选或索引文档。"
                if stream_cb:
                    stream_cb(msg)
                return {"answer": msg, "sources": [], "action": action, "cited": []}
            marks = ",".join("?" * len(allowed))
            rows = conn.execute(
                f"SELECT c.id, c.file_id, c.seq, c.text, f.path AS file_path "
                f"FROM chunks c JOIN kb_files f ON f.id=c.file_id "
                f"WHERE c.id IN ({marks}) ORDER BY c.file_id, c.seq LIMIT 80",
                sorted(allowed),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT c.id, c.file_id, c.seq, c.text, f.path AS file_path "
                "FROM chunks c JOIN kb_files f ON f.id=c.file_id "
                "WHERE f.status='ok' ORDER BY c.file_id DESC, c.seq LIMIT 80"
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        msg = "知识库中暂无已索引文档，请先添加并索引文件夹。"
        if stream_cb:
            stream_cb(msg)
        return {"answer": msg, "sources": [], "action": action, "cited": []}

    # 按文件聚合（1 份文档 = 1 个清晰编号与真实文件名），防止同一文档分块被拆成"资料1/资料2/资料3"
    by_file = {}
    for r in rows:
        d = dict(r)
        by_file.setdefault(d["file_path"], []).append(d)

    max_docs = 8 if action == "compare" else 10
    per_doc_budget = 1400 if len(by_file) <= 6 else 1000
    ctx_parts, sources, total_chars = [], [], 0
    for fp, lst in list(by_file.items())[:max_docs]:
        fname = os.path.basename(fp)
        merged = "\n".join((x["text"] or "") for x in lst[:3])[:per_doc_budget]
        if total_chars + len(merged) > 10500 and ctx_parts:
            break
        idx = len(sources) + 1
        ctx_parts.append(f"[{idx}] 文档：{fname}\n{merged}")
        total_chars += len(merged)
        _, body = _split_prefix(lst[0]["text"] or "")
        sources.append({
            "index": idx, "file": fp, "score": 1.0,
            "title": fname, "locator": _locator(lst[0]["text"] or ""), "snippet": body[:200],
        })

    prompts_zh = {
        "overview": "请基于以上文档生成一份结构化研读导读：1. 核心主题与定位；2. 各文档关键脉络（用真实文件名）；3. 值得深挖的问题清单（3-5条）。末尾附 来源 [n]。",
        "compare": (
            "请对以上多份文档做高可读性的**去同求异**对比，严格遵守以下排版规则：\n"
            "1. 先用 2~3 句话概括所有文档的**共同点**（严禁把各文档完全相同的基础信息在表格里重复填多遍）。\n"
            "2. 再输出一张**紧凑 Markdown 表格**：**每一行是一份文档（第一列写简短真实文件名，不要写“资料1/资料2”）**，列只放 **3~4 个最有区分度的差异维度**（如：版本定位/侧重点、核心差异与删改、突出亮点/短板），总列数严禁超过 5 列。\n"
            "3. 最后给出 2~3 条明确的**选用/优化建议**，末尾标注引用 [n]。"
        ),
        "extract": "请从以上文档中提取关键事实、核心数据/指标、重要日期与待办/风险事项，按条理清晰的 Markdown 清单输出。末尾附 来源 [n]。",
    }
    prompts_en = {
        "overview": "Generate a structured reading guide based on the documents above: 1. Core thesis, 2. Document structure (use real filenames), 3. 3-5 key follow-up questions. Cite Sources [n] at the end.",
        "compare": (
            "Compare the documents above focusing on **meaningful differences** (do NOT repeat identical baseline fields across every document):\n"
            "1. Start with a 2-3 sentence summary of what all documents share.\n"
            "2. Output a **compact Markdown table** where **each ROW is one document (first column = short real filename)** and columns are **3-4 key differentiating dimensions** (max 5 columns total).\n"
            "3. End with 2-3 actionable recommendations and cite Sources [n]."
        ),
        "extract": "Extract key facts, core figures/metrics, dates, and action items/risks as a structured Markdown checklist. Cite Sources [n] at the end.",
    }
    is_en = _is_en_ui()
    pmap = prompts_en if is_en else prompts_zh
    q = pmap.get(action, pmap["overview"])
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT_EN if is_en else SYSTEM_PROMPT},
        {"role": "user", "content": (QA_TEMPLATE_EN if is_en else QA_TEMPLATE).format(
            context="\n\n".join(ctx_parts), question=q)},
    ]
    answer = _call_chat(
        client, messages, stream_cb=stream_cb,
        options={"temperature": 0.25, "num_predict": 2200},
        cancel_event=cancel_event,
    )
    return {"answer": answer, "sources": sources, "action": action,
            "cited": _parse_citations(answer, len(sources))}


def ask_attachment(prompt, file_path=None, image_b64=None, stream_cb=None, cancel_event=None):
    """临时截图粘贴（Ctrl+V）或单文件直传问答：不入库即可就地分析。"""
    import base64
    import os
    import tempfile
    from backend.knowledge import imgsearch, parsers, winocr

    if not llm.chat_available():
        raise OllamaNotRunning("对话模型不可用：" + llm.chat_status()["reason"])
    client = llm.get_chat_client()
    q = (prompt or "").strip() or "请分析并总结这份内容的核心要点。"

    if image_b64:
        raw_b64 = image_b64.split(",", 1)[1] if "," in image_b64 else image_b64
        can_vl = (llm.mode() == "api") or imgsearch.vl_ready()
        if can_vl:
            vl_mod = None if llm.mode() == "api" else imgsearch.vl_model()
            msgs = [{"role": "user", "content": q, "images": [raw_b64]}]
            if llm.mode() == "api":
                msgs = [{"role": "user", "content": [
                    {"type": "text", "text": q},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{raw_b64}"}},
                ]}]
            ans = _call_chat(client, msgs, stream_cb=stream_cb,
                             options={"temperature": 0.2, "num_predict": 1000},
                             model=vl_mod, cancel_event=cancel_event)
            return {"answer": ans, "sources": [], "mode": "vision", "cited": []}
        # 降级：Windows 内置 OCR 提字后送文本模型作答
        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                f.write(base64.b64decode(raw_b64))
            ocr_text = winocr.ocr_file(tmp) if winocr.available() else ""
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if not (ocr_text or "").strip():
            msg = "未检测到可用的视觉模型，且系统 OCR 未识别出图片中的文字。请在设置页安装视觉模型（如 qwen2.5vl）或切换到支持多模态的云端模型。"
            if stream_cb:
                stream_cb(msg)
            return {"answer": msg, "sources": [], "mode": "vision_fallback", "cited": []}
        ans = _call_chat(
            client,
            [{"role": "system", "content": "用户粘贴了一张截图，以下是本地 OCR 提取的图中文字，请结合文字回答用户问题。"},
             {"role": "user", "content": f"图中文字：\n{ocr_text[:8000]}\n\n问题：{q}"}],
            stream_cb=stream_cb, options={"temperature": 0.2, "num_predict": 1000},
            cancel_event=cancel_event,
        )
        return {"answer": ans, "sources": [], "mode": "ocr", "cited": []}

    if file_path and os.path.isfile(file_path):
        text = parsers.parse_file(file_path) or ""
        if not text.strip():
            msg = f"未能从 {os.path.basename(file_path)} 提取到正文内容（可能是扫描件或暂不支持的格式）。"
            if stream_cb:
                stream_cb(msg)
            return {"answer": msg, "sources": [], "mode": "attachment", "cited": []}
        ans = _call_chat(
            client,
            [{"role": "system", "content": "请依据提供的临时文档正文准确回答用户提问，用 Markdown 清晰呈现。"},
             {"role": "user", "content": f"文档：{os.path.basename(file_path)}\n\n{text[:10000]}\n\n问题：{q}"}],
            stream_cb=stream_cb, options={"temperature": 0.2, "num_predict": 1200},
            cancel_event=cancel_event,
        )
        return {"answer": ans,
                "sources": [{"index": 1, "file": file_path, "score": 1.0,
                             "title": os.path.basename(file_path), "locator": "", "snippet": text[:200]}],
                "mode": "attachment", "cited": [1]}
    return {"error": "未提供有效附件或截图"}


_LIST_META_RE = re.compile(
    r"(?:知识库|库里|资料库|已索引).*(?:有什么|有哪些|有些什么|有那些|全部|所有|列表|清单)"
    r"|(?:有什么|有哪些|有些什么|有那些|列出|列一下|查看|看看)\s*(?:全部|所有)?\s*(?:文件|文档|资料)"
    r"|^(?:全部文件|所有文件|文件列表|文件清单|文档列表|文档清单|看过什么|list\s+files?|all\s+files?)\s*[?？。!！]*$",
    re.I,
)


def _is_list_intent(query):
    """用户是否明确想问"知识库里有什么文件"（列文件清单元意图）。
    避免把「报价清单」「违约条款有哪些」「Checklist」等正常业务问题误拦成列文件。"""
    if not query:
        return False
    return bool(_LIST_META_RE.search(query.strip()))


def _list_kb_files(limit=20, scope=None):
    """返回知识库里已索引的文件路径列表（遵守 scope 范围）。"""
    if scope:
        p = (scope.get("path") or "").strip()
        if p:
            return [p]
        fid = scope.get("folder_id")
        if fid:
            return db.kb_file_paths(folder_id=fid, limit=limit)
    return db.kb_file_paths(limit=limit)
