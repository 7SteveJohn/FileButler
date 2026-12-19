"""识海知识星图（build_graph）：零额外模型请求编织节点与多维关系网络。"""
import os
import re

from backend import db
from ._shared import _fact_to_dict, get_db, norm_path_key, resolve_symbol
from .facts import doctor

_GRAPH_STOP_CHARS = set(
    "的了在是和与为对将把等及或可应须需不有无中上下内外前后个条项次每日月年元万于之以从到按由并且若如被已经要用这那其所都也还就再很更最"
)
_GRAPH_STOP_WORDS = {
    "进行", "需要", "可以", "以及", "相关", "规定", "要求", "方式", "内容",
    "情况", "问题", "使用", "通过", "支持", "实现", "处理", "管理", "系统",
    "默认", "当前", "全部", "所有", "部分", "主要", "一般", "通常", "如果",
    "或者", "同时", "因此", "所以", "但是", "然而", "必须", "应该", "不得",
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "not",
}
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,24}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _extract_graph_keywords(text):
    """零模型轻量关键词提取：中文 2-gram（过滤虚词）+ 英文标识符。"""
    s = (text or "").strip()
    if not s:
        return set()
    kws = set()
    for w in _EN_WORD_RE.findall(s):
        wl = w.lower().strip("._-")
        if len(wl) >= 2 and wl not in _GRAPH_STOP_WORDS:
            kws.add(wl)
    for run in _CJK_RUN_RE.findall(s):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg in _GRAPH_STOP_WORDS:
                continue
            if bg[0] in _GRAPH_STOP_CHARS or bg[1] in _GRAPH_STOP_CHARS:
                continue
            kws.add(bg)
    return kws


def _pair_key(u, v):
    return (u, v) if u < v else (v, u)


def _cosine_matrix(items_with_vecs):
    """按主维度对齐并做 L2 归一化，返回 (aligned_items, cosine_sim_matrix)。"""
    import numpy as np

    dim_counts = {}
    for _, v in items_with_vecs:
        dim_counts[v.size] = dim_counts.get(v.size, 0) + 1
    if not dim_counts:
        return [], None
    main_dim = max(dim_counts.items(), key=lambda x: x[1])[0]
    aligned, rows = [], []
    for item, v in items_with_vecs:
        if v.size != main_dim:
            continue
        norm = float(np.linalg.norm(v))
        if norm > 1e-8:
            aligned.append(item)
            rows.append(v / norm)
    if len(aligned) < 2:
        return [], None
    mat = np.stack(rows)
    return aligned, mat @ mat.T


def _load_graph_snapshot(conn, limit_docs):
    collections = [dict(r) for r in conn.execute("SELECT * FROM kb_collections ORDER BY id").fetchall()]
    col_files = conn.execute("SELECT collection_id, path FROM kb_collection_files").fetchall()
    fact_rows = conn.execute("SELECT * FROM kb_facts ORDER BY pinned DESC, updated_at DESC LIMIT 250").fetchall()
    docs = [dict(r) for r in conn.execute("SELECT id, folder_id, path, status FROM kb_files ORDER BY id DESC LIMIT ?", (int(limit_docs),)).fetchall()]
    links = [dict(r) for r in conn.execute("SELECT * FROM kb_links").fetchall()]
    manual_links = [dict(r) for r in conn.execute("SELECT src_id, dst_id, label FROM kb_manual_links ORDER BY id DESC").fetchall()]
    file_tags_rows = conn.execute("SELECT path, tag_id FROM file_tags").fetchall()
    doc_vec_blobs = {}
    if docs:
        doc_ids = [d["id"] for d in docs]
        marks = ",".join("?" * len(doc_ids))
        for r in conn.execute(
            f"SELECT file_id, vec FROM chunks WHERE file_id IN ({marks}) AND vec IS NOT NULL ORDER BY file_id, seq",
            doc_ids,
        ).fetchall():
            lst = doc_vec_blobs.setdefault(r["file_id"], [])
            if len(lst) < 4:
                lst.append(r["vec"])
    return collections, col_files, fact_rows, docs, links, manual_links, file_tags_rows, doc_vec_blobs


def _add_fact_semantic_edges(active_facts, fact_vecs, add_edge):
    """Fact ↔ Fact 跨主题语义/关键词自动连线（每节点 Top-2）。"""
    fact_sem_deg = {}
    vec_fact_ids = set()
    if active_facts and fact_vecs:
        try:
            import numpy as np
            raw_vecs = []
            for f in active_facts:
                blob = fact_vecs.get(f["fid"])
                if not blob:
                    continue
                v = np.frombuffer(blob, dtype=np.float32)
                if v.size > 0:
                    raw_vecs.append((f, v))
            aligned, sims = _cosine_matrix(raw_vecs)
            if sims is not None:
                vec_fact_ids = {f["fid"] for f in aligned}
                for i, fi in enumerate(aligned):
                    if fact_sem_deg.get(fi["fid"], 0) >= 2:
                        continue
                    cands = [
                        (float(sims[i, j]), fj["fid"])
                        for j, fj in enumerate(aligned)
                        if i != j and fi["topic"] != fj["topic"] and float(sims[i, j]) >= 0.56
                    ]
                    cands.sort(key=lambda x: -x[0])
                    for sc, tid in cands:
                        if fact_sem_deg.get(fi["fid"], 0) >= 2:
                            break
                        if fact_sem_deg.get(tid, 0) >= 3:
                            continue
                        if add_edge(fi["fid"], tid, "semantic", strength=round(sc, 3)):
                            fact_sem_deg[fi["fid"]] = fact_sem_deg.get(fi["fid"], 0) + 1
                            fact_sem_deg[tid] = fact_sem_deg.get(tid, 0) + 1
        except Exception:
            pass

    # 无向量（或零模型）降级：基于中文 2-gram / 实体词重合建立跨主题 semantic 边
    kw_facts = [f for f in active_facts if f["fid"] not in vec_fact_ids]
    if len(kw_facts) >= 2:
        kw_fn = resolve_symbol(_extract_graph_keywords, _ORIG_EXTRACT_KW, "_extract_graph_keywords")
        kw_map = {
            f["fid"]: kw_fn(f"{f.get('topic', '')} {f.get('text', '')} {f.get('quote', '')}")
            for f in kw_facts
        }
        for i, fi in enumerate(kw_facts):
            fid_i = fi["fid"]
            if fact_sem_deg.get(fid_i, 0) >= 2:
                continue
            kws_i = kw_map[fid_i]
            if not kws_i:
                continue
            cands = []
            for j, fj in enumerate(kw_facts):
                if i == j or fi["topic"] == fj["topic"]:
                    continue
                fid_j = fj["fid"]
                kws_j = kw_map[fid_j]
                if not kws_j:
                    continue
                inter = kws_i & kws_j
                if not inter:
                    continue
                has_strong_en = any(len(w) >= 3 and w.isascii() for w in inter)
                if len(inter) >= 2 or has_strong_en:
                    union_len = len(kws_i | kws_j) or 1
                    overlap = len(inter) / min(len(kws_i), len(kws_j))
                    score = len(inter) * 0.35 + (len(inter) / union_len) * 0.65 + overlap * 0.25
                    cands.append((score, fid_j))
            cands.sort(key=lambda x: -x[0])
            for sc, tid in cands:
                if fact_sem_deg.get(fid_i, 0) >= 2:
                    break
                if fact_sem_deg.get(tid, 0) >= 3:
                    continue
                if add_edge(fid_i, tid, "semantic", strength=round(min(0.95, sc), 3)):
                    fact_sem_deg[fid_i] = fact_sem_deg.get(fid_i, 0) + 1
                    fact_sem_deg[tid] = fact_sem_deg.get(tid, 0) + 1


def _add_doc_auto_edges(docs, doc_by_norm, doc_id_by_file_id, file_tags_rows,
                        doc_vec_blobs, seen_pairs, add_edge):
    """Doc ↔ Doc 自动脉络（每文档最多 2 条：标签共现 -> 块向量语义 -> 同父目录兜底）。"""
    doc_auto_deg = {}

    def _link_doc(u, v, kind, **extra):
        if doc_auto_deg.get(u, 0) >= 2 or doc_auto_deg.get(v, 0) >= 2:
            return False
        if add_edge(u, v, kind, **extra):
            doc_auto_deg[u] = doc_auto_deg.get(u, 0) + 1
            doc_auto_deg[v] = doc_auto_deg.get(v, 0) + 1
            return True
        return False

    # 7a) 共享标签（file_tags）
    tag_docs = {}
    for r in file_tags_rows:
        did = doc_by_norm.get(norm_path_key(r["path"]))
        if did:
            tag_docs.setdefault(r["tag_id"], []).append(did)
    for dids in tag_docs.values():
        uniq = list(dict.fromkeys(dids))
        if len(uniq) < 2:
            continue
        for idx in range(len(uniq) - 1):
            _link_doc(uniq[idx], uniq[idx + 1], "cooccur")
        if len(uniq) >= 3:
            _link_doc(uniq[0], uniq[-1], "cooccur")

    # 7b) 已有块向量余弦相似（Top-1, cos >= 0.62）
    if len(doc_vec_blobs) >= 2:
        try:
            import numpy as np
            doc_means = []
            for fid_num, blobs in doc_vec_blobs.items():
                did = doc_id_by_file_id.get(fid_num)
                if not did:
                    continue
                arrs = [np.frombuffer(b, dtype=np.float32) for b in blobs if b]
                arrs = [a for a in arrs if a.size > 0]
                if not arrs:
                    continue
                d0 = arrs[0].size
                arrs = [a for a in arrs if a.size == d0]
                mean_v = np.mean(np.stack(arrs), axis=0)
                if float(np.linalg.norm(mean_v)) > 1e-8:
                    doc_means.append((did, mean_v))
            aligned_d, dsims = _cosine_matrix(doc_means)
            if dsims is not None:
                for i, did_i in enumerate(aligned_d):
                    if doc_auto_deg.get(did_i, 0) >= 2:
                        continue
                    best_sc, best_j = -1.0, -1
                    for j, did_j in enumerate(aligned_d):
                        if i == j or _pair_key(did_i, did_j) in seen_pairs:
                            continue
                        sc = float(dsims[i, j])
                        if sc >= 0.62 and sc > best_sc and doc_auto_deg.get(did_j, 0) < 2:
                            best_sc, best_j = sc, j
                    if best_j >= 0:
                        _link_doc(did_i, aligned_d[best_j], "semantic", strength=round(best_sc, 3))
        except Exception:
            pass

    # 7c) 同父目录兜底（仅对目前 doc-doc 边为 0 的文档补充相邻连线）
    by_parent = {}
    for d in docs:
        parent = norm_path_key(os.path.dirname(os.path.abspath(d["path"])))
        by_parent.setdefault(parent, []).append(f"doc:{d['id']}")
    for dids in by_parent.values():
        n_dir = len(dids)
        if n_dir < 2:
            continue
        for idx, u in enumerate(dids):
            if doc_auto_deg.get(u, 0) > 0:
                continue
            for offset in range(1, n_dir):
                nxt = dids[(idx + offset) % n_dir]
                if u != nxt and _pair_key(u, nxt) not in seen_pairs and _link_doc(u, nxt, "cooccur"):
                    break


def _add_cooccur_bridges(active_facts, hub_doc_paths, add_edge):
    """跨主题共现桥接：同源文档不同主题 facts 桥接 + 共享源文档的不同 Hub 间桥接。"""
    facts_by_src = {}
    for f in active_facts:
        if f.get("src_path"):
            facts_by_src.setdefault(norm_path_key(f["src_path"]), []).append(f)
    for flist in facts_by_src.values():
        rep_by_topic = {}
        for f in flist:
            rep_by_topic.setdefault(f["topic"], f["fid"])
        reps = list(rep_by_topic.values())
        if len(reps) >= 2:
            for idx in range(len(reps) - 1):
                add_edge(reps[idx], reps[idx + 1], "cooccur")
            if len(reps) >= 3:
                add_edge(reps[0], reps[-1], "cooccur")

    hub_ids = list(hub_doc_paths.keys())
    if len(hub_ids) >= 2:
        hub_pairs = []
        for i, hi in enumerate(hub_ids):
            pi = hub_doc_paths[hi]
            for j in range(i + 1, len(hub_ids)):
                hj = hub_ids[j]
                shared = len(pi & hub_doc_paths[hj])
                if shared > 0:
                    hub_pairs.append((shared, hi, hj))
        hub_pairs.sort(key=lambda x: -x[0])
        hub_bridge_deg = {}
        for _, hi, hj in hub_pairs:
            if hub_bridge_deg.get(hi, 0) >= 3 or hub_bridge_deg.get(hj, 0) >= 3:
                continue
            if add_edge(hi, hj, "cooccur"):
                hub_bridge_deg[hi] = hub_bridge_deg.get(hi, 0) + 1
                hub_bridge_deg[hj] = hub_bridge_deg.get(hj, 0) + 1


def build_graph(scope=None, limit_docs=60):
    """生成知识星图数据：nodes(hub/doc/fact) + edges(contains/source/wikilink/manual/semantic/cooccur/supersede) + stats。

    零额外 LLM / Embedder 网络请求，毫秒级编织跨主题语义、文档标签/向量与手动连线网络。
    """
    conn = get_db(db).get_conn()
    try:
        (collections, col_files, fact_rows, docs,
         links, manual_links, file_tags_rows, doc_vec_blobs) = _load_graph_snapshot(conn, limit_docs)
    finally:
        conn.close()

    to_dict = resolve_symbol(_fact_to_dict, _ORIG_FACT_TO_DICT, "_fact_to_dict")
    fact_vecs, facts = {}, []
    for r in fact_rows:
        if r["vec"] is not None:
            fact_vecs[r["fid"]] = r["vec"]
        facts.append(to_dict(r))

    nodes, edges = [], []
    seen_nodes, seen_pairs, edge_idx_by_pair = set(), set(), {}

    def _add_node(nid, **kw):
        if nid not in seen_nodes:
            seen_nodes.add(nid)
            nodes.append({"id": nid, **kw})

    def _add_edge(u, v, kind, force=False, **extra):
        if not u or not v or u == v or u not in seen_nodes or v not in seen_nodes:
            return False
        pk = _pair_key(u, v)
        edge = {"source": u, "target": v, "kind": kind}
        if extra:
            edge.update(extra)
        if pk in seen_pairs:
            if not force:
                return False
            idx = edge_idx_by_pair.get(pk)
            if idx is not None:
                edges[idx] = edge
                return True
        seen_pairs.add(pk)
        edge_idx_by_pair[pk] = len(edges)
        edges.append(edge)
        return True

    # 1. Hub 节点：专题笔记本 + 知识卡 topic
    for c in collections:
        _add_node(f"hub:col:{c['id']}", kind="hub", label=c["name"],
                  topic=c["name"], color=c.get("color") or "")
    for tp in sorted({f["topic"] for f in facts if f.get("topic")}):
        _add_node(f"hub:topic:{tp}", kind="hub", label=tp, topic=tp)

    # 2. 文档节点与专题包含边
    doc_by_norm, doc_id_by_file_id, hub_doc_paths = {}, {}, {}
    for d in docs:
        did = f"doc:{d['id']}"
        doc_by_norm[norm_path_key(d["path"])] = did
        doc_id_by_file_id[d["id"]] = did
        _add_node(did, kind="doc", label=os.path.basename(d["path"]), path=d["path"], status=d["status"])

    for cf in col_files:
        np_ = norm_path_key(cf["path"])
        did = doc_by_norm.get(np_)
        hid = f"hub:col:{cf['collection_id']}"
        if did and hid in seen_nodes:
            _add_edge(hid, did, "contains")
            hub_doc_paths.setdefault(hid, set()).add(np_)

    # 3. 知识卡节点与包含/溯源/替代边
    active_facts = []
    for f in facts:
        _add_node(
            f["fid"], kind="fact", label=f["text"][:36], text=f["text"], topic=f["topic"],
            tier=f["tier"], pinned=f["pinned"], state=f["state"], quote=f["quote"],
            src_path=f["src_path"], locator=f["locator"], superseded_by=f["superseded_by"],
            mentions=f["mentions"], created_at=f["created_at"], updated_at=f["updated_at"],
        )
        if f.get("state") == "active":
            active_facts.append(f)

    for f in facts:
        fid, hid = f["fid"], f"hub:topic:{f['topic']}"
        _add_edge(hid, fid, "contains")
        if f.get("src_path"):
            np_ = norm_path_key(f["src_path"])
            if f.get("state") == "active" and hid in seen_nodes:
                hub_doc_paths.setdefault(hid, set()).add(np_)
            did = doc_by_norm.get(np_)
            if did:
                _add_edge(fid, did, "source")
        if f.get("superseded_by"):
            _add_edge(fid, f["superseded_by"], "supersede")

    # 4. 显式 Obsidian 双链边
    for lk in links:
        sid = doc_by_norm.get(norm_path_key(lk["src_path"]))
        did = doc_by_norm.get(norm_path_key(lk["dst_path"])) if lk.get("dst_path") else None
        if sid and did and sid != did:
            _add_edge(sid, did, "wikilink")

    # 5. 用户手动连线（kb_manual_links）——最高视觉优先级
    seen_manual, manual_count = set(), 0
    for ml in manual_links:
        u, v = ml["src_id"], ml["dst_id"]
        if u not in seen_nodes or v not in seen_nodes or u == v:
            continue
        pk = _pair_key(u, v)
        if pk in seen_manual:
            continue
        seen_manual.add(pk)
        if _add_edge(u, v, "manual", force=True, label=ml.get("label") or ""):
            manual_count += 1

    # 6~8. 语义边、文档自动脉络与跨主题共现桥接
    _add_fact_semantic_edges(active_facts, fact_vecs, _add_edge)
    _add_doc_auto_edges(docs, doc_by_norm, doc_id_by_file_id, file_tags_rows,
                        doc_vec_blobs, seen_pairs, _add_edge)
    _add_cooccur_bridges(active_facts, hub_doc_paths, _add_edge)

    doc_stats = resolve_symbol(doctor, _ORIG_DOCTOR, "doctor")()
    return {
        "ok": True, "nodes": nodes, "edges": edges, "doctor": doc_stats,
        "stats": {
            "docs": len(docs), "hubs": sum(1 for n in nodes if n["kind"] == "hub"),
            "active": doc_stats["active"], "pinned": doc_stats["pinned"],
            "superseded": doc_stats["superseded"], "dead": doc_stats["dead"],
            "links": len(links), "manual_links": manual_count,
        },
    }


_ORIG_FACT_TO_DICT = _fact_to_dict
_ORIG_EXTRACT_KW = _extract_graph_keywords
_ORIG_DOCTOR = doctor
