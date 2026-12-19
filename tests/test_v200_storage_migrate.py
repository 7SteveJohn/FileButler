"""FileButler v2.0.0 Phase 1 Lane A 综合测试：
1. 四库 Schema 分段解析与幂等初始化（schema.py）
2. Single-Writer 权限隔离与强制只读拦截（multi_db.py）
3. sync_outbox / sync_cursor 跨库同步（worker 零写 user.db）
4. 安全 VACUUM（活连接 mmap 暂停/恢复、磁盘空间不足早退并必调 on_done）
5. 完整 v1 模拟库只读迁移 + 原库 SHA-256 100% 一致校验（archive_v1=False & True）
6. 老用户 bge-m3 / qwen2.5vl:7b 自动保护 + 旧库缺列兼容（parent_name/photo_time/space_id 等）
7. 磁盘空间预检、取消回滚、异常回滚与断点续传幂等

安全声明：所有测试仅使用独立 tempfile.TemporaryDirectory，严禁读写任何真实用户数据目录。
"""
import hashlib
import json
import os
import sqlite3
import struct
import sys
import tempfile
import threading
from collections import namedtuple
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from worker.storage import (  # noqa: E402
    DB_NAMES,
    MMAP_SIZE,
    SCHEMA_VERSION,
    MultiDbStore,
    ReadOnlyViolationError,
    consume_outbox,
    enqueue_outbox,
    find_schema_path,
    get_schema_version,
    init_all,
    init_db,
    load_migration_state,
    load_schema_sections,
    migrate_v1_to_v2,
    needs_migration,
    open_readonly,
)

PASS = 0
FAIL = 0
_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {name}" + (f" -> {detail}" if detail else ""))


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def make_f16_vec(dim, seed=1.0):
    # 生成合法 F16\x00 魔数头 + float16 字节流（零 numpy 依赖）
    vals = [seed * ((i % 7) + 1) * 0.01 for i in range(dim)]
    return b"F16\x00" + struct.pack(f"<{dim}e", *vals)


def make_f32_vec(dim, seed=1.0):
    vals = [seed * ((i % 5) + 1) * 0.02 for i in range(dim)]
    return struct.pack(f"<{dim}f", *vals)


def create_full_v1_db(
    db_path,
    *,
    num_files=120,
    with_bge_m3_tag=True,
    with_chunk_vecs=True,
    with_img_descr=True,
    preset_settings=None,
    legacy_missing_cols=False,
    use_wal=False,
):
    """构造完整模拟 v1 filebutler.db（覆盖全部 26 张业务表 + 4 张 FTS）。"""
    conn = sqlite3.connect(os.fspath(db_path))
    try:
        if use_wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE rules (id INTEGER PRIMARY KEY AUTOINCREMENT, pattern TEXT NOT NULL, category TEXT NOT NULL, sub TEXT, enabled INTEGER DEFAULT 1);
        CREATE TABLE favorites (path TEXT PRIMARY KEY, note TEXT, created_at REAL);
        CREATE TABLE exclude_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, added_at REAL);
        CREATE TABLE tags (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL);
        CREATE TABLE file_tags (path TEXT NOT NULL, tag_id INTEGER NOT NULL, PRIMARY KEY (path, tag_id));
        CREATE TABLE organize_templates (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, target_root TEXT, images_by_year INTEGER DEFAULT 1, created_at REAL);
        CREATE TABLE operations (id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, ts REAL, action TEXT, src TEXT, dst TEXT, undone INTEGER DEFAULT 0);
        CREATE TABLE weekly_reports (id INTEGER PRIMARY KEY AUTOINCREMENT, week_start TEXT UNIQUE, created_at REAL, data TEXT);
        CREATE TABLE qa_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, created_at REAL, updated_at REAL);
        CREATE TABLE qa_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL, role TEXT, content TEXT, sources TEXT, ts REAL);

        CREATE TABLE watch_roots (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, label TEXT, enabled INTEGER DEFAULT 1, added_at REAL);
        """)
        if legacy_missing_cols:
            conn.executescript("""
            CREATE TABLE file_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                root_id INTEGER, path TEXT UNIQUE NOT NULL, name TEXT, ext TEXT,
                category TEXT, size INTEGER, mtime REAL
            );
            CREATE TABLE kb_folders (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, added_at REAL, last_index_at REAL);
            CREATE TABLE kb_files (id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id INTEGER NOT NULL, path TEXT UNIQUE NOT NULL, mtime REAL, size INTEGER, hash TEXT, status TEXT DEFAULT 'ok');
            CREATE TABLE img_index (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, descr TEXT, vec BLOB);
            CREATE TABLE doc_content_state (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, chars INTEGER, bytes INTEGER, err TEXT, fts_rowid INTEGER, indexed_at REAL);
            """)
        else:
            conn.executescript("""
            CREATE TABLE file_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                root_id INTEGER, path TEXT UNIQUE NOT NULL, name TEXT, ext TEXT,
                category TEXT, size INTEGER, mtime REAL,
                pinyin TEXT, pinyin_ini TEXT, photo_time REAL, parent_name TEXT
            );
            CREATE TABLE kb_folders (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, added_at REAL, last_index_at REAL, source TEXT DEFAULT 'manual');
            CREATE TABLE kb_files (id INTEGER PRIMARY KEY AUTOINCREMENT, folder_id INTEGER NOT NULL, path TEXT UNIQUE NOT NULL, mtime REAL, size INTEGER, hash TEXT, status TEXT DEFAULT 'ok', parse_ver TEXT, err TEXT, embed_model TEXT);
            CREATE TABLE img_index (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, descr TEXT, ocr TEXT, vec BLOB);
            CREATE TABLE doc_content_state (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, chars INTEGER, bytes INTEGER, err TEXT, fts_rowid INTEGER, indexed_at REAL, parse_ver TEXT);
            """)

        # 其余知识库与旧版 img_clip（故意无 space_id 列，模拟 v1 真实表结构）
        conn.executescript("""
        CREATE TABLE kb_collections (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, description TEXT DEFAULT '', color TEXT DEFAULT '#0a7d54', created_at REAL);
        CREATE TABLE kb_collection_files (collection_id INTEGER NOT NULL, path TEXT NOT NULL, added_at REAL, PRIMARY KEY (collection_id, path));
        CREATE TABLE kb_links (id INTEGER PRIMARY KEY AUTOINCREMENT, src_path TEXT NOT NULL, dst_target TEXT NOT NULL, dst_path TEXT DEFAULT '', link_type TEXT DEFAULT 'wikilink');
        CREATE TABLE kb_facts (id INTEGER PRIMARY KEY AUTOINCREMENT, fid TEXT UNIQUE NOT NULL, topic TEXT DEFAULT '通用', tier TEXT DEFAULT 'note', text TEXT NOT NULL, btext TEXT, quote TEXT DEFAULT '', src_path TEXT DEFAULT '', locator TEXT DEFAULT '', pinned INTEGER DEFAULT 0, state TEXT DEFAULT 'active', superseded_by TEXT DEFAULT '', mentions INTEGER DEFAULT 1, created_at REAL, updated_at REAL, vec BLOB);
        CREATE TABLE kb_fact_events (id INTEGER PRIMARY KEY AUTOINCREMENT, fid TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, ts REAL NOT NULL);
        CREATE TABLE kb_shadow (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, topic TEXT DEFAULT '通用', tier TEXT DEFAULT 'note', text TEXT NOT NULL, quote TEXT DEFAULT '', src_path TEXT DEFAULT '', locator TEXT DEFAULT '', target_fid TEXT DEFAULT '', reason TEXT DEFAULT '', status TEXT DEFAULT 'pending', created_at REAL);
        CREATE TABLE kb_manual_links (id INTEGER PRIMARY KEY AUTOINCREMENT, src_id TEXT NOT NULL, dst_id TEXT NOT NULL, label TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, UNIQUE(src_id, dst_id));
        CREATE TABLE chunks (id INTEGER PRIMARY KEY AUTOINCREMENT, file_id INTEGER NOT NULL, seq INTEGER, text TEXT, btext TEXT, vec BLOB);
        CREATE TABLE img_clip (path TEXT PRIMARY KEY, mtime REAL, size INTEGER, vec BLOB);
        CREATE VIRTUAL TABLE doc_content_fts USING fts5(body, tokenize='trigram');
        """)

        now = 1733600000.0
        # 1. user.db 11 表数据
        base_settings = {"theme": "dark", "lang": "zh-CN"}
        if preset_settings:
            base_settings.update(preset_settings)
        conn.executemany("INSERT INTO settings(key, value) VALUES(?, ?)", list(base_settings.items()))
        conn.executemany(
            "INSERT INTO rules(pattern, category, sub, enabled) VALUES(?, ?, ?, ?)",
            [("pdf", "文档", "PDF", 1), ("png", "图片", "截图", 1)],
        )
        conn.execute(
            "INSERT INTO favorites(path, note, created_at) VALUES(?, ?, ?)",
            (r"C:\sandbox\工作\季度报告.pdf", "重要", now),
        )
        conn.execute(
            "INSERT INTO exclude_rules(path, added_at) VALUES(?, ?)",
            (r"C:\sandbox\node_modules", now),
        )
        conn.executemany("INSERT INTO tags(id, name) VALUES(?, ?)", [(1, "财务"), (2, "重要")])
        conn.executemany(
            "INSERT INTO file_tags(path, tag_id) VALUES(?, ?)",
            [(r"C:\sandbox\工作\季度报告.pdf", 1), (r"C:\sandbox\工作\季度报告.pdf", 2)],
        )
        conn.execute(
            "INSERT INTO organize_templates(name, target_root, images_by_year, created_at) VALUES(?, ?, ?, ?)",
            ("默认整理", r"C:\sandbox\Archive", 1, now),
        )
        conn.execute(
            "INSERT INTO operations(batch_id, ts, action, src, dst, undone) VALUES(?, ?, ?, ?, ?, ?)",
            ("b-001", now, "move", r"C:\sandbox\a.pdf", r"C:\sandbox\工作\a.pdf", 0),
        )
        conn.execute(
            "INSERT INTO weekly_reports(week_start, created_at, data) VALUES(?, ?, ?)",
            ("2026-12-07", now, '{"files": 120}'),
        )
        conn.execute(
            "INSERT INTO qa_sessions(id, title, created_at, updated_at) VALUES(?, ?, ?, ?)",
            (1, "预算复盘", now, now),
        )
        conn.executemany(
            "INSERT INTO qa_messages(session_id, role, content, sources, ts) VALUES(?, ?, ?, ?, ?)",
            [
                (1, "user", "Q4 预算多少？", "[]", now),
                (1, "assistant", "Q4 预算为 100 万。", '["季度报告.pdf"]', now + 1),
            ],
        )

        # 2. knowledge.db 表数据
        if legacy_missing_cols:
            conn.execute(
                "INSERT INTO kb_folders(id, path, added_at, last_index_at) VALUES(1, ?, ?, ?)",
                (r"C:\sandbox\kb", now, now),
            )
            conn.execute(
                "INSERT INTO kb_files(id, folder_id, path, mtime, size, hash, status) VALUES(1, 1, ?, ?, 2048, 'abc', 'ok')",
                (r"C:\sandbox\kb\架构笔记.md", now),
            )
        else:
            conn.execute(
                "INSERT INTO kb_folders(id, path, added_at, last_index_at, source) VALUES(1, ?, ?, ?, 'manual')",
                (r"C:\sandbox\kb", now, now),
            )
            conn.execute(
                "INSERT INTO kb_files(id, folder_id, path, mtime, size, hash, status, parse_ver, err, embed_model) "
                "VALUES(1, 1, ?, ?, 2048, 'abc', 'ok', 'v3', NULL, ?)",
                (r"C:\sandbox\kb\架构笔记.md", now, "bge-m3" if with_bge_m3_tag else ""),
            )
        conn.execute(
            "INSERT INTO kb_collections(id, name, description, color, created_at) VALUES(1, '核心项目', '架构', '#0a7d54', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO kb_collection_files(collection_id, path, added_at) VALUES(1, ?, ?)",
            (r"C:\sandbox\kb\架构笔记.md", now),
        )
        conn.execute(
            "INSERT INTO kb_links(src_path, dst_target, dst_path, link_type) VALUES(?, '设计方案', ?, 'wikilink')",
            (r"C:\sandbox\kb\架构笔记.md", r"C:\sandbox\kb\设计方案.md"),
        )
        fact_vec = make_f16_vec(1024, 0.5) if with_chunk_vecs else None
        conn.execute(
            "INSERT INTO kb_facts(id, fid, topic, tier, text, btext, quote, src_path, locator, pinned, state, mentions, created_at, updated_at, vec) "
            "VALUES(1, 'fact-001', '架构', 'core', '四库单写者策略', '四库 库单 单写 写者 者策 策略', 'Single-Writer', ?, 'L10', 1, 'active', 3, ?, ?, ?)",
            (r"C:\sandbox\kb\架构笔记.md", now, now, fact_vec),
        )
        conn.execute(
            "INSERT INTO kb_fact_events(fid, kind, payload, ts) VALUES('fact-001', 'add', '{\"ok\":true}', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO kb_shadow(action, topic, tier, text, src_path, status, created_at) "
            "VALUES('ADD', '架构', 'note', '候选事实', ?, 'pending', ?)",
            (r"C:\sandbox\kb\架构笔记.md", now),
        )
        conn.execute(
            "INSERT INTO kb_manual_links(src_id, dst_id, label, created_at) VALUES('fact-001', 'doc-001', '依据', ?)",
            (now,),
        )

        chunk_vec1 = make_f16_vec(1024, 1.0) if with_chunk_vecs else None
        chunk_vec2 = make_f32_vec(1024, 2.0) if with_chunk_vecs else None
        conn.executemany(
            "INSERT INTO chunks(id, file_id, seq, text, btext, vec) VALUES(?, 1, ?, ?, ?, ?)",
            [
                (1, 0, "FileButler 四库架构拆分方案", None if legacy_missing_cols else "filebutler 四库 库架 架构 构拆 拆分 分方 方案", chunk_vec1),
                (2, 1, "USearch SIMD 向量索引设计", "usearch simd 向量 量索 索引 引设 设计", chunk_vec2),
            ],
        )

        img_vec = make_f16_vec(1024, 0.8) if with_img_descr else None
        if with_img_descr:
            if legacy_missing_cols:
                conn.execute(
                    "INSERT INTO img_index(path, mtime, size, descr, vec) VALUES(?, ?, 40960, '窗台上的橘猫晒太阳', ?)",
                    (r"C:\sandbox\照片\cat.jpg", now, img_vec),
                )
            else:
                conn.execute(
                    "INSERT INTO img_index(path, mtime, size, descr, ocr, vec) VALUES(?, ?, 40960, '窗台上的橘猫晒太阳', 'CAT-2026', ?)",
                    (r"C:\sandbox\照片\cat.jpg", now, img_vec),
                )

        clip_blob = make_f16_vec(512, 0.3)
        conn.execute(
            "INSERT INTO img_clip(path, mtime, size, vec) VALUES(?, ?, 40960, ?)",
            (r"C:\sandbox\照片\cat.jpg", now, clip_blob),
        )

        # 3. content.db 表数据（使用非连续 rowid 验证精确 rowid 保留）
        conn.execute("INSERT INTO doc_content_fts(rowid, body) VALUES(17, '四库单写者与离线发件箱设计说明书')")
        conn.execute("INSERT INTO doc_content_fts(rowid, body) VALUES(42, '年度财务预算总表 2026')")
        if legacy_missing_cols:
            conn.executemany(
                "INSERT INTO doc_content_state(path, size, mtime, chars, bytes, err, fts_rowid, indexed_at) "
                "VALUES(?, 1024, ?, 18, 54, NULL, ?, ?)",
                [
                    (r"C:\sandbox\工作\架构.txt", now, 17, now),
                    (r"C:\sandbox\工作\预算.txt", now, 42, now),
                ],
            )
        else:
            conn.executemany(
                "INSERT INTO doc_content_state(path, size, mtime, chars, bytes, err, fts_rowid, indexed_at, parse_ver) "
                "VALUES(?, 1024, ?, 18, 54, NULL, ?, ?, 'v3')",
                [
                    (r"C:\sandbox\工作\架构.txt", now, 17, now),
                    (r"C:\sandbox\工作\预算.txt", now, 42, now),
                ],
            )

        # 4. catalog.db 表数据
        conn.execute(
            "INSERT INTO watch_roots(id, path, label, enabled, added_at) VALUES(1, ?, '工作盘', 1, ?)",
            (r"C:\sandbox", now),
        )
        for i in range(1, num_files + 1):
            fname = f"测试文档_{i:03d}.pdf" if i % 2 else f"旅行照片_{i:03d}.jpg"
            parent = "工作文档" if i % 2 else "相册2026"
            fpath = rf"C:\sandbox\{parent}\{fname}"
            ext = "pdf" if i % 2 else "jpg"
            cat = "文档" if i % 2 else "图片"
            if legacy_missing_cols:
                conn.execute(
                    "INSERT INTO file_index(id, root_id, path, name, ext, category, size, mtime) "
                    "VALUES(?, 1, ?, ?, ?, ?, ?, ?)",
                    (i, fpath, fname, ext, cat, 1000 + i, now + i),
                )
            else:
                conn.execute(
                    "INSERT INTO file_index(id, root_id, path, name, ext, category, size, mtime, pinyin, pinyin_ini, photo_time, parent_name) "
                    "VALUES(?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (i, fpath, fname, ext, cat, 1000 + i, now + i, f"ceshi{i}", f"cs{i}", 0.0 if i % 2 else now, parent),
                )
        conn.commit()
    finally:
        conn.close()
    return {"clip_blob": clip_blob}


def test_schema_init():
    p = find_schema_path()
    check("T1.1 找到 contracts/schema-v2.sql", p.is_file() and p.name == "schema-v2.sql")
    sections = load_schema_sections()
    check("T1.2 精确解析 4 个 @db 分段", set(sections.keys()) == set(DB_NAMES))

    with tempfile.TemporaryDirectory(prefix="fb_v2_schema 空间_") as td:
        paths = init_all(td)
        check("T1.3 init_all 返回全部 4 个库", set(paths.keys()) == set(DB_NAMES))
        for db_name, db_p in paths.items():
            check(f"T1.4 {db_name} 文件创建成功", db_p.is_file())
            conn = open_readonly(db_p, mmap_size=0)
            try:
                ver = get_schema_version(conn)
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                check(f"T1.5 {db_name} schema_version==2.0.0", ver == SCHEMA_VERSION, str(ver))
                check(f"T1.6 {db_name} 为 WAL 模式", str(mode).lower() == "wal", str(mode))
            finally:
                conn.close()

        # 幂等复调 init_db 不丢失既有数据
        with MultiDbStore(td, role="host") as host:
            with host.write("user.db") as uconn:
                uconn.execute("INSERT INTO settings(key, value) VALUES('k1', 'v1')")
        init_db(td, "user.db")
        with MultiDbStore(td, role="worker") as worker:
            with worker.read("user.db") as uconn:
                row = uconn.execute("SELECT value FROM settings WHERE key='k1'").fetchone()
                check("T1.7 init_db 幂等保留既有数据", row is not None and row["value"] == "v1")

        bad_raised = False
        try:
            init_db(td, "invalid.db")
        except ValueError:
            bad_raised = True
        check("T1.8 非法数据库名抛出 ValueError", bad_raised)


def test_single_writer_and_outbox():
    with tempfile.TemporaryDirectory(prefix="fb_v2_multidb 中文_") as td:
        init_all(td)

        # Worker 越权授予 user.db 写权限必须在构造期直接拦截
        worker_grant_blocked = False
        try:
            MultiDbStore(td, role="worker", allow_write=("user.db", "content.db"))
        except ReadOnlyViolationError:
            worker_grant_blocked = True
        check("T2.1 worker 拒绝通过 allow_write 越权", worker_grant_blocked)

        with MultiDbStore(td, role="worker") as worker, MultiDbStore(td, role="host") as host:
            # Worker 禁止写 user.db / catalog.db
            for forbidden in ("user.db", "catalog.db"):
                blocked = False
                try:
                    with worker.write(forbidden) as c:
                        c.execute("SELECT 1")
                except ReadOnlyViolationError:
                    blocked = True
                check(f"T2.2 worker 写 {forbidden} 被拦截", blocked)

                # 通过 read() 拿到的连接强行写，必须被 SQLite mode=ro / query_only 拦截
                sql_blocked = False
                with worker.read(forbidden) as rc:
                    try:
                        if forbidden == "user.db":
                            rc.execute("INSERT INTO settings(key, value) VALUES('hack', '1')")
                        else:
                            rc.execute("INSERT INTO watch_roots(path) VALUES('C:\\\\hack')")
                    except sqlite3.OperationalError:
                        sql_blocked = True
                check(f"T2.3 worker 只读连接强写 {forbidden} 被 SQLite 拦截", sql_blocked)

            # Worker 调用 enqueue_outbox 必须被拦截
            enq_blocked = False
            try:
                worker.enqueue_outbox("path_removed", r"C:\sandbox\x.txt")
            except ReadOnlyViolationError:
                enq_blocked = True
            check("T2.4 worker 调 enqueue_outbox 被拦截", enq_blocked)

            # Host 禁止写 content.db / knowledge.db
            for forbidden in ("content.db", "knowledge.db"):
                blocked = False
                try:
                    with host.write(forbidden) as c:
                        c.execute("SELECT 1")
                except ReadOnlyViolationError:
                    blocked = True
                check(f"T2.5 host 写 {forbidden} 被拦截", blocked)

            # Host 显式 allow_write 用于迁移初始化允许写全部 4 库
            with MultiDbStore(td, role="host", allow_write=DB_NAMES) as mig_host:
                with mig_host.write("content.db") as cc:
                    cc.execute("INSERT INTO doc_content_fts(rowid, body) VALUES(1, 'hello')")
                check("T2.6 host 显式 allow_write 可初始化写 content.db", True)

            # Outbox / Cursor 跨库同步测试（校验 worker 零写 user.db）
            id1 = enqueue_outbox(host, "path_moved", r"C:\a.pdf", r"C:\b.pdf", ts=100.0)
            id2 = host.enqueue_outbox("path_removed", r"C:\c.pdf", ts=101.0)
            id3 = host.enqueue_outbox("dir_removed", r"C:\old_dir", ts=102.0)
            check("T3.1 host 入队 3 条 outbox 事件递增", (id1, id2, id3) == (1, 2, 3), str((id1, id2, id3)))

            # Checkpoint user.db WAL 以便精确校验消费前后 user.db 零字节变动
            with host.write("user.db") as uconn:
                uconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            user_db_path = Path(td) / "user.db"
            user_sha_before = sha256_file(user_db_path)
            user_wal_before = os.path.exists(str(user_db_path) + "-wal") and os.path.getsize(str(user_db_path) + "-wal") or 0

            # 先模拟第 2 条失败，验证第 1 条游标已保存，第 2 条不丢失
            seen_first = []
            failed_once = False
            try:
                def flaky_handler(ev):
                    if ev["id"] == 2:
                        raise RuntimeError("transient error")
                    seen_first.append(ev["id"])
                consume_outbox(worker, flaky_handler)
            except RuntimeError:
                failed_once = True
            check("T3.2 outbox handler 异常向上透传", failed_once)
            check("T3.3 失败前已处理事件游标已落盘",
                  worker.get_sync_cursor("content.db") == 1 and worker.get_sync_cursor("knowledge.db") == 1)

            # 重跑消费剩余 2、3 条
            seen_rest = []
            res = consume_outbox(worker, lambda ev: seen_rest.append((ev["id"], ev["kind"], ev["src_path"], ev["dst_path"])))
            check("T3.4 续消费精确处理剩余 2 条", res["consumed"] == 2 and res["last_id"] == 3, str(res))
            check("T3.5 事件内容完整按序抵达",
                  seen_rest == [(2, "path_removed", r"C:\c.pdf", ""), (3, "dir_removed", r"C:\old_dir", "")],
                  str(seen_rest))
            check("T3.6 content.db 与 knowledge.db 游标均推进至 3",
                  worker.get_sync_cursor("content.db") == 3 and worker.get_sync_cursor("knowledge.db") == 3)

            # 关键断言：worker 消费全程零写 user.db！
            user_sha_after = sha256_file(user_db_path)
            user_wal_after = os.path.exists(str(user_db_path) + "-wal") and os.path.getsize(str(user_db_path) + "-wal") or 0
            with worker.read("user.db") as uconn:
                acked_cnt = uconn.execute("SELECT COUNT(*) FROM sync_outbox WHERE acked_by_worker=1").fetchone()[0]
            check("T3.7 worker 消费后 user.db 主文件 SHA-256 100% 不变", user_sha_after == user_sha_before)
            check("T3.8 worker 消费未向 user.db WAL 写入", user_wal_after == user_wal_before, f"{user_wal_before}->{user_wal_after}")
            check("T3.9 worker 未改写 sync_outbox.acked_by_worker", acked_cnt == 0)

            # 再次消费幂等返回 0
            res2 = worker.consume_outbox(lambda ev: seen_rest.append(ev))
            check("T3.10 重复消费幂等返回 consumed==0", res2["consumed"] == 0 and res2["last_id"] == 3)

            # Host 侧 ack_outbox 正常工作
            acked = host.ack_outbox(3)
            check("T3.11 host ack_outbox 标记 3 条已确认", acked == 3)


def test_safe_vacuum():
    with tempfile.TemporaryDirectory(prefix="fb_v2_vacuum_") as td:
        init_all(td)
        with MultiDbStore(td, role="worker") as worker:
            # 灌入可观体积数据再删除，制造明显空洞
            with worker.write("knowledge.db") as conn:
                conn.execute("INSERT INTO kb_folders(id, path) VALUES(1, 'C:\\\\kb')")
                conn.execute("INSERT INTO kb_files(id, folder_id, path) VALUES(1, 1, 'C:\\\\kb\\\\big.md')")
                payload = "X" * 8000
                conn.executemany(
                    "INSERT INTO chunks(file_id, seq, text, btext) VALUES(1, ?, ?, ?)",
                    [(i, payload, "xx") for i in range(120)],
                )
            with worker.write("knowledge.db") as conn:
                conn.execute("DELETE FROM chunks")
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            # 故意保持一条带 mmap 的只读连接，检验 vacuum 会先暂停再恢复 mmap 并成功缩容
            ro_conn = worker.connect_ro("knowledge.db")
            try:
                mmap_before = ro_conn.execute("PRAGMA mmap_size").fetchone()[0]
                done_holder = []
                res = worker.vacuum("knowledge.db", on_done=lambda r: done_holder.append(r))
                mmap_after = ro_conn.execute("PRAGMA mmap_size").fetchone()[0]
                check("T4.1 安全 VACUUM 成功且文件缩小",
                      res["ok"] and res["after"] < res["before"], f"{res}")
                check("T4.2 VACUUM 回调 on_done 且恢复活连接 mmap",
                      len(done_holder) == 1 and done_holder[0]["ok"] and mmap_before > 0 and mmap_after == MMAP_SIZE,
                      f"before={mmap_before} after={mmap_after}")
            finally:
                worker.close_conn(ro_conn, "knowledge.db")

            # 磁盘空间不足时必须早退且依然回调 on_done
            low_done = []
            low_res = worker.vacuum(
                "knowledge.db",
                on_done=lambda r: low_done.append(r),
                disk_usage_fn=lambda _p: _DiskUsage(10**9, 10**9 - 1024, 1024),
            )
            check("T4.3 磁盘空间不足早退并回调 on_done",
                  (not low_res["ok"]) and len(low_done) == 1 and "空间不足" in low_res.get("error", ""),
                  str(low_res))

            # 越权对只读库 vacuum 拦截
            vac_blocked = False
            try:
                worker.vacuum("user.db")
            except ReadOnlyViolationError:
                vac_blocked = True
            check("T4.4 worker 对 user.db 调 vacuum 被拦截", vac_blocked)


def test_full_v1_migration_and_sha256():
    with tempfile.TemporaryDirectory(prefix="fb_v2_mig_full_") as td:
        v1_path = Path(td) / "filebutler.db"
        meta = create_full_v1_db(v1_path, num_files=120, with_bge_m3_tag=True, with_img_descr=True)
        sha_before = sha256_file(v1_path)
        check("T5.1 迁移前 needs_migration 为 True", needs_migration(td))

        progress_events = []
        res = migrate_v1_to_v2(
            td,
            progress_cb=lambda ev: progress_events.append(ev),
            archive_v1=False,
            skip_space_check=True,
            batch_size=35,
        )
        sha_after = sha256_file(v1_path)
        check("T5.2 完整迁移成功", res["ok"] and not res["already_migrated"], str(res))
        check("T5.3 原 filebutler.db SHA-256 迁移前后 100% 一致", sha_after == sha_before, f"{sha_before} != {sha_after}")
        check("T5.4 进度回调覆盖全部 5 步且包含多批 catalog 回调",
              {e["step"] for e in progress_events} == {1, 2, 3, 4, 5}
              and sum(1 for e in progress_events if e["stage"] == "step4_catalog") >= 4,
              str(len(progress_events)))
        check("T5.5 迁移后 needs_migration 为 False 且写入 v2_ready.json",
              not needs_migration(td) and (Path(td) / "v2_ready.json").is_file())

        # 验证四库数据完整性
        with MultiDbStore(td, role="worker") as store:
            with store.read("user.db") as u:
                settings = {r["key"]: r["value"] for r in u.execute("SELECT key, value FROM settings")}
                check("T5.6 老用户自动保护写入 embed_model=bge-m3", settings.get("embed_model") == "bge-m3", str(settings))
                check("T5.7 老用户自动保护写入 vl_model=qwen2.5vl:7b", settings.get("vl_model") == "qwen2.5vl:7b", str(settings))
                check("T5.8 user.db 关键业务表行数一致",
                      u.execute("SELECT COUNT(*) FROM rules").fetchone()[0] == 2
                      and u.execute("SELECT COUNT(*) FROM favorites").fetchone()[0] == 1
                      and u.execute("SELECT COUNT(*) FROM qa_messages").fetchone()[0] == 2
                      and u.execute("SELECT COUNT(*) FROM file_tags").fetchone()[0] == 2)

            with store.read("knowledge.db") as k:
                clip_row = k.execute("SELECT path, vec, space_id FROM img_clip").fetchone()
                check("T5.9 img_clip 向量逐字节无损且补齐默认 space_id",
                      clip_row is not None
                      and bytes(clip_row["vec"]) == meta["clip_blob"]
                      and clip_row["space_id"] == "onnx:chinese-clip-vit-b16:512")
                spaces = {r["modality"]: dict(r) for r in k.execute("SELECT * FROM vector_spaces")}
                check("T5.10 vector_spaces 初始化涵盖 text_chunk / img_clip / kb_fact / img_descr",
                      {"text_chunk", "img_clip", "kb_fact", "img_descr"}.issubset(set(spaces.keys()))
                      and spaces["text_chunk"]["model"] == "bge-m3"
                      and spaces["text_chunk"]["dim"] == 1024
                      and spaces["img_clip"]["dim"] == 512,
                      str(spaces))
                ch_hit = k.execute("SELECT rowid FROM chunk_fts WHERE chunk_fts MATCH 'usearch'").fetchall()
                ft_hit = k.execute("SELECT rowid FROM kb_facts_fts WHERE kb_facts_fts MATCH '\"四库\"'").fetchall()
                check("T5.11 knowledge.db chunk_fts & kb_facts_fts 触发器检索正常",
                      len(ch_hit) == 1 and len(ft_hit) == 1)

            with store.read("content.db") as c:
                s_rows = {r["path"]: r["fts_rowid"] for r in c.execute("SELECT path, fts_rowid FROM doc_content_state")}
                hits = c.execute(
                    "SELECT rowid FROM doc_content_fts WHERE doc_content_fts MATCH '\"发件箱\"'"
                ).fetchall()
                check("T5.12 content.db 保留原 fts_rowid=17 且 trigram 命中",
                      s_rows.get(r"C:\sandbox\工作\架构.txt") == 17 and [h[0] for h in hits] == [17],
                      f"rows={s_rows} hits={[h[0] for h in hits]}")

            with store.read("catalog.db") as cat:
                fi_n = cat.execute("SELECT COUNT(*) FROM file_index").fetchone()[0]
                fts_n = cat.execute("SELECT COUNT(*) FROM file_fts").fetchone()[0]
                hits = cat.execute(
                    "SELECT rowid FROM file_fts WHERE file_fts MATCH '\"测试文\"'"
                ).fetchall()
                check("T5.13 catalog.db file_index==120 且触发器同步 file_fts",
                      fi_n == 120 and fts_n == 120 and len(hits) == 60,
                      f"fi={fi_n} fts={fts_n} hits={len(hits)}")

        # 幂等重跑
        res_again = migrate_v1_to_v2(td, archive_v1=False, skip_space_check=True)
        check("T5.14 已完成后重复调用幂等返回 already_migrated=True",
              res_again["ok"] and res_again.get("already_migrated") is True)
        check("T5.15 重复调用后原库 SHA-256 仍 100% 不变", sha256_file(v1_path) == sha_before)


def test_legacy_compat_and_model_protection_variants():
    # 6a: 极老库缺列（无 embed_model/parent_name/photo_time/ocr/parse_ver/btext）但有 chunks.vec
    with tempfile.TemporaryDirectory(prefix="fb_v2_legacy_cols_") as td:
        v1_path = Path(td) / "filebutler.db"
        create_full_v1_db(
            v1_path,
            num_files=20,
            with_bge_m3_tag=False,
            with_chunk_vecs=True,
            with_img_descr=True,
            legacy_missing_cols=True,
            use_wal=True,
        )
        sha_before = sha256_file(v1_path)
        res = migrate_v1_to_v2(td, archive_v1=False, skip_space_check=True)
        check("T6.1 缺列极老库 + WAL 模式迁移成功", res["ok"], str(res))
        check("T6.2 WAL 模式原库主文件 SHA-256 100% 一致", sha256_file(v1_path) == sha_before)
        with MultiDbStore(td, role="worker") as store:
            with store.read("user.db") as u:
                settings = {r["key"]: r["value"] for r in u.execute("SELECT key, value FROM settings")}
                check("T6.3 无 embed_model 列但有 chunks.vec 自动保护 bge-m3",
                      settings.get("embed_model") == "bge-m3" and settings.get("vl_model") == "qwen2.5vl:7b",
                      str(settings))
            with store.read("catalog.db") as cat:
                pnames = {r[0] for r in cat.execute("SELECT DISTINCT parent_name FROM file_index")}
                hits = cat.execute("SELECT rowid FROM file_fts WHERE file_fts MATCH '\"工作文\"'").fetchall()
                check("T6.4 缺 parent_name 列自动按路径推导并进入 file_fts",
                      pnames == {"工作文档", "相册2026"} and len(hits) == 10, f"pnames={pnames} hits={len(hits)}")
            with store.read("knowledge.db") as k:
                hits = k.execute("SELECT rowid FROM chunk_fts WHERE chunk_fts MATCH '\"四库\"'").fetchall()
                check("T6.5 旧库 chunks 缺 btext 自动补二元切分进 chunk_fts", len(hits) == 1)

    # 6b: 用户已显式配置自定义模型时绝不覆盖
    with tempfile.TemporaryDirectory(prefix="fb_v2_custom_models_") as td:
        v1_path = Path(td) / "filebutler.db"
        create_full_v1_db(
            v1_path,
            num_files=10,
            with_bge_m3_tag=True,
            with_img_descr=True,
            preset_settings={"embed_model": "text-embedding-3-small", "vl_model": "qwen3-vl:8b-instruct"},
        )
        res = migrate_v1_to_v2(td, archive_v1=False, skip_space_check=True)
        check("T6.6 含自定义模型库迁移成功", res["ok"], str(res))
        with MultiDbStore(td, role="worker") as store:
            with store.read("user.db") as u:
                settings = {r["key"]: r["value"] for r in u.execute("SELECT key, value FROM settings")}
                check("T6.7 不覆盖用户显式设置的 embed_model 与 vl_model",
                      settings.get("embed_model") == "text-embedding-3-small"
                      and settings.get("vl_model") == "qwen3-vl:8b-instruct",
                      str(settings))

    # 6c: 全新无向量无图描库不强写 bge-m3 / qwen2.5vl:7b
    with tempfile.TemporaryDirectory(prefix="fb_v2_fresh_empty_") as td:
        v1_path = Path(td) / "filebutler.db"
        create_full_v1_db(
            v1_path,
            num_files=5,
            with_bge_m3_tag=False,
            with_chunk_vecs=False,
            with_img_descr=False,
        )
        res = migrate_v1_to_v2(td, archive_v1=False, skip_space_check=True)
        check("T6.8 无旧向量库迁移成功", res["ok"], str(res))
        with MultiDbStore(td, role="worker") as store:
            with store.read("user.db") as u:
                settings = {r["key"]: r["value"] for r in u.execute("SELECT key, value FROM settings")}
                check("T6.9 无旧向量时不强写 bge-m3 与 qwen2.5vl:7b",
                      "embed_model" not in settings and "vl_model" not in settings, str(settings))
            with store.read("knowledge.db") as k:
                row = k.execute("SELECT model FROM vector_spaces WHERE modality='text_chunk'").fetchone()
                check("T6.10 无旧向量时默认文本空间为 qwen3-embedding:0.6b",
                      row is not None and row["model"] == "qwen3-embedding:0.6b")


def test_archive_v1_and_space_check():
    # T7: archive_v1=True 完整归档校验
    with tempfile.TemporaryDirectory(prefix="fb_v2_archive_") as td:
        v1_path = Path(td) / "filebutler.db"
        create_full_v1_db(v1_path, num_files=30)
        sha_before = sha256_file(v1_path)

        res = migrate_v1_to_v2(td, archive_v1=True, skip_space_check=True)
        check("T7.1 archive_v1=True 迁移成功", res["ok"], str(res))
        archived = Path(res["archived_v1_path"]) if res.get("archived_v1_path") else None
        check("T7.2 原路径 filebutler.db 已移至 backups/filebutler-v1-migrated-*.db",
              (not v1_path.exists())
              and archived is not None
              and archived.is_file()
              and archived.parent.name == "backups"
              and archived.name.startswith("filebutler-v1-migrated-")
              and archived.name.endswith(".db"),
              str(archived))
        check("T7.3 归档文件 SHA-256 与迁移前原库 100% 一致",
              archived is not None and sha256_file(archived) == sha_before)

        ready = json.loads((Path(td) / "v2_ready.json").read_text(encoding="utf-8"))
        check("T7.4 v2_ready.json 记录精确归档路径", ready.get("archived_v1_path") == str(archived))

    # T8: 磁盘空间预检
    with tempfile.TemporaryDirectory(prefix="fb_v2_space_") as td:
        v1_path = Path(td) / "filebutler.db"
        create_full_v1_db(v1_path, num_files=10)
        sha_before = sha256_file(v1_path)

        # 模拟剩余空间仅 100 MB（低于 3 GB 门槛）
        res = migrate_v1_to_v2(
            td,
            archive_v1=False,
            skip_space_check=False,
            disk_usage_fn=lambda _p: _DiskUsage(10**11, 10**11 - 100 * 1024**2, 100 * 1024**2),
        )
        check("T8.1 磁盘空间不足返回 structured error",
              (not res["ok"]) and res.get("code") == "insufficient_space" and res.get("required_bytes") >= 3 * 1024**3,
              str(res))
        check("T8.2 空间不足时不生成任何 v2 库且原库 SHA-256 不变",
              all(not (Path(td) / n).exists() for n in DB_NAMES)
              and not (Path(td) / "v2_ready.json").exists()
              and sha256_file(v1_path) == sha_before)

        # 自定义 min_free_bytes 阈值覆盖
        res_ok = migrate_v1_to_v2(
            td,
            archive_v1=False,
            skip_space_check=False,
            min_free_bytes=1024,
            disk_usage_fn=lambda _p: _DiskUsage(10**11, 10**11 - 100 * 1024**2, 100 * 1024**2),
        )
        check("T8.3 自定义阈值满足时放行迁移", res_ok["ok"], str(res_ok))


def test_cancel_failure_rollback_and_resume():
    # T9a: Step 3 前取消 → 回滚临时态 → 断点续传幂等完成
    with tempfile.TemporaryDirectory(prefix="fb_v2_resume_") as td:
        v1_path = Path(td) / "filebutler.db"
        create_full_v1_db(v1_path, num_files=60)
        sha_before = sha256_file(v1_path)

        cancel_evt = threading.Event()

        def cancel_at_step3(ev):
            if ev["stage"] == "step3_content":
                cancel_evt.set()

        res1 = migrate_v1_to_v2(
            td,
            progress_cb=cancel_at_step3,
            cancel_event=cancel_evt,
            archive_v1=False,
            skip_space_check=True,
            batch_size=20,
        )
        check("T9.1 中途取消返回 ok=False & cancelled=True",
              (not res1["ok"]) and res1.get("cancelled") is True and res1.get("code") == "cancelled",
              str(res1))
        leftover_tmp = [f for f in os.listdir(td) if ".migrating" in f]
        check("T9.2 取消后零 .migrating 临时文件残留", not leftover_tmp, str(leftover_tmp))
        check("T9.3 已完成 Step 1/2 持久化记录，未完成 Step 3/4 未落盘，原库完好",
              set(res1.get("completed_steps", [])) == {"step1_user", "step2_knowledge"}
              and (Path(td) / "user.db").is_file()
              and (Path(td) / "knowledge.db").is_file()
              and not (Path(td) / "content.db").exists()
              and not (Path(td) / "catalog.db").exists()
              and not (Path(td) / "v2_ready.json").exists()
              and sha256_file(v1_path) == sha_before)

        state = load_migration_state(td)
        check("T9.4 migration_state.json 记录 cancelled 状态与断点",
              state is not None and state.get("status") == "cancelled"
              and state.get("completed_steps") == ["step1_user", "step2_knowledge"])

        # 清除取消信号续跑
        cancel_evt.clear()
        res2 = migrate_v1_to_v2(td, archive_v1=False, skip_space_check=True, batch_size=20)
        check("T9.5 断点续传成功且跳过已完成 Step 1/2",
              res2["ok"] and res2.get("resumed_steps") == ["step1_user", "step2_knowledge"],
              str(res2))
        check("T9.6 断点续传后全部 4 库完整且原库 SHA-256 始终 100% 不变",
              all((Path(td) / n).is_file() for n in DB_NAMES)
              and (Path(td) / "v2_ready.json").is_file()
              and sha256_file(v1_path) == sha_before)

    # T9b: Step 4 批处理中途注入异常 → 安全回滚清理 .migrating → 重试恢复成功
    with tempfile.TemporaryDirectory(prefix="fb_v2_fail_rollback_") as td:
        v1_path = Path(td) / "filebutler.db"
        create_full_v1_db(v1_path, num_files=80)
        sha_before = sha256_file(v1_path)

        def fail_mid_step4(ev):
            if ev["stage"] == "step4_catalog" and ev["done"] >= 25:
                raise RuntimeError("simulated disk IO error")

        res_fail = migrate_v1_to_v2(
            td,
            progress_cb=fail_mid_step4,
            archive_v1=False,
            skip_space_check=True,
            batch_size=25,
        )
        leftover_tmp = [f for f in os.listdir(td) if ".migrating" in f]
        check("T9.7 异常失败返回 code=failed 且清理全部 .migrating 临时文件",
              (not res_fail["ok"]) and res_fail.get("code") == "failed"
              and "simulated disk IO error" in res_fail.get("error", "")
              and not leftover_tmp
              and not (Path(td) / "catalog.db").exists()
              and sha256_file(v1_path) == sha_before,
              f"res={res_fail} tmp={leftover_tmp}")

        res_recover = migrate_v1_to_v2(td, archive_v1=False, skip_space_check=True, batch_size=25)
        check("T9.8 故障消除后断点续跑完整成功",
              res_recover["ok"]
              and res_recover.get("resumed_steps") == ["step1_user", "step2_knowledge", "step3_content"]
              and sha256_file(v1_path) == sha_before,
              str(res_recover))
        with MultiDbStore(td, role="worker") as store:
            with store.read("catalog.db") as cat:
                check("T9.9 恢复后 catalog.db 80 行完整无重复",
                      cat.execute("SELECT COUNT(*) FROM file_index").fetchone()[0] == 80
                      and cat.execute("SELECT COUNT(*) FROM file_fts").fetchone()[0] == 80)


def test_minimal_v1_missing_tables_and_concurrency():
    # T10a: 缺失 filebutler.db 时返回结构化错误
    with tempfile.TemporaryDirectory(prefix="fb_v2_missing_v1_") as td:
        res = migrate_v1_to_v2(td, skip_space_check=True)
        check("T10.1 缺少 filebutler.db 返回 code=v1_not_found",
              (not res["ok"]) and res.get("code") == "v1_not_found", str(res))

    # T10b: 极早期 v1 库仅含基础表（缺 doc_content_state / kb_facts / img_clip 等）
    with tempfile.TemporaryDirectory(prefix="fb_v2_minimal_v1_") as td:
        v1_path = Path(td) / "filebutler.db"
        conn = sqlite3.connect(os.fspath(v1_path))
        try:
            conn.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE favorites (path TEXT PRIMARY KEY, note TEXT, created_at REAL);
            CREATE TABLE watch_roots (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL, label TEXT, enabled INTEGER DEFAULT 1, added_at REAL);
            CREATE TABLE file_index (id INTEGER PRIMARY KEY AUTOINCREMENT, root_id INTEGER, path TEXT UNIQUE NOT NULL, name TEXT, ext TEXT, category TEXT, size INTEGER, mtime REAL);
            """)
            conn.execute("INSERT INTO settings(key, value) VALUES('theme', 'light')")
            conn.execute("INSERT INTO favorites(path, note, created_at) VALUES('C:\\\\a\\\\b.txt', 'note', 1.0)")
            conn.execute("INSERT INTO watch_roots(id, path, label) VALUES(1, 'C:\\\\a', 'A')")
            conn.execute("INSERT INTO file_index(id, root_id, path, name, ext, category, size, mtime) VALUES(1, 1, 'C:\\\\a\\\\b.txt', 'b.txt', 'txt', '文档', 12, 1.0)")
            conn.commit()
        finally:
            conn.close()
        sha_before = sha256_file(v1_path)
        res = migrate_v1_to_v2(td, archive_v1=False, skip_space_check=True)
        check("T10.2 极早期缺表 v1 库无损迁移成功且原库 SHA-256 不变",
              res["ok"] and sha256_file(v1_path) == sha_before, str(res))

    # T10c: 多线程并发写 + 读并发稳定性（单写者锁串行化 + WAL 读写并发）
    with tempfile.TemporaryDirectory(prefix="fb_v2_concurrent_") as td:
        init_all(td)
        errors = []
        with MultiDbStore(td, role="host") as host, MultiDbStore(td, role="worker") as worker:
            def writer_job(tid):
                try:
                    for i in range(15):
                        host.enqueue_outbox("path_moved", rf"C:\t{tid}\{i}.txt", rf"C:\d{tid}\{i}.txt")
                except Exception as e:
                    errors.append(f"writer-{tid}: {e}")

            def reader_job():
                try:
                    for _ in range(30):
                        with worker.read("user.db") as rc:
                            rc.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()
                except Exception as e:
                    errors.append(f"reader: {e}")

            threads = [threading.Thread(target=writer_job, args=(i,)) for i in range(4)]
            threads.append(threading.Thread(target=reader_job))
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            with worker.read("user.db") as rc:
                total = rc.execute("SELECT COUNT(*) FROM sync_outbox").fetchone()[0]
        check("T10.3 多线程并发写+只读 WAL 零报错且 60 条完整落盘",
              not errors and total == 60, f"errors={errors} total={total}")


def main():
    test_schema_init()
    test_single_writer_and_outbox()
    test_safe_vacuum()
    test_full_v1_migration_and_sha256()
    test_legacy_compat_and_model_protection_variants()
    test_archive_v1_and_space_check()
    test_cancel_failure_rollback_and_resume()
    test_minimal_v1_missing_tables_and_concurrency()

    print(f"test_v200_storage_migrate: {PASS} passed, {FAIL} failed")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
