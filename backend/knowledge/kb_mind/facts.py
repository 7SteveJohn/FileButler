"""知识卡事件流（Event Sourcing + 原位改字 + 出处保真 + 替代溯源 + 体检自愈 + 上下文卡）。"""
import json
import os
import time

from backend import db
from ._shared import (
    FACT_TIERS, _fact_to_dict, _try_embed_one, _vec_bytes,
    clean_locator, clean_quote, clean_tier, clean_topic,
    fact_btext, get_db, norm_abs_path, resolve_symbol, sync_facts_fts,
)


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


def _embed_blob(topic, text):
    embed_fn = resolve_symbol(_try_embed_one, _ORIG_TRY_EMBED_ONE, "_try_embed_one")
    vec_fn = resolve_symbol(_vec_bytes, _ORIG_VEC_BYTES, "_vec_bytes")
    return vec_fn(embed_fn(f"{topic} · {text}"))


def _as_dict(row):
    return resolve_symbol(_fact_to_dict, _ORIG_FACT_TO_DICT, "_fact_to_dict")(row)


def _record_event(conn, fid, kind, payload, ts):
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    conn.execute("INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES(?,?,?,?)", (fid, kind, raw, ts))


def _mutate_fact(fid, update_sql, params, event_kind, payload, invalidate_vec=False):
    db_mod = get_db(db)
    now = time.time()
    conn = db_mod.get_conn()
    try:
        cur = conn.execute(update_sql, (*params, now, fid))
        if cur.rowcount == 0:
            return {"ok": False, "error": "未找到该知识卡"}
        _record_event(conn, fid, event_kind, payload, now)
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
    finally:
        conn.close()
    if invalidate_vec:
        db_mod.fact_vec_index.invalidate()
    return {"ok": True, "fact": _as_dict(row)}


def _cascade_delete_fids(conn, fids, db_mod):
    """按批级联清理知识卡本体、事件流、手动连线及悬空引用，并同步 FTS。"""
    for i in range(0, len(fids), 400):
        batch = fids[i:i + 400]
        marks = ",".join("?" * len(batch))
        conn.execute(f"DELETE FROM kb_facts WHERE fid IN ({marks})", batch)
        conn.execute(f"DELETE FROM kb_fact_events WHERE fid IN ({marks})", batch)
        conn.execute(
            f"DELETE FROM kb_manual_links WHERE src_id IN ({marks}) OR dst_id IN ({marks})",
            batch + batch,
        )
        conn.execute(f"UPDATE kb_facts SET superseded_by='' WHERE superseded_by IN ({marks})", batch)
        conn.execute(
            f"UPDATE kb_shadow SET target_fid='', action=CASE WHEN action='UPDATE' THEN 'ADD' ELSE action END "
            f"WHERE target_fid IN ({marks}) AND status='pending'",
            batch,
        )
    sync_facts_fts(conn, db_mod)


def add_fact(text, topic="通用", tier="note", quote="", src_path="", locator="",
             pinned=False, supersede_fid=""):
    txt = (text or "").strip()
    if len(txt) < 2 or len(txt) > 1000:
        return {"ok": False, "error": "知识内容长度需在 2~1000 字之间"}
    tp, tr, qt = clean_topic(topic), clean_tier(tier), clean_quote(quote)
    sp, loc, sup = norm_abs_path(src_path), clean_locator(locator), (supersede_fid or "").strip()
    now = time.time()
    blob = _embed_blob(tp, txt)

    db_mod = get_db(db)
    next_fid_fn = resolve_symbol(_next_fid, _ORIG_NEXT_FID, "_next_fid")
    conn = db_mod.get_conn()
    try:
        fid = next_fid_fn(conn, now)
        btext = fact_btext(tp, txt, qt, db_mod)
        conn.execute(
            "INSERT INTO kb_facts(fid, topic, tier, text, btext, quote, src_path, locator, "
            "pinned, state, superseded_by, mentions, created_at, updated_at, vec) "
            "VALUES(?,?,?,?,?,?,?,?,?,'active','',1,?,?,?)",
            (fid, tp, tr, txt, btext, qt, sp, loc, 1 if pinned else 0, now, now, blob),
        )
        _record_event(conn, fid, "add", {
            "topic": tp, "tier": tr, "text": txt, "quote": qt,
            "src_path": sp, "locator": loc, "pinned": bool(pinned),
        }, now)
        superseded_old = None
        if sup:
            old = conn.execute("SELECT fid, text FROM kb_facts WHERE fid=?", (sup,)).fetchone()
            if old:
                conn.execute("UPDATE kb_facts SET state='superseded', superseded_by=?, pinned=0, updated_at=? WHERE fid=?", (fid, now, sup))
                _record_event(conn, sup, "supersede", {"superseded_by": fid}, now)
                superseded_old = dict(old)
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
    finally:
        conn.close()
    if blob is not None or superseded_old is not None:
        db_mod.fact_vec_index.invalidate()
    return {"ok": True, "fact": _as_dict(row), "superseded": superseded_old}


def edit_fact(fid, new_text, topic=None):
    """原位改字：永久保留 fid、最初出处 quote、src_path、locator、mentions 与 pinned。"""
    txt = (new_text or "").strip()
    if len(txt) < 2 or len(txt) > 1000:
        return {"ok": False, "error": "知识内容长度需在 2~1000 字之间"}
    now = time.time()
    db_mod = get_db(db)
    conn = db_mod.get_conn()
    try:
        old = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
        if not old:
            return {"ok": False, "error": "未找到该知识卡"}
        tp, qt = clean_topic(topic or old["topic"]), old["quote"] or ""
    finally:
        conn.close()

    blob = _embed_blob(tp, txt)
    btext = fact_btext(tp, txt, qt, db_mod)
    conn = db_mod.get_conn()
    try:
        conn.execute(
            "UPDATE kb_facts SET text=?, btext=?, topic=?, updated_at=?, vec=? WHERE fid=?",
            (txt, btext, tp, now, blob, fid),
        )
        _record_event(conn, fid, "edit", {"text": txt, "topic": tp}, now)
        conn.commit()
        row = conn.execute("SELECT * FROM kb_facts WHERE fid=?", (fid,)).fetchone()
    finally:
        conn.close()
    db_mod.fact_vec_index.invalidate()
    return {"ok": True, "fact": _as_dict(row)}


def pin_fact(fid, pinned=True):
    return _mutate_fact(fid, "UPDATE kb_facts SET pinned=?, updated_at=? WHERE fid=?", (1 if pinned else 0,), "pin", {"pinned": bool(pinned)})


def set_fact_tier(fid, tier):
    if tier not in FACT_TIERS:
        return {"ok": False, "error": "无效档位"}
    return _mutate_fact(fid, "UPDATE kb_facts SET tier=?, updated_at=? WHERE fid=?", (tier,), "tier", {"tier": tier})


def invalidate_fact(fid):
    return _mutate_fact(fid, "UPDATE kb_facts SET state='dead', pinned=0, updated_at=? WHERE fid=?", (), "invalidate", "{}", invalidate_vec=True)


def restore_fact(fid):
    return _mutate_fact(fid, "UPDATE kb_facts SET state='active', superseded_by='', updated_at=? WHERE fid=?", (), "restore", "{}", invalidate_vec=True)


def delete_fact_permanently(fid):
    """物理彻底删除单条文档知识卡及其事件流（绝不触碰硬盘原文件）。"""
    fid_s = str(fid).strip() if fid is not None else ""
    if not fid_s:
        return {"ok": False, "error": "未找到该知识卡"}
    db_mod = get_db(db)
    conn = db_mod.get_conn()
    try:
        if not conn.execute("SELECT 1 FROM kb_facts WHERE fid=?", (fid_s,)).fetchone():
            return {"ok": False, "error": "未找到该知识卡"}
        _cascade_delete_fids(conn, [fid_s], db_mod)
        conn.commit()
    finally:
        conn.close()
    db_mod.fact_vec_index.invalidate()
    return {"ok": True, "fid": fid_s}


def purge_archived_facts():
    """批量物理清空所有非 active（已归档/已替代）知识卡及其事件流（绝不触碰硬盘原文件）。"""
    db_mod = get_db(db)
    conn = db_mod.get_conn()
    try:
        fids = [r["fid"] for r in conn.execute("SELECT fid FROM kb_facts WHERE state<>'active'").fetchall()]
        if not fids:
            return {"ok": True, "deleted": 0}
        _cascade_delete_fids(conn, fids, db_mod)
        conn.commit()
    finally:
        conn.close()
    db_mod.fact_vec_index.invalidate()
    return {"ok": True, "deleted": len(fids)}


def list_facts(topic=None, tier=None, state=None, query=None, limit=500):
    conds, params = [], []
    for col, val in (("topic", topic), ("tier", tier), ("state", state)):
        if val:
            conds.append(f"{col}=?")
            params.append(val)
    if (query or "").strip():
        q = f"%{query.strip()}%"
        conds.append("(text LIKE ? OR topic LIKE ? OR quote LIKE ? OR src_path LIKE ?)")
        params.extend([q, q, q, q])
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    conn = get_db(db).get_conn()
    try:
        rows = conn.execute(
            f"SELECT * FROM kb_facts{where} ORDER BY pinned DESC, updated_at DESC, id DESC LIMIT ?",
            [*params, int(limit)],
        ).fetchall()
        return [_as_dict(r) for r in rows]
    finally:
        conn.close()


def search_facts(query, limit=6, include_pinned=True):
    """检索激活状态知识卡（向量 + kb_facts_fts 混合，无模型走 FTS/LIKE 降级），并置入 pinned 常驻卡。"""
    q = (query or "").strip()
    out_map = {}
    db_mod = get_db(db)
    embed_fn = resolve_symbol(_try_embed_one, _ORIG_TRY_EMBED_ONE, "_try_embed_one")

    def _add_rows(rows, reason, overwrite=False):
        for r in rows:
            d = _as_dict(r)
            if overwrite:
                d["reason"] = reason
                out_map[d["fid"]] = d
            else:
                d.setdefault("reason", reason)
                out_map.setdefault(d["fid"], d)

    conn = db_mod.get_conn()
    try:
        if include_pinned:
            _add_rows(conn.execute(
                "SELECT * FROM kb_facts WHERE state='active' AND pinned=1 ORDER BY updated_at DESC LIMIT 8"
            ).fetchall(), "pinned", overwrite=True)
        if q:
            qv = embed_fn(q)
            if qv is not None:
                vhits = db_mod.fact_vec_index.search(qv, k=limit)
                if vhits:
                    marks = ",".join("?" * len(vhits))
                    _add_rows(conn.execute(
                        f"SELECT * FROM kb_facts WHERE id IN ({marks}) AND state='active'",
                        [i for i, _ in vhits],
                    ).fetchall(), "vector")
            expr = db_mod.chunk_fts_expr(q)
            if expr:
                try:
                    _add_rows(conn.execute(
                        "SELECT f.* FROM kb_facts_fts fts JOIN kb_facts f ON f.id=fts.rowid "
                        "WHERE kb_facts_fts MATCH ? AND f.state='active' ORDER BY rank LIMIT ?",
                        (expr, int(limit)),
                    ).fetchall(), "fts")
                except Exception:
                    pass
    finally:
        conn.close()
    return list(out_map.values())[:max(limit, 8)]


def _replay_events(conn):
    """从 append-only 事件流 kb_fact_events 全量重放重建 kb_facts 与 FTS 索引。"""
    db_mod = get_db(db)
    old_vecs = {}
    try:
        old_vecs = {(r["fid"], r["text"]): r["vec"] for r in conn.execute("SELECT fid, text, vec FROM kb_facts WHERE vec IS NOT NULL").fetchall()}
    except Exception:
        pass

    events = conn.execute("SELECT id, fid, kind, payload, ts FROM kb_fact_events ORDER BY id ASC").fetchall()
    conn.execute("DELETE FROM kb_facts")

    for ev in events:
        fid, kind, ts = ev["fid"], ev["kind"], ev["ts"]
        try:
            data = json.loads(ev["payload"] or "{}")
        except Exception:
            data = {}

        if kind == "add":
            tp, tr = clean_topic(data.get("topic")), clean_tier(data.get("tier"))
            txt, qt = (data.get("text") or "").strip(), clean_quote(data.get("quote"))
            sp, loc = (data.get("src_path") or "").strip(), clean_locator(data.get("locator"))
            conn.execute(
                "INSERT OR REPLACE INTO kb_facts(fid, topic, tier, text, btext, quote, "
                "src_path, locator, pinned, state, superseded_by, mentions, created_at, updated_at, vec) "
                "VALUES(?,?,?,?,?,?,?,?,?,'active','',1,?,?,?)",
                (fid, tp, tr, txt, fact_btext(tp, txt, qt, db_mod), qt, sp, loc,
                 1 if data.get("pinned") else 0, ts, ts, old_vecs.get((fid, txt))),
            )
        elif kind == "edit":
            row = conn.execute("SELECT topic, quote FROM kb_facts WHERE fid=?", (fid,)).fetchone()
            if row:
                txt = (data.get("text") or "").strip()
                tp, qt = clean_topic(data.get("topic") or row["topic"]), row["quote"] or ""
                conn.execute(
                    "UPDATE kb_facts SET text=?, btext=?, topic=?, updated_at=?, vec=? WHERE fid=?",
                    (txt, fact_btext(tp, txt, qt, db_mod), tp, ts, old_vecs.get((fid, txt)), fid),
                )
        elif kind == "pin":
            conn.execute("UPDATE kb_facts SET pinned=?, updated_at=? WHERE fid=?", (1 if data.get("pinned") else 0, ts, fid))
        elif kind == "tier" and data.get("tier") in FACT_TIERS:
            conn.execute("UPDATE kb_facts SET tier=?, updated_at=? WHERE fid=?", (data["tier"], ts, fid))
        elif kind == "supersede":
            conn.execute("UPDATE kb_facts SET state='superseded', superseded_by=?, pinned=0, updated_at=? WHERE fid=?", (data.get("superseded_by") or "", ts, fid))
        elif kind == "invalidate":
            conn.execute("UPDATE kb_facts SET state='dead', pinned=0, updated_at=? WHERE fid=?", (ts, fid))
        elif kind == "restore":
            conn.execute("UPDATE kb_facts SET state='active', superseded_by='', updated_at=? WHERE fid=?", (ts, fid))

    conn.execute(
        "UPDATE kb_facts SET superseded_by='' "
        "WHERE superseded_by<>'' AND superseded_by NOT IN (SELECT fid FROM kb_facts)"
    )
    sync_facts_fts(conn, db_mod)
    conn.commit()
    return len(events)


def replay_facts():
    """显式触发从 kb_fact_events 全量重放自愈。"""
    db_mod = get_db(db)
    replay_fn = resolve_symbol(_replay_events, _ORIG_REPLAY_EVENTS, "_replay_events")
    conn = db_mod.get_conn()
    try:
        n = replay_fn(conn)
        total = conn.execute("SELECT COUNT(*) c FROM kb_facts").fetchone()["c"]
    finally:
        conn.close()
    db_mod.fact_vec_index.invalidate()
    return {"ok": True, "replayed_events": n, "total": total}


def doctor():
    """事件流与知识库一致性体检（发现 kb_facts 与事件流不一致时自动全量重放自愈）。"""
    db_mod = get_db(db)
    replay_fn = resolve_symbol(_replay_events, _ORIG_REPLAY_EVENTS, "_replay_events")
    conn = db_mod.get_conn()
    replayed = False

    def _cnt(sql):
        return conn.execute(sql).fetchone()["c"]

    try:
        n_events = _cnt("SELECT COUNT(*) c FROM kb_fact_events")
        n_expected = _cnt("SELECT COUNT(DISTINCT fid) c FROM kb_fact_events WHERE kind='add'")
        n_facts = _cnt("SELECT COUNT(*) c FROM kb_facts")
        if n_events > 0 and (n_facts == 0 or n_facts != n_expected):
            replay_fn(conn)
            replayed = True
            n_facts = _cnt("SELECT COUNT(*) c FROM kb_facts")
        n_fts = _cnt("SELECT COUNT(*) c FROM kb_facts_fts")
        if n_facts != n_fts:
            sync_facts_fts(conn, db_mod)
            n_fts = _cnt("SELECT COUNT(*) c FROM kb_facts_fts")
        try:
            conn.execute(
                "DELETE FROM kb_manual_links WHERE "
                "(src_id LIKE 'doc:%' AND CAST(SUBSTR(src_id, 5) AS INTEGER) NOT IN (SELECT id FROM kb_files)) OR "
                "(dst_id LIKE 'doc:%' AND CAST(SUBSTR(dst_id, 5) AS INTEGER) NOT IN (SELECT id FROM kb_files))"
            )
            conn.commit()
        except Exception:
            pass
        if replayed:
            db_mod.fact_vec_index.invalidate()
        return {
            "ok": n_facts == n_fts and (n_expected == 0 or n_facts == n_expected),
            "events": n_events, "total": n_facts,
            "active": _cnt("SELECT COUNT(*) c FROM kb_facts WHERE state='active'"),
            "pinned": _cnt("SELECT COUNT(*) c FROM kb_facts WHERE state='active' AND pinned=1"),
            "superseded": _cnt("SELECT COUNT(*) c FROM kb_facts WHERE state='superseded'"),
            "dead": _cnt("SELECT COUNT(*) c FROM kb_facts WHERE state='dead'"),
            "links": _cnt("SELECT COUNT(*) c FROM kb_links"),
            "collections": _cnt("SELECT COUNT(*) c FROM kb_collections"),
            "shadow_pending": _cnt("SELECT COUNT(*) c FROM kb_shadow WHERE status='pending'"),
            "fts_synced": n_facts == n_fts, "replayed": replayed,
        }
    finally:
        conn.close()


def context_card(scope=None):
    """返回当前范围注入大模型的置顶知识卡与上下文摘要预览（打破黑盒）。"""
    doc_fn = resolve_symbol(doctor, _ORIG_DOCTOR, "doctor")
    conn = get_db(db).get_conn()
    try:
        pinned = [_as_dict(r) for r in conn.execute(
            "SELECT * FROM kb_facts WHERE state='active' AND pinned=1 ORDER BY updated_at DESC LIMIT 20"
        ).fetchall()]
        n_docs = conn.execute("SELECT COUNT(*) c FROM kb_files WHERE status='ok'").fetchone()["c"]
        scope_desc = "全部知识库文档"
        if scope:
            if scope.get("path"):
                scope_desc = f"单文档：{os.path.basename(scope['path'])}"
            elif scope.get("paths"):
                scope_desc = f"已勾选 {len(scope['paths'])} 份文档"
            elif scope.get("collection_id"):
                crow = conn.execute("SELECT name FROM kb_collections WHERE id=?", (int(scope["collection_id"]),)).fetchone()
                scope_desc = f"专题：{crow['name']}" if crow else "专题笔记本"
            elif scope.get("folder_id"):
                frow = conn.execute("SELECT path FROM kb_folders WHERE id=?", (int(scope["folder_id"]),)).fetchone()
                scope_desc = f"目录：{frow['path']}" if frow else "指定文件夹"
    finally:
        conn.close()

    lines = [f"[范围] {scope_desc}"]
    for p in pinned:
        loc = f" ({os.path.basename(p['src_path'])} {p['locator']})".strip() if p.get("src_path") else ""
        lines.append(f"- [{p['topic']}] {p['text']}{loc}")
    return {"ok": True, "scope_desc": scope_desc, "pinned": pinned,
            "n_docs": n_docs, "text": "\n".join(lines), "doctor": doc_fn()}


_ORIG_FACT_TO_DICT, _ORIG_TRY_EMBED_ONE, _ORIG_VEC_BYTES = _fact_to_dict, _try_embed_one, _vec_bytes
_ORIG_NEXT_FID, _ORIG_REPLAY_EVENTS, _ORIG_DOCTOR = _next_fid, _replay_events, doctor
