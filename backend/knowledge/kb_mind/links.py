"""Obsidian 元数据双链解析（kb_links）与用户手动连线（kb_manual_links）。"""
import os
import time

from backend import db
from backend.knowledge import parsers
from ._shared import get_db, get_parsers, norm_path_key, resolve_symbol


def _resolve_link_target(conn, src_path, target):
    """把 [[目标]] 或相对路径解析为库内真实文档路径，找不到返回空串。"""
    t = (target or "").strip().replace("/", os.sep)
    if not t:
        return ""
    # 1) 相对路径优先
    base_dir = os.path.dirname(os.path.abspath(src_path))
    cand = norm_path_key(os.path.abspath(os.path.join(base_dir, t)))
    cands = [cand]
    if not os.path.splitext(cand)[1]:
        cands.append(cand + ".md")
    rows = conn.execute("SELECT path FROM kb_files").fetchall()
    by_norm = {norm_path_key(r["path"]): r["path"] for r in rows}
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
    parsers_mod = get_parsers(parsers)
    if raw_text is None:
        if not os.path.isfile(ap):
            return {"tags": [], "links": []}
        raw_text = parsers_mod._read_decoded(ap)
    meta = parsers_mod.extract_md_meta(raw_text)
    resolve_fn = resolve_symbol(_resolve_link_target, _ORIG_RESOLVE_LINK_TARGET, "_resolve_link_target")
    conn = get_db(db).get_conn()
    try:
        # 1) 更新出链
        conn.execute("DELETE FROM kb_links WHERE src_path=?", (ap,))
        for lk in meta["links"]:
            dst = resolve_fn(conn, ap, lk["target"])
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
    norm_fn = resolve_symbol(_normalize_link_pair, _ORIG_NORMALIZE_LINK_PAIR, "_normalize_link_pair")
    a, b, err = norm_fn(src_id, dst_id)
    if err:
        return {"ok": False, "error": err}
    lbl = str(label or "").strip()[:60]
    now = time.time()
    conn = get_db(db).get_conn()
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
    conn = get_db(db).get_conn()
    try:
        cur = conn.execute(
            "DELETE FROM kb_manual_links WHERE (src_id=? AND dst_id=?) OR (src_id=? AND dst_id=?)",
            (s, d, d, s),
        )
        conn.commit()
        return {"ok": True, "removed": cur.rowcount}
    finally:
        conn.close()


_ORIG_RESOLVE_LINK_TARGET = _resolve_link_target
_ORIG_NORMALIZE_LINK_PAIR = _normalize_link_pair
