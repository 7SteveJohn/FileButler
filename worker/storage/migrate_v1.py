"""FileButler v1 (filebutler.db) → v2 四库无损只读迁移器。

核心安全红线：
1. 全程仅通过 `file:<v1_path>?mode=ro` 只读 URI + `PRAGMA query_only=ON` 打开 `filebutler.db`，
   绝不修改原库任何字节；
2. 磁盘空间预检（默认 >= max(1.5 * v1_size, 3GB)）；
3. 5 步分阶段迁移 + 每库 `.migrating` 临时文件原子落盘 + `migration_state.json` 断点续传幂等；
4. 失败或取消时彻底清理未完成的 `.migrating` 临时文件，原 `filebutler.db` 完好无损。
"""
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

from worker.storage.multi_db import open_readonly, open_readwrite
from worker.storage.schema import DB_NAMES, SCHEMA_VERSION, get_schema_version, init_db

DEFAULT_SPACE_MULTIPLIER = 1.5
DEFAULT_MIN_SPACE_FLOOR = 3 * 1024 ** 3  # 3 GB
DEFAULT_CATALOG_BATCH_SIZE = 50000
DEFAULT_CLIP_SPACE_ID = "onnx:chinese-clip-vit-b16:512"

STATE_FILENAME = "migration_state.json"
READY_FILENAME = "v2_ready.json"
V1_DB_FILENAME = "filebutler.db"

_USER_TABLES = (
    ("settings", ("key", "value"), {}),
    ("rules", ("id", "pattern", "category", "sub", "enabled"), {"enabled": 1}),
    ("favorites", ("path", "note", "created_at"), {}),
    ("exclude_rules", ("id", "path", "added_at"), {}),
    ("tags", ("id", "name"), {}),
    ("file_tags", ("path", "tag_id"), {}),
    ("organize_templates", ("id", "name", "target_root", "images_by_year", "created_at"), {"images_by_year": 1}),
    ("operations", ("id", "batch_id", "ts", "action", "src", "dst", "undone"), {"undone": 0}),
    ("weekly_reports", ("id", "week_start", "created_at", "data"), {}),
    ("qa_sessions", ("id", "title", "created_at", "updated_at"), {}),
    ("qa_messages", ("id", "session_id", "role", "content", "sources", "ts"), {}),
)

_KNOWLEDGE_TABLES = (
    ("kb_folders", ("id", "path", "added_at", "last_index_at", "source"), {"source": "manual"}),
    (
        "kb_files",
        ("id", "folder_id", "path", "mtime", "size", "hash", "status", "parse_ver", "err", "embed_model"),
        {"status": "ok"},
    ),
    ("kb_collections", ("id", "name", "description", "color", "created_at"), {"description": "", "color": "#0a7d54"}),
    ("kb_collection_files", ("collection_id", "path", "added_at"), {}),
    ("kb_links", ("id", "src_path", "dst_target", "dst_path", "link_type"), {"dst_path": "", "link_type": "wikilink"}),
    (
        "kb_facts",
        (
            "id", "fid", "topic", "tier", "text", "btext", "quote", "src_path", "locator",
            "pinned", "state", "superseded_by", "mentions", "created_at", "updated_at", "vec",
        ),
        {
            "topic": "通用", "tier": "note", "quote": "", "src_path": "", "locator": "",
            "pinned": 0, "state": "active", "superseded_by": "", "mentions": 1,
        },
    ),
    ("kb_fact_events", ("id", "fid", "kind", "payload", "ts"), {}),
    (
        "kb_shadow",
        (
            "id", "action", "topic", "tier", "text", "quote", "src_path",
            "locator", "target_fid", "reason", "status", "created_at",
        ),
        {
            "topic": "通用", "tier": "note", "quote": "", "src_path": "",
            "locator": "", "target_fid": "", "reason": "", "status": "pending",
        },
    ),
    ("kb_manual_links", ("id", "src_id", "dst_id", "label", "created_at"), {"label": ""}),
    ("chunks", ("id", "file_id", "seq", "text", "btext", "vec"), {}),
    ("img_index", ("path", "mtime", "size", "descr", "ocr", "vec"), {}),
    ("img_clip", ("path", "mtime", "size", "vec", "space_id"), {"space_id": DEFAULT_CLIP_SPACE_ID}),
)

_CONTENT_STATE_COLS = (
    "path", "size", "mtime", "chars", "bytes", "err", "fts_rowid", "indexed_at", "parse_ver",
)
_WATCH_ROOT_COLS = ("id", "path", "label", "enabled", "added_at")
_FILE_INDEX_COLS = (
    "id", "root_id", "path", "name", "ext", "category",
    "size", "mtime", "pinyin", "pinyin_ini", "photo_time", "parent_name",
)

_STEP_TO_DB = {
    "step1_user": "user.db",
    "step2_knowledge": "knowledge.db",
    "step3_content": "content.db",
    "step4_catalog": "catalog.db",
}


class MigrationCancelled(Exception):
    """用户或调度器通过 cancel_event 取消迁移。"""


def needs_migration(data_dir):
    """判断是否满足 v1 → v2 迁移触发条件。"""
    base = Path(data_dir)
    return (base / V1_DB_FILENAME).is_file() and not (base / READY_FILENAME).is_file()


def load_migration_state(data_dir):
    """读取 migration_state.json（不存在或损坏返回 None）。"""
    p = Path(data_dir) / STATE_FILENAME
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json_atomic(path, payload):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise MigrationCancelled("迁移已取消")


def _emit_progress(progress_cb, step, stage, message, done=0, total=0, pct=None):
    if progress_cb is None:
        return
    if pct is None:
        base = (step - 1) * 20.0
        frac = (done / total) if total > 0 else 1.0
        pct = min(100.0, round(base + frac * 20.0, 1))
    progress_cb({
        "step": step,
        "total_steps": 5,
        "stage": stage,
        "message": message,
        "done": done,
        "total": total,
        "pct": pct,
    })


def _parent_dir_name(path):
    """提取末级父目录名（不含盘根），兼容旧 file_index 缺 parent_name 列。"""
    if not path:
        return ""
    d = os.path.dirname(path).rstrip("\\/")
    if not d or d.endswith(":"):
        return ""
    return os.path.basename(d)


def _chunk_btext(text):
    """与 backend/db.py 对齐的 CJK 二元切分（仅在旧库缺 btext 时兜底补齐）。"""
    out, buf, word = [], [], []

    def _flush_cjk():
        for i in range(len(buf) - 1):
            out.append(buf[i] + buf[i + 1])
        if len(buf) == 1:
            out.append(buf[0])
        del buf[:]

    def _flush_word():
        if word:
            out.append("".join(word))
            del word[:]

    for ch in text:
        o = ord(ch)
        if (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF
                or 0x3040 <= o <= 0x30FF or 0xF900 <= o <= 0xFAFF):
            _flush_word()
            buf.append(ch)
        elif ch.isalnum() and o < 128:
            _flush_cjk()
            word.append(ch.lower())
        else:
            _flush_cjk()
            _flush_word()
    _flush_cjk()
    _flush_word()
    return " ".join(out)


def _infer_vec_dim(blob, default_dim=1024):
    """根据落盘 BLOB 格式（F16\\x00 头或裸 float32）无依赖推断向量维度。"""
    if not blob:
        return default_dim
    if len(blob) > 4 and blob[:4] == b"F16\x00":
        body = len(blob) - 4
        if body > 0 and body % 2 == 0:
            return body // 2
    if len(blob) % 4 == 0 and len(blob) > 0:
        return len(blob) // 4
    return default_dim


def _table_exists(conn, table):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(conn, table):
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}


def _count_rows(conn, table):
    if not _table_exists(conn, table):
        return 0
    return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


def _remove_db_files(path):
    base = os.fspath(path)
    for suffix in ("", "-wal", "-shm"):
        p = base + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _cleanup_migrating_files(base_dir):
    """清理任意未完成步骤遗留的 *.migrating* 临时文件。"""
    for name in DB_NAMES:
        _remove_db_files(base_dir / f"{name}.migrating")


def _finalize_migrating_db(tmp_path, final_path):
    """将已完成校验的 .migrating 临时库 checkpoint 后原子替换为正式目标库。"""
    conn = open_readwrite(tmp_path, mmap_size=0, enable_wal=True, isolation_level=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        for target in (os.fspath(tmp_path) + suffix, os.fspath(final_path) + suffix):
            if os.path.exists(target):
                try:
                    os.remove(target)
                except OSError:
                    pass
    os.replace(tmp_path, final_path)


def _v1_signature(v1_path):
    st = os.stat(v1_path)
    wal_size = 0
    wal = os.fspath(v1_path) + "-wal"
    if os.path.isfile(wal):
        try:
            wal_size = os.path.getsize(wal)
        except OSError:
            wal_size = 0
    return {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns), "wal_size": int(wal_size)}


def _copy_table(
    src_conn,
    dst_conn,
    table,
    dst_cols,
    *,
    defaults=None,
    transform=None,
    order_col=None,
    batch_size=5000,
    cancel_event=None,
    on_batch=None,
):
    """流式复制单表（自动兼容旧库缺列），结束后严格核对 COUNT(*)。"""
    if not _table_exists(src_conn, table):
        return 0
    defaults = defaults or {}
    src_cols = _table_columns(src_conn, table)
    present_cols = [c for c in dst_cols if c in src_cols]
    if not present_cols:
        return 0

    src_total = _count_rows(src_conn, table)
    select_list = ", ".join(f'"{c}"' for c in present_cols)
    insert_cols = ", ".join(f'"{c}"' for c in dst_cols)
    placeholders = ", ".join("?" * len(dst_cols))
    insert_sql = f'INSERT INTO "{table}" ({insert_cols}) VALUES ({placeholders})'

    def _build_rows(raw_rows):
        out = []
        for r in raw_rows:
            rec = {c: defaults.get(c) for c in dst_cols}
            for i, col in enumerate(present_cols):
                val = r[i]
                if val is None and col in defaults:
                    val = defaults[col]
                rec[col] = val
            if transform is not None:
                transform(rec)
            out.append(tuple(rec[c] for c in dst_cols))
        return out

    copied = 0
    if order_col and order_col in src_cols:
        last_key = None
        key_idx = present_cols.index(order_col)
        first_sql = f'SELECT {select_list} FROM "{table}" ORDER BY "{order_col}" ASC LIMIT ?'
        next_sql = (
            f'SELECT {select_list} FROM "{table}" '
            f'WHERE "{order_col}" > ? ORDER BY "{order_col}" ASC LIMIT ?'
        )
        while True:
            _check_cancel(cancel_event)
            if last_key is None:
                raw = src_conn.execute(first_sql, (int(batch_size),)).fetchall()
            else:
                raw = src_conn.execute(next_sql, (last_key, int(batch_size))).fetchall()
            if not raw:
                break
            dst_conn.executemany(insert_sql, _build_rows(raw))
            dst_conn.commit()
            last_key = raw[-1][key_idx]
            copied += len(raw)
            if on_batch is not None:
                on_batch(copied, src_total)
    else:
        cur = src_conn.execute(f'SELECT {select_list} FROM "{table}"')
        while True:
            _check_cancel(cancel_event)
            raw = cur.fetchmany(int(batch_size))
            if not raw:
                break
            dst_conn.executemany(insert_sql, _build_rows(raw))
            dst_conn.commit()
            copied += len(raw)
            if on_batch is not None:
                on_batch(copied, src_total)

    dst_total = _count_rows(dst_conn, table)
    if dst_total != src_total:
        raise RuntimeError(f"表 {table} 行数校验不一致：源库 {src_total} != 目标库 {dst_total}")
    return dst_total


def _detect_and_apply_legacy_models(src_conn, user_conn):
    """保护老用户已有模型配置，避免升级 v2 后被迫重算向量或视觉描述。"""
    preserved = {}
    added_rows = 0

    def _setting_state(key):
        row = user_conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return False, ""
        return True, (row[0] or "").strip()

    # 1. embed_model 保护：kb_files 含 bge-m3 或无 embed_model 但已有 chunks.vec
    has_embed_row, cur_embed = _setting_state("embed_model")
    if not cur_embed:
        need_bge_m3 = False
        has_kb_files = _table_exists(src_conn, "kb_files")
        kb_cols = _table_columns(src_conn, "kb_files") if has_kb_files else set()
        if has_kb_files and "embed_model" in kb_cols:
            hit = src_conn.execute(
                "SELECT 1 FROM kb_files "
                "WHERE LOWER(TRIM(COALESCE(embed_model, ''))) = 'bge-m3' "
                "OR LOWER(TRIM(COALESCE(embed_model, ''))) LIKE 'bge-m3:%' LIMIT 1"
            ).fetchone()
            if hit:
                need_bge_m3 = True
        if not need_bge_m3 and _table_exists(src_conn, "chunks"):
            has_chunk_vec = src_conn.execute(
                "SELECT 1 FROM chunks WHERE vec IS NOT NULL AND length(vec) > 0 LIMIT 1"
            ).fetchone()
            if has_chunk_vec:
                if not has_kb_files or "embed_model" not in kb_cols:
                    need_bge_m3 = True
                else:
                    untagged = src_conn.execute(
                        "SELECT 1 FROM chunks c LEFT JOIN kb_files f ON f.id = c.file_id "
                        "WHERE c.vec IS NOT NULL AND length(c.vec) > 0 "
                        "AND TRIM(COALESCE(f.embed_model, '')) = '' LIMIT 1"
                    ).fetchone()
                    if untagged:
                        need_bge_m3 = True
        if need_bge_m3:
            user_conn.execute(
                "INSERT INTO settings(key, value) VALUES('embed_model', 'bge-m3') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
            preserved["embed_model"] = "bge-m3"
            if not has_embed_row:
                added_rows += 1

    # 2. vl_model 保护：img_index 有非空 descr 且未设 vl_model
    has_vl_row, cur_vl = _setting_state("vl_model")
    if not cur_vl and _table_exists(src_conn, "img_index"):
        img_cols = _table_columns(src_conn, "img_index")
        if "descr" in img_cols:
            has_descr = src_conn.execute(
                "SELECT 1 FROM img_index WHERE TRIM(COALESCE(descr, '')) != '' LIMIT 1"
            ).fetchone()
            if has_descr:
                user_conn.execute(
                    "INSERT INTO settings(key, value) VALUES('vl_model', 'qwen2.5vl:7b') "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
                )
                preserved["vl_model"] = "qwen2.5vl:7b"
                if not has_vl_row:
                    added_rows += 1

    if preserved:
        user_conn.commit()
    return preserved, added_rows


def _init_vector_spaces(base_dir, kn_conn):
    """在 knowledge.db 初始化 vector_spaces 元数据表（幂等）。"""
    settings = {}
    user_db = base_dir / "user.db"
    if user_db.is_file():
        uconn = open_readonly(user_db, mmap_size=0)
        try:
            for r in uconn.execute("SELECT key, value FROM settings"):
                settings[r["key"]] = r["value"]
        finally:
            uconn.close()

    chunk_vec_row = kn_conn.execute(
        "SELECT vec FROM chunks WHERE vec IS NOT NULL AND length(vec) > 0 LIMIT 1"
    ).fetchone()
    fact_vec_row = kn_conn.execute(
        "SELECT vec FROM kb_facts WHERE vec IS NOT NULL AND length(vec) > 0 LIMIT 1"
    ).fetchone()
    img_vec_row = kn_conn.execute(
        "SELECT vec FROM img_index WHERE vec IS NOT NULL AND length(vec) > 0 LIMIT 1"
    ).fetchone()
    clip_rows = kn_conn.execute(
        "SELECT DISTINCT space_id, vec FROM img_clip WHERE vec IS NOT NULL AND length(vec) > 0"
    ).fetchall()

    embed_model = (settings.get("embed_model") or "").strip()
    if not embed_model:
        row = kn_conn.execute(
            "SELECT embed_model FROM kb_files WHERE TRIM(COALESCE(embed_model, '')) != '' LIMIT 1"
        ).fetchone()
        if row:
            embed_model = row[0].strip()
    if not embed_model:
        embed_model = "bge-m3" if (chunk_vec_row or fact_vec_row or img_vec_row) else "qwen3-embedding:0.6b"

    provider = "openai" if (
        (settings.get("llm_mode") or "").strip() == "api"
        and (settings.get("embed_source") or "").strip() == "api"
    ) else "ollama"

    sample_text_vec = (
        (chunk_vec_row[0] if chunk_vec_row else None)
        or (fact_vec_row[0] if fact_vec_row else None)
        or (img_vec_row[0] if img_vec_row else None)
    )
    text_dim = _infer_vec_dim(sample_text_vec, 1024)
    now = time.time()

    spaces = [
        (f"{provider}:{embed_model}:{text_dim}", "text_chunk", provider, embed_model, text_dim, "l2", "", 1, now),
    ]
    if fact_vec_row:
        fact_dim = _infer_vec_dim(fact_vec_row[0], text_dim)
        spaces.append(
            (f"{provider}:{embed_model}:{fact_dim}:kb_fact", "kb_fact", provider, embed_model, fact_dim, "l2", "", 1, now)
        )
    if img_vec_row:
        img_dim = _infer_vec_dim(img_vec_row[0], text_dim)
        spaces.append(
            (f"{provider}:{embed_model}:{img_dim}:img_descr", "img_descr", provider, embed_model, img_dim, "l2", "", 1, now)
        )

    clip_spaces_added = set()
    for r in clip_rows:
        sid = (r["space_id"] or DEFAULT_CLIP_SPACE_ID).strip() or DEFAULT_CLIP_SPACE_ID
        if sid in clip_spaces_added:
            continue
        clip_spaces_added.add(sid)
        clip_dim = _infer_vec_dim(r["vec"], 512)
        parts = sid.split(":")
        c_provider = parts[0] if len(parts) >= 2 else "onnx"
        c_model = parts[1] if len(parts) >= 2 else "chinese-clip-vit-b16"
        spaces.append((sid, "img_clip", c_provider, c_model, clip_dim, "l2", "", 1, now))
    if DEFAULT_CLIP_SPACE_ID not in clip_spaces_added:
        spaces.append(
            (DEFAULT_CLIP_SPACE_ID, "img_clip", "onnx", "chinese-clip-vit-b16", 512, "l2", "", 1, now)
        )

    kn_conn.executemany(
        "INSERT OR IGNORE INTO vector_spaces"
        "(space_id, modality, provider, model, dim, norm, index_file, active, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        spaces,
    )
    kn_conn.commit()


def _migrate_step1_user(src_conn, base_dir, schema_path, cancel_event, progress_cb):
    _emit_progress(progress_cb, 1, "step1_user", "迁移核心用户资产 user.db", 0, len(_USER_TABLES))
    tmp_path = base_dir / "user.db.migrating"
    _remove_db_files(tmp_path)
    init_db(base_dir, "user.db", schema_path=schema_path, filename=tmp_path.name)

    counts = {}
    preserved = {}
    conn = open_readwrite(tmp_path, mmap_size=0, enable_wal=True)
    try:
        for idx, (table, cols, defaults) in enumerate(_USER_TABLES, 1):
            _check_cancel(cancel_event)
            counts[table] = _copy_table(
                src_conn, conn, table, cols, defaults=defaults, cancel_event=cancel_event
            )
            _emit_progress(progress_cb, 1, "step1_user", f"user.db: {table}", idx, len(_USER_TABLES))
        preserved, added_settings = _detect_and_apply_legacy_models(src_conn, conn)
    finally:
        conn.close()

    _finalize_migrating_db(tmp_path, base_dir / "user.db")
    return counts, preserved, added_settings


def _migrate_step2_knowledge(src_conn, base_dir, schema_path, cancel_event, progress_cb):
    _emit_progress(progress_cb, 2, "step2_knowledge", "迁移知识库与向量 knowledge.db", 0, len(_KNOWLEDGE_TABLES))
    tmp_path = base_dir / "knowledge.db.migrating"
    _remove_db_files(tmp_path)
    init_db(base_dir, "knowledge.db", schema_path=schema_path, filename=tmp_path.name)

    def _fill_btext(rec):
        if rec.get("btext") is None and rec.get("text"):
            rec["btext"] = _chunk_btext(rec["text"])

    def _fill_clip_space(rec):
        if not rec.get("space_id"):
            rec["space_id"] = DEFAULT_CLIP_SPACE_ID

    counts = {}
    conn = open_readwrite(tmp_path, mmap_size=0, enable_wal=True, foreign_keys=True)
    try:
        for idx, (table, cols, defaults) in enumerate(_KNOWLEDGE_TABLES, 1):
            _check_cancel(cancel_event)
            transform = None
            if table in ("chunks", "kb_facts"):
                transform = _fill_btext
            elif table == "img_clip":
                transform = _fill_clip_space
            order_col = "id" if "id" in cols else None
            counts[table] = _copy_table(
                src_conn,
                conn,
                table,
                cols,
                defaults=defaults,
                transform=transform,
                order_col=order_col,
                batch_size=5000,
                cancel_event=cancel_event,
            )
            _emit_progress(progress_cb, 2, "step2_knowledge", f"knowledge.db: {table}", idx, len(_KNOWLEDGE_TABLES))

        # 核对触发器同步生成的 FTS 行数
        chunk_fts_n = _count_rows(conn, "chunk_fts")
        if chunk_fts_n != counts.get("chunks", 0):
            raise RuntimeError(f"chunk_fts 行数不一致：{chunk_fts_n} != {counts.get('chunks', 0)}")
        facts_fts_n = _count_rows(conn, "kb_facts_fts")
        if facts_fts_n != counts.get("kb_facts", 0):
            raise RuntimeError(f"kb_facts_fts 行数不一致：{facts_fts_n} != {counts.get('kb_facts', 0)}")
        counts["chunk_fts"] = chunk_fts_n
        counts["kb_facts_fts"] = facts_fts_n

        _init_vector_spaces(base_dir, conn)
        counts["vector_spaces"] = _count_rows(conn, "vector_spaces")
    finally:
        conn.close()

    _finalize_migrating_db(tmp_path, base_dir / "knowledge.db")
    return counts


def _migrate_step3_content(src_conn, base_dir, schema_path, cancel_event, progress_cb):
    _emit_progress(progress_cb, 3, "step3_content", "迁移文档正文索引 content.db", 0, 2)
    tmp_path = base_dir / "content.db.migrating"
    _remove_db_files(tmp_path)
    init_db(base_dir, "content.db", schema_path=schema_path, filename=tmp_path.name)

    counts = {}
    conn = open_readwrite(tmp_path, mmap_size=0, enable_wal=True)
    try:
        _check_cancel(cancel_event)
        counts["doc_content_state"] = _copy_table(
            src_conn, conn, "doc_content_state", _CONTENT_STATE_COLS, batch_size=2000, cancel_event=cancel_event
        )
        _emit_progress(progress_cb, 3, "step3_content", "content.db: doc_content_state", 1, 2)

        # doc_content_fts 必须保留原 rowid 以保持与 doc_content_state.fts_rowid 一致
        fts_src_total = _count_rows(src_conn, "doc_content_fts")
        if fts_src_total > 0:
            last_rowid = None
            while True:
                _check_cancel(cancel_event)
                if last_rowid is None:
                    rows = src_conn.execute(
                        "SELECT rowid, body FROM doc_content_fts ORDER BY rowid ASC LIMIT 1000"
                    ).fetchall()
                else:
                    rows = src_conn.execute(
                        "SELECT rowid, body FROM doc_content_fts "
                        "WHERE rowid > ? ORDER BY rowid ASC LIMIT 1000",
                        (last_rowid,),
                    ).fetchall()
                if not rows:
                    break
                conn.executemany(
                    "INSERT INTO doc_content_fts(rowid, body) VALUES(?, ?)",
                    [(r[0], r[1]) for r in rows],
                )
                conn.commit()
                last_rowid = rows[-1][0]
        fts_dst_total = _count_rows(conn, "doc_content_fts")
        if fts_dst_total != fts_src_total:
            raise RuntimeError(f"doc_content_fts 行数不一致：源库 {fts_src_total} != 目标库 {fts_dst_total}")
        counts["doc_content_fts"] = fts_dst_total
        _emit_progress(progress_cb, 3, "step3_content", "content.db: doc_content_fts", 2, 2)
    finally:
        conn.close()

    _finalize_migrating_db(tmp_path, base_dir / "content.db")
    return counts


def _migrate_step4_catalog(src_conn, base_dir, schema_path, batch_size, cancel_event, progress_cb):
    src_fi_total = _count_rows(src_conn, "file_index")
    _emit_progress(progress_cb, 4, "step4_catalog", "迁移全盘文件索引 catalog.db", 0, max(1, src_fi_total))
    tmp_path = base_dir / "catalog.db.migrating"
    _remove_db_files(tmp_path)
    init_db(base_dir, "catalog.db", schema_path=schema_path, filename=tmp_path.name)

    def _fill_parent_name(rec):
        if rec.get("parent_name") is None:
            rec["parent_name"] = _parent_dir_name(rec.get("path"))

    counts = {}
    conn = open_readwrite(tmp_path, mmap_size=0, enable_wal=True)
    try:
        _check_cancel(cancel_event)
        # 独占临时库批量灌入优化：先卸载辅助 B-tree 索引与逐行 FTS 触发器，
        # 灌完 file_index 后在 SQLite C 引擎内一次性构建 file_fts，最后幂等恢复全部索引与触发器。
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -131072")
        for trig in ("fi_ai", "fi_ad", "fi_au"):
            conn.execute(f'DROP TRIGGER IF EXISTS "{trig}"')
        for idx_name in (
            "idx_fi_root",
            "idx_fi_category",
            "idx_fi_stats",
            "idx_fi_mtime",
            "idx_fi_size",
            "idx_fi_name",
        ):
            conn.execute(f'DROP INDEX IF EXISTS "{idx_name}"')
        conn.commit()

        counts["watch_roots"] = _copy_table(
            src_conn, conn, "watch_roots", _WATCH_ROOT_COLS, defaults={"enabled": 1}, cancel_event=cancel_event
        )
        counts["file_index"] = _copy_table(
            src_conn,
            conn,
            "file_index",
            _FILE_INDEX_COLS,
            transform=_fill_parent_name,
            order_col="id",
            batch_size=max(1, int(batch_size)),
            cancel_event=cancel_event,
            on_batch=lambda done, total: _emit_progress(
                progress_cb, 4, "step4_catalog", f"catalog.db: file_index {done}/{total}", done, max(1, total)
            ),
        )
        _check_cancel(cancel_event)
        _emit_progress(
            progress_cb,
            4,
            "step4_catalog",
            f"catalog.db: 构建全盘 FTS 检索索引 ({counts['file_index']})",
            max(1, counts["file_index"]),
            max(1, src_fi_total),
        )
        conn.execute(
            "INSERT INTO file_fts(rowid, name, parent_name, pinyin, pinyin_ini) "
            "SELECT id, name, COALESCE(parent_name, ''), pinyin, pinyin_ini "
            "FROM file_index ORDER BY id"
        )
        conn.commit()
        fts_total = _count_rows(conn, "file_fts")
        if fts_total != counts["file_index"]:
            raise RuntimeError(f"file_fts 行数不一致：{fts_total} != {counts['file_index']}")
        counts["file_fts"] = fts_total
        conn.execute("PRAGMA synchronous = NORMAL")
    finally:
        conn.close()

    # 按权威 schema-v2.sql 幂等重建 6 个辅助索引与 3 个 FTS 维护触发器
    _check_cancel(cancel_event)
    init_db(base_dir, "catalog.db", schema_path=schema_path, filename=tmp_path.name)
    _finalize_migrating_db(tmp_path, base_dir / "catalog.db")
    return counts


def _verify_all_dbs_ready(base_dir, src_conn, added_settings=0):
    """Step 5 统一复核四库 schema_version 与全部表 COUNT(*)（覆盖断点续传场景）。"""
    db_checks = {
        "user.db": [t for t, _, _ in _USER_TABLES],
        "knowledge.db": [t for t, _, _ in _KNOWLEDGE_TABLES],
        "content.db": ["doc_content_state", "doc_content_fts"],
        "catalog.db": ["watch_roots", "file_index"],
    }
    for name in DB_NAMES:
        p = base_dir / name
        if not p.is_file():
            raise RuntimeError(f"最终校验失败：缺少目标库 {name}")
        c = open_readonly(p, mmap_size=0)
        try:
            ver = get_schema_version(c)
            if ver != SCHEMA_VERSION:
                raise RuntimeError(f"最终校验失败：{name} schema_version={ver!r} != {SCHEMA_VERSION!r}")
            for tbl in db_checks[name]:
                expected = _count_rows(src_conn, tbl)
                if name == "user.db" and tbl == "settings":
                    expected += int(added_settings)
                actual = _count_rows(c, tbl)
                if actual != expected:
                    raise RuntimeError(f"最终行数校验失败：{name}.{tbl} 期望 {expected} != 实际 {actual}")
            if name == "catalog.db":
                fi_n = _count_rows(c, "file_index")
                fts_n = _count_rows(c, "file_fts")
                if fts_n != fi_n:
                    raise RuntimeError(f"最终校验失败：catalog.db file_fts={fts_n} != file_index={fi_n}")
            elif name == "knowledge.db":
                if _count_rows(c, "chunk_fts") != _count_rows(c, "chunks"):
                    raise RuntimeError("最终校验失败：knowledge.db chunk_fts 行数与 chunks 不一致")
                if _count_rows(c, "kb_facts_fts") != _count_rows(c, "kb_facts"):
                    raise RuntimeError("最终校验失败：knowledge.db kb_facts_fts 行数与 kb_facts 不一致")
        finally:
            c.close()


def _archive_v1_db(base_dir, v1_path):
    backups_dir = base_dir / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    archive_path = backups_dir / f"filebutler-v1-migrated-{ts}.db"
    seq = 1
    while archive_path.exists():
        archive_path = backups_dir / f"filebutler-v1-migrated-{ts}-{seq}.db"
        seq += 1

    shutil.move(os.fspath(v1_path), os.fspath(archive_path))
    for suffix in ("-wal", "-shm"):
        side = Path(os.fspath(v1_path) + suffix)
        if side.is_file():
            shutil.move(os.fspath(side), os.fspath(archive_path) + suffix)
    return archive_path


def _is_step_already_valid(base_dir, step_key, completed_steps):
    if step_key not in completed_steps:
        return False
    db_name = _STEP_TO_DB[step_key]
    p = base_dir / db_name
    if not p.is_file():
        return False
    try:
        c = open_readonly(p, mmap_size=0)
        try:
            return get_schema_version(c) == SCHEMA_VERSION
        finally:
            c.close()
    except sqlite3.Error:
        return False


def migrate_v1_to_v2(
    data_dir,
    progress_cb=None,
    cancel_event=None,
    archive_v1=True,
    skip_space_check=False,
    *,
    min_free_bytes=None,
    space_multiplier=DEFAULT_SPACE_MULTIPLIER,
    min_space_floor=DEFAULT_MIN_SPACE_FLOOR,
    batch_size=DEFAULT_CATALOG_BATCH_SIZE,
    schema_path=None,
    disk_usage_fn=None,
):
    """将 v1 `filebutler.db` 只读无损迁移为 v2 四库，支持断点续传与安全回滚。"""
    base_dir = Path(os.path.abspath(os.fspath(data_dir)))
    v1_path = base_dir / V1_DB_FILENAME
    ready_path = base_dir / READY_FILENAME
    state_path = base_dir / STATE_FILENAME

    if ready_path.is_file():
        try:
            ready_info = json.loads(ready_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ready_info = {}
        return {
            "ok": True,
            "already_migrated": True,
            "schema_version": SCHEMA_VERSION,
            "counts": ready_info.get("counts", {}),
            "preserved_models": ready_info.get("preserved_models", {}),
            "archived_v1_path": ready_info.get("archived_v1_path"),
        }

    if not v1_path.is_file():
        return {
            "ok": False,
            "code": "v1_not_found",
            "error": f"未找到旧版数据库：{v1_path}",
        }

    sig = _v1_signature(v1_path)
    v1_total_size = sig["size"] + sig["wal_size"]
    required_bytes = (
        int(min_free_bytes)
        if min_free_bytes is not None
        else max(int(v1_total_size * float(space_multiplier)), int(min_space_floor))
    )

    if not skip_space_check:
        usage_fn = disk_usage_fn or shutil.disk_usage
        free_bytes = int(usage_fn(os.fspath(base_dir)).free)
        if free_bytes < required_bytes:
            return {
                "ok": False,
                "code": "insufficient_space",
                "error": (
                    f"磁盘剩余空间不足（至少需要 {required_bytes // (1024 * 1024)} MB，"
                    f"当前可用 {free_bytes // (1024 * 1024)} MB）"
                ),
                "required_bytes": required_bytes,
                "free_bytes": free_bytes,
                "v1_size": v1_total_size,
            }

    # 加载断点状态（同源库才复用已完成步骤）
    prev = load_migration_state(base_dir)
    if prev and prev.get("source_sig") == sig:
        completed_steps = [
            s for s in prev.get("completed_steps", [])
            if s in _STEP_TO_DB and _is_step_already_valid(base_dir, s, prev.get("completed_steps", []))
        ]
        counts = dict(prev.get("counts", {}))
        preserved_models = dict(prev.get("preserved_models", {}))
        added_settings = int(prev.get("added_settings", 0))
        started_at = prev.get("started_at", time.time())
    else:
        completed_steps = []
        counts = {}
        preserved_models = {}
        added_settings = 0
        started_at = time.time()

    state = {
        "schema_version": SCHEMA_VERSION,
        "status": "in_progress",
        "source_db": V1_DB_FILENAME,
        "source_sig": sig,
        "completed_steps": completed_steps,
        "counts": counts,
        "preserved_models": preserved_models,
        "added_settings": added_settings,
        "started_at": started_at,
        "updated_at": time.time(),
        "error": "",
    }
    _cleanup_migrating_files(base_dir)
    _write_json_atomic(state_path, state)

    resumed_steps = list(completed_steps)
    src_conn = open_readonly(v1_path, mmap_size=0)
    try:
        # Step 1: user.db
        if "step1_user" not in state["completed_steps"]:
            _check_cancel(cancel_event)
            u_counts, preserved, added_cnt = _migrate_step1_user(
                src_conn, base_dir, schema_path, cancel_event, progress_cb
            )
            state["counts"]["user.db"] = u_counts
            state["preserved_models"].update(preserved)
            state["added_settings"] = added_cnt
            state["completed_steps"].append("step1_user")
            state["updated_at"] = time.time()
            _write_json_atomic(state_path, state)
        else:
            _emit_progress(progress_cb, 1, "step1_user", "跳过已完成：user.db", 1, 1)

        # Step 2: knowledge.db
        if "step2_knowledge" not in state["completed_steps"]:
            _check_cancel(cancel_event)
            k_counts = _migrate_step2_knowledge(
                src_conn, base_dir, schema_path, cancel_event, progress_cb
            )
            state["counts"]["knowledge.db"] = k_counts
            state["completed_steps"].append("step2_knowledge")
            state["updated_at"] = time.time()
            _write_json_atomic(state_path, state)
        else:
            _emit_progress(progress_cb, 2, "step2_knowledge", "跳过已完成：knowledge.db", 1, 1)

        # Step 3: content.db
        if "step3_content" not in state["completed_steps"]:
            _check_cancel(cancel_event)
            c_counts = _migrate_step3_content(
                src_conn, base_dir, schema_path, cancel_event, progress_cb
            )
            state["counts"]["content.db"] = c_counts
            state["completed_steps"].append("step3_content")
            state["updated_at"] = time.time()
            _write_json_atomic(state_path, state)
        else:
            _emit_progress(progress_cb, 3, "step3_content", "跳过已完成：content.db", 1, 1)

        # Step 4: catalog.db
        if "step4_catalog" not in state["completed_steps"]:
            _check_cancel(cancel_event)
            cat_counts = _migrate_step4_catalog(
                src_conn, base_dir, schema_path, batch_size, cancel_event, progress_cb
            )
            state["counts"]["catalog.db"] = cat_counts
            state["completed_steps"].append("step4_catalog")
            state["updated_at"] = time.time()
            _write_json_atomic(state_path, state)
        else:
            _emit_progress(progress_cb, 4, "step4_catalog", "跳过已完成：catalog.db", 1, 1)

        # Step 5: 最终全量行数与完整性校验（必须在关闭只读 src_conn 前完成）
        _check_cancel(cancel_event)
        _emit_progress(progress_cb, 5, "step5_finalize", "校验四库并写入 v2_ready.json", 0, 2)
        _verify_all_dbs_ready(base_dir, src_conn, added_settings=state["added_settings"])
        _emit_progress(progress_cb, 5, "step5_finalize", "四库完整性核验通过", 1, 2)
    except MigrationCancelled as e:
        src_conn.close()
        src_conn = None
        _cleanup_migrating_files(base_dir)
        state["status"] = "cancelled"
        state["error"] = str(e)
        state["updated_at"] = time.time()
        _write_json_atomic(state_path, state)
        return {
            "ok": False,
            "cancelled": True,
            "code": "cancelled",
            "error": str(e),
            "completed_steps": list(state["completed_steps"]),
        }
    except Exception as e:
        src_conn.close()
        src_conn = None
        _cleanup_migrating_files(base_dir)
        state["status"] = "failed"
        state["error"] = str(e)
        state["updated_at"] = time.time()
        _write_json_atomic(state_path, state)
        return {
            "ok": False,
            "cancelled": False,
            "code": "failed",
            "error": str(e),
            "completed_steps": list(state["completed_steps"]),
        }
    finally:
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass

    # 关闭只读连接后再归档并写入 v2_ready.json（确保 Windows 下文件句柄已完全释放）
    try:
        archived_path = None
        if archive_v1 and v1_path.is_file():
            archived_path = str(_archive_v1_db(base_dir, v1_path))

        finished_at = time.time()
        ready_payload = {
            "schema_version": SCHEMA_VERSION,
            "migrated_at": finished_at,
            "source_db": V1_DB_FILENAME,
            "source_sig": sig,
            "counts": state["counts"],
            "preserved_models": state["preserved_models"],
            "archived_v1_path": archived_path,
        }
        _write_json_atomic(ready_path, ready_payload)

        state["status"] = "completed"
        state["completed_steps"] = list(state["completed_steps"]) + ["step5_finalize"]
        state["archived_v1_path"] = archived_path
        state["updated_at"] = finished_at
        _write_json_atomic(state_path, state)
        _emit_progress(progress_cb, 5, "step5_finalize", "迁移完成", 2, 2, pct=100.0)

        return {
            "ok": True,
            "already_migrated": False,
            "schema_version": SCHEMA_VERSION,
            "counts": state["counts"],
            "preserved_models": state["preserved_models"],
            "resumed_steps": resumed_steps,
            "archived_v1_path": archived_path,
        }
    except Exception as e:
        _cleanup_migrating_files(base_dir)
        state["status"] = "failed"
        state["error"] = str(e)
        state["updated_at"] = time.time()
        _write_json_atomic(state_path, state)
        return {
            "ok": False,
            "cancelled": False,
            "code": "failed",
            "error": str(e),
            "completed_steps": list(state["completed_steps"]),
        }
