"""影子待转正队列（Shadow Queue）：列表、审批、驳回、逐字校验、冲突裁决与对话/范围提炼。"""
import json
import os
import re
import time

from backend import db
from backend import llm
from ._shared import (
    FACT_TIERS, SHADOW_ACTIONS, _EXTRACT_FORMAT, _cos_sim, _norm_quote_text,
    clean_locator, clean_quote, clean_tier, clean_topic,
    get_db, get_llm, norm_abs_path, resolve_symbol,
)
from .facts import add_fact, edit_fact, list_facts
from .vault import sample_scope_docs

_ADJ_NOOP = 0.92
_ADJ_ASK = 0.85

_ADJ_PROMPT = (
    "你是知识卡裁决器。判断「新候选知识」与「已有旧知识」的关系：\n"
    "- 信息完全等价/重复 → NOOP\n"
    "- 旧知识缺细节、新候选是补充完善 → UPDATE\n"
    "- 新旧存在冲突/版本或数值更新 → SUPERSEDE\n"
    "- 相关但属于不同知识点 → ADD\n"
    '只输出 JSON：{"op":"ADD|UPDATE|SUPERSEDE|NOOP"}，不要解释。\n\n'
)


def _apply_fact_action(action, text, topic, tier, quote, src_path, locator, target_fid):
    add_fn = resolve_symbol(add_fact, _ORIG_ADD_FACT, "add_fact")
    edit_fn = resolve_symbol(edit_fact, _ORIG_EDIT_FACT, "edit_fact")
    if action == "UPDATE" and target_fid:
        return edit_fn(target_fid, text, topic=topic)
    sup = target_fid if action == "SUPERSEDE" and target_fid else ""
    return add_fn(
        text, topic=topic or "通用", tier=tier or "note", quote=quote or "",
        src_path=src_path or "", locator=locator or "", supersede_fid=sup,
    )


def list_shadow(status="pending", limit=100):
    conn = get_db(db).get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM kb_shadow WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d.get("target_fid"):
                t = conn.execute(
                    "SELECT fid, text, topic, tier FROM kb_facts WHERE fid=?", (d["target_fid"],)
                ).fetchone()
                d["target_fact"] = dict(t) if t else None
            else:
                d["target_fact"] = None
            out.append(d)
        return out
    finally:
        conn.close()


def enqueue_shadow(action, text, topic="通用", tier="note", quote="", src_path="",
                   locator="", target_fid="", reason=""):
    act = action if action in SHADOW_ACTIONS else "ADD"
    txt = (text or "").strip()
    if len(txt) < 2:
        return {"ok": False, "error": "内容过短"}
    now = time.time()
    conn = get_db(db).get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO kb_shadow(action, topic, tier, text, quote, src_path, locator, "
            "target_fid, reason, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,'pending',?)",
            (act, clean_topic(topic), clean_tier(tier), txt[:1000], clean_quote(quote),
             norm_abs_path(src_path), clean_locator(locator), (target_fid or "").strip(),
             (reason or "").strip()[:200], now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM kb_shadow WHERE id=?", (cur.lastrowid,)).fetchone()
        return {"ok": True, "item": dict(row)}
    finally:
        conn.close()


def approve_shadow(shadow_id):
    """将待转正条目写入正式知识卡（支持单个 id 或 "all"）。"""
    db_mod = get_db(db)
    conn = db_mod.get_conn()
    try:
        if shadow_id == "all":
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM kb_shadow WHERE status='pending' ORDER BY id").fetchall()]
        else:
            r = conn.execute(
                "SELECT * FROM kb_shadow WHERE id=? AND status='pending'", (int(shadow_id),)
            ).fetchone()
            rows = [dict(r)] if r else []
    finally:
        conn.close()
    if not rows:
        return {"ok": False, "error": "没有待转正条目"}

    approved, created_fids = 0, []
    for item in rows:
        res = _apply_fact_action(
            item.get("action") or "ADD", item["text"], item.get("topic"),
            item.get("tier"), item.get("quote"), item.get("src_path"),
            item.get("locator"), item.get("target_fid") or "",
        )
        if res.get("ok"):
            approved += 1
            if res.get("fact"):
                created_fids.append(res["fact"]["fid"])
            conn = db_mod.get_conn()
            try:
                conn.execute("UPDATE kb_shadow SET status='approved' WHERE id=?", (item["id"],))
                conn.commit()
            finally:
                conn.close()
    return {"ok": True, "approved": approved, "fids": created_fids}


def dismiss_shadow(shadow_id):
    conn = get_db(db).get_conn()
    try:
        if shadow_id == "all":
            cur = conn.execute("UPDATE kb_shadow SET status='dismissed' WHERE status='pending'")
        else:
            cur = conn.execute(
                "UPDATE kb_shadow SET status='dismissed' WHERE id=? AND status='pending'",
                (int(shadow_id),),
            )
        conn.commit()
        return {"ok": True, "dismissed": cur.rowcount}
    finally:
        conn.close()


def verify_quote(quote, source_texts=None, src_path=""):
    """逐字校验 quote 是否真实存在于源片段或源文档分块中，防提炼幻觉。"""
    qt = _norm_quote_text(quote)
    if not qt:
        return True
    corpus = [t for t in (source_texts or []) if t]
    if src_path:
        try:
            conn = get_db(db).get_conn()
            try:
                rows = conn.execute(
                    "SELECT c.text FROM chunks c JOIN kb_files k ON k.id=c.file_id "
                    "WHERE k.path=? ORDER BY c.seq ASC LIMIT 40",
                    (os.path.abspath(src_path),),
                ).fetchall()
                corpus.extend(r["text"] for r in rows if r["text"])
            finally:
                conn.close()
        except Exception:
            pass
    if not corpus:
        return True
    return any(qt in _norm_quote_text(raw) for raw in corpus)


def _parse_adj_op(raw):
    text = (raw or "").strip()
    m = re.search(r"\{.*?\}", text, re.S)
    if m:
        try:
            op = str(json.loads(m.group(0)).get("op") or "").upper()
            if op in ("ADD", "UPDATE", "SUPERSEDE", "NOOP"):
                return op
        except Exception:
            pass
    for op in ("SUPERSEDE", "UPDATE", "NOOP", "ADD"):
        if re.search(rf"\b{op}\b", text.upper()):
            return op
    return ""


def _resolve_adj_result(op, fid, fallback_reason):
    if op == "NOOP":
        return "NOOP", fid, f"经裁决与「{fid}」等价"
    if op == "UPDATE":
        return "UPDATE", fid, f"补充更新旧知识「{fid}」"
    if op == "SUPERSEDE":
        return "SUPERSEDE", fid, f"替代冲突旧知识「{fid}」"
    if op == "ADD":
        return "ADD", "", ""
    return "SUPERSEDE", fid, fallback_reason


def adjudicate_candidate(txt, topic, existing, llm_fn=None, embed_fn=None):
    """升级版冲突裁决：余弦相似度阈值 + LLM 四操作裁决（ADD/UPDATE/SUPERSEDE/NOOP）。
    无向量器或无 LLM 时自动平滑降级为词面重合检测。"""
    if not existing:
        return "ADD", "", ""

    for ex in existing:
        if (ex.get("text") or "").strip() == txt:
            return "NOOP", ex["fid"], f"与已有知识「{ex['fid']}」完全一致"

    llm_mod = get_llm(llm)

    def _ask_llm(old_fact):
        fn = llm_fn
        if fn is None and llm_mod.chat_available():
            try:
                client = llm_mod.get_chat_client()
                fn = lambda p: client.chat(
                    [{"role": "user", "content": p}],
                    options={"temperature": 0.0, "num_predict": 80},
                    think=False,
                )
            except Exception:
                fn = None
        if not callable(fn):
            return ""
        try:
            prompt = _ADJ_PROMPT + f"新候选：「{txt}」\n已有旧知识：「{old_fact['text']}」"
            return _parse_adj_op(fn(prompt))
        except Exception:
            return ""

    # 1. 优先走向量余弦相似度
    vecs = None
    try:
        if callable(embed_fn):
            vecs = embed_fn([txt] + [ex["text"] for ex in existing])
        elif llm_mod.embed_available():
            vecs = llm_mod.get_embed_client().embed([txt] + [ex["text"] for ex in existing])
    except Exception:
        vecs = None

    if vecs and len(vecs) >= len(existing) + 1:
        q_vec = vecs[0]
        best_s, best_ex = 0.0, None
        for v, ex in zip(vecs[1:], existing):
            s = _cos_sim(q_vec, v)
            if s > best_s:
                best_s, best_ex = s, ex
        if best_ex is not None:
            if best_s >= _ADJ_NOOP:
                return "NOOP", best_ex["fid"], f"与已有知识「{best_ex['fid']}」高度重复 ({best_s:.2f})"
            if best_s >= _ADJ_ASK:
                return _resolve_adj_result(
                    _ask_llm(best_ex), best_ex["fid"],
                    f"与旧知识「{best_ex['fid']}」高度相似 ({best_s:.2f})",
                )
        return "ADD", "", ""

    # 2. 无向量器降级：同专题显著词面重合 → 可选 LLM 裁决或标为 SUPERSEDE
    for ex in existing:
        ex_txt = ex.get("text") or ""
        if ex.get("topic") == topic and (txt[:12] in ex_txt or ex_txt[:12] in txt):
            return _resolve_adj_result(
                _ask_llm(ex), ex["fid"], f"可能更新同专题旧知识「{ex['fid']}」"
            )
    return "ADD", "", ""


def _commit_candidate_fact(action, txt, topic, tier, quote, src_path, locator, target_fid, existing):
    """将通过逐字校验与冲突裁决的候选直接写入正式知识卡，并同步刷新内存中的 existing 列表。"""
    res = _apply_fact_action(action, txt, topic, tier, quote, src_path, locator, target_fid)
    if res.get("ok") and res.get("fact"):
        fact = res["fact"]
        if action in ("UPDATE", "SUPERSEDE") and target_fid:
            existing[:] = [ex for ex in existing if ex.get("fid") != target_fid]
        existing.append(fact)
        return fact
    return None


def _parse_extract_array(raw):
    m = re.search(r"\[.*\]", raw or "", re.S)
    if not m:
        return None, "模型未返回有效知识点"
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return None, "解析提炼结果失败"
    if not isinstance(arr, list):
        return None, "提炼格式异常"
    return arr, None


def _ingest_extracted_candidates(arr, srcs, src_map, max_items, default_reason,
                                 auto_commit, use_all_snippets):
    list_fn = resolve_symbol(list_facts, _ORIG_LIST_FACTS, "list_facts")
    verify_fn = resolve_symbol(verify_quote, _ORIG_VERIFY_QUOTE, "verify_quote")
    adj_fn = resolve_symbol(adjudicate_candidate, _ORIG_ADJUDICATE, "adjudicate_candidate")
    commit_fn = resolve_symbol(_commit_candidate_fact, _ORIG_COMMIT_CANDIDATE, "_commit_candidate_fact")
    enqueue_fn = resolve_symbol(enqueue_shadow, _ORIG_ENQUEUE_SHADOW, "enqueue_shadow")

    existing = list_fn(state="active", limit=200)
    added = []
    for obj in arr[:max_items]:
        if not isinstance(obj, dict):
            continue
        txt = str(obj.get("text") or "").strip()
        if len(txt) < 4:
            continue
        topic = clean_topic(str(obj.get("topic") or "通用"))
        tier = str(obj.get("tier") or "note").strip()
        if tier not in FACT_TIERS:
            tier = "note"
        try:
            sidx = int(obj.get("source_index") or 0)
        except (TypeError, ValueError):
            sidx = 0
        src = src_map.get(sidx) or (srcs[0] if srcs else {})
        raw_quote = str(obj.get("quote") or "").strip()[:300]
        if use_all_snippets:
            src_path = src.get("file") or src.get("file_path") or ""
            locator = src.get("locator") or ""
            src_texts = [s.get("snippet") or "" for s in srcs if s.get("snippet")]
        else:
            src_path = src.get("file") or ""
            locator = ""
            src_texts = [src.get("body") or src.get("snippet") or ""]
        if raw_quote and verify_fn(raw_quote, src_texts, src_path=src_path):
            quote, quote_note = raw_quote, ""
        elif raw_quote:
            quote, quote_note = "", "（原文摘录未通过逐字校验已清空）"
        else:
            quote, quote_note = str(src.get("snippet") or "")[:300], ""

        action, target_fid, adj_reason = adj_fn(txt, topic, existing)
        if action == "NOOP":
            continue
        if auto_commit:
            fact = commit_fn(action, txt, topic, tier, quote, src_path, locator, target_fid, existing)
            if fact:
                added.append(fact)
        else:
            reason = (adj_reason or default_reason) + quote_note
            res = enqueue_fn(
                action, txt, topic=topic, tier=tier, quote=quote,
                src_path=src_path, locator=locator, target_fid=target_fid, reason=reason,
            )
            if res.get("ok"):
                added.append(res["item"])
    return added


def extract_shadow_from_qa(question, answer, sources=None, auto_commit=False):
    """由模型从单轮问答与来源中提炼 1~3 条候选知识卡（auto_commit=True 时直接入库生效）。"""
    llm_mod = get_llm(llm)
    if not llm_mod.chat_available():
        return {"ok": False, "error": "对话模型未就绪，请先配置本地 Ollama 或云端 API（仍可手动「+ 记一条」）"}
    srcs = list(sources or [])[:8]
    src_lines = "\n".join(
        f"[{s.get('index', i + 1)}] {s.get('file', '')} ({s.get('locator', '')}): {(s.get('snippet') or '')[:220]}"
        for i, s in enumerate(srcs)
    )
    prompt = (
        "请从以下文档问答中提炼 1~3 条最值得长期沉淀的原子知识点（定义、规定、参数、结论或关键事实）。\n"
        "严格只输出 JSON 数组，每项包含：topic(2-10字专题)、tier(core|note|temp)、"
        "text(精炼完整的一句话结论)、quote(对应资料中的原文短句)、source_index(引用资料编号，无则为0)。\n\n"
        f"问题：{question}\n回答：{answer[:1500]}\n资料：\n{src_lines}"
    )
    try:
        raw = llm_mod.get_chat_client().chat(
            [{"role": "user", "content": prompt}],
            options={"temperature": 0.1, "num_predict": 500},
            think=False,
            format=_EXTRACT_FORMAT,
        )
    except Exception as e:
        return {"ok": False, "error": f"提炼失败：{e}"}

    arr, err = _parse_extract_array(raw)
    if err:
        return {"ok": False, "error": err}
    src_map = {int(s.get("index", i + 1)): s for i, s in enumerate(srcs)}
    added = _ingest_extracted_candidates(
        arr, srcs, src_map, max_items=3, default_reason="从问答提炼",
        auto_commit=auto_commit, use_all_snippets=True,
    )
    return {"ok": True, "added": len(added), "items": added, "committed": bool(auto_commit)}


def extract_shadow_from_scope(scope=None, limit_docs=10, auto_commit=False):
    """直接从指定专题/文件夹/全部知识库文档中自动提炼 3~6 条精华知识卡。
    auto_commit=False（默认）写入待审队列；auto_commit=True 经逐字校验与冲突裁决后直接入库生效。"""
    llm_mod = get_llm(llm)
    if not llm_mod.chat_available():
        return {"ok": False, "error": "对话模型未就绪，请先配置本地 Ollama 或云端 API"}

    srcs, blocks, sample_err = sample_scope_docs(scope=scope, limit_docs=limit_docs)
    if sample_err:
        return {"ok": False, "error": sample_err}

    prompt = (
        "请通读以下本地文档片段，自动提炼 3~6 条最有价值、最值得长期沉淀的关键信息或核心结论"
        "（例如：人物背景/核心技能/关键参数/项目结论/制度规则/版本差异等）。\n"
        "严格只输出 JSON 数组，每项包含：topic(2-8字归类主题)、tier(core|note|temp)、"
        "text(精炼清晰的一句话结论)、quote(对应的原文依据短句)、source_index(文档编号)。\n\n"
        + "\n\n---\n\n".join(blocks)
    )
    try:
        raw = llm_mod.get_chat_client().chat(
            [{"role": "user", "content": prompt}],
            options={"temperature": 0.15, "num_predict": 900},
            think=False,
            format=_EXTRACT_FORMAT,
        )
    except Exception as e:
        return {"ok": False, "error": f"自动提炼失败：{e}"}

    arr, err = _parse_extract_array(raw)
    if err:
        return {"ok": False, "error": err}
    src_map = {s["index"]: s for s in srcs}
    added = _ingest_extracted_candidates(
        arr, srcs, src_map, max_items=6, default_reason="从文档自动提炼",
        auto_commit=auto_commit, use_all_snippets=False,
    )
    return {
        "ok": True, "added": len(added), "items": added,
        "scanned_docs": len(srcs), "committed": bool(auto_commit),
    }


_ORIG_ADD_FACT, _ORIG_EDIT_FACT, _ORIG_LIST_FACTS = add_fact, edit_fact, list_facts
_ORIG_VERIFY_QUOTE, _ORIG_ADJUDICATE = verify_quote, adjudicate_candidate
_ORIG_COMMIT_CANDIDATE, _ORIG_ENQUEUE_SHADOW = _commit_candidate_fact, enqueue_shadow
