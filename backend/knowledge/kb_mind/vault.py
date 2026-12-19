"""Vault 目录树、索引状态、分块与大纲检视及跨格式关联文档。"""
import os

from backend import db
from backend.knowledge import parsers
from ._shared import get_db, get_parsers, norm_path_key


def kb_tree(folder_id=None, collection_id=None, tag_ids=None):
    """返回知识库树形与文件索引状态（ok / parse_failed / unindexed），带标签与分块数。"""
    conn = get_db(db).get_conn()
    try:
        sql_folders = "SELECT id, path, last_index_at, COALESCE(source,'manual') AS source FROM kb_folders"
        fargs = ()
        if folder_id:
            sql_folders += " WHERE id=?"
            fargs = (int(folder_id),)
        sql_folders += " ORDER BY id"
        folders = [dict(r) for r in conn.execute(sql_folders, fargs).fetchall()]

        col_paths = None
        if collection_id:
            col_paths = {
                norm_path_key(r["path"])
                for r in conn.execute(
                    "SELECT path FROM kb_collection_files WHERE collection_id=?",
                    (int(collection_id),),
                ).fetchall()
            }

        tag_paths = None
        if tag_ids:
            tids = [int(x) for x in tag_ids if str(x).isdigit()]
            if tids:
                marks = ",".join("?" * len(tids))
                tag_paths = {
                    norm_path_key(r["path"])
                    for r in conn.execute(
                        f"SELECT DISTINCT path FROM file_tags WHERE tag_id IN ({marks})", tids
                    ).fetchall()
                }
            else:
                tag_paths = set()

        # 一次性预加载 tags、chunk 统计与知识卡计数避免 N+1 查询
        file_tags_map = {}
        for r in conn.execute(
            "SELECT ft.path, t.id, t.name FROM file_tags ft JOIN tags t ON t.id=ft.tag_id"
        ).fetchall():
            file_tags_map.setdefault(norm_path_key(r["path"]), []).append(
                {"id": r["id"], "name": r["name"]}
            )

        fact_cnt_map = {}
        for r in conn.execute(
            "SELECT src_path, COUNT(*) c FROM kb_facts WHERE state='active' AND src_path<>'' GROUP BY src_path"
        ).fetchall():
            fact_cnt_map[norm_path_key(r["src_path"])] = r["c"]

        out_folders = []
        for fld in folders:
            fid = fld["id"]
            froot = fld["path"]
            rows = conn.execute(
                "SELECT k.id, k.path, k.mtime, k.size, COALESCE(k.status,'ok') AS status, "
                "COALESCE(k.err,'') AS err, COALESCE(k.embed_model,'') AS embed_model, "
                "(SELECT COUNT(*) FROM chunks c WHERE c.file_id=k.id) AS n_chunks "
                "FROM kb_files k WHERE k.folder_id=? ORDER BY k.path",
                (fid,),
            ).fetchall()
            items = []
            for r in rows:
                p = r["path"]
                np_ = norm_path_key(p)
                if col_paths is not None and np_ not in col_paths:
                    continue
                if tag_paths is not None and np_ not in tag_paths:
                    continue
                try:
                    rel = os.path.relpath(p, froot)
                except ValueError:
                    rel = os.path.basename(p)
                items.append({
                    "id": r["id"],
                    "folder_id": fid,
                    "path": p,
                    "rel": rel,
                    "name": os.path.basename(p),
                    "ext": os.path.splitext(p)[1].lstrip(".").lower(),
                    "mtime": r["mtime"] or 0,
                    "size": r["size"] or 0,
                    "status": r["status"],
                    "err": r["err"],
                    "embed_model": r["embed_model"],
                    "n_chunks": r["n_chunks"],
                    "n_facts": fact_cnt_map.get(np_, 0),
                    "tags": file_tags_map.get(np_, []),
                })
            out_folders.append({
                "id": fid,
                "path": froot,
                "name": os.path.basename(froot.rstrip("\\/")) or froot,
                "source": fld["source"],
                "last_index_at": fld["last_index_at"],
                "n_files": len(items),
                "n_failed": sum(1 for x in items if x["status"] == "parse_failed"),
                "files": items,
            })
        return {"folders": out_folders}
    finally:
        conn.close()


def file_outline(path):
    """提取文档多级标题大纲（不存在或空路径返回空列表）。"""
    if not path:
        return []
    ap = os.path.abspath(path)
    return get_parsers(parsers).extract_outline(ap) if os.path.isfile(ap) else []


def file_chunks(path):
    """分块检视器：返回文件在知识库中的切块明细与目录大纲。"""
    ap = os.path.abspath(path)
    conn = get_db(db).get_conn()
    try:
        frow = conn.execute(
            "SELECT id, status, COALESCE(err,'') AS err, COALESCE(parse_ver,'') AS parse_ver, "
            "COALESCE(embed_model,'') AS embed_model FROM kb_files WHERE path=?",
            (ap,),
        ).fetchone()
        chunks = []
        if frow:
            crows = conn.execute(
                "SELECT id, seq, text, (vec IS NOT NULL) AS has_vec "
                "FROM chunks WHERE file_id=? ORDER BY seq",
                (frow["id"],),
            ).fetchall()
            chunks = [dict(r) for r in crows]
        outline = file_outline(ap)
        return {
            "ok": True,
            "path": ap,
            "indexed": frow is not None,
            "status": frow["status"] if frow else "unindexed",
            "err": frow["err"] if frow else "",
            "parse_ver": frow["parse_ver"] if frow else "",
            "embed_model": frow["embed_model"] if frow else "",
            "chunks": chunks,
            "outline": outline,
        }
    finally:
        conn.close()


def related_docs(path, limit=8):
    """获取某文档的：出链、反向链接、跨格式语义关联文档与关联知识卡。"""
    ap = os.path.abspath(path)
    db_mod = get_db(db)
    conn = db_mod.get_conn()
    try:
        outlinks = [
            {"target": r["dst_target"], "path": r["dst_path"], "link_type": r["link_type"]}
            for r in conn.execute(
                "SELECT dst_target, dst_path, link_type FROM kb_links WHERE src_path=?", (ap,)
            ).fetchall()
        ]
        backlinks = [
            {"path": r["src_path"], "name": os.path.basename(r["src_path"]), "link_type": r["link_type"]}
            for r in conn.execute(
                "SELECT DISTINCT src_path, link_type FROM kb_links WHERE dst_path=? AND src_path<>?",
                (ap, ap),
            ).fetchall()
        ]
        facts = [
            {"fid": r["fid"], "topic": r["topic"], "tier": r["tier"],
             "text": r["text"], "locator": r["locator"], "pinned": bool(r["pinned"])}
            for r in conn.execute(
                "SELECT fid, topic, tier, text, locator, pinned FROM kb_facts "
                "WHERE state='active' AND src_path=? ORDER BY pinned DESC, id DESC LIMIT 20",
                (ap,),
            ).fetchall()
        ]
        # 语义相似文档（用本文件 chunks 已有向量求平均，不额外触发模型网络请求）
        frow = conn.execute("SELECT id FROM kb_files WHERE path=?", (ap,)).fetchone()
        vec_blobs = []
        if frow:
            vec_blobs = [
                r["vec"]
                for r in conn.execute(
                    "SELECT vec FROM chunks WHERE file_id=? AND vec IS NOT NULL LIMIT 16",
                    (frow["id"],),
                ).fetchall()
            ]
    finally:
        conn.close()

    semantic = []
    if vec_blobs:
        try:
            import numpy as np
            vecs = []
            dim = None
            for b in vec_blobs:
                v = np.frombuffer(b, dtype=np.float32)
                if v.size == 0:
                    continue
                if dim is None:
                    dim = v.size
                if v.size == dim:
                    vecs.append(v)
            if vecs:
                mean_v = np.mean(np.stack(vecs), axis=0)
                hits = db_mod.vec_index.search(mean_v, k=40)
                if hits:
                    rows = db_mod.search_chunks_by_ids([cid for cid, _ in hits])
                    doc_scores = {}
                    for cid, sc in hits:
                        r = rows.get(cid)
                        if not r:
                            continue
                        fp = r["file_path"]
                        if norm_path_key(fp) == norm_path_key(ap):
                            continue
                        if fp not in doc_scores or sc > doc_scores[fp]["score"]:
                            doc_scores[fp] = {
                                "path": fp,
                                "name": os.path.basename(fp),
                                "score": round(float(sc), 4),
                                "snippet": (r["text"] or "")[:140],
                            }
                    semantic = sorted(doc_scores.values(), key=lambda x: -x["score"])[:limit]
        except Exception:
            semantic = []

    if not semantic:
        # 降级：用文件名去扩展名走 chunk_fts 关联同主题文档
        stem = os.path.splitext(os.path.basename(ap))[0]
        if len(stem) >= 2:
            cids = db_mod.chunk_fts_search(stem, k=20)
            if cids:
                rows = db_mod.search_chunks_by_ids(cids)
                seen = {norm_path_key(ap)}
                for cid in cids:
                    r = rows.get(cid)
                    if not r:
                        continue
                    fp = r["file_path"]
                    nf = norm_path_key(fp)
                    if nf in seen:
                        continue
                    seen.add(nf)
                    semantic.append({
                        "path": fp,
                        "name": os.path.basename(fp),
                        "score": 0.0,
                        "snippet": (r["text"] or "")[:140],
                    })
                    if len(semantic) >= limit:
                        break

    return {
        "ok": True,
        "path": ap,
        "outlinks": outlinks,
        "backlinks": backlinks,
        "semantic": semantic,
        "facts": facts,
    }


def sample_scope_docs(scope=None, limit_docs=10, max_chars=8000):
    """按作用域采样已索引文档的前 2 个分块，供知识提炼与概览分析复用。"""
    db_mod = get_db(db)
    allowed = db_mod.chunk_ids_in_scope(scope)
    conn = db_mod.get_conn()
    try:
        if allowed is not None:
            if not allowed:
                return None, None, "当前选定范围内没有已索引的文档，请先勾选或索引文档"
            id_list = sorted(allowed)[:400]
            marks = ",".join("?" * len(id_list))
            rows = conn.execute(
                f"SELECT c.id, c.seq, c.text, k.path AS file_path FROM chunks c "
                f"JOIN kb_files k ON k.id=c.file_id WHERE c.id IN ({marks}) "
                f"ORDER BY k.id DESC, c.seq ASC",
                id_list,
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT c.id, c.seq, c.text, k.path AS file_path FROM chunks c "
                "JOIN kb_files k ON k.id=c.file_id WHERE k.status='ok' "
                "ORDER BY k.id DESC, c.seq ASC LIMIT 200"
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        return None, None, "知识库中还没有已索引的文档内容，请先添加并索引文件夹"

    by_doc, doc_order = {}, []
    for r in rows:
        fp = r["file_path"]
        if fp not in by_doc:
            if len(doc_order) >= int(limit_docs):
                continue
            by_doc[fp] = []
            doc_order.append(fp)
        if len(by_doc[fp]) < 2:
            by_doc[fp].append(r["text"] or "")

    srcs, blocks, total_chars = [], [], 0
    for idx, fp in enumerate(doc_order, 1):
        body = "\n".join(by_doc[fp])[:1100]
        if total_chars + len(body) > max_chars and blocks:
            break
        total_chars += len(body)
        srcs.append({"index": idx, "file": fp, "locator": "", "snippet": body[:240], "body": body})
        blocks.append(f"[{idx}] {os.path.basename(fp)}\n{body}")
    return srcs, blocks, None
