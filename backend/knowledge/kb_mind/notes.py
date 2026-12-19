"""Obsidian 兼容 Markdown 笔记安全读写、写后同步与知识卡 Markdown 导出。"""
import os
import re
import time

from backend import db
from backend import llm
from backend.knowledge import parsers
from ._shared import get_db, get_llm, get_parsers, norm_path_key, resolve_symbol
from .facts import list_facts
from .links import sync_md_metadata


def _is_under_kb_folders(target_path):
    """安全校验：目标路径绝不含 .. 且严格位于某个已注册 kb_folders 内部。"""
    if not target_path:
        return False
    raw = str(target_path)
    if ".." in raw.replace("/", "\\").split("\\"):
        return False
    norm = norm_path_key(os.path.abspath(raw))
    conn = get_db(db).get_conn()
    try:
        rows = conn.execute("SELECT path FROM kb_folders").fetchall()
    finally:
        conn.close()
    for r in rows:
        kb = norm_path_key(os.path.abspath(r["path"])).rstrip("\\/") + os.sep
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
    conn = get_db(db).get_conn()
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
    under_fn = resolve_symbol(_is_under_kb_folders, _ORIG_IS_UNDER, "_is_under_kb_folders")
    if not under_fn(dst):
        return {"ok": False, "error": "安全拦截：只能写入知识库目录内部"}
    write_fn = resolve_symbol(_atomic_write_utf8, _ORIG_ATOMIC_WRITE, "_atomic_write_utf8")
    sync_fn = resolve_symbol(_sync_after_md_write, _ORIG_SYNC_AFTER, "_sync_after_md_write")
    write_fn(dst, content or "")
    sync_fn(dst, int(folder_id), content or "")
    return {"ok": True, "path": dst}


def update_markdown_file(path, content):
    """在知识库目录白名单内原地更新现有 Markdown 文件。"""
    ap = os.path.abspath(path or "")
    ext = os.path.splitext(ap)[1].lstrip(".").lower()
    if ext not in ("md", "markdown"):
        return {"ok": False, "error": "仅允许在线编辑 Markdown (.md) 文件"}
    under_fn = resolve_symbol(_is_under_kb_folders, _ORIG_IS_UNDER, "_is_under_kb_folders")
    if not under_fn(ap):
        return {"ok": False, "error": "安全拦截：只能编辑已加入知识库目录的笔记"}
    write_fn = resolve_symbol(_atomic_write_utf8, _ORIG_ATOMIC_WRITE, "_atomic_write_utf8")
    sync_fn = resolve_symbol(_sync_after_md_write, _ORIG_SYNC_AFTER, "_sync_after_md_write")
    write_fn(ap, content or "")
    from backend.knowledge import indexer
    fid = indexer._folder_id_of(ap)
    sync_fn(ap, fid, content or "")
    return {"ok": True, "path": ap}


def _sync_after_md_write(path, folder_id, content):
    try:
        from backend import fileindex
        fileindex.upsert_file(path)
    except Exception:
        pass
    sync_meta_fn = resolve_symbol(sync_md_metadata, _ORIG_SYNC_META, "sync_md_metadata")
    sync_meta_fn(path, content)
    # 立即可搜：有向量模型走常规索引，无向量模型直接写入 FTS 文本块
    try:
        from backend.knowledge import chunker, indexer
        llm_mod = get_llm(llm)
        db_mod = get_db(db)
        parsers_mod = get_parsers(parsers)
        if folder_id:
            if llm_mod.embed_available():
                st = os.stat(path)
                indexer._index_file_into_kb(
                    llm_mod.get_embed_client(),
                    {"path": path, "mtime": st.st_mtime, "size": st.st_size},
                    folder_id,
                )
            else:
                st = os.stat(path)
                pieces = chunker.chunk_text(content, title=os.path.splitext(os.path.basename(path))[0])
                conn = db_mod.get_conn()
                try:
                    conn.execute("DELETE FROM chunks WHERE file_id IN (SELECT id FROM kb_files WHERE path=?)", (path,))
                    conn.execute("DELETE FROM kb_files WHERE path=?", (path,))
                    cur = conn.execute(
                        "INSERT INTO kb_files(folder_id,path,mtime,size,hash,status,parse_ver,err,embed_model) "
                        "VALUES(?,?,?,?,?,'ok',?,'','')",
                        (folder_id, path, st.st_mtime, st.st_size, None, parsers_mod.parse_ver()),
                    )
                    fid = cur.lastrowid
                    conn.executemany(
                        "INSERT INTO chunks(file_id,seq,text,btext,vec) VALUES(?,?,?,?,NULL)",
                        [(fid, seq, p, db_mod.chunk_btext(p)) for seq, p in enumerate(pieces)],
                    )
                    conn.commit()
                finally:
                    conn.close()
    except Exception:
        pass


def export_facts_markdown(folder_id=None):
    """把全部活跃知识卡按专题导出为标准 Obsidian 兼容 Markdown 文档。"""
    list_fn = resolve_symbol(list_facts, _ORIG_LIST_FACTS, "list_facts")
    facts = list_fn(state="active", limit=2000)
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
        conn = get_db(db).get_conn()
        try:
            row = conn.execute("SELECT path FROM kb_folders WHERE id=?", (int(folder_id),)).fetchone()
        finally:
            conn.close()
        if not row:
            return {"ok": False, "error": "目标知识库文件夹不存在"}
        out_dir = os.path.join(row["path"], "FileButler-知识卡归档")
        under_fn = resolve_symbol(_is_under_kb_folders, _ORIG_IS_UNDER, "_is_under_kb_folders")
        if not under_fn(os.path.join(out_dir, "probe.md")):
            return {"ok": False, "error": "安全拦截：目标路径越界"}
        write_fn = resolve_symbol(_atomic_write_utf8, _ORIG_ATOMIC_WRITE, "_atomic_write_utf8")
        sync_meta_fn = resolve_symbol(sync_md_metadata, _ORIG_SYNC_META, "sync_md_metadata")
        for fn, md in files_md.items():
            dst = os.path.join(out_dir, fn)
            write_fn(dst, md)
            written.append(dst)
            sync_meta_fn(dst, md)
    return {"ok": True, "count": len(facts), "files": files_md, "written": written}


_ORIG_IS_UNDER = _is_under_kb_folders
_ORIG_ATOMIC_WRITE = _atomic_write_utf8
_ORIG_SYNC_AFTER = _sync_after_md_write
_ORIG_SYNC_META = sync_md_metadata
_ORIG_LIST_FACTS = list_facts
