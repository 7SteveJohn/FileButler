"""知识库 2.0 识海内核：专题笔记本 · Obsidian 双链与语义反链 · 知识卡事件流 · 影子队列 · 知识星图。

设计原则：
1. 面向所有公开分发用户，零外部依赖、零本机硬编码路径。
2. 无 AI 模型（未装 Ollama 且无云端 API）时，所有组织、笔记、双链、手动知识卡、
   FTS 检索、星图浏览、台账管理与导出全部 100% 可用；接入模型后自动解锁语义关联、
   向量检索与影子队列自动提炼。
3. 事件溯源（kb_fact_events）：知识卡的增/改/钉/档位/替代/作废/恢复均记入事件流，
   原位改字永久保真逐字出处（quote + src_path + locator）。
"""
import json
import os
import re
import time

from backend import db
from backend import llm
from backend.knowledge import parsers

FACT_TIERS = ("core", "note", "temp")
SHADOW_ACTIONS = ("ADD", "UPDATE", "SUPERSEDE")

_EXTRACT_FORMAT = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "topic": {"type": "string"},
            "tier": {"type": "string", "enum": list(FACT_TIERS)},
            "text": {"type": "string"},
            "quote": {"type": "string"},
            "source_index": {"type": "integer"},
        },
        "required": ["topic", "tier", "text", "quote", "source_index"],
    },
}


def _vec_bytes(vec):
    if vec is None:
        return None
    import numpy as np
    return np.asarray(vec, dtype=np.float32).tobytes()


def _try_embed_one(text):
    """模型就绪时算向量（在 DB 写事务之外调用），不可用或异常返回 None。"""
    if not text or not llm.embed_available():
        return None
    try:
        return llm.get_embed_client().embed_one(text)
    except Exception:
        return None


# ==============================================================================
# 1. 专题笔记本（Collections，不移动原文件）
# ==============================================================================

def list_collections():
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT c.id, c.name, c.description, c.color, c.created_at, "
            "(SELECT COUNT(*) FROM kb_collection_files cf WHERE cf.collection_id=c.id) AS n_files "
            "FROM kb_collections c ORDER BY c.id DESC"
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            frows = conn.execute(
                "SELECT path FROM kb_collection_files WHERE collection_id=? ORDER BY added_at DESC",
                (r["id"],),
            ).fetchall()
            d["paths"] = [fr["path"] for fr in frows]
            out.append(d)
        return out
    finally:
        conn.close()


def create_collection(name, description="", color="#0a7d54", paths=None):
    nm = (name or "").strip()[:60]
    if not nm:
        return {"ok": False, "error": "专题名称不能为空"}
    now = time.time()
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO kb_collections(name, description, color, created_at) "
            "VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
            "description=excluded.description, color=excluded.color",
            (nm, (description or "").strip()[:200], (color or "#0a7d54").strip()[:20], now),
        )
        row = conn.execute("SELECT id, name, description, color, created_at FROM kb_collections WHERE name=?",
                           (nm,)).fetchone()
        cid = row["id"] if row else cur.lastrowid
        if paths:
            conn.executemany(
                "INSERT OR IGNORE INTO kb_collection_files(collection_id, path, added_at) VALUES(?,?,?)",
                [(cid, os.path.abspath(p), now) for p in paths if str(p).strip()],
            )
        conn.commit()
        return {"ok": True, "collection": dict(row) if row else {"id": cid, "name": nm}}
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}
    finally:
        conn.close()


def delete_collection(collection_id):
    cid = int(collection_id)
    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM kb_collection_files WHERE collection_id=?", (cid,))
        conn.execute("DELETE FROM kb_collections WHERE id=?", (cid,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def set_collection_files(collection_id, paths, mode="replace"):
    """设置/追加/移除专题关联文件。mode: replace | add | remove。"""
    cid = int(collection_id)
    now = time.time()
    clean = [os.path.abspath(str(p)) for p in (paths or []) if str(p).strip()]
    conn = db.get_conn()
    try:
        exists = conn.execute("SELECT 1 FROM kb_collections WHERE id=?", (cid,)).fetchone()
        if not exists:
            return {"ok": False, "error": "专题不存在"}
        if mode == "replace":
            conn.execute("DELETE FROM kb_collection_files WHERE collection_id=?", (cid,))
            if clean:
                conn.executemany(
                    "INSERT OR IGNORE INTO kb_collection_files(collection_id, path, added_at) VALUES(?,?,?)",
                    [(cid, p, now) for p in clean],
                )
        elif mode == "add":
            if clean:
                conn.executemany(
                    "INSERT OR IGNORE INTO kb_collection_files(collection_id, path, added_at) VALUES(?,?,?)",
                    [(cid, p, now) for p in clean],
                )
        elif mode == "remove":
            if clean:
                conn.executemany(
                    "DELETE FROM kb_collection_files WHERE collection_id=? AND path=?",
                    [(cid, p) for p in clean],
                )
        else:
            return {"ok": False, "error": "无效操作模式"}
        conn.commit()
        n = conn.execute("SELECT COUNT(*) c FROM kb_collection_files WHERE collection_id=?", (cid,)).fetchone()["c"]
        return {"ok": True, "n_files": n}
    finally:
        conn.close()


# ==============================================================================
# 2. Vault 目录树、状态与分块检视
# ==============================================================================

def kb_tree(folder_id=None, collection_id=None, tag_ids=None):
    """返回知识库树形与文件索引状态（ok / parse_failed / unindexed），带标签与分块数。"""
    conn = db.get_conn()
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
                os.path.normcase(r["path"])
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
                    os.path.normcase(r["path"])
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
            file_tags_map.setdefault(os.path.normcase(r["path"]), []).append(
                {"id": r["id"], "name": r["name"]}
            )

        fact_cnt_map = {}
        for r in conn.execute(
            "SELECT src_path, COUNT(*) c FROM kb_facts WHERE state='active' AND src_path<>'' GROUP BY src_path"
        ).fetchall():
            fact_cnt_map[os.path.normcase(r["src_path"])] = r["c"]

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
                np_ = os.path.normcase(p)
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


def file_chunks(path):
    """分块检视器：返回文件在知识库中的切块明细与目录大纲。"""
    ap = os.path.abspath(path)
    conn = db.get_conn()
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
        outline = parsers.extract_outline(ap) if os.path.isfile(ap) else []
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


# ==============================================================================
# 3. Obsidian 元数据、双链与跨格式语义关联
# ==============================================================================

def _resolve_link_target(conn, src_path, target):
    """把 [[目标]] 或相对路径解析为库内真实文档路径，找不到返回空串。"""
    t = (target or "").strip().replace("/", os.sep)
    if not t:
        return ""
    # 1) 相对路径优先
    base_dir = os.path.dirname(os.path.abspath(src_path))
    cand = os.path.normcase(os.path.abspath(os.path.join(base_dir, t)))
    cands = [cand]
    if not os.path.splitext(cand)[1]:
        cands.append(cand + ".md")
    rows = conn.execute("SELECT path FROM kb_files").fetchall()
    by_norm = {os.path.normcase(r["path"]): r["path"] for r in rows}
    for c in cands:
        if c in by_norm:
            return by_norm[c]
    # 2) 文件名或去扩展名 stem 匹配（Obsidian 默认 [[笔记名]] 语义）
    t_low = os.path.basename(t).lower()
    t_stem = os.path.splitext(t_low)[0]
    for r in rows:
        bn = os.path.basename(r["path"]).lower()
        if bn == t_low or os.path.splitext(bn)[0] == t_stem:
            return r["path"]
    return ""


def sync_md_metadata(path, raw_text=None):
    """解析 .md 文档的 Frontmatter / #tags / [[wikilink]] 并写入 kb_links 与标签表。"""
    ap = os.path.abspath(path)
    ext = os.path.splitext(ap)[1].lstrip(".").lower()
    if ext not in ("md", "markdown"):
        return {"tags": [], "links": []}
    if raw_text is None:
        if not os.path.isfile(ap):
            return {"tags": [], "links": []}
        raw_text = parsers._read_decoded(ap)
    meta = parsers.extract_md_meta(raw_text)
    conn = db.get_conn()
    try:
        # 1) 更新出链
        conn.execute("DELETE FROM kb_links WHERE src_path=?", (ap,))
        for lk in meta["links"]:
            dst = _resolve_link_target(conn, ap, lk["target"])
            conn.execute(
                "INSERT INTO kb_links(src_path, dst_target, dst_path, link_type) VALUES(?,?,?,?)",
                (ap, lk["target"], dst, lk["kind"]),
            )
        # 2) 回填之前指向本文件的悬空双链
        stem = os.path.splitext(os.path.basename(ap))[0].lower()
        bname = os.path.basename(ap).lower()
        for r in conn.execute("SELECT id, dst_target FROM kb_links WHERE dst_path=''").fetchall():
            dt = os.path.basename((r["dst_target"] or "").replace("/", os.sep)).lower()
            if dt == bname or os.path.splitext(dt)[0] == stem:
                conn.execute("UPDATE kb_links SET dst_path=? WHERE id=?", (ap, r["id"]))
        # 3) 合并 Frontmatter / #tags 到标签表（仅追加不覆盖手打标签）
        for tag_name in meta["tags"]:
            conn.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (tag_name,))
            trow = conn.execute("SELECT id FROM tags WHERE name=?", (tag_name,)).fetchone()
            if trow:
                conn.execute(
                    "INSERT OR IGNORE INTO file_tags(path, tag_id) VALUES(?,?)",
                    (ap, trow["id"]),
                )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    return meta


def related_docs(path, limit=8):
    """获取某文档的：出链、反向链接、跨格式语义关联文档与关联知识卡。"""
    ap = os.path.abspath(path)
    conn = db.get_conn()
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
                hits = db.vec_index.search(mean_v, k=40)
                if hits:
                    rows = db.search_chunks_by_ids([cid for cid, _ in hits])
                    doc_scores = {}
                    for cid, sc in hits:
                        r = rows.get(cid)
                        if not r:
                            continue
                        fp = r["file_path"]
                        if os.path.normcase(fp) == os.path.normcase(ap):
                            continue
                        if fp not in doc_scores or sc > doc_scores[fp]["score"]:
                            doc_scores[fp] = {"path": fp, "name": os.path.basename(fp),
                                              "score": round(float(sc), 4),
                                              "snippet": (r["text"] or "")[:140]}
                    semantic = sorted(doc_scores.values(), key=lambda x: -x["score"])[:limit]
        except Exception:
            semantic = []

    if not semantic:
        # 降级：用文件名去扩展名走 chunk_fts 关联同主题文档
        stem = os.path.splitext(os.path.basename(ap))[0]
        if len(stem) >= 2:
            cids = db.chunk_fts_search(stem, k=20)
            if cids:
                rows = db.search_chunks_by_ids(cids)
                seen = {os.path.normcase(ap)}
                for cid in cids:
                    r = rows.get(cid)
                    if not r:
                        continue
                    fp = r["file_path"]
                    nf = os.path.normcase(fp)
                    if nf in seen:
                        continue
                    seen.add(nf)
                    semantic.append({"path": fp, "name": os.path.basename(fp),
                                     "score": 0.0, "snippet": (r["text"] or "")[:140]})
                    if len(semantic) >= limit:
                        break

    return {"ok": True, "path": ap, "outlinks": outlinks, "backlinks": backlinks,
            "semantic": semantic, "facts": facts}


# ==============================================================================
# 4. 知识卡事件流（Event Sourcing + 原位改字 + 出处保真 + 替代溯源）
# ==============================================================================

def _next_fid(conn, now=None):
    t = time.localtime(now or time.time())
    day = f"kb-{t.tm_year:04d}{t.tm_mon:02d}{t.tm_mday:02d}"
    rows = conn.execute("SELECT fid FROM kb_facts WHERE fid LIKE ?", (day + "-%",)).fetchall()
    max_seq = 0
    for r in rows:
        tail = r["fid"].rsplit("-", 1)[-1]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{day}-{max_seq + 1:03d}"


def _fact_to_dict(r):
    d = dict(r)
    d.pop("vec", None)
    d.pop("btext", None)
    d["pinned"] = bool(d.get("pinned"))
    return d


def add_fact(text, topic="通用", tier="note", quote="", src_path="", locator="",
             pinned=False, supersede_fid=""):
    txt = (text or "").strip()
    if len(txt) < 2 or len(txt) > 1000:
        return {"ok": False, "error": "知识内容长度需在 2~1000 字之间"}
    tp = (topic or "通用").strip()[:40] or "通用"
    tr = tier if tier in FACT_TIERS else "note"
    qt = (quote or "").strip()[:500]
    sp = os.path.abspath(src_path) if (src_path or "").strip() else ""
    loc = (locator or "").strip()[:80]
    sup = (supersede_fid or "").strip()
    now = time.time()

    vec = _try_embed_one(f"{tp} · {txt}")
    blob = _vec_bytes(vec)

    conn = db.get_conn()
    try:
        fid = _next_fid(conn, now)
        btext = db.chunk_btext(f"{tp} {txt} {qt}")
        conn.execute(
            "INSERT INTO kb_facts(fid, topic, tier, text, btext, quote, src_path, locator, "
            "pinned, state, superseded_by, mentions, created_at, updated_at, vec) "
            "VALUES(?,?,?,?,?,?,?,?,?,'active','',1,?,?,?)",
            (fid, tp, tr, txt, btext, qt, sp, loc, 1 if pinned else 0, now, now, blob),
        )
        conn.execute(
            "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)",
            (fid, "add", json.dumps({"topic": tp, "tier": tr, "text": txt,
                                     "quote": qt, "src_path": sp, "locator": loc,
                                     "pinned": bool(pinned)}, ensure_ascii=False), now),
        )
        superseded_old = None
        if sup:
            old = conn.execute("SELECT fid, text FROM kb_facts WHERE fid=?", (sup,)).fetchone()
            if old:
                conn.execute(
                    "UPDATE kb_facts SET state='superseded', superseded_by=?, pinned=0, updated_at=? WHERE fid=?",
                    (fid, now, sup),
                )
                conn.execute(
                    "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)",
                    (sup, "supersede", json.dumps({"superseded_by": fid}, ensure_ascii=False), now),
                )
                superseded_old = dict(old)
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
    finally:
        conn.close()
    if blob is not None or superseded_old is not None:
        db.fact_vec_index.invalidate()
    return {"ok": True, "fact": _fact_to_dict(row), "superseded": superseded_old}


def edit_fact(fid, new_text, topic=None):
    """原位改字：永久保留 fid、最初出处 quote、src_path、locator、mentions 与 pinned。"""
    txt = (new_text or "").strip()
    if len(txt) < 2 or len(txt) > 1000:
        return {"ok": False, "error": "知识内容长度需在 2~1000 字之间"}
    now = time.time()
    conn = db.get_conn()
    try:
        old = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
        if not old:
            return {"ok": False, "error": "未找到该知识卡"}
        tp = (topic or old["topic"] or "通用").strip()[:40] or "通用"
        qt = old["quote"] or ""
    finally:
        conn.close()

    vec = _try_embed_one(f"{tp} · {txt}")
    blob = _vec_bytes(vec)
    btext = db.chunk_btext(f"{tp} {txt} {qt}")

    conn = db.get_conn()
    try:
        conn.execute(
            "UPDATE kb_facts SET text=?, btext=?, topic=?, updated_at=?, vec=? WHERE fid=?",
            (txt, btext, tp, now, blob, fid),
        )
        conn.execute(
            "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)",
            (fid, "edit", json.dumps({"text": txt, "topic": tp}, ensure_ascii=False), now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
    finally:
        conn.close()
    db.fact_vec_index.invalidate()
    return {"ok": True, "fact": _fact_to_dict(row)}


def pin_fact(fid, pinned=True):
    now = time.time()
    val = 1 if pinned else 0
    conn = db.get_conn()
    try:
        cur = conn.execute("UPDATE kb_facts SET pinned=?, updated_at=? WHERE fid=?", (val, now, fid))
        if cur.rowcount == 0:
            return {"ok": False, "error": "未找到该知识卡"}
        conn.execute(
            "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)",
            (fid, "pin", json.dumps({"pinned": bool(pinned)}), now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
        return {"ok": True, "fact": _fact_to_dict(row)}
    finally:
        conn.close()


def set_fact_tier(fid, tier):
    if tier not in FACT_TIERS:
        return {"ok": False, "error": "无效档位"}
    now = time.time()
    conn = db.get_conn()
    try:
        cur = conn.execute("UPDATE kb_facts SET tier=?, updated_at=? WHERE fid=?", (tier, now, fid))
        if cur.rowcount == 0:
            return {"ok": False, "error": "未找到该知识卡"}
        conn.execute(
            "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)",
            (fid, "tier", json.dumps({"tier": tier}), now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
        return {"ok": True, "fact": _fact_to_dict(row)}
    finally:
        conn.close()


def invalidate_fact(fid):
    now = time.time()
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "UPDATE kb_facts SET state='dead', pinned=0, updated_at=? WHERE fid=?", (now, fid))
        if cur.rowcount == 0:
            return {"ok": False, "error": "未找到该知识卡"}
        conn.execute(
            "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)",
            (fid, "invalidate", "{}", now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
    finally:
        conn.close()
    db.fact_vec_index.invalidate()
    return {"ok": True, "fact": _fact_to_dict(row)}


def restore_fact(fid):
    now = time.time()
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "UPDATE kb_facts SET state='active', superseded_by='', updated_at=? WHERE fid=?", (now, fid))
        if cur.rowcount == 0:
            return {"ok": False, "error": "未找到该知识卡"}
        conn.execute(
            "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)",
            (fid, "restore", "{}", now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
    finally:
        conn.close()
    db.fact_vec_index.invalidate()
    return {"ok": True, "fact": _fact_to_dict(row)}


def delete_fact_permanently(fid):
    """物理彻底删除单条文档知识卡及其事件流（绝不触碰硬盘原文件）。"""
    fid_s = str(fid).strip() if fid is not None else ""
    if not fid_s:
        return {"ok": False, "error": "未找到该知识卡"}
    conn = db.get_conn()
    try:
        cur = conn.execute("DELETE FROM kb_facts WHERE fid=?", (fid_s,))
        if cur.rowcount == 0:
            return {"ok": False, "error": "未找到该知识卡"}
        conn.execute("DELETE FROM kb_fact_events WHERE fid=?", (fid_s,))
        conn.execute("DELETE FROM kb_manual_links WHERE src_id=? OR dst_id=?", (fid_s, fid_s))
        conn.execute("UPDATE kb_facts SET superseded_by='' WHERE superseded_by=?", (fid_s,))
        conn.execute(
            "UPDATE kb_shadow SET target_fid='', action=CASE WHEN action='UPDATE' THEN 'ADD' ELSE action END "
            "WHERE target_fid=? AND status='pending'",
            (fid_s,),
        )
        db._check_kb_facts_fts_consistency(conn)
        conn.commit()
    finally:
        conn.close()
    db.fact_vec_index.invalidate()
    return {"ok": True, "fid": fid_s}


def purge_archived_facts():
    """批量物理清空所有非 active（已归档/已替代）知识卡及其事件流（绝不触碰硬盘原文件）。"""
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT fid FROM kb_facts WHERE state<>'active'").fetchall()
        fids = [r["fid"] for r in rows]
        if not fids:
            return {"ok": True, "deleted": 0}
        for i in range(0, len(fids), 400):
            batch = fids[i:i + 400]
            marks = ",".join("?" * len(batch))
            conn.execute(f"DELETE FROM kb_facts WHERE fid IN ({marks})", batch)
            conn.execute(f"DELETE FROM kb_fact_events WHERE fid IN ({marks})", batch)
            conn.execute(
                f"DELETE FROM kb_manual_links WHERE src_id IN ({marks}) OR dst_id IN ({marks})",
                batch + batch,
            )
            conn.execute(
                f"UPDATE kb_facts SET superseded_by='' WHERE superseded_by IN ({marks})",
                batch,
            )
            conn.execute(
                f"UPDATE kb_shadow SET target_fid='', action=CASE WHEN action='UPDATE' THEN 'ADD' ELSE action END "
                f"WHERE target_fid IN ({marks}) AND status='pending'",
                batch,
            )
        db._check_kb_facts_fts_consistency(conn)
        conn.commit()
    finally:
        conn.close()
    db.fact_vec_index.invalidate()
    return {"ok": True, "deleted": len(fids)}


def list_facts(topic=None, tier=None, state=None, query=None, limit=500):
    conds, params = [], []
    if topic:
        conds.append("topic=?")
        params.append(topic)
    if tier:
        conds.append("tier=?")
        params.append(tier)
    if state:
        conds.append("state=?")
        params.append(state)
    if (query or "").strip():
        q = f"%{query.strip()}%"
        conds.append("(text LIKE ? OR topic LIKE ? OR quote LIKE ? OR src_path LIKE ?)")
        params.extend([q, q, q, q])
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    conn = db.get_conn()
    try:
        rows = conn.execute(
            f"SELECT * FROM kb_facts{where} ORDER BY pinned DESC, updated_at DESC, id DESC LIMIT ?",
            [*params, int(limit)],
        ).fetchall()
        return [_fact_to_dict(r) for r in rows]
    finally:
        conn.close()


def search_facts(query, limit=6, include_pinned=True):
    """检索激活状态知识卡（向量 + kb_facts_fts 混合，无模型走 FTS/LIKE 降级），并置入 pinned 常驻卡。"""
    q = (query or "").strip()
    out_map = {}
    conn = db.get_conn()
    try:
        if include_pinned:
            for r in conn.execute(
                "SELECT * FROM kb_facts WHERE state='active' AND pinned=1 ORDER BY updated_at DESC LIMIT 8"
            ).fetchall():
                d = _fact_to_dict(r)
                d["reason"] = "pinned"
                out_map[d["fid"]] = d
        if q:
            # 1) 向量召回
            qv = _try_embed_one(q)
            if qv is not None:
                vhits = db.fact_vec_index.search(qv, k=limit)
                if vhits:
                    marks = ",".join("?" * len(vhits))
                    for r in conn.execute(
                        f"SELECT * FROM kb_facts WHERE id IN ({marks}) AND state='active'",
                        [i for i, _ in vhits],
                    ).fetchall():
                        d = _fact_to_dict(r)
                        d.setdefault("reason", "vector")
                        out_map.setdefault(d["fid"], d)
            # 2) FTS 召回（零模型也可用）
            expr = db.chunk_fts_expr(q)
            if expr:
                try:
                    frows = conn.execute(
                        "SELECT f.* FROM kb_facts_fts fts JOIN kb_facts f ON f.id=fts.rowid "
                        "WHERE kb_facts_fts MATCH ? AND f.state='active' ORDER BY rank LIMIT ?",
                        (expr, int(limit)),
                    ).fetchall()
                    for r in frows:
                        d = _fact_to_dict(r)
                        d.setdefault("reason", "fts")
                        out_map.setdefault(d["fid"], d)
                except Exception:
                    pass
    finally:
        conn.close()
    return list(out_map.values())[:max(limit, 8)]


def _replay_events(conn):
    """从 append-only 事件流 kb_fact_events 全量重放重建 kb_facts 与 FTS 索引。"""
    # 保留已有未变文本的向量缓存，避免无谓丢弃
    old_vecs = {}
    try:
        for r in conn.execute("SELECT fid, text, vec FROM kb_facts WHERE vec IS NOT NULL").fetchall():
            old_vecs[(r["fid"], r["text"])] = r["vec"]
    except Exception:
        old_vecs = {}

    events = conn.execute(
        "SELECT id, fid, kind, payload, ts FROM kb_fact_events ORDER BY id ASC"
    ).fetchall()
    conn.execute("DELETE FROM kb_facts")

    for ev in events:
        fid = ev["fid"]
        kind = ev["kind"]
        ts = ev["ts"]
        try:
            data = json.loads(ev["payload"] or "{}")
        except Exception:
            data = {}

        if kind == "add":
            tp = (data.get("topic") or "通用").strip()[:40] or "通用"
            tr = data.get("tier") if data.get("tier") in FACT_TIERS else "note"
            txt = (data.get("text") or "").strip()
            qt = (data.get("quote") or "").strip()[:500]
            sp = (data.get("src_path") or "").strip()
            loc = (data.get("locator") or "").strip()[:80]
            pinned = 1 if data.get("pinned") else 0
            btext = db.chunk_btext(f"{tp} {txt} {qt}")
            vec = old_vecs.get((fid, txt))
            conn.execute(
                "INSERT OR REPLACE INTO kb_facts(fid, topic, tier, text, btext, quote, "
                "src_path, locator, pinned, state, superseded_by, mentions, created_at, updated_at, vec) "
                "VALUES(?,?,?,?,?,?,?,?,?,'active','',1,?,?,?)",
                (fid, tp, tr, txt, btext, qt, sp, loc, pinned, ts, ts, vec),
            )
        elif kind == "edit":
            row = conn.execute("SELECT topic, quote FROM kb_facts WHERE fid=?", (fid,)).fetchone()
            if row:
                txt = (data.get("text") or "").strip()
                tp = (data.get("topic") or row["topic"] or "通用").strip()[:40] or "通用"
                qt = row["quote"] or ""
                btext = db.chunk_btext(f"{tp} {txt} {qt}")
                vec = old_vecs.get((fid, txt))
                conn.execute(
                    "UPDATE kb_facts SET text=?, btext=?, topic=?, updated_at=?, vec=? WHERE fid=?",
                    (txt, btext, tp, ts, vec, fid),
                )
        elif kind == "pin":
            conn.execute(
                "UPDATE kb_facts SET pinned=?, updated_at=? WHERE fid=?",
                (1 if data.get("pinned") else 0, ts, fid),
            )
        elif kind == "tier":
            tr = data.get("tier")
            if tr in FACT_TIERS:
                conn.execute(
                    "UPDATE kb_facts SET tier=?, updated_at=? WHERE fid=?",
                    (tr, ts, fid),
                )
        elif kind == "supersede":
            by = data.get("superseded_by") or ""
            conn.execute(
                "UPDATE kb_facts SET state='superseded', superseded_by=?, pinned=0, updated_at=? WHERE fid=?",
                (by, ts, fid),
            )
        elif kind == "invalidate":
            conn.execute(
                "UPDATE kb_facts SET state='dead', pinned=0, updated_at=? WHERE fid=?",
                (ts, fid),
            )
        elif kind == "restore":
            conn.execute(
                "UPDATE kb_facts SET state='active', superseded_by='', updated_at=? WHERE fid=?",
                (ts, fid),
            )

    conn.execute(
        "UPDATE kb_facts SET superseded_by='' "
        "WHERE superseded_by<>'' AND superseded_by NOT IN (SELECT fid FROM kb_facts)"
    )
    db._check_kb_facts_fts_consistency(conn)
    conn.commit()
    return len(events)


def replay_facts():
    """显式触发从 kb_fact_events 全量重放自愈。"""
    conn = db.get_conn()
    try:
        n = _replay_events(conn)
        total = conn.execute("SELECT COUNT(*) c FROM kb_facts").fetchone()["c"]
    finally:
        conn.close()
    db.fact_vec_index.invalidate()
    return {"ok": True, "replayed_events": n, "total": total}


def doctor():
    """事件流与知识库一致性体检（发现 kb_facts 与事件流不一致时自动全量重放自愈）。"""
    conn = db.get_conn()
    replayed = False
    try:
        n_events = conn.execute("SELECT COUNT(*) c FROM kb_fact_events").fetchone()["c"]
        n_expected = conn.execute(
            "SELECT COUNT(DISTINCT fid) c FROM kb_fact_events WHERE kind='add'"
        ).fetchone()["c"]
        n_facts = conn.execute("SELECT COUNT(*) c FROM kb_facts").fetchone()["c"]
        if n_events > 0 and (n_facts == 0 or n_facts != n_expected):
            _replay_events(conn)
            replayed = True
            n_facts = conn.execute("SELECT COUNT(*) c FROM kb_facts").fetchone()["c"]
        n_fts = conn.execute("SELECT COUNT(*) c FROM kb_facts_fts").fetchone()["c"]
        if n_facts != n_fts:
            db._check_kb_facts_fts_consistency(conn)
            n_fts = conn.execute("SELECT COUNT(*) c FROM kb_facts_fts").fetchone()["c"]
        # 顺手清理指向已删除文档的悬空手动连线，防止长期使用后积灰
        try:
            conn.execute(
                "DELETE FROM kb_manual_links WHERE "
                "(src_id LIKE 'doc:%' AND CAST(SUBSTR(src_id, 5) AS INTEGER) NOT IN (SELECT id FROM kb_files)) OR "
                "(dst_id LIKE 'doc:%' AND CAST(SUBSTR(dst_id, 5) AS INTEGER) NOT IN (SELECT id FROM kb_files))"
            )
            conn.commit()
        except Exception:
            pass
        active = conn.execute("SELECT COUNT(*) c FROM kb_facts WHERE state='active'").fetchone()["c"]
        pinned = conn.execute("SELECT COUNT(*) c FROM kb_facts WHERE state='active' AND pinned=1").fetchone()["c"]
        superseded = conn.execute("SELECT COUNT(*) c FROM kb_facts WHERE state='superseded'").fetchone()["c"]
        dead = conn.execute("SELECT COUNT(*) c FROM kb_facts WHERE state='dead'").fetchone()["c"]
        links = conn.execute("SELECT COUNT(*) c FROM kb_links").fetchone()["c"]
        cols = conn.execute("SELECT COUNT(*) c FROM kb_collections").fetchone()["c"]
        shadow = conn.execute("SELECT COUNT(*) c FROM kb_shadow WHERE status='pending'").fetchone()["c"]
        if replayed:
            db.fact_vec_index.invalidate()
        return {
            "ok": n_facts == n_fts and (n_expected == 0 or n_facts == n_expected),
            "events": n_events,
            "total": n_facts,
            "active": active,
            "pinned": pinned,
            "superseded": superseded,
            "dead": dead,
            "links": links,
            "collections": cols,
            "shadow_pending": shadow,
            "fts_synced": n_facts == n_fts,
            "replayed": replayed,
        }
    finally:
        conn.close()


# ==============================================================================
# 5. 影子待转正队列（Shadow Queue：不静默改写，审批后转正）
# ==============================================================================

def list_shadow(status="pending", limit=100):
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM kb_shadow WHERE status=? ORDER BY id DESC LIMIT ?",
            (status, int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d.get("target_fid"):
                t = conn.execute("SELECT fid, text, topic, tier FROM kb_facts WHERE fid=?",
                                 (d["target_fid"],)).fetchone()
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
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO kb_shadow(action, topic, tier, text, quote, src_path, locator, "
            "target_fid, reason, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,'pending',?)",
            (act, (topic or "通用").strip()[:40] or "通用",
             tier if tier in FACT_TIERS else "note",
             txt[:1000], (quote or "").strip()[:500],
             os.path.abspath(src_path) if (src_path or "").strip() else "",
             (locator or "").strip()[:80], (target_fid or "").strip(),
             (reason or "").strip()[:200], now),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM kb_shadow WHERE id=?", (cur.lastrowid,)).fetchone()
        return {"ok": True, "item": dict(row)}
    finally:
        conn.close()


def approve_shadow(shadow_id):
    """将待转正条目写入正式知识卡（支持单个 id 或 "all"）。"""
    conn = db.get_conn()
    try:
        if shadow_id == "all":
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM kb_shadow WHERE status='pending' ORDER BY id").fetchall()]
        else:
            r = conn.execute("SELECT * FROM kb_shadow WHERE id=? AND status='pending'",
                             (int(shadow_id),)).fetchone()
            rows = [dict(r)] if r else []
    finally:
        conn.close()
    if not rows:
        return {"ok": False, "error": "没有待转正条目"}

    approved = 0
    created_fids = []
    for item in rows:
        act = item.get("action") or "ADD"
        tfid = item.get("target_fid") or ""
        if act == "UPDATE" and tfid:
            res = edit_fact(tfid, item["text"], topic=item.get("topic"))
        elif act == "SUPERSEDE" and tfid:
            res = add_fact(
                item["text"], topic=item.get("topic") or "通用",
                tier=item.get("tier") or "note", quote=item.get("quote") or "",
                src_path=item.get("src_path") or "", locator=item.get("locator") or "",
                supersede_fid=tfid,
            )
        else:
            res = add_fact(
                item["text"], topic=item.get("topic") or "通用",
                tier=item.get("tier") or "note", quote=item.get("quote") or "",
                src_path=item.get("src_path") or "", locator=item.get("locator") or "",
            )
        if res.get("ok"):
            approved += 1
            if res.get("fact"):
                created_fids.append(res["fact"]["fid"])
            conn = db.get_conn()
            try:
                conn.execute("UPDATE kb_shadow SET status='approved' WHERE id=?", (item["id"],))
                conn.commit()
            finally:
                conn.close()
    return {"ok": True, "approved": approved, "fids": created_fids}


def dismiss_shadow(shadow_id):
    conn = db.get_conn()
    try:
        if shadow_id == "all":
            cur = conn.execute("UPDATE kb_shadow SET status='dismissed' WHERE status='pending'")
        else:
            cur = conn.execute("UPDATE kb_shadow SET status='dismissed' WHERE id=? AND status='pending'",
                               (int(shadow_id),))
        conn.commit()
        return {"ok": True, "dismissed": cur.rowcount}
    finally:
        conn.close()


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


def _cos_sim(u, v):
    if not u or not v:
        return 0.0
    import math
    dot = sum(a * b for a, b in zip(u, v))
    nu = sum(a * a for a in u) ** 0.5
    nv = sum(b * b for b in v) ** 0.5
    if not (math.isfinite(dot) and math.isfinite(nu) and math.isfinite(nv)):
        return 0.0
    if nu < 1e-12 or nv < 1e-12:
        return 0.0
    r = dot / (nu * nv)
    return r if math.isfinite(r) else 0.0


def _norm_quote_text(s):
    return re.sub(r"\s+", "", (s or "").lower())


def verify_quote(quote, source_texts=None, src_path=""):
    """逐字校验 quote 是否真实存在于源片段或源文档分块中，防提炼幻觉。"""
    qt = _norm_quote_text(quote)
    if not qt:
        return True
    corpus = [t for t in (source_texts or []) if t]
    if src_path:
        try:
            conn = db.get_conn()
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
    for raw in corpus:
        if qt in _norm_quote_text(raw):
            return True
    return False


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


def adjudicate_candidate(txt, topic, existing, llm_fn=None, embed_fn=None):
    """升级版冲突裁决：余弦相似度阈值 + LLM 四操作裁决（ADD/UPDATE/SUPERSEDE/NOOP）。
    无向量器或无 LLM 时自动平滑降级为词面重合检测。"""
    if not existing:
        return "ADD", "", ""

    for ex in existing:
        if (ex.get("text") or "").strip() == txt:
            return "NOOP", ex["fid"], f"与已有知识「{ex['fid']}」完全一致"

    def _ask_llm(old_fact):
        fn = llm_fn
        if fn is None and llm.chat_available():
            try:
                client = llm.get_chat_client()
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
        elif llm.embed_available():
            vecs = llm.get_embed_client().embed([txt] + [ex["text"] for ex in existing])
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
                op = _ask_llm(best_ex)
                if op == "NOOP":
                    return "NOOP", best_ex["fid"], f"经裁决与「{best_ex['fid']}」等价"
                if op == "UPDATE":
                    return "UPDATE", best_ex["fid"], f"补充更新旧知识「{best_ex['fid']}」"
                if op == "SUPERSEDE":
                    return "SUPERSEDE", best_ex["fid"], f"替代冲突旧知识「{best_ex['fid']}」"
                if op == "ADD":
                    return "ADD", "", ""
                return "SUPERSEDE", best_ex["fid"], f"与旧知识「{best_ex['fid']}」高度相似 ({best_s:.2f})"
        return "ADD", "", ""

    # 2. 无向量器降级：同专题显著词面重合 → 可选 LLM 裁决或标为 SUPERSEDE
    for ex in existing:
        ex_txt = ex.get("text") or ""
        if ex.get("topic") == topic and (txt[:12] in ex_txt or ex_txt[:12] in txt):
            op = _ask_llm(ex)
            if op == "NOOP":
                return "NOOP", ex["fid"], f"经裁决与「{ex['fid']}」等价"
            if op == "UPDATE":
                return "UPDATE", ex["fid"], f"补充更新旧知识「{ex['fid']}」"
            if op == "ADD":
                return "ADD", "", ""
            return "SUPERSEDE", ex["fid"], f"可能更新同专题旧知识「{ex['fid']}」"
    return "ADD", "", ""


def _commit_candidate_fact(action, txt, topic, tier, quote, src_path, locator, target_fid, existing):
    """将通过逐字校验与冲突裁决的候选直接写入正式知识卡，并同步刷新内存中的 existing 列表。"""
    if action == "UPDATE" and target_fid:
        res = edit_fact(target_fid, txt, topic=topic)
    elif action == "SUPERSEDE" and target_fid:
        res = add_fact(
            txt, topic=topic, tier=tier, quote=quote,
            src_path=src_path, locator=locator, supersede_fid=target_fid,
        )
    else:
        res = add_fact(
            txt, topic=topic, tier=tier, quote=quote,
            src_path=src_path, locator=locator,
        )
    if res.get("ok") and res.get("fact"):
        fact = res["fact"]
        if action in ("UPDATE", "SUPERSEDE") and target_fid:
            existing[:] = [ex for ex in existing if ex.get("fid") != target_fid]
        existing.append(fact)
        return fact
    return None


def extract_shadow_from_qa(question, answer, sources=None, auto_commit=False):
    """由模型从单轮问答与来源中提炼 1~3 条候选知识卡（auto_commit=True 时直接入库生效）。"""
    if not llm.chat_available():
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
        client = llm.get_chat_client()
        raw = client.chat(
            [{"role": "user", "content": prompt}],
            options={"temperature": 0.1, "num_predict": 500},
            think=False,
            format=_EXTRACT_FORMAT,
        )
    except Exception as e:
        return {"ok": False, "error": f"提炼失败：{e}"}

    m = re.search(r"\[.*\]", raw or "", re.S)
    if not m:
        return {"ok": False, "error": "模型未返回有效知识点"}
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return {"ok": False, "error": "解析提炼结果失败"}
    if not isinstance(arr, list):
        return {"ok": False, "error": "提炼格式异常"}

    src_map = {int(s.get("index", i + 1)): s for i, s in enumerate(srcs)}
    existing = list_facts(state="active", limit=200)
    added = []
    for obj in arr[:3]:
        if not isinstance(obj, dict):
            continue
        txt = str(obj.get("text") or "").strip()
        if len(txt) < 4:
            continue
        topic = str(obj.get("topic") or "通用").strip()[:40] or "通用"
        tier = str(obj.get("tier") or "note").strip()
        if tier not in FACT_TIERS:
            tier = "note"
        sidx = 0
        try:
            sidx = int(obj.get("source_index") or 0)
        except (TypeError, ValueError):
            sidx = 0
        src = src_map.get(sidx) or (srcs[0] if srcs else {})
        raw_quote = str(obj.get("quote") or "").strip()[:300]
        src_path = src.get("file") or src.get("file_path") or ""
        locator = src.get("locator") or ""
        src_texts = [s.get("snippet") or "" for s in srcs if s.get("snippet")]
        if raw_quote and verify_quote(raw_quote, src_texts, src_path=src_path):
            quote = raw_quote
            quote_note = ""
        elif raw_quote:
            # 原文逐字校验未通过：清空疑似幻觉摘录，避免伪造出处入库
            quote = ""
            quote_note = "（原文摘录未通过逐字校验已清空）"
        else:
            quote = str(src.get("snippet") or "")[:300]
            quote_note = ""

        # 冲突/相似裁决：余弦相似度阈值 + LLM 四操作（无模型时平滑降级）
        action, target_fid, adj_reason = adjudicate_candidate(txt, topic, existing)
        if action == "NOOP":
            continue
        if auto_commit:
            fact = _commit_candidate_fact(
                action, txt, topic, tier, quote, src_path, locator, target_fid, existing
            )
            if fact:
                added.append(fact)
        else:
            reason = (adj_reason or "从问答提炼") + quote_note
            res = enqueue_shadow(action, txt, topic=topic, tier=tier, quote=quote,
                                 src_path=src_path, locator=locator, target_fid=target_fid, reason=reason)
            if res.get("ok"):
                added.append(res["item"])
    return {"ok": True, "added": len(added), "items": added, "committed": bool(auto_commit)}


def extract_shadow_from_scope(scope=None, limit_docs=10, auto_commit=False):
    """直接从指定专题/文件夹/全部知识库文档中自动提炼 3~6 条精华知识卡。
    auto_commit=False（默认）写入待审队列；auto_commit=True 经逐字校验与冲突裁决后直接入库生效。"""
    if not llm.chat_available():
        return {"ok": False, "error": "对话模型未就绪，请先配置本地 Ollama 或云端 API"}

    allowed = db.chunk_ids_in_scope(scope)
    conn = db.get_conn()
    try:
        if allowed is not None:
            if not allowed:
                return {"ok": False, "error": "当前选定范围内没有已索引的文档，请先勾选或索引文档"}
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
        return {"ok": False, "error": "知识库中还没有已索引的文档内容，请先添加并索引文件夹"}

    # 每个文档取前 2 块拼装采样，最多 limit_docs 份文档、总字数上限 8000
    by_doc = {}
    doc_order = []
    for r in rows:
        fp = r["file_path"]
        if fp not in by_doc:
            if len(doc_order) >= int(limit_docs):
                continue
            by_doc[fp] = []
            doc_order.append(fp)
        if len(by_doc[fp]) < 2:
            by_doc[fp].append(r["text"] or "")

    srcs = []
    blocks = []
    total_chars = 0
    for idx, fp in enumerate(doc_order, 1):
        body = "\n".join(by_doc[fp])[:1100]
        if total_chars + len(body) > 8000 and blocks:
            break
        total_chars += len(body)
        srcs.append({"index": idx, "file": fp, "locator": "", "snippet": body[:240], "body": body})
        blocks.append(f"[{idx}] {os.path.basename(fp)}\n{body}")

    prompt = (
        "请通读以下本地文档片段，自动提炼 3~6 条最有价值、最值得长期沉淀的关键信息或核心结论"
        "（例如：人物背景/核心技能/关键参数/项目结论/制度规则/版本差异等）。\n"
        "严格只输出 JSON 数组，每项包含：topic(2-8字归类主题)、tier(core|note|temp)、"
        "text(精炼清晰的一句话结论)、quote(对应的原文依据短句)、source_index(文档编号)。\n\n"
        + "\n\n---\n\n".join(blocks)
    )
    try:
        client = llm.get_chat_client()
        raw = client.chat(
            [{"role": "user", "content": prompt}],
            options={"temperature": 0.15, "num_predict": 900},
            think=False,
            format=_EXTRACT_FORMAT,
        )
    except Exception as e:
        return {"ok": False, "error": f"自动提炼失败：{e}"}

    m = re.search(r"\[.*\]", raw or "", re.S)
    if not m:
        return {"ok": False, "error": "模型未返回有效知识点"}
    try:
        arr = json.loads(m.group(0))
    except Exception:
        return {"ok": False, "error": "解析提炼结果失败"}
    if not isinstance(arr, list):
        return {"ok": False, "error": "提炼格式异常"}

    src_map = {s["index"]: s for s in srcs}
    existing = list_facts(state="active", limit=200)
    added = []
    for obj in arr[:6]:
        if not isinstance(obj, dict):
            continue
        txt = str(obj.get("text") or "").strip()
        if len(txt) < 4:
            continue
        topic = str(obj.get("topic") or "通用").strip()[:40] or "通用"
        tier = str(obj.get("tier") or "note").strip()
        if tier not in FACT_TIERS:
            tier = "note"
        try:
            sidx = int(obj.get("source_index") or 0)
        except (TypeError, ValueError):
            sidx = 0
        src = src_map.get(sidx) or (srcs[0] if srcs else {})
        raw_quote = str(obj.get("quote") or "").strip()[:300]
        src_path = src.get("file") or ""
        src_texts = [src.get("body") or src.get("snippet") or ""]
        if raw_quote and verify_quote(raw_quote, src_texts, src_path=src_path):
            quote = raw_quote
            quote_note = ""
        elif raw_quote:
            quote = ""
            quote_note = "（原文摘录未通过逐字校验已清空）"
        else:
            quote = str(src.get("snippet") or "")[:300]
            quote_note = ""

        action, target_fid, adj_reason = adjudicate_candidate(txt, topic, existing)
        if action == "NOOP":
            continue
        if auto_commit:
            fact = _commit_candidate_fact(
                action, txt, topic, tier, quote, src_path, "", target_fid, existing
            )
            if fact:
                added.append(fact)
        else:
            reason = (adj_reason or "从文档自动提炼") + quote_note
            res = enqueue_shadow(action, txt, topic=topic, tier=tier, quote=quote,
                                 src_path=src_path, locator="", target_fid=target_fid, reason=reason)
            if res.get("ok"):
                added.append(res["item"])
    return {
        "ok": True,
        "added": len(added),
        "items": added,
        "scanned_docs": len(srcs),
        "committed": bool(auto_commit),
    }


# ==============================================================================
# 6. 知识星图 & 上下文注入卡透视
# ==============================================================================

def context_card(scope=None):
    """返回当前范围注入大模型的置顶知识卡与上下文摘要预览（打破黑盒）。"""
    conn = db.get_conn()
    try:
        pinned_rows = conn.execute(
            "SELECT * FROM kb_facts WHERE state='active' AND pinned=1 ORDER BY updated_at DESC LIMIT 20"
        ).fetchall()
        pinned = [_fact_to_dict(r) for r in pinned_rows]
        n_docs = conn.execute("SELECT COUNT(*) c FROM kb_files WHERE status='ok'").fetchone()["c"]
        scope_desc = "全部知识库文档"
        if scope:
            if scope.get("path"):
                scope_desc = f"单文档：{os.path.basename(scope['path'])}"
            elif scope.get("paths"):
                scope_desc = f"已勾选 {len(scope['paths'])} 份文档"
            elif scope.get("collection_id"):
                crow = conn.execute("SELECT name FROM kb_collections WHERE id=?",
                                    (int(scope["collection_id"]),)).fetchone()
                scope_desc = f"专题：{crow['name']}" if crow else "专题笔记本"
            elif scope.get("folder_id"):
                frow = conn.execute("SELECT path FROM kb_folders WHERE id=?",
                                    (int(scope["folder_id"]),)).fetchone()
                scope_desc = f"目录：{frow['path']}" if frow else "指定文件夹"
    finally:
        conn.close()

    lines = [f"[范围] {scope_desc}"]
    for p in pinned:
        loc = f" ({os.path.basename(p['src_path'])} {p['locator']})".strip() if p.get("src_path") else ""
        lines.append(f"- [{p['topic']}] {p['text']}{loc}")
    return {
        "ok": True,
        "scope_desc": scope_desc,
        "pinned": pinned,
        "n_docs": n_docs,
        "text": "\n".join(lines),
        "doctor": doctor(),
    }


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
        n = len(run)
        for i in range(n - 1):
            bg = run[i:i + 2]
            if bg in _GRAPH_STOP_WORDS:
                continue
            if bg[0] in _GRAPH_STOP_CHARS or bg[1] in _GRAPH_STOP_CHARS:
                continue
            kws.add(bg)
    return kws


def _normalize_link_pair(src_id, dst_id):
    s = str(src_id or "").strip()
    d = str(dst_id or "").strip()
    if not s or not d:
        return None, None, "节点 ID 不能为空"
    if s == d:
        return None, None, "不能将节点连接到自身"
    return (s, d, None) if s < d else (d, s, None)


def add_manual_link(src_id, dst_id, label=""):
    """新增一条无向手动连线（自动规范化 pair，防自环与反向重复）。"""
    a, b, err = _normalize_link_pair(src_id, dst_id)
    if err:
        return {"ok": False, "error": err}
    lbl = str(label or "").strip()[:60]
    now = time.time()
    conn = db.get_conn()
    try:
        # 兼容历史/外部可能写入的反向行：先查双向是否已存在
        existing = conn.execute(
            "SELECT id, src_id, dst_id, label FROM kb_manual_links "
            "WHERE (src_id=? AND dst_id=?) OR (src_id=? AND dst_id=?)",
            (a, b, b, a),
        ).fetchone()
        if existing:
            if lbl and lbl != existing["label"]:
                conn.execute("UPDATE kb_manual_links SET label=? WHERE id=?", (lbl, existing["id"]))
                conn.commit()
            return {
                "ok": True,
                "already": True,
                "src_id": existing["src_id"],
                "dst_id": existing["dst_id"],
                "label": lbl or existing["label"],
            }
        conn.execute(
            "INSERT INTO kb_manual_links(src_id, dst_id, label, created_at) VALUES(?,?,?,?)",
            (a, b, lbl, now),
        )
        conn.commit()
        return {"ok": True, "already": False, "src_id": a, "dst_id": b, "label": lbl}
    except Exception as e:
        return {"ok": False, "error": str(e)[:160]}
    finally:
        conn.close()


def remove_manual_link(src_id, dst_id):
    """移除任意方向的一条手动连线。"""
    s = str(src_id or "").strip()
    d = str(dst_id or "").strip()
    if not s or not d:
        return {"ok": False, "error": "节点 ID 不能为空"}
    conn = db.get_conn()
    try:
        cur = conn.execute(
            "DELETE FROM kb_manual_links WHERE (src_id=? AND dst_id=?) OR (src_id=? AND dst_id=?)",
            (s, d, d, s),
        )
        conn.commit()
        return {"ok": True, "removed": cur.rowcount}
    finally:
        conn.close()


def build_graph(scope=None, limit_docs=60):
    """生成知识星图数据：nodes(hub/doc/fact) + edges(contains/source/wikilink/manual/semantic/cooccur/supersede) + stats。

    零额外 LLM / Embedder 网络请求，毫秒级编织跨主题语义、文档标签/向量与手动连线网络。
    """
    conn = db.get_conn()
    try:
        collections = [dict(r) for r in conn.execute("SELECT * FROM kb_collections ORDER BY id").fetchall()]
        col_files = conn.execute("SELECT collection_id, path FROM kb_collection_files").fetchall()
        fact_rows = conn.execute(
            "SELECT * FROM kb_facts ORDER BY pinned DESC, updated_at DESC LIMIT 250"
        ).fetchall()
        docs = [dict(r) for r in conn.execute(
            "SELECT id, folder_id, path, status FROM kb_files ORDER BY id DESC LIMIT ?",
            (int(limit_docs),),
        ).fetchall()]
        links = [dict(r) for r in conn.execute("SELECT * FROM kb_links").fetchall()]
        manual_links = [dict(r) for r in conn.execute(
            "SELECT src_id, dst_id, label FROM kb_manual_links ORDER BY id DESC"
        ).fetchall()]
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
    finally:
        conn.close()

    fact_vecs = {}
    facts = []
    for r in fact_rows:
        if r["vec"] is not None:
            fact_vecs[r["fid"]] = r["vec"]
        facts.append(_fact_to_dict(r))

    nodes = []
    edges = []
    seen_nodes = set()
    seen_pairs = set()
    edge_idx_by_pair = {}

    def _pair_key(u, v):
        return (u, v) if u < v else (v, u)

    def _add_node(nid, **kw):
        if nid not in seen_nodes:
            seen_nodes.add(nid)
            nodes.append({"id": nid, **kw})

    def _add_edge(u, v, kind, force=False, **extra):
        if not u or not v or u == v:
            return False
        if u not in seen_nodes or v not in seen_nodes:
            return False
        pk = _pair_key(u, v)
        edge = {"source": u, "target": v, "kind": kind}
        if extra:
            edge.update(extra)
        if pk in seen_pairs:
            if not force:
                return False
            # 高优先级边（如 manual）原位升级替换，确保无向边严格去重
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
    topics = sorted({f["topic"] for f in facts if f.get("topic")})
    for tp in topics:
        _add_node(f"hub:topic:{tp}", kind="hub", label=tp, topic=tp)

    # 2. 文档节点
    doc_by_norm = {}
    doc_id_by_file_id = {}
    for d in docs:
        did = f"doc:{d['id']}"
        doc_by_norm[os.path.normcase(d["path"])] = did
        doc_id_by_file_id[d["id"]] = did
        _add_node(did, kind="doc", label=os.path.basename(d["path"]),
                  path=d["path"], status=d["status"])

    hub_doc_paths = {}  # hub_id -> set(norm_path)
    for cf in col_files:
        np_ = os.path.normcase(cf["path"])
        did = doc_by_norm.get(np_)
        hid = f"hub:col:{cf['collection_id']}"
        if did and hid in seen_nodes:
            _add_edge(hid, did, "contains")
            hub_doc_paths.setdefault(hid, set()).add(np_)

    # 3. 知识卡节点
    active_facts = []
    for f in facts:
        fid = f["fid"]
        _add_node(
            fid,
            kind="fact",
            label=f["text"][:36],
            text=f["text"],
            topic=f["topic"],
            tier=f["tier"],
            pinned=f["pinned"],
            state=f["state"],
            quote=f["quote"],
            src_path=f["src_path"],
            locator=f["locator"],
            superseded_by=f["superseded_by"],
            mentions=f["mentions"],
            created_at=f["created_at"],
            updated_at=f["updated_at"],
        )
        if f.get("state") == "active":
            active_facts.append(f)

    for f in facts:
        fid = f["fid"]
        hid = f"hub:topic:{f['topic']}"
        _add_edge(hid, fid, "contains")
        if f.get("src_path"):
            np_ = os.path.normcase(f["src_path"])
            if f.get("state") == "active" and hid in seen_nodes:
                hub_doc_paths.setdefault(hid, set()).add(np_)
            did = doc_by_norm.get(np_)
            if did:
                _add_edge(fid, did, "source")
        if f.get("superseded_by"):
            _add_edge(fid, f["superseded_by"], "supersede")

    # 4. 显式 Obsidian 双链边
    for lk in links:
        sid = doc_by_norm.get(os.path.normcase(lk["src_path"]))
        did = doc_by_norm.get(os.path.normcase(lk["dst_path"])) if lk.get("dst_path") else None
        if sid and did and sid != did:
            _add_edge(sid, did, "wikilink")

    # 5. 用户手动连线（kb_manual_links）——最高视觉优先级，允许跨任意节点类型
    seen_manual = set()
    manual_count = 0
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

    # 6. Fact ↔ Fact 跨主题语义/关键词自动连线（kind="semantic"，每节点 Top-2）
    fact_sem_deg = {}
    vec_fact_ids = set()
    if active_facts and fact_vecs:
        try:
            import numpy as np
            raw_vecs = []
            dim_counts = {}
            for f in active_facts:
                blob = fact_vecs.get(f["fid"])
                if not blob:
                    continue
                v = np.frombuffer(blob, dtype=np.float32)
                if v.size == 0:
                    continue
                dim_counts[v.size] = dim_counts.get(v.size, 0) + 1
                raw_vecs.append((f, v))
            if dim_counts:
                main_dim = max(dim_counts.items(), key=lambda x: x[1])[0]
                aligned = []
                mat_rows = []
                for f, v in raw_vecs:
                    if v.size != main_dim:
                        continue
                    norm = float(np.linalg.norm(v))
                    if norm > 1e-8:
                        aligned.append(f)
                        mat_rows.append(v / norm)
                if len(aligned) >= 2:
                    M = np.stack(mat_rows)
                    sims = M @ M.T
                    n_v = len(aligned)
                    vec_fact_ids = {f["fid"] for f in aligned}
                    for i in range(n_v):
                        fi = aligned[i]
                        if fact_sem_deg.get(fi["fid"], 0) >= 2:
                            continue
                        cands = []
                        for j in range(n_v):
                            if i == j:
                                continue
                            fj = aligned[j]
                            if fi["topic"] == fj["topic"]:
                                continue
                            sc = float(sims[i, j])
                            if sc >= 0.56:
                                cands.append((sc, fj["fid"]))
                        cands.sort(key=lambda x: -x[0])
                        for sc, tid in cands:
                            if fact_sem_deg.get(fi["fid"], 0) >= 2:
                                break
                            if fact_sem_deg.get(tid, 0) >= 3:
                                continue
                            if _add_edge(fi["fid"], tid, "semantic", strength=round(sc, 3)):
                                fact_sem_deg[fi["fid"]] = fact_sem_deg.get(fi["fid"], 0) + 1
                                fact_sem_deg[tid] = fact_sem_deg.get(tid, 0) + 1
        except Exception:
            pass

    # 无向量（或零模型）降级：基于中文 2-gram / 实体词重合建立跨主题 semantic 边
    kw_facts = [f for f in active_facts if f["fid"] not in vec_fact_ids]
    if len(kw_facts) >= 2:
        kw_map = {
            f["fid"]: _extract_graph_keywords(f"{f.get('topic', '')} {f.get('text', '')} {f.get('quote', '')}")
            for f in kw_facts
        }
        n_k = len(kw_facts)
        for i in range(n_k):
            fi = kw_facts[i]
            fid_i = fi["fid"]
            if fact_sem_deg.get(fid_i, 0) >= 2:
                continue
            kws_i = kw_map[fid_i]
            if not kws_i:
                continue
            cands = []
            for j in range(n_k):
                if i == j:
                    continue
                fj = kw_facts[j]
                if fi["topic"] == fj["topic"]:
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
                if _add_edge(fid_i, tid, "semantic", strength=round(min(0.95, sc), 3)):
                    fact_sem_deg[fid_i] = fact_sem_deg.get(fid_i, 0) + 1
                    fact_sem_deg[tid] = fact_sem_deg.get(tid, 0) + 1

    # 7. Doc ↔ Doc 自动脉络（每文档最多 2 条：标签共现 -> 块向量语义 -> 同父目录兜底）
    doc_auto_deg = {}

    def _can_link_doc(u, v):
        return doc_auto_deg.get(u, 0) < 2 and doc_auto_deg.get(v, 0) < 2

    def _link_doc(u, v, kind, **extra):
        if not _can_link_doc(u, v):
            return False
        if _add_edge(u, v, kind, **extra):
            doc_auto_deg[u] = doc_auto_deg.get(u, 0) + 1
            doc_auto_deg[v] = doc_auto_deg.get(v, 0) + 1
            return True
        return False

    # 7a) 共享标签（file_tags）
    tag_docs = {}
    for r in file_tags_rows:
        did = doc_by_norm.get(os.path.normcase(r["path"]))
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
            dim_counts = {}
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
                norm = float(np.linalg.norm(mean_v))
                if norm > 1e-8:
                    dim_counts[d0] = dim_counts.get(d0, 0) + 1
                    doc_means.append((did, mean_v / norm))
            if dim_counts:
                main_dim = max(dim_counts.items(), key=lambda x: x[1])[0]
                aligned_d = [(did, v) for did, v in doc_means if v.size == main_dim]
                if len(aligned_d) >= 2:
                    DM = np.stack([v for _, v in aligned_d])
                    dsims = DM @ DM.T
                    n_d = len(aligned_d)
                    for i in range(n_d):
                        did_i = aligned_d[i][0]
                        if doc_auto_deg.get(did_i, 0) >= 2:
                            continue
                        best_sc, best_j = -1.0, -1
                        for j in range(n_d):
                            if i == j:
                                continue
                            did_j = aligned_d[j][0]
                            if _pair_key(did_i, did_j) in seen_pairs:
                                continue
                            sc = float(dsims[i, j])
                            if sc >= 0.62 and sc > best_sc and doc_auto_deg.get(did_j, 0) < 2:
                                best_sc, best_j = sc, j
                        if best_j >= 0:
                            _link_doc(did_i, aligned_d[best_j][0], "semantic", strength=round(best_sc, 3))
        except Exception:
            pass

    # 7c) 同父目录兜底（仅对目前 doc-doc 边为 0 的文档补充相邻连线）
    by_parent = {}
    for d in docs:
        did = f"doc:{d['id']}"
        parent = os.path.normcase(os.path.dirname(os.path.abspath(d["path"])))
        by_parent.setdefault(parent, []).append(did)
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

    # 8. 跨主题共现桥接（kind="cooccur"）
    # 8a) 同一源文档提炼出的不同主题 active facts 桥接
    facts_by_src = {}
    for f in active_facts:
        if f.get("src_path"):
            facts_by_src.setdefault(os.path.normcase(f["src_path"]), []).append(f)
    for flist in facts_by_src.values():
        rep_by_topic = {}
        for f in flist:
            rep_by_topic.setdefault(f["topic"], f["fid"])
        reps = list(rep_by_topic.values())
        if len(reps) >= 2:
            for idx in range(len(reps) - 1):
                _add_edge(reps[idx], reps[idx + 1], "cooccur")
            if len(reps) >= 3:
                _add_edge(reps[0], reps[-1], "cooccur")

    # 8b) 共享源文档的不同 Hub 间桥接（每 Hub 最多 3 条桥接边）
    hub_ids = list(hub_doc_paths.keys())
    if len(hub_ids) >= 2:
        hub_pairs = []
        for i in range(len(hub_ids)):
            hi = hub_ids[i]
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
            if _add_edge(hi, hj, "cooccur"):
                hub_bridge_deg[hi] = hub_bridge_deg.get(hi, 0) + 1
                hub_bridge_deg[hj] = hub_bridge_deg.get(hj, 0) + 1

    doc_stats = doctor()
    return {
        "ok": True,
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "docs": len(docs),
            "hubs": sum(1 for n in nodes if n["kind"] == "hub"),
            "active": doc_stats["active"],
            "pinned": doc_stats["pinned"],
            "superseded": doc_stats["superseded"],
            "dead": doc_stats["dead"],
            "links": len(links),
            "manual_links": manual_count,
        },
        "doctor": doc_stats,
    }


# ==============================================================================
# 7. Obsidian 兼容 Markdown 笔记读写与导出（严格路径白名单）
# ==============================================================================

def _is_under_kb_folders(target_path):
    """安全校验：目标路径绝不含 .. 且严格位于某个已注册 kb_folders 内部。"""
    if not target_path:
        return False
    raw = str(target_path)
    if ".." in raw.replace("/", "\\").split("\\"):
        return False
    norm = os.path.normcase(os.path.abspath(raw))
    conn = db.get_conn()
    try:
        rows = conn.execute("SELECT path FROM kb_folders").fetchall()
    finally:
        conn.close()
    for r in rows:
        kb = os.path.normcase(os.path.abspath(r["path"])).rstrip("\\/") + os.sep
        if norm.startswith(kb):
            return True
    return False


def _atomic_write_utf8(dst, text):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = f"{dst}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, dst)


def save_markdown_note(folder_id, rel_name, content):
    """在已注册的知识库目录内新建或覆写 .md 笔记，安全同步索引与双链。"""
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT path FROM kb_folders WHERE id=?", (int(folder_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"ok": False, "error": "指定的知识库目录不存在"}
    clean_name = (rel_name or "").strip().replace("\\", "/").lstrip("/")
    if not clean_name or ".." in clean_name.split("/"):
        return {"ok": False, "error": "文件名无效（不能包含 ..）"}
    if not clean_name.lower().endswith((".md", ".markdown")):
        clean_name += ".md"
    # 过滤 Windows 非法字符（保留子目录斜杠）
    parts = [re.sub(r'[<>:"|?*]', "_", seg).strip() for seg in clean_name.split("/") if seg.strip()]
    if not parts:
        return {"ok": False, "error": "文件名无效"}
    dst = os.path.abspath(os.path.join(row["path"], *parts))
    if not _is_under_kb_folders(dst):
        return {"ok": False, "error": "安全拦截：只能写入知识库目录内部"}
    _atomic_write_utf8(dst, content or "")
    _sync_after_md_write(dst, int(folder_id), content or "")
    return {"ok": True, "path": dst}


def update_markdown_file(path, content):
    """在知识库目录白名单内原地更新现有 Markdown 文件。"""
    ap = os.path.abspath(path or "")
    ext = os.path.splitext(ap)[1].lstrip(".").lower()
    if ext not in ("md", "markdown"):
        return {"ok": False, "error": "仅允许在线编辑 Markdown (.md) 文件"}
    if not _is_under_kb_folders(ap):
        return {"ok": False, "error": "安全拦截：只能编辑已加入知识库目录的笔记"}
    _atomic_write_utf8(ap, content or "")
    from backend.knowledge import indexer
    fid = indexer._folder_id_of(ap)
    _sync_after_md_write(ap, fid, content or "")
    return {"ok": True, "path": ap}


def _sync_after_md_write(path, folder_id, content):
    try:
        from backend import fileindex
        fileindex.upsert_file(path)
    except Exception:
        pass
    sync_md_metadata(path, content)
    # 立即可搜：有向量模型走常规索引，无向量模型直接写入 FTS 文本块
    try:
        from backend.knowledge import chunker, indexer
        if folder_id:
            if llm.embed_available():
                st = os.stat(path)
                indexer._index_file_into_kb(
                    llm.get_embed_client(),
                    {"path": path, "mtime": st.st_mtime, "size": st.st_size},
                    folder_id,
                )
            else:
                st = os.stat(path)
                pieces = chunker.chunk_text(content, title=os.path.splitext(os.path.basename(path))[0])
                conn = db.get_conn()
                try:
                    conn.execute("DELETE FROM chunks WHERE file_id IN (SELECT id FROM kb_files WHERE path=?)", (path,))
                    conn.execute("DELETE FROM kb_files WHERE path=?", (path,))
                    cur = conn.execute(
                        "INSERT INTO kb_files(folder_id,path,mtime,size,hash,status,parse_ver,err,embed_model) "
                        "VALUES(?,?,?,?,?,'ok',?,'','')",
                        (folder_id, path, st.st_mtime, st.st_size, None, parsers.parse_ver()),
                    )
                    fid = cur.lastrowid
                    conn.executemany(
                        "INSERT INTO chunks(file_id,seq,text,btext,vec) VALUES(?,?,?,?,NULL)",
                        [(fid, seq, p, db.chunk_btext(p)) for seq, p in enumerate(pieces)],
                    )
                    conn.commit()
                finally:
                    conn.close()
    except Exception:
        pass


def export_facts_markdown(folder_id=None):
    """把全部活跃知识卡按专题导出为标准 Obsidian 兼容 Markdown 文档。"""
    facts = list_facts(state="active", limit=2000)
    by_topic = {}
    for f in facts:
        by_topic.setdefault(f["topic"] or "通用", []).append(f)

    files_md = {}
    for topic, items in by_topic.items():
        safe = re.sub(r'[<>:"/\\|?*]', "_", topic).strip() or "通用"
        lines = [
            "---",
            f"title: {topic} · 知识卡归档",
            "tags: [FileButler, 知识卡]",
            f"exported_at: {time.strftime('%Y-%m-%d %H:%M')}",
            "---",
            "",
            f"# {topic}",
            "",
        ]
        for it in items:
            pin_mark = "📌 " if it.get("pinned") else ""
            lines.append(f"## {pin_mark}[{it['fid']}] ({it['tier']})")
            lines.append(it["text"])
            if it.get("src_path"):
                stem = os.path.splitext(os.path.basename(it["src_path"]))[0]
                loc = f" · {it['locator']}" if it.get("locator") else ""
                lines.append(f"- 来源：[[{stem}]]{loc}")
            if it.get("quote"):
                lines.append(f"> {it['quote']}")
            lines.append("")
        files_md[f"{safe}.md"] = "\n".join(lines)

    written = []
    if folder_id:
        conn = db.get_conn()
        try:
            row = conn.execute("SELECT path FROM kb_folders WHERE id=?", (int(folder_id),)).fetchone()
        finally:
            conn.close()
        if not row:
            return {"ok": False, "error": "目标知识库文件夹不存在"}
        out_dir = os.path.join(row["path"], "FileButler-知识卡归档")
        if not _is_under_kb_folders(os.path.join(out_dir, "probe.md")):
            return {"ok": False, "error": "安全拦截：目标路径越界"}
        for fn, md in files_md.items():
            dst = os.path.join(out_dir, fn)
            _atomic_write_utf8(dst, md)
            written.append(dst)
            sync_md_metadata(dst, md)
    return {"ok": True, "count": len(facts), "files": files_md, "written": written}
