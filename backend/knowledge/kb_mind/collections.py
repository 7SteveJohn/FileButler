"""专题笔记本（Collections，不移动原文件）CRUD 与关联文件集管理。"""
import os
import time

from backend import db
from ._shared import get_db


def list_collections():
    conn = get_db(db).get_conn()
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
    conn = get_db(db).get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO kb_collections(name, description, color, created_at) "
            "VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
            "description=excluded.description, color=excluded.color",
            (nm, (description or "").strip()[:200], (color or "#0a7d54").strip()[:20], now),
        )
        row = conn.execute(
            "SELECT id, name, description, color, created_at FROM kb_collections WHERE name=?",
            (nm,),
        ).fetchone()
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
    conn = get_db(db).get_conn()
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
    conn = get_db(db).get_conn()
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
        n = conn.execute(
            "SELECT COUNT(*) c FROM kb_collection_files WHERE collection_id=?", (cid,)
        ).fetchone()["c"]
        return {"ok": True, "n_files": n}
    finally:
        conn.close()
