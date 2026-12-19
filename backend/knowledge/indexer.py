"""知识库索引：扫描文件夹 → 解析 → 切块 → 向量化 → 入库（增量更新）。"""
import os
import sqlite3
import struct
import threading

from backend import db, idle
from backend.core import scanner
from backend.knowledge import chunker, parsers
from backend import llm
from backend.ollama_client import OllamaNotRunning, get_index_perf_config

# 批量循环期间用线程局部标记延后 vec_index.invalidate()，避免破坏单文件函数签名与测试 monkeypatch
_batch_ctx = threading.local()
# 超大文档分段向量化的单段最大切块数（避免一次在内存中堆积数百/数千条浮点向量）
_EMBED_SEGMENT_CHUNKS = 64

# numpy 惰性导入：仅在真正向量化时加载（省纯搜索用户的常驻内存）


def _vec_to_blob(vec):
    return db.encode_vec(vec)


def add_folder(path, source="manual"):
    """添加知识库文件夹。"""
    path = os.path.abspath(path)
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO kb_folders(path, added_at, source) VALUES(?,?,?)",
            (path, import_time(), source))
        conn.commit()
        row = conn.execute("SELECT id FROM kb_folders WHERE path=?", (path,)).fetchone()
        return dict(row)
    finally:
        conn.close()


# 知识库收录降噪：永久排除系统元数据、隐藏文件与软件配置/日志文件
KB_NOISE_NAMES = frozenset({
    "desktop.ini", "thumbs.db", "ehthumbs.db", ".ds_store", "ntuser.dat",
})
KB_NOISE_EXTS = frozenset({"ini", "cfg", "conf", "log", "tmp", "bak"})


def is_kb_noise_file(path):
    """判定是否为不应进入个人知识库的系统元数据、隐藏文件或软件配置/日志噪声。"""
    if not path:
        return True
    base = os.path.basename(path)
    low = base.lower()
    if low in KB_NOISE_NAMES or low.startswith(".") or low.startswith("~$"):
        return True
    ext = os.path.splitext(low)[1].lstrip(".")
    if ext in KB_NOISE_EXTS:
        return True
    # 跳过位于隐藏目录（.git / .vscode / .idea 等）下的文件
    norm = os.path.abspath(path)
    _drive, tail = os.path.splitdrive(norm)
    parts = [p for p in tail.replace("/", "\\").split("\\") if p]
    for parent in parts[:-1]:
        if parent.startswith("."):
            return True
    return False


def sync_auto_folders():
    """知识源完全由用户手动添加管理，不再自动向知识库塞入任何系统目录（如 Pictures/Documents）。

    保留此接口供历史调用兼容，固定返回 ([], [])。"""
    return [], []


def purge_legacy_auto_and_noise():
    """v2.0 升级一次性幂等清污：移除旧版自动塞入的 source='auto' 系统目录及历史噪音条目。

    仅清除 source='auto' 目录与命中 is_kb_noise_file() 的垃圾文件（desktop.ini / 隐藏文件 / .log 等），
    100% 保留用户手动添加的 source='manual' 知识源与正常文档。
    """
    if db.get_setting("kb_v2_legacy_cleaned", "") == "1":
        return {"skipped": True, "removed_folders": 0, "removed_files": 0}

    removed_folders = 0
    removed_files = 0
    conn = db.get_conn()
    try:
        auto_ids = [
            r["id"]
            for r in conn.execute("SELECT id FROM kb_folders WHERE source='auto'").fetchall()
        ]
        if auto_ids:
            marks = ",".join("?" * len(auto_ids))
            conn.execute(
                f"DELETE FROM chunks WHERE file_id IN (SELECT id FROM kb_files WHERE folder_id IN ({marks}))",
                auto_ids,
            )
            conn.execute(f"DELETE FROM kb_files WHERE folder_id IN ({marks})", auto_ids)
            conn.execute(f"DELETE FROM kb_folders WHERE id IN ({marks})", auto_ids)
            removed_folders = len(auto_ids)

        noise_ids = [
            r["id"]
            for r in conn.execute("SELECT id, path FROM kb_files").fetchall()
            if is_kb_noise_file(r["path"])
        ]
        if noise_ids:
            marks = ",".join("?" * len(noise_ids))
            conn.execute(f"DELETE FROM chunks WHERE file_id IN ({marks})", noise_ids)
            conn.execute(f"DELETE FROM kb_files WHERE id IN ({marks})", noise_ids)
            removed_files = len(noise_ids)

        conn.commit()
    finally:
        conn.close()

    db.set_setting("kb_v2_legacy_cleaned", "1")
    if removed_folders or removed_files:
        db.vec_index.invalidate()
    return {
        "skipped": False,
        "removed_folders": removed_folders,
        "removed_files": removed_files,
    }


def import_time():
    import time
    return time.time()


def remove_folder(folder_id):
    """移除文件夹及其全部索引数据。"""
    conn = db.get_conn()
    try:
        conn.execute(
            "DELETE FROM chunks WHERE file_id IN (SELECT id FROM kb_files WHERE folder_id=?)",
            (folder_id,))
        conn.execute("DELETE FROM kb_files WHERE folder_id=?", (folder_id,))
        conn.execute("DELETE FROM kb_folders WHERE id=?", (folder_id,))
        conn.commit()
    finally:
        conn.close()
    db.vec_index.invalidate()


def list_folders():
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT f.id, f.path, f.last_index_at, COALESCE(f.source,'manual') AS source, "
            "(SELECT COUNT(*) FROM kb_files k WHERE k.folder_id=f.id) AS n_files, "
            "(SELECT COUNT(*) FROM kb_files k WHERE k.folder_id=f.id "
            " AND k.status='parse_failed') AS n_failed, "
            "(SELECT COUNT(*) FROM chunks c JOIN kb_files k ON k.id=c.file_id "
            " WHERE k.folder_id=f.id) AS n_chunks "
            "FROM kb_folders f ORDER BY f.id").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _current_embed_id():
    """当前生效向量模型标识（用于记录与检测模型变更漂移）。"""
    try:
        c = llm.get_embed_client()
        m = (c.embed_model() or "").strip()
        es = llm.embed_source()
        prov = "ollama" if (es == "ollama" or (es == "follow" and llm.mode() == "ollama")) else "api"
        return f"{prov}:{m}" if m else ""
    except Exception:
        return ""


def list_failed(folder_id=None):
    """解析/嵌入失败的文件（kb_files.status='parse_failed'）。

    index_files 失败时把行改写成 parse_failed，并记录 err 失败原因供用户排查与重试。"""
    conn = db.get_conn()
    try:
        sql = ("SELECT k.path, k.folder_id, k.mtime, COALESCE(k.err,'') AS err "
               "FROM kb_files k WHERE k.status='parse_failed'")
        args = ()
        if folder_id is not None:
            sql += " AND k.folder_id=?"
            args = (folder_id,)
        return [dict(r) for r in conn.execute(sql + " ORDER BY k.path", args).fetchall()]
    finally:
        conn.close()


def embed_drift_info():
    """检测已索引文档使用的向量模型是否与当前配置不一致（防止换模型混检）。"""
    cur = _current_embed_id()
    if not cur:
        return {"current": "", "drifted": 0, "models": []}
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT COALESCE(embed_model,'') AS em, COUNT(*) c FROM kb_files "
            "WHERE status='ok' AND COALESCE(embed_model,'')<>'' GROUP BY em"
        ).fetchall()
    finally:
        conn.close()
    drifted = sum(r["c"] for r in rows if r["em"] != cur)
    models = [r["em"] for r in rows if r["em"] != cur]
    return {"current": cur, "drifted": drifted, "models": models}


def index_folder(folder_id, progress_cb=None, cancel=None):
    """
    增量索引一个文件夹。progress_cb(stage, i, n, detail)：
      stage: scan/parse/done/cancelled
    cancel: threading.Event，置位后处理完当前文件即停（已入库的保留）。
    返回 {"indexed": n, "skipped": n, "removed": n, "failed": n, "cancelled": bool}
    """
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT path FROM kb_folders WHERE id=?", (folder_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"error": "文件夹不存在"}
    root = row["path"]
    if not os.path.isdir(root):
        return {"error": f"路径不可访问：{root}"}
    if db.is_disk_critical():
        ds = db.disk_watermark_status()
        return {"error": f"数据盘剩余空间不足（仅剩 {ds['free_gb']} GB），已自动暂停索引，请先迁移数据目录或清理空间",
                "paused_disk_low": True}

    if not llm.embed_available():
        raise OllamaNotRunning("向量模型未就绪：" + llm.embed_status()["reason"])
    client = llm.get_embed_client()

    # 1. 扫描（过滤系统隐藏文件、desktop.ini 与软件配置/日志噪声）
    if progress_cb:
        progress_cb("scan", 0, 0, root)
    files = [
        f for f in scanner.scan_folder(root)
        if f["ext"] in parsers.SUPPORTED and not is_kb_noise_file(f["path"])
    ]

    # 2. 增量判断：mtime+size 未变且解析管线版本一致才跳过
    conn = db.get_conn()
    try:
        known = {r["path"]: r for r in conn.execute(
            "SELECT id, path, mtime, size, parse_ver FROM kb_files WHERE folder_id=?",
            (folder_id,))}
    finally:
        conn.close()

    todo = []
    skipped = 0
    for fi in files:
        old = known.get(fi["path"])
        if old and abs(old["mtime"] - fi["mtime"]) < 1 and old["size"] == fi["size"] \
                and (old["parse_ver"] or "") == parsers.parse_ver():
            skipped += 1
        else:
            todo.append(fi)

    indexed, failed = 0, 0
    folder_rows = None
    conn = db.get_conn()
    try:
        folder_rows = conn.execute("SELECT id, path FROM kb_folders").fetchall()
    finally:
        conn.close()
    prev_defer = getattr(_batch_ctx, "defer", False)
    _batch_ctx.defer = True
    try:
        for i, fi in enumerate(todo):
            if cancel is not None and cancel.is_set():
                db.vec_index.invalidate()
                if progress_cb:
                    progress_cb("cancelled", i, len(todo), "")
                return {"indexed": indexed, "skipped": skipped, "removed": 0,
                        "failed": failed, "cancelled": True}
            if not idle.wait_until_idle(
                cancel=cancel,
                on_wait=(lambda _s, _t: progress_cb("idle_wait", i, len(todo), fi["name"]))
                if progress_cb else None,
            ):
                db.vec_index.invalidate()
                if progress_cb:
                    progress_cb("cancelled", i, len(todo), "")
                return {"indexed": indexed, "skipped": skipped, "removed": 0,
                        "failed": failed, "cancelled": True}
            if progress_cb:
                progress_cb("parse", i + 1, len(todo), fi["name"])
            status_one = _index_file_into_kb(
                client, fi, _folder_id_of(fi["path"], folder_rows))
            if status_one == "ok":
                indexed += 1
            else:
                failed += 1
    finally:
        _batch_ctx.defer = prev_defer
        if todo and get_index_perf_config().get("unload_after_batch") and hasattr(client, "unload_model"):
            try:
                client.unload_model(client.embed_model())
            except Exception:
                pass

    # 3. 清理已删除文件的索引
    removed = _clean_missing(folder_id)

    conn = db.get_conn()
    try:
        conn.execute("UPDATE kb_folders SET last_index_at=? WHERE id=?",
                     (import_time(), folder_id))
        conn.commit()
    finally:
        conn.close()
    db.vec_index.invalidate()
    if progress_cb:
        progress_cb("done", indexed, len(todo), "")
    return {"indexed": indexed, "skipped": skipped, "removed": removed, "failed": failed}


def _folder_id_of(path, folder_rows=None):
    """文件路径 → 所属知识库文件夹 id（最长前缀匹配，auto/manual 均可）。
    folder_rows 传入本轮缓存的 kb_folders 行，避免每个文件重查一次库。"""
    if folder_rows is None:
        conn = db.get_conn()
        try:
            folder_rows = conn.execute("SELECT id, path FROM kb_folders").fetchall()
        finally:
            conn.close()
    best_id, best_len = None, -1
    norm = os.path.normcase(os.path.abspath(path))
    for r in folder_rows:
        rn = os.path.normcase(r["path"])
        if norm.startswith(rn.rstrip("\\") + os.sep) and len(rn) > best_len:
            best_id, best_len = r["id"], len(rn)
    return best_id


def _index_file_into_kb(client, fi, folder_id):
    """解析单个文件并写入知识库。fi 含 path/mtime/size。返回 'ok'/'skip'/'failed'。"""
    if folder_id is None:
        return "skip"
    # 旧版 .doc 或系统/配置/隐藏噪声文件：直接跳过而不是记为解析失败
    ext = os.path.splitext(fi["path"])[1].lstrip(".").lower()
    if ext == "doc" or is_kb_noise_file(fi["path"]):
        return "skip"
    text = parsers.parse_file(fi["path"])
    if not text:
        _mark_parse_failed(folder_id, fi, "未能提取到文本（可能是扫描件、加密 PDF 或格式不支持）")
        return "failed"
    # 每块前置文件名，块向量携带文档上下文
    pieces = chunker.chunk_text(text, title=os.path.splitext(os.path.basename(fi["path"]))[0])
    if not pieces:
        _mark_parse_failed(folder_id, fi, "文档有效内容切块为空")
        return "failed"
    # 超大文档分段向量化并立即转为紧凑二进制，及时释放中间浮点列表以压低内存峰值
    emb_id = _current_embed_id()
    chunk_rows = []
    try:
        for start in range(0, len(pieces), _EMBED_SEGMENT_CHUNKS):
            seg = pieces[start:start + _EMBED_SEGMENT_CHUNKS]
            vecs = client.embed(seg)
            for offset, (piece, v) in enumerate(zip(seg, vecs)):
                chunk_rows.append((start + offset, piece, db.chunk_btext(piece), _vec_to_blob(v)))
            del vecs
    except Exception as e:
        _mark_parse_failed(folder_id, fi, f"向量嵌入失败：{str(e)[:120]}")
        return "failed"

    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM chunks WHERE file_id IN "
                     "(SELECT id FROM kb_files WHERE path=?)", (fi["path"],))
        conn.execute("DELETE FROM kb_files WHERE path=?", (fi["path"],))
        cur = conn.execute(
            "INSERT INTO kb_files(folder_id,path,mtime,size,hash,status,parse_ver,err,embed_model) "
            "VALUES(?,?,?,?,?,'ok',?,'',?)",
            (folder_id, fi["path"], fi["mtime"], fi["size"], None, parsers.parse_ver(), emb_id))
        fid = cur.lastrowid
        rows = [(fid, seq, piece, btext, blob) for seq, piece, btext, blob in chunk_rows]
        conn.executemany(
            "INSERT INTO chunks(file_id,seq,text,btext,vec) VALUES(?,?,?,?,?)", rows)
        conn.commit()
    finally:
        conn.close()
    del chunk_rows, pieces
    if ext in ("md", "markdown"):
        try:
            from backend.knowledge import kb_mind
            kb_mind.sync_md_metadata(fi["path"], text)
        except Exception:
            pass
    if not getattr(_batch_ctx, "defer", False):
        db.vec_index.invalidate()
    return "ok"


def _mark_parse_failed(folder_id, fi, err=""):
    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM chunks WHERE file_id IN "
                     "(SELECT id FROM kb_files WHERE path=?)", (fi["path"],))
        conn.execute("DELETE FROM kb_files WHERE path=?", (fi["path"],))
        conn.execute(
            "INSERT INTO kb_files(folder_id,path,mtime,size,hash,status,parse_ver,err) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (folder_id, fi["path"], fi["mtime"], fi["size"], None,
             "parse_failed", parsers.parse_ver(), (err or "")[:240]))
        conn.commit()
    finally:
        conn.close()
    if not getattr(_batch_ctx, "defer", False):
        db.vec_index.invalidate()


def index_single_file(path):
    """手动重索引单个文件（供 Vault 文件树右键菜单使用）。"""
    ap = os.path.abspath(path or "")
    if not os.path.isfile(ap):
        return {"ok": False, "error": "文件不存在"}
    if not llm.embed_available():
        return {"ok": False, "error": "向量模型未就绪：" + llm.embed_status()["reason"]}
    fid = _folder_id_of(ap)
    if fid is None:
        return {"ok": False, "error": "该文件不在任何已添加的知识库目录内"}
    st = os.stat(ap)
    r = _index_file_into_kb(
        llm.get_embed_client(),
        {"path": ap, "mtime": st.st_mtime, "size": st.st_size},
        fid,
    )
    return {"ok": r == "ok", "status": r}


def retry_failed(folder_id=None, progress_cb=None, cancel=None):
    """重试知识库中解析/嵌入失败的文件。"""
    if not llm.embed_available():
        return {"ok": False, "error": "向量模型未就绪：" + llm.embed_status()["reason"]}
    items = list_failed(folder_id)
    if not items:
        return {"ok": True, "retried": 0, "succeeded": 0, "failed": 0}
    client = llm.get_embed_client()
    succeeded = failed = 0
    prev_defer = getattr(_batch_ctx, "defer", False)
    _batch_ctx.defer = True
    try:
        for i, it in enumerate(items):
            if cancel is not None and cancel.is_set():
                break
            p = it["path"]
            if progress_cb:
                progress_cb("parse", i + 1, len(items), os.path.basename(p))
            if not os.path.isfile(p):
                remove_kb_file(p)
                continue
            st = os.stat(p)
            r = _index_file_into_kb(
                client, {"path": p, "mtime": st.st_mtime, "size": st.st_size},
                it["folder_id"],
            )
            if r == "ok":
                succeeded += 1
            else:
                failed += 1
    finally:
        _batch_ctx.defer = prev_defer
    db.vec_index.invalidate()
    return {"ok": True, "retried": len(items), "succeeded": succeeded, "failed": failed}


def index_files(paths, progress_cb=None):
    """增量索引指定文件（watcher 自动队列调用）。
    跳过未变化的；返回 {"indexed": n, "failed": n, "skipped": n}。"""
    paths = [p for p in paths if os.path.splitext(p)[1].lstrip(".").lower() in parsers.SUPPORTED]
    if not paths:
        return {"indexed": 0, "failed": 0, "skipped": 0}
    if db.is_disk_critical():
        return {"indexed": 0, "failed": 0, "skipped": len(paths), "paused_disk_low": True}
    if not llm.embed_available():
        return {"error": "向量模型未就绪，跳过本轮自动索引：" + llm.embed_status()["reason"]}
    client = llm.get_embed_client()

    conn = db.get_conn()
    try:
        known = {r["path"]: r for r in conn.execute(
            "SELECT path, mtime, size, parse_ver FROM kb_files")}
    finally:
        conn.close()

    indexed = failed = skipped = 0
    prev_defer = getattr(_batch_ctx, "defer", False)
    _batch_ctx.defer = True
    try:
        for i, path in enumerate(paths):
            if progress_cb:
                progress_cb(i + 1, len(paths), os.path.basename(path))
            if not os.path.exists(path):
                remove_kb_file(path)
                continue
            old = known.get(path)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if old and abs(old["mtime"] - st.st_mtime) < 1 and old["size"] == st.st_size \
                    and (old["parse_ver"] or "") == parsers.parse_ver() \
                    and _folder_id_of(path) is not None:
                skipped += 1
                continue
            fi = {"path": path, "mtime": st.st_mtime, "size": st.st_size}
            r = _index_file_into_kb(client, fi, _folder_id_of(path))
            if r == "ok":
                indexed += 1
            elif r == "failed":
                failed += 1
            else:
                skipped += 1
    finally:
        _batch_ctx.defer = prev_defer
    if indexed or failed:
        db.vec_index.invalidate()
    return {"indexed": indexed, "failed": failed, "skipped": skipped}


def remove_kb_file(path):
    """从知识库移除单个文件（文件被删除时 watcher 调用）。"""
    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM chunks WHERE file_id IN "
                     "(SELECT id FROM kb_files WHERE path=?)", (path,))
        conn.execute("DELETE FROM kb_files WHERE path=?", (path,))
        conn.commit()
    finally:
        conn.close()
    db.vec_index.invalidate()


def _upsert_file(conn, folder_id, fi, status_flag):
    _mark_parse_failed(folder_id, fi)


def _clean_missing(folder_id):
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT id, path FROM kb_files WHERE folder_id=?", (folder_id,)).fetchall()
        removed = 0
        for r in rows:
            if not os.path.exists(r["path"]):
                conn.execute("DELETE FROM chunks WHERE file_id=?", (r["id"],))
                conn.execute("DELETE FROM kb_files WHERE id=?", (r["id"],))
                removed += 1
        conn.commit()
        return removed
    finally:
        conn.close()
