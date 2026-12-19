"""SQLite 存储层：文件索引、知识库分块向量、操作日志、规则、设置。

向量检索用 numpy 暴力余弦（float32 矩阵，个人规模 <10 万分块为毫秒级）。
不用 sqlite-vec：P0 spike（tests/spikes/spike_sqlite_vec.py，2026-10-01）
实测其 KNN 在 10 万 x 1024 维上 662ms/次，比 numpy float32 暴力（26ms）慢
26 倍——它的 C 实现无 SIMD；且 numpy float16 路径无 BLAS 同样不可取
（505ms/次），故矩阵一律 float32。

数据目录可迁移：默认 %APPDATA%/FileButler，其中 datadir.txt 指针文件
指向实际数据目录（数据库 + 缩略图缓存随迁）。
"""
import json
import os
import shutil
import sqlite3
import threading
import time
import uuid

# numpy 惰性导入：仅向量检索/写入时加载（纯文件名搜索用户省 30-40MB 常驻内存）

DEFAULT_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "FileButler")
MARKER_FILE = os.path.join(DEFAULT_DIR, "datadir.txt")

# 当前数据目录与数据库路径（模块级变量，切换时原位更新）
APP_DIR = DEFAULT_DIR
DB_PATH = os.path.join(APP_DIR, "filebutler.db")
# v2.0.0 四库联合连接模式目录（None = 保持 v1 单库 filebutler.db 行为，100% 兼容旧测试与入口）
_V2_MULTI_DB_DIR = None


def enable_v2_multi_db(data_dir):
    """启用 v2.0.0 四库联合连接（main=knowledge.db, ATTACH content/catalog(ro)/user）。"""
    global APP_DIR, DB_PATH, _V2_MULTI_DB_DIR
    abs_dir = os.path.abspath(os.fspath(data_dir))
    os.makedirs(abs_dir, exist_ok=True)
    from worker.storage.schema import init_all
    init_all(abs_dir)
    with _conn_lock:
        _V2_MULTI_DB_DIR = abs_dir
        APP_DIR = abs_dir
        DB_PATH = os.path.join(abs_dir, "knowledge.db")
        close_all_conns()
        _close_cached()


def disable_v2_multi_db():
    """退出 v2.0.0 四库模式并恢复常规单库路径（主要供测试隔离清理使用）。"""
    global _V2_MULTI_DB_DIR
    with _conn_lock:
        _V2_MULTI_DB_DIR = None
        _apply_data_dir()
        close_all_conns()
        _close_cached()


# 指针指向但已不存在的目录（None = 正常）。get_data_dir 会回落默认位置，
# 但必须把这个异常留出来给设置页提示，否则用户只会看到"我明明选了 D 盘"。
_POINTER_ISSUE = None


def get_data_dir():
    """读取指针文件返回实际数据目录；无指针或指针失效则用默认目录。"""
    global _POINTER_ISSUE
    _POINTER_ISSUE = None
    try:
        with open(MARKER_FILE, "r", encoding="utf-8") as f:
            path = f.read().strip()
    except OSError:
        return DEFAULT_DIR
    if not path:
        return DEFAULT_DIR
    if os.path.isdir(path):
        return path
    _POINTER_ISSUE = path
    return DEFAULT_DIR


def pointer_issue():
    """指针指向、但当前已不存在的目录（None 表示指针正常）。"""
    return _POINTER_ISSUE


def set_data_dir(path):
    """写入指针文件（path=None 恢复默认）。

    先把目标目录建出来并试写一次：指针若指向一个不存在的目录，
    get_data_dir 会静默回落默认位置，用户根本不知道切换没生效。
    """
    os.makedirs(DEFAULT_DIR, exist_ok=True)
    if not path:
        if os.path.exists(MARKER_FILE):
            os.remove(MARKER_FILE)
        return
    abs_path = os.path.abspath(path)
    try:
        os.makedirs(abs_path, exist_ok=True)
        probe = os.path.join(abs_path, ".fb_write_test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except OSError as e:
        raise ValueError(f"数据目录不可用：{abs_path}（{e}）") from e
    with open(MARKER_FILE, "w", encoding="utf-8") as f:
        f.write(abs_path)


def _apply_data_dir():
    global APP_DIR, DB_PATH
    APP_DIR = get_data_dir()
    DB_PATH = os.path.join(APP_DIR, "filebutler.db")


def find_data_dirs(drives=(), exclude=None, min_bytes=1 << 20):
    """有界地找一找别处是否还有装着数据的 FileButler 库。

    只用于「当前库是空的」这一异常场景（指针文件丢失 / 迁移半途失败），所以刻意
    不做递归全盘扫描：只看默认目录、各盘根本身、以及盘根的一级子目录里的
    filebutler.db——一次 readdir 加若干 stat，代价可控。
    返回按体积降序的前 5 个候选，调用方据此提示用户，切换与否仍由用户决定。
    """
    exc = os.path.normcase(os.path.abspath(exclude or DB_PATH))
    dirs = [DEFAULT_DIR]
    for d in drives:
        dirs.append(d)
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            dirs.append(e.path)
                    except OSError:
                        continue
        except OSError:
            continue
    hits = {}
    for parent in dirs:
        p = os.path.join(parent, "filebutler.db")
        if os.path.normcase(os.path.abspath(p)) == exc:
            continue
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        if size < min_bytes:
            continue
        hits[os.path.normcase(p)] = {"dir": parent, "db_path": p, "size": size}
    return sorted(hits.values(), key=lambda x: -x["size"])[:5]


_apply_data_dir()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL,          -- 扩展名（不含点，小写）
    category TEXT NOT NULL,
    sub TEXT,
    enabled INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS kb_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    added_at REAL,
    last_index_at REAL,
    source TEXT DEFAULT 'manual'    -- manual 手动添加 / auto 跟随监控目录自动创建
);
CREATE TABLE IF NOT EXISTS kb_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    folder_id INTEGER NOT NULL,
    path TEXT UNIQUE NOT NULL,
    mtime REAL,
    size INTEGER,
    hash TEXT,
    status TEXT DEFAULT 'ok',
    parse_ver TEXT,      -- 解析管线版本（parsers.PARSE_VER），不一致则下次索引自动重解析
    err TEXT,            -- 解析/嵌入失败原因（供前端展示与重试）
    embed_model TEXT     -- 生成向量时使用的 embedding 模型标识（防换模型混检）
);
CREATE TABLE IF NOT EXISTS kb_collections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    description TEXT DEFAULT '',
    color TEXT DEFAULT '#0a7d54',
    created_at REAL
);
CREATE TABLE IF NOT EXISTS kb_collection_files (
    collection_id INTEGER NOT NULL,
    path TEXT NOT NULL,
    added_at REAL,
    PRIMARY KEY (collection_id, path)
);
CREATE TABLE IF NOT EXISTS kb_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_path TEXT NOT NULL,
    dst_target TEXT NOT NULL,
    dst_path TEXT DEFAULT '',
    link_type TEXT DEFAULT 'wikilink'
);
CREATE TABLE IF NOT EXISTS kb_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fid TEXT UNIQUE NOT NULL,
    topic TEXT DEFAULT '通用',
    tier TEXT DEFAULT 'note',           -- core | note | temp
    text TEXT NOT NULL,
    btext TEXT,
    quote TEXT DEFAULT '',
    src_path TEXT DEFAULT '',
    locator TEXT DEFAULT '',
    pinned INTEGER DEFAULT 0,
    state TEXT DEFAULT 'active',        -- active | superseded | dead
    superseded_by TEXT DEFAULT '',
    mentions INTEGER DEFAULT 1,
    created_at REAL,
    updated_at REAL,
    vec BLOB
);
CREATE TABLE IF NOT EXISTS kb_fact_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fid TEXT NOT NULL,
    kind TEXT NOT NULL,                 -- add | edit | pin | tier | supersede | invalidate | restore | mention
    payload TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_shadow (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,               -- ADD | UPDATE | SUPERSEDE
    topic TEXT DEFAULT '通用',
    tier TEXT DEFAULT 'note',
    text TEXT NOT NULL,
    quote TEXT DEFAULT '',
    src_path TEXT DEFAULT '',
    locator TEXT DEFAULT '',
    target_fid TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',      -- pending | approved | dismissed
    created_at REAL
);
CREATE TABLE IF NOT EXISTS kb_manual_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_id TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(src_id, dst_id)
);
CREATE INDEX IF NOT EXISTS idx_kblinks_src ON kb_links(src_path);
CREATE INDEX IF NOT EXISTS idx_kblinks_dst ON kb_links(dst_path);
CREATE INDEX IF NOT EXISTS idx_kbmanuallinks_src ON kb_manual_links(src_id);
CREATE INDEX IF NOT EXISTS idx_kbmanuallinks_dst ON kb_manual_links(dst_id);
CREATE INDEX IF NOT EXISTS idx_kbfacts_state ON kb_facts(state);
CREATE INDEX IF NOT EXISTS idx_kbfacts_topic ON kb_facts(topic);
CREATE INDEX IF NOT EXISTS idx_kbevents_fid ON kb_fact_events(fid);
CREATE INDEX IF NOT EXISTS idx_kbshadow_status ON kb_shadow(status);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL,
    seq INTEGER,
    text TEXT,
    btext TEXT,         -- CJK 二元切分文本（chunk_fts 索引源，见 chunk_btext）
    vec BLOB,
    FOREIGN KEY(file_id) REFERENCES kb_files(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    ts REAL,
    action TEXT,        -- move / rename / trash
    src TEXT,
    dst TEXT,           -- trash 操作时为目标文件夹
    undone INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS img_index (
    path TEXT PRIMARY KEY,
    mtime REAL,
    size INTEGER,
    descr TEXT,          -- 视觉模型生成的中文描述
    ocr TEXT,            -- 视觉模型转录的图中文字（可搜索）
    vec BLOB
);
CREATE TABLE IF NOT EXISTS img_clip (
    path TEXT PRIMARY KEY,
    mtime REAL,
    size INTEGER,
    vec BLOB             -- Chinese-CLIP 512 维半精度落盘向量（本地毫秒级文搜图）
);
CREATE TABLE IF NOT EXISTS qa_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS qa_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    role TEXT,
    content TEXT,
    sources TEXT,
    ts REAL
);
CREATE TABLE IF NOT EXISTS weekly_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week_start TEXT UNIQUE,
    created_at REAL,
    data TEXT
);
CREATE TABLE IF NOT EXISTS organize_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE,
    target_root TEXT,
    images_by_year INTEGER DEFAULT 1,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS favorites (
    path TEXT PRIMARY KEY,
    note TEXT,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS exclude_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    added_at REAL
);
CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS file_tags (
    path TEXT NOT NULL,
    tag_id INTEGER NOT NULL,
    PRIMARY KEY (path, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_qam_session ON qa_messages(session_id);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id);
CREATE INDEX IF NOT EXISTS idx_ops_batch ON operations(batch_id);
CREATE INDEX IF NOT EXISTS idx_filetags_tag ON file_tags(tag_id);
"""

_conn_lock = threading.Lock()


# 读加速用的 mmap 窗口：实测 33MB 库上查询快 2.5-3.5 倍（11ms vs 28ms），
# 代价是「被连接映射着的库文件 SQLite 不会截断」——VACUUM 因此只重组页不缩文件。
# vacuum() 会临时撤掉所有活连接的映射再恢复，两边都不牺牲。
# PRAGMA 不支持参数绑定，只能写内联字面量；_connect/_resume_mmap/测试三处值须一致。
MMAP_SIZE = 268435456

_live_conns = {}           # conn -> 登记时的线程对象（线程死后由 _reap_conns 回收）
_live_lock = threading.Lock()
_reap_last = 0.0


def _connect():
    if _V2_MULTI_DB_DIR:
        from pathlib import Path
        base = Path(_V2_MULTI_DB_DIR)
        os.makedirs(base, exist_ok=True)
        kn_uri = (base / "knowledge.db").as_uri()
        conn = sqlite3.connect(kn_uri, uri=True, check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA mmap_size=268435456")
        conn.execute("PRAGMA cache_size=-4000")
        # 挂接另外三库：catalog.db 强制 mode=ro 守卫 Rust 单写者边界
        conn.execute("ATTACH DATABASE ? AS content_db", (os.fspath(base / "content.db"),))
        conn.execute("ATTACH DATABASE ? AS catalog_db", ((base / "catalog.db").as_uri() + "?mode=ro",))
        conn.execute("ATTACH DATABASE ? AS user_db", (os.fspath(base / "user.db"),))
        with _live_lock:
            _live_conns[conn] = threading.current_thread()
        return conn
    os.makedirs(APP_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    # WAL + busy_timeout 解决多线程写竞争（watcher 实时 upsert + rescan 后台 + 用户 query）
    # busy_timeout=15000ms：SQLite 写锁竞争等 15s 才报 OperationalError
    # （大库后台批量写入的单批事务在慢盘上也可能超过 5s，5s 阈值实测会误伤前台写入）
    # journal_mode 是持久属性（写在库头），只有还不是 WAL 时才发切换请求。
    # 无条件 PRAGMA journal_mode=WAL 会让每条新连接都申请一次模式切换，
    # 与并发写事务相撞时对方会拿到 SQLITE_READONLY（启动期 FTS 一致性检查
    # 线程 + 首次写库实测约 1/3 概率复现），先读后切避免无谓的切换尝试。
    if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")  # WAL 模式下折中（FULL=安全，NORMAL=性能+安全平衡）
    # 读性能调优（速度）：mmap 让 FTS/大表查询免掉页拷贝（文件页由 OS 缓存共享，
    # 不额外占私有内存）；页缓存 4MB/连接——多线程各持连接，过大内存会翻倍
    conn.execute("PRAGMA mmap_size=268435456")
    conn.execute("PRAGMA cache_size=-4000")
    with _live_lock:
        _live_conns[conn] = threading.current_thread()
    return conn


def _close_direct(conn):
    """关闭由 _connect() 直接打开的非复用连接，并同步从 _live_conns 摘除，防止死引用堆积。"""
    with _live_lock:
        _live_conns.pop(conn, None)
    try:
        conn.close()
    except Exception:
        pass


def _reap_conns(force=False):
    """关闭已死亡线程遗留的连接。

    pywebview 每次 JS 调用都开一个新线程，线程本地缓存的连接随线程死亡失联，
    但 _live_conns 持有强引用让它永不回收——每条泄漏的连接占一个句柄加最多
    4MB 页缓存，托盘常驻数日会持续劣化。按登记线程是否存活来回收。
    """
    global _reap_last
    now = time.monotonic()
    if not force and now - _reap_last < 30:
        return
    _reap_last = now
    dead = []
    with _live_lock:
        for c, t in list(_live_conns.items()):
            try:
                alive = t.is_alive()
            except Exception:
                alive = True  # 拿不准就当活着：宁可晚回收，不可误关在用的连接
            if not alive:
                dead.append(c)
                _live_conns.pop(c, None)
    for c in dead:
        try:
            c.close()
        except Exception:
            pass


def _suspend_mmap():
    """临时撤掉所有活连接的 mmap 映射，返回被撤过的连接（供 vacuum 后恢复）。

    vacuum 可能跑在后台新线程上，而 UI 线程 / watcher / 缓存预热线程各持一条
    长期缓存连接——只要有一条还映射着文件，SQLite 就不截断。
    别的线程在此期间照常查询，只是走普通的 read+copy。
    """
    _reap_conns(force=True)  # 死线程连接的映射同样挡截断，先回收掉
    suspended = []
    with _live_lock:
        for c in list(_live_conns):
            try:
                if c.execute("PRAGMA mmap_size").fetchone()[0]:
                    c.execute("PRAGMA mmap_size=0")
                    suspended.append(c)
            except Exception:
                _live_conns.pop(c, None)   # 已关闭的连接，顺手摘掉
    return suspended


def _resume_mmap(conns):
    with _live_lock:
        for c in conns:
            try:
                c.execute("PRAGMA mmap_size=268435456")
            except Exception:
                _live_conns.pop(c, None)


# ---------- 线程本地连接复用 ----------
# 每次操作都新开连接会让页缓存每次冷启动（SQLite 官方论坛：新连接需重新从磁盘读数据），
# 且 watcher 高频事件下开关连接 + WAL pragma 的开销会累积成可观的 CPU 占用。
# 方案：每个线程缓存一个连接，get_conn() 返回代理，close() 归还线程槽而不是真关闭。
# 数据目录切换/恢复备份时 bump _conn_generation，旧连接在下次 get_conn 时被替换。

_conn_tls = threading.local()
_conn_generation = 0


class _ConnProxy:
    """sqlite3.Connection 代理：close() 归还线程槽，其余全部透传。"""

    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    def close(self):
        # 归还：连接留在 _conn_tls 里复用；真正关闭由 _close_cached / 代际失效处理
        if getattr(_conn_tls, "proxy", None) is self:
            return
        try:
            self._conn.close()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc):
        return self._conn.__exit__(*exc)


def _close_cached():
    """关闭当前线程缓存的连接（数据目录切换 / 退出时调用）。"""
    proxy = getattr(_conn_tls, "proxy", None)
    if proxy is not None:
        try:
            proxy._conn.close()
        except Exception:
            pass
        _conn_tls.proxy = None


def close_all_conns():
    """失效所有线程的缓存连接（只能在持有 _conn_lock 时调用，
    因为其他线程的缓存连接在下次 get_conn 时才会惰性替换）。"""
    global _conn_generation
    _conn_generation += 1


def get_conn():
    global _conn_generation
    _reap_conns()  # 便宜的限频检查（30s 一次），顺手回收死线程的连接
    proxy = getattr(_conn_tls, "proxy", None)
    if proxy is not None and getattr(_conn_tls, "gen", -1) == _conn_generation:
        return proxy
    _close_cached()
    conn = _connect()
    proxy = _ConnProxy(conn)
    _conn_tls.proxy = proxy
    _conn_tls.gen = _conn_generation
    return proxy


_UNSAFE_DIR_PARTS = {"windows", "program files", "program files (x86)", "programdata"}


def _validate_data_dir(path):
    """迁移目标目录安全校验：拒绝空路径 / 相对路径 / .. / 盘根 / 系统目录。
    返回 (规范化绝对路径, None) 或 (None, 错误信息)。"""
    raw = (path or "").strip()
    if not raw:
        return None, "目录不能为空"
    if ".." in raw.replace("/", "\\").split("\\"):
        return None, "目录路径不能包含 .."
    p = os.path.abspath(os.path.normpath(raw))
    drive, tail = os.path.splitdrive(p)
    parts = [x for x in tail.replace("/", "\\").split("\\") if x]
    if not parts:
        return None, "不能使用盘根（如 D:\\）作为数据目录"
    if parts[0].lower() in _UNSAFE_DIR_PARTS:
        return None, "不能使用系统目录作为数据目录"
    return p, None


def switch_data_dir(new_dir, overwrite=False, mode="copy", on_status=None):
    """安全搬迁数据目录：checkpoint WAL → 复制 → 完整性校验 → 更新指针。
    mode=copy：旧目录数据保留作为天然备份（默认）。
    mode=move：把旧目录记入 pending_delete_dir，下次启动后台删除——
    本进程还握着旧库的连接句柄，当场删必然失败；且删除前新库必须已经
    真正在用（重启后），否则误删唯一副本。需调用方先停掉 watcher 等写入源。"""
    new_dir, err = _validate_data_dir(new_dir)
    if err:
        return {"ok": False, "error": err}
    if mode not in ("copy", "move"):
        return {"ok": False, "error": "无效的搬迁方式"}
    if os.path.normcase(new_dir) == os.path.normcase(APP_DIR):
        return {"ok": False, "error": "新目录与当前目录相同"}
    if os.path.normcase(APP_DIR).startswith(os.path.normcase(new_dir + os.sep)) or \
       os.path.normcase(new_dir).startswith(os.path.normcase(APP_DIR + os.sep)):
        return {"ok": False, "error": "新旧目录不能互相嵌套"}

    def say(msg):
        if on_status:
            on_status(msg)

    say("准备目标目录")
    try:
        os.makedirs(new_dir, exist_ok=True)
        probe = os.path.join(new_dir, ".fb_write_test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except OSError as e:
        return {"ok": False, "error": f"目标目录不可写：{e}"}

    dst_db = os.path.join(new_dir, "filebutler.db")
    if os.path.exists(dst_db) and not overwrite:
        return {"ok": False,
                "error": "目标目录已存在 filebutler.db（如确定覆盖请重试并选择覆盖）"}

    old_dir = APP_DIR  # 指针切换前记住旧目录
    with _conn_lock:
        say("合并未落盘数据")
        conn = _connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            _close_direct(conn)

        say("复制数据库（在线 backup API，目标库一步成型）")
        try:
            if overwrite and os.path.exists(dst_db):
                # backup API 拒绝向已存在的无效/异页大文件写入，覆盖语义先清场
                os.remove(dst_db)
            dst = sqlite3.connect(dst_db)
            try:
                src = _connect()
                try:
                    src.backup(dst, pages=-1)
                finally:
                    _close_direct(src)
            finally:
                dst.close()
        except (sqlite3.Error, OSError) as e:
            try:
                os.remove(dst_db)
            except OSError:
                pass
            return {"ok": False, "error": f"复制数据库失败：{e}"}

        say("校验数据完整性")
        check = sqlite3.connect(dst_db)
        try:
            row = check.execute("PRAGMA quick_check").fetchone()
            if not row or row[0] != "ok":
                os.remove(dst_db)
                return {"ok": False, "error": f"校验失败：{row[0] if row else '未知错误'}，已回滚"}
        finally:
            check.close()

        say("复制缩略图缓存")
        old_thumbs = os.path.join(APP_DIR, "thumbs")
        if os.path.isdir(old_thumbs):
            try:
                shutil.copytree(old_thumbs, os.path.join(new_dir, "thumbs"),
                                dirs_exist_ok=True)
            except OSError:
                pass  # 缩略图仅是缓存，失败可忽略（会自动重新生成）

        say("复制本地 AI 模型")
        old_models = os.path.join(APP_DIR, "models")
        if os.path.isdir(old_models):
            try:
                shutil.copytree(old_models, os.path.join(new_dir, "models"),
                                dirs_exist_ok=True)
            except OSError as e:
                return {"ok": False, "error": f"复制本地模型目录失败：{e}"}

        say("迁移个人长期记忆")
        try:
            _migrate_shihai_dir(APP_DIR, new_dir, overwrite=overwrite)
        except (sqlite3.Error, OSError) as e:
            return {"ok": False, "error": f"迁移个人长期记忆失败：{e}"}

        say("切换指针")
        set_data_dir(new_dir)
        _apply_data_dir()
        close_all_conns()  # 各线程缓存的连接指向旧库文件，必须失效
        vec_index.invalidate()
        img_vec_index.invalidate()
        clip_vec_index.invalidate()
        fact_vec_index.invalidate()
        try:
            from backend import contentindex as _ci
            _ci._ensured = False
        except Exception:
            pass
        try:
            from backend.memindex import mem_index as _mem_idx
            _mem_idx.invalidate()
        except Exception:
            pass
        try:
            from backend.knowledge import user_memory
            user_memory.reset_memory()
        except Exception:
            pass
        if mode == "move":
            set_setting("pending_delete_dir", old_dir)

    say("完成")
    return {"ok": True, "new_dir": new_dir, "mode": mode}


def _migrate_shihai_dir(old_dir, new_dir, overwrite=False):
    """同步迁移 `<old_dir>/shihai/` 到 `<new_dir>/shihai/`（在线 backup + 附属文件拷贝）。"""
    old_shihai = os.path.join(old_dir, "shihai")
    if not os.path.isdir(old_shihai):
        return
    new_shihai = os.path.join(new_dir, "shihai")
    os.makedirs(new_shihai, exist_ok=True)

    lock = None
    try:
        from backend.knowledge import user_memory
        mem = user_memory.get_memory()
        if os.path.normcase(os.path.abspath(mem.data_dir)) == os.path.normcase(os.path.abspath(old_shihai)):
            lock = mem._lock
    except Exception:
        lock = None

    def _do_copy():
        old_mem_db = os.path.join(old_shihai, "memory.db")
        dst_mem_db = os.path.join(new_shihai, "memory.db")
        if os.path.isfile(old_mem_db):
            if overwrite:
                for suf in ("", "-wal", "-shm"):
                    p = dst_mem_db + suf
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
            src_c = sqlite3.connect(old_mem_db, timeout=30)
            try:
                try:
                    src_c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                dst_c = sqlite3.connect(dst_mem_db, timeout=30)
                try:
                    src_c.backup(dst_c, pages=-1)
                finally:
                    dst_c.close()
            finally:
                src_c.close()

        for sub in ("memory_raw", "memory_md", "memory_snapshot", "namespaces"):
            sp = os.path.join(old_shihai, sub)
            if os.path.isdir(sp):
                shutil.copytree(sp, os.path.join(new_shihai, sub), dirs_exist_ok=True)

        shadow_src = os.path.join(old_shihai, "memory_shadow.jsonl")
        if os.path.isfile(shadow_src):
            shutil.copy2(shadow_src, os.path.join(new_shihai, "memory_shadow.jsonl"))

    if lock is not None:
        with lock:
            _do_copy()
    else:
        _do_copy()


def consume_pending_delete_dir():
    """取出并清除待删除的旧数据目录（迁移模式遗留）。
    校验：目录存在、不是当前数据目录，才允许删。"""
    old = get_setting("pending_delete_dir")
    if not old:
        return None
    set_setting("pending_delete_dir", "")
    old = old.strip()
    if not old or not os.path.isdir(old):
        return None
    if os.path.normcase(os.path.abspath(old)) == os.path.normcase(APP_DIR):
        return None  # 指针实际又指回去了，绝不能删
    return old


def remove_data_dir_tree(old_dir):
    """删除迁移后的旧数据目录（仅接受 consume_pending_delete_dir 放行的路径）。
    盘根/系统目录绝不删；默认位置保留外壳与 datadir.txt（指针永远住默认目录，
    删了它 get_data_dir 就找不到自定义目录了）。"""
    old_dir = os.path.abspath(os.path.normpath((old_dir or "").strip()))
    if not os.path.isdir(old_dir):
        return
    drive, tail = os.path.splitdrive(old_dir)
    parts = [x for x in tail.replace("/", "\\").split("\\") if x]
    if not parts or parts[0].lower() in _UNSAFE_DIR_PARTS:
        return  # 盘根或系统目录：拒绝删除
    is_default = os.path.normcase(old_dir) == os.path.normcase(DEFAULT_DIR)
    if is_default:
        for name in os.listdir(old_dir):
            if name == "datadir.txt":
                continue
            p = os.path.join(old_dir, name)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)
            except OSError:
                pass
    else:
        shutil.rmtree(old_dir, ignore_errors=True)


def _async_wal_checkpoint():
    """启动后后台异步回收残留 WAL，绝不阻塞主线程创建窗口。"""
    try:
        time.sleep(5.0)
        conn = _connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        finally:
            _close_direct(conn)
    except Exception:
        pass


def init_db():
    if _V2_MULTI_DB_DIR:
        from worker.storage.schema import init_all
        with _conn_lock:
            init_all(_V2_MULTI_DB_DIR)
        return
    with _conn_lock:
        conn = _connect()
        try:
            # 回收上次运行残留的大 WAL：不在主线程同步执行 TRUNCATE checkpoint——
            # 刚全盘扫完 60 万文件或大量写库后 -wal 可达数百 MB，同步刷盘会把建窗口
            # 阻塞 30~60 秒（表现为“光有进程没界面”）。改为后台异步线程延迟执行。
            threading.Thread(target=_async_wal_checkpoint, daemon=True,
                             name="fb-wal-ckpt").start()
            conn.executescript(SCHEMA)
            # 旧库迁移：kb_folders 补 source 列，img_index 补 ocr 列
            cols = {r[1] for r in conn.execute("PRAGMA table_info(kb_folders)")}
            if "source" not in cols:
                conn.execute("ALTER TABLE kb_folders ADD COLUMN source TEXT DEFAULT 'manual'")
            icols = {r[1] for r in conn.execute("PRAGMA table_info(img_index)")}
            if "ocr" not in icols:
                conn.execute("ALTER TABLE img_index ADD COLUMN ocr TEXT")
            # 知识库块 FTS（P1 混合检索）：btext 列 + 旧数据回填 + chunk_fts 索引
            ccols = {r[1] for r in conn.execute("PRAGMA table_info(chunks)")}
            if "btext" not in ccols:
                conn.execute("ALTER TABLE chunks ADD COLUMN btext TEXT")
            kcols = {r[1] for r in conn.execute("PRAGMA table_info(kb_files)")}
            if "parse_ver" not in kcols:
                conn.execute("ALTER TABLE kb_files ADD COLUMN parse_ver TEXT")
            if "err" not in kcols:
                conn.execute("ALTER TABLE kb_files ADD COLUMN err TEXT")
            if "embed_model" not in kcols:
                conn.execute("ALTER TABLE kb_files ADD COLUMN embed_model TEXT")
            conn.executemany(
                "UPDATE chunks SET btext=? WHERE id=?",
                [(chunk_btext(r["text"]), r["id"]) for r in conn.execute(
                    "SELECT id, text FROM chunks "
                    "WHERE btext IS NULL AND text IS NOT NULL").fetchall()])
            # 规则表 pattern 唯一化迁移：历史版本无 UNIQUE 约束，重复添加会堆冗余行
            conn.execute(
                "DELETE FROM rules WHERE id NOT IN (SELECT MAX(id) FROM rules GROUP BY pattern)"
            )
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_rules_pattern ON rules(pattern)")
            # v1.4.4：.doc 不再声明支持（旧版二进制 Word 当文本读只会入库乱码）。
            # 清掉历史残留：kb_files/chunks 与正文索引两套都要删，否则乱码仍能被搜到。
            # 无匹配时只是一次 kb_files 扫描，有匹配才碰 chunks，启动开销可忽略。
            stale = conn.execute(
                "SELECT id FROM kb_files WHERE path LIKE '%.doc'").fetchall()
            for r in stale:
                conn.execute("DELETE FROM chunks WHERE file_id=?", (r["id"],))
                conn.execute("DELETE FROM kb_files WHERE id=?", (r["id"],))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='doc_content_state'").fetchone():
                rows = conn.execute("SELECT fts_rowid FROM doc_content_state "
                                    "WHERE path LIKE '%.doc'").fetchall()
                for r in rows:
                    if r["fts_rowid"]:
                        conn.execute("DELETE FROM doc_content_fts WHERE rowid=?",
                                     (r["fts_rowid"],))
                conn.execute("DELETE FROM doc_content_state WHERE path LIKE '%.doc'")
            conn.commit()
            _ensure_fts(conn)
            _ensure_chunk_fts(conn)
            _ensure_kb_facts_fts(conn)
            conn.commit()
            _check_chunk_fts_consistency(conn)
            _check_kb_facts_fts_consistency(conn)
        finally:
            _close_direct(conn)


def ensure_fts():
    """file_index 表就绪后补建 FTS（首次全新安装时 init_db 跑在
    file_index 建表之前，触发器引用的表不存在会整体跳过——
    由 fileindex.ensure_default_roots 建好表后回调这里）。"""
    if _V2_MULTI_DB_DIR:
        return
    conn = _connect()
    try:
        _ensure_fts(conn)
        conn.commit()
    finally:
        _close_direct(conn)


def _parent_dir_name(path):
    """提取路径的末级父目录名（不含盘根），用于瘦身后的 file_fts 索引。"""
    if not path:
        return ""
    d = os.path.dirname(path).rstrip("\\/")
    if not d or d.endswith(":"):
        return ""
    return os.path.basename(d)


def _ensure_fts(conn):
    """FTS5 全文索引（trigram，支持中文子串），独立表 + 触发器与 file_index 自动同步。

    注意：早期版本用外部内容表（content='file_index'）+ 'rebuild' 命令，在
    SQLite 3.50 + trigram + WAL 组合下有损坏风险（rebuild 后触发器任何写操作
    即报 database disk image is malformed）。这里统一迁移为独立表：
    - 触发器用显式 DELETE（不依赖 content 表同步）
    - 一致性重建逐行 INSERT（不用 'rebuild' 特殊命令）

    v1.3.0 拼音列：file_index 增加 pinyin / pinyin_ini / photo_time 三列。
    v1.6.0 FTS 瘦身：去掉完整绝对路径 path 的 trigram 倒排膨胀，改为仅索引
    (name, parent_name, pinyin, pinyin_ini)，磁盘占用大幅下降。
    """
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(file_index)")}
        if cols:
            if "pinyin" not in cols:
                conn.execute("ALTER TABLE file_index ADD COLUMN pinyin TEXT")
            if "pinyin_ini" not in cols:
                conn.execute("ALTER TABLE file_index ADD COLUMN pinyin_ini TEXT")
            if "photo_time" not in cols:
                conn.execute("ALTER TABLE file_index ADD COLUMN photo_time REAL")
            if "parent_name" not in cols:
                conn.execute("ALTER TABLE file_index ADD COLUMN parent_name TEXT")
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='file_fts'").fetchone()
        fts_sql = (row["sql"] or "") if row else ""
        need_migrate = bool(row and ("content=" in fts_sql
                                     or "pinyin" not in fts_sql
                                     or "parent_name" not in fts_sql))
        if need_migrate:
            # 大库（> 1000 行）上同步 DROP 几百 MB 的旧 file_fts 会把主线程建窗口
            # 阻塞几十秒（表现为“光有进程没界面”）；大库一律放后台线程平滑迁移，
            # 窗口瞬间弹出，期间内存索引正常加载提供毫秒级检索。
            is_large = bool(conn.execute(
                "SELECT 1 FROM file_index LIMIT 1 OFFSET 1000").fetchone())
            if is_large:
                threading.Thread(target=_fts_migrate_async, daemon=True,
                                 name="fb-fts-migrate").start()
                return
            # 小库 / 单测：瞬间同步迁移
            conn.execute("DROP TABLE IF EXISTS file_fts")
            conn.execute("DROP TRIGGER IF EXISTS fi_ai")
            conn.execute("DROP TRIGGER IF EXISTS fi_ad")
            conn.execute("DROP TRIGGER IF EXISTS fi_au")
        conn.executescript("""
CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5(
    name, parent_name, pinyin, pinyin_ini, tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS fi_ai AFTER INSERT ON file_index BEGIN
    INSERT INTO file_fts(rowid, name, parent_name, pinyin, pinyin_ini)
    VALUES (new.id, new.name, COALESCE(new.parent_name, ''), new.pinyin, new.pinyin_ini);
END;
CREATE TRIGGER IF NOT EXISTS fi_ad AFTER DELETE ON file_index BEGIN
    DELETE FROM file_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS fi_au AFTER UPDATE ON file_index BEGIN
    DELETE FROM file_fts WHERE rowid = old.id;
    INSERT INTO file_fts(rowid, name, parent_name, pinyin, pinyin_ini)
    VALUES (new.id, new.name, COALESCE(new.parent_name, ''), new.pinyin, new.pinyin_ini);
END;
""")
        # 一致性检查：数量不一致（进程被杀导致触发器中断等）时后台重建。
        # 83 万行 COUNT 对比本身也要数百 ms～秒级，同步做会拖慢窗口创建——
        # 连同重建一起移到后台线程。期间搜索可能命中部分旧数据（可接受）。
        threading.Thread(target=_check_fts_consistency, daemon=True,
                         name="fb-fts-check").start()
    except Exception as e:
        print("FTS5 init skipped:", e)  # FTS 不可用时搜索自动退回 LIKE


def _fts_migrate_async():
    """后台将旧版臃肿 file_fts 平滑迁移为瘦身版 (name, parent_name, pinyin, pinyin_ini)。"""
    global _fts_rebuilding
    if _fts_rebuilding or not _fts_rebuild_lock.acquire(blocking=False):
        return
    _fts_rebuilding = True
    conn = None
    try:
        # 稍作让路，等窗口完成首屏渲染与内存索引启动加载后再开始写盘迁移
        time.sleep(3.0)
        conn = _connect()
        conn.execute("DROP TABLE IF EXISTS file_fts")
        conn.execute("DROP TRIGGER IF EXISTS fi_ai")
        conn.execute("DROP TRIGGER IF EXISTS fi_ad")
        conn.execute("DROP TRIGGER IF EXISTS fi_au")
        conn.executescript("""
CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5(
    name, parent_name, pinyin, pinyin_ini, tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS fi_ai AFTER INSERT ON file_index BEGIN
    INSERT INTO file_fts(rowid, name, parent_name, pinyin, pinyin_ini)
    VALUES (new.id, new.name, COALESCE(new.parent_name, ''), new.pinyin, new.pinyin_ini);
END;
CREATE TRIGGER IF NOT EXISTS fi_ad AFTER DELETE ON file_index BEGIN
    DELETE FROM file_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS fi_au AFTER UPDATE ON file_index BEGIN
    DELETE FROM file_fts WHERE rowid = old.id;
    INSERT INTO file_fts(rowid, name, parent_name, pinyin, pinyin_ini)
    VALUES (new.id, new.name, COALESCE(new.parent_name, ''), new.pinyin, new.pinyin_ini);
END;
""")
        conn.commit()
        _fts_resync(conn)
        print("[fts] background slim migration done")
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        print("[fts] background slim migration failed:", e)
    finally:
        if conn is not None:
            _close_direct(conn)
        _fts_rebuilding = False
        _fts_rebuild_lock.release()


def _check_fts_consistency():
    try:
        conn = _connect()
        try:
            n = conn.execute("SELECT COUNT(*) c FROM file_index").fetchone()["c"]
            f = conn.execute("SELECT COUNT(*) c FROM file_fts").fetchone()["c"]
        finally:
            _close_direct(conn)
        if n != f:
            _fts_rebuild_async()
    except Exception as e:
        print("FTS consistency check skipped:", e)


_fts_rebuild_lock = threading.Lock()
_fts_rebuilding = False


def _fts_rebuild_async():
    """后台一致性重建（单实例防重入）。
    分批提交：旧实现把清空+重灌全表放进一个 BEGIN IMMEDIATE，几十万行
    会把全局写锁握几分钟，期间保存聊天记录、改设置等一切写库全部
    「database is locked」。改为每批一个短事务，写锁每次只占几十毫秒；
    批与批之间其他线程照常写库，触发器写入的行由 INSERT OR REPLACE
    与重灌逻辑自然对齐，最终一致。"""
    global _fts_rebuilding
    if _fts_rebuilding or not _fts_rebuild_lock.acquire(blocking=False):
        return

    def _run():
        global _fts_rebuilding
        _fts_rebuilding = True
        conn = None
        try:
            conn = _connect()
            _fts_resync(conn)
            print("[fts] background rebuild done")
        except Exception as e:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            print("[fts] background rebuild failed:", e)
        finally:
            if conn is not None:
                _close_direct(conn)
            _fts_rebuilding = False
            _fts_rebuild_lock.release()

    threading.Thread(target=_run, daemon=True, name="fb-fts-rebuild").start()


def _fts_resync(conn, batch=1000, sleep_sec=0.04):
    """把 file_fts 全量对齐到 file_index（分批短事务 + 礼让休眠，不长期占写锁、不卡 UI）。

    两阶段，均按 id 升序推进，每批一个事务：
      1) 分批清空 file_fts 现有行；
      2) 按 file_index.id 升序分批 INSERT OR REPLACE 重灌。
    每批提交后短暂休眠 sleep_sec，确保前台查询、设置保存与窗口渲染零卡顿。"""
    while True:  # 阶段 1：分批清空
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "DELETE FROM file_fts WHERE rowid IN "
                "(SELECT rowid FROM file_fts LIMIT ?)", (batch,))
            done = cur.rowcount == 0
            conn.commit()
            if done:
                break
        except Exception:
            conn.rollback()
            raise
        if sleep_sec:
            time.sleep(sleep_sec)
    last = 0  # 阶段 2：分批重灌
    while True:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT id, name, path, parent_name, pinyin, pinyin_ini FROM file_index WHERE id>? "
                "ORDER BY id LIMIT ?", (last, batch)).fetchall()
            if not rows:
                conn.commit()
                break
            conn.executemany(
                "INSERT OR REPLACE INTO file_fts(rowid, name, parent_name, pinyin, pinyin_ini) "
                "VALUES(?,?,?,?,?)",
                [(r["id"], r["name"], r["parent_name"] or _parent_dir_name(r["path"]),
                  r["pinyin"], r["pinyin_ini"])
                 for r in rows])
            last = rows[-1]["id"]
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        if sleep_sec:
            time.sleep(sleep_sec)


# ---------- 知识库块 FTS（P1 混合检索的词法通道） ----------
# 用 unicode61 + CJK 二元切分实现中文检索（Lucene CJK 分析器的同款思路）：
# trigram 对「问法与原文分词不同」的中文天然失配（「运费怎么结算」
# 与「运费结算周期」无共享三元组），二元组则能对上。零外部依赖。


def chunk_btext(text):
    """chunk 原文 → 索引与查询共用的二元切分文本。
    CJK 连续段输出重叠二元组（「运费结算」→「运费 费结 结算」），连续 ASCII
    字母数字保留整词并归一小写（「2025」「XQ」），其余字符作分隔。
    索引与查询必须用同一函数，两侧词元才对得上。"""
    out = []
    buf = []    # 连续 CJK 字符
    word = []   # 连续 ASCII 字母数字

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


def chunk_fts_expr(query):
    """查询 → FTS MATCH 表达式（二元词元 OR + bm25 排名）。
    OR 而非 AND：提问与原文共享的二元组通常只有几个，AND 会全军覆没；
    相关性靠 bm25 的 IDF 权重排出来（命中「UPS」的块排在只命中「什么」的块前面）。"""
    toks = [t for t in chunk_btext(query or "").split(" ") if t]
    if not toks:
        return ""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in toks[:24])


_SQL_CHUNK_FTS = ("SELECT rowid AS id FROM chunk_fts WHERE chunk_fts MATCH ?{cond} "
                  "ORDER BY rank LIMIT ?")


def _scope_where(scope, rowid_col):
    """知识库检索范围 → (SQL 条件, 参数)；空范围返回 (None, []) 即全库。
    scope 支持：
      - {"folder_id": int}
      - {"path": str}
      - {"paths": [str, ...]}       （工作台勾选多文件）
      - {"collection_id": int}      （专题笔记本）
      - {"tag_ids": [int, ...]}     （按标签筛选）
    支持多项组合（取交集）；若显式传入空列表过滤则严格返回不命中任何行，绝不回退全库。"""
    if not scope:
        return None, []
    sub_conds, params = [], []
    try:
        fid = int(scope.get("folder_id") or 0)
    except (TypeError, ValueError):
        fid = 0
    if fid:
        sub_conds.append("f.folder_id=?")
        params.append(fid)
    path = (scope.get("path") or "").strip()
    if path:
        sub_conds.append("f.path=?")
        params.append(path)
    if "paths" in scope and scope.get("paths") is not None:
        plist = [str(p).strip() for p in scope["paths"] if str(p).strip()]
        if not plist:
            return "1=0", []
        marks = ",".join("?" * len(plist))
        sub_conds.append(f"f.path IN ({marks})")
        params.extend(plist)
    if scope.get("collection_id"):
        try:
            cid = int(scope["collection_id"])
            sub_conds.append(
                "EXISTS(SELECT 1 FROM kb_collection_files cf "
                "WHERE cf.collection_id=? AND cf.path=f.path)")
            params.append(cid)
        except (TypeError, ValueError):
            return "1=0", []
    if "tag_ids" in scope and scope.get("tag_ids") is not None:
        tlist = []
        for x in scope["tag_ids"]:
            try:
                tlist.append(int(x))
            except (TypeError, ValueError):
                pass
        if not tlist:
            return "1=0", []
        marks = ",".join("?" * len(tlist))
        sub_conds.append(
            f"EXISTS(SELECT 1 FROM file_tags ft WHERE ft.path=f.path AND ft.tag_id IN ({marks}))")
        params.extend(tlist)
    if not sub_conds:
        return None, []
    cond_sql = " AND ".join(sub_conds)
    return (f"{rowid_col} IN (SELECT c2.id FROM chunks c2 "
            f"JOIN kb_files f ON f.id=c2.file_id WHERE {cond_sql})", params)


def chunk_ids_in_scope(scope):
    """范围内的 chunk id 集合。None = 不限范围；空集 = 范围内没有已索引内容。"""
    where, params = _scope_where(scope, "id")
    if not where:
        return None
    conn = get_conn()
    try:
        return {r["id"] for r in conn.execute(
            f"SELECT id FROM chunks WHERE {where}", params).fetchall()}
    finally:
        conn.close()


def chunk_fts_search(query, k=24, scope=None):
    """词法通道：返回按 bm25 相关性降序的 chunk id 列表。FTS 不可用返回 []。"""
    expr = chunk_fts_expr(query)
    if not expr:
        return []
    where, wparams = _scope_where(scope, "rowid")
    cond = (" AND " + where) if where else ""
    conn = get_conn()
    try:
        try:
            rows = conn.execute(_SQL_CHUNK_FTS.format(cond=cond),
                                [expr, *wparams, k]).fetchall()
        except sqlite3.OperationalError:
            return []   # 表缺失/损坏等：词法通道静默缺席，调用方走单路降级
        return [r["id"] for r in rows]
    finally:
        conn.close()


def _ensure_chunk_fts(conn):
    """chunk_fts（独立表 + 显式触发器，形态同 file_fts——external content +
    rebuild 在本机 SQLite 3.50.4 实测会坏库，见 docs/internal/ROADMAP.md 🔧 节）。"""
    try:
        conn.executescript("""
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
    btext, tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS cf_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunk_fts(rowid, btext) VALUES (new.id, new.btext);
END;
CREATE TRIGGER IF NOT EXISTS cf_ad AFTER DELETE ON chunks BEGIN
    DELETE FROM chunk_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS cf_au AFTER UPDATE ON chunks BEGIN
    DELETE FROM chunk_fts WHERE rowid = old.id;
    INSERT INTO chunk_fts(rowid, btext) VALUES (new.id, new.btext);
END;
""")
    except Exception as e:
        print("chunk FTS init skipped:", e)


def _check_chunk_fts_consistency(conn):
    """chunk_fts 与 chunks 数量不一致（进程被杀中断等）就逐行重建。
    chunks 规模小（知识库文档级），同步做即可，不必像 file_fts 那样上后台线程。"""
    try:
        n_c = conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()["c"]
        n_f = conn.execute("SELECT COUNT(*) AS c FROM chunk_fts").fetchone()["c"]
        if n_c != n_f:
            _chunk_fts_resync(conn)
    except Exception as e:
        print("chunk FTS consistency check skipped:", e)


def _chunk_fts_resync(conn, batch=5000):
    """把 chunk_fts 全量对齐到 chunks（两阶段分批短事务，形态同 _fts_resync）。"""
    while True:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "DELETE FROM chunk_fts WHERE rowid IN "
                "(SELECT rowid FROM chunk_fts LIMIT ?)", (batch,))
            done = cur.rowcount == 0
            conn.commit()
            if done:
                break
        except Exception:
            conn.rollback()
            raise
    last = 0
    while True:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT id, btext FROM chunks WHERE id>? AND btext IS NOT NULL "
                "ORDER BY id LIMIT ?", (last, batch)).fetchall()
            if not rows:
                conn.commit()
                break
            conn.executemany(
                "INSERT OR REPLACE INTO chunk_fts(rowid, btext) VALUES(?,?)",
                [(r["id"], r["btext"]) for r in rows])
            last = rows[-1]["id"]
            conn.commit()
        except Exception:
            conn.rollback()
            raise


# ---------- 设置 ----------

def get_setting(key, default=None):
    conn = get_conn()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default
    finally:
        conn.close()


def set_setting(key, value):
    """写设置（带短重试）。
    后台扫描/索引持写锁时，busy_timeout(15s) 仍可能超时报 locked——主题、语言、
    各种开关的写入不该因为"正好在扫描"就丢掉，重试三次（0.2/0.4s）。"""
    for attempt in range(3):
        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            conn.commit()
            return
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            # locked：扫描/索引持写锁超 busy_timeout
            # readonly：_connect 里切换 journal_mode 与其他写事务相撞的已知竞态
            #           （SQLite 会短暂把库判成只读），重试即可
            retryable = "locked" in msg or "readonly" in msg
            if not retryable or attempt == 2:
                raise
            time.sleep(0.2 * (attempt + 1))
        finally:
            conn.close()


# ---------- 规则 ----------

def get_rules():
    conn = get_conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM rules WHERE enabled=1 ORDER BY id")]
    finally:
        conn.close()


def add_rule(pattern, category, sub=None):
    pat = (pattern or "").lower().lstrip(".").strip()
    if not pat:
        return
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO rules(pattern,category,sub,enabled) VALUES(?,?,?,1) "
            "ON CONFLICT(pattern) DO UPDATE SET category=excluded.category, "
            "sub=excluded.sub, enabled=1",
            (pat, category, sub or ""),
        )
        conn.commit()
    finally:
        conn.close()


def delete_rule(rule_id):
    conn = get_conn()
    try:
        if isinstance(rule_id, str) and not rule_id.isdigit():
            pat = rule_id.lower().lstrip(".").strip()
            conn.execute("DELETE FROM rules WHERE pattern=?", (pat,))
        else:
            conn.execute("DELETE FROM rules WHERE id=?", (rule_id,))
        conn.commit()
    finally:
        conn.close()


# ---------- 操作日志（整理/撤销） ----------

def new_batch_id():
    return uuid.uuid4().hex[:12]


def log_operation(batch_id, action, src, dst):
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO operations(batch_id,ts,action,src,dst) VALUES(?,?,?,?,?)",
            (batch_id, time.time(), action, src, dst),
        )
        conn.commit()
    finally:
        conn.close()


def list_operations(batch_id=None, limit=500):
    conn = get_conn()
    try:
        if batch_id:
            rows = conn.execute(
                "SELECT * FROM operations WHERE batch_id=? AND undone=0 ORDER BY id DESC",
                (batch_id,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM operations ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_batches(limit=50):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT batch_id, MIN(ts) AS ts, COUNT(*) AS n, "
            "SUM(undone) AS undone_n FROM operations "
            "GROUP BY batch_id ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def mark_undone(batch_id):
    conn = get_conn()
    try:
        conn.execute("UPDATE operations SET undone=1 WHERE batch_id=?", (batch_id,))
        conn.commit()
    finally:
        conn.close()


# ---------- 向量检索 ----------

VEC_F16_MAGIC = b"F16\x00"


def encode_vec(vec):
    """向量落盘编码：4 字节魔数头 + float16 字节流，磁盘与备份体积较 float32 减半。"""
    import numpy as np
    arr = np.asarray(vec, dtype=np.float16)
    return VEC_F16_MAGIC + arr.tobytes()


def decode_vec(blob):
    """向量读取解码：自动识别新 float16（带 F16\\x00 头）与历史 float32，统一返回 float32 向量供 BLAS 检索。"""
    import numpy as np
    if not blob:
        return None
    if len(blob) > 4 and blob[:4] == VEC_F16_MAGIC:
        body = blob[4:]
        if len(body) % 2 != 0:
            return None
        return np.frombuffer(body, dtype=np.float16).astype(np.float32)
    if len(blob) % 4 != 0:
        return None
    return np.frombuffer(blob, dtype=np.float32)


def compress_legacy_vectors():
    """将 chunks / img_index 中历史 float32 向量原地转为 float16 落盘，返回转换条数。"""
    import numpy as np
    conn = _connect()
    converted = 0
    try:
        for table in ("chunks", "img_index"):
            try:
                rows = conn.execute(f"SELECT id, vec FROM {table} WHERE vec IS NOT NULL").fetchall()
            except sqlite3.OperationalError:
                continue
            updates = []
            for r in rows:
                blob = r["vec"]
                if not blob or blob[:4] == VEC_F16_MAGIC or len(blob) % 4 != 0:
                    continue
                arr = np.frombuffer(blob, dtype=np.float32)
                if arr.size == 0:
                    continue
                updates.append((encode_vec(arr), r["id"]))
            if updates:
                conn.executemany(f"UPDATE {table} SET vec=? WHERE id=?", updates)
                converted += len(updates)
        if converted:
            conn.commit()
    finally:
        _close_direct(conn)
    if converted:
        vec_index.invalidate()
        img_vec_index.invalidate()
        clip_vec_index.invalidate()
    return converted


class VectorIndex:
    """内存缓存全部向量（float32 归一化），余弦相似度检索。写入后调用 invalidate()。
    select_sql 需返回 (id, vec) 两列。

    精度必须是 float32：float16 矩阵乘法在 numpy 里没有 BLAS 路径，
    实测比 float32 慢 30 倍以上（2 万块 103ms vs 2.8ms，见 docs/internal/UPGRADE_PLAN.md P0 基线）；
    内存换速度是正确取舍——个人知识库规模下 float32 常驻内存通常 < 100MB。"""

    def __init__(self, select_sql):
        self._select_sql = select_sql
        self._ids = None
        self._matrix = None
        self._by_dim = None   # {dim: (ids_int64, norm_matrix_float32)}
        self._hub_cache = {}  # dim -> (anchor_bytes, hub_float32)
        self._lock = threading.Lock()

    def invalidate(self):
        with self._lock:
            self._ids = None
            self._matrix = None
            self._by_dim = None
            self._hub_cache = {}

    def _ensure_loaded(self):
        with self._lock:
            if self._by_dim is not None:
                return
            import numpy as np
            conn = _connect()
            try:
                rows = conn.execute(self._select_sql).fetchall()
            finally:
                _close_direct(conn)
            if not rows:
                self._ids = np.empty(0, dtype=np.int64)
                self._matrix = np.empty((0, 0), dtype=np.float32)
                self._by_dim = {}
                return
            buckets = {}
            for r in rows:
                v = decode_vec(r["vec"])
                if v is None or v.size == 0:
                    continue
                buckets.setdefault(int(v.size), ([], []))[0].append(r["id"])
                buckets[int(v.size)][1].append(v)
            by_dim = {}
            for dim, (id_list, vec_list) in buckets.items():
                ids = np.array(id_list, dtype=np.int64)
                vecs = np.stack(vec_list)
                norms = np.linalg.norm(vecs, axis=1, keepdims=True)
                norms[norms == 0] = 1.0
                by_dim[dim] = (ids, vecs / norms)
            self._by_dim = by_dim
            if by_dim:
                primary_dim = max(by_dim, key=lambda d: len(by_dim[d][0]))
                self._ids, self._matrix = by_dim[primary_dim]
            else:
                self._ids = np.empty(0, dtype=np.int64)
                self._matrix = np.empty((0, 0), dtype=np.float32)

    def search(self, query_vec, k=8, allowed=None):
        """返回 [(id, score)]，按相似度降序。float32 走 BLAS，分块控制峰值内存。
        allowed：允许命中的 id 集合（知识库限定范围时用）；None 表示全量。
        按 query_vec 维度匹配同维度矩阵，避免切换 embedding 模型后维度冲突崩溃。"""
        import numpy as np
        self._ensure_loaded()
        with self._lock:
            q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
            if q.size == 0:
                return []
            dim = int(q.size)
            slot = (self._by_dim or {}).get(dim)
            if (self._ids is not None and self._matrix is not None
                    and self._matrix.ndim == 2 and self._matrix.shape[1] == dim
                    and (slot is None or self._ids is not slot[0])):
                slot = (self._ids, self._matrix)
            if slot is None:
                return []
            ids, matrix = slot
            if len(ids) == 0:
                return []
            mask = None
            if allowed is not None:
                if not allowed:
                    return []
                mask = np.isin(ids, np.fromiter(allowed, dtype=np.int64))
                if not mask.any():
                    return []
            n = np.linalg.norm(q)
            if n == 0:
                return []
            q = q / n
            k = min(k, len(ids))
            best = []
            step = 8192
            for start in range(0, len(ids), step):
                scores = matrix[start:start + step] @ q
                if mask is not None:
                    scores = np.where(mask[start:start + step], scores, -np.inf)
                m = len(scores)
                top = min(k, m)
                idx = np.argpartition(-scores, top - 1)[:top]
                best += [(start + int(i), float(scores[i]))
                         for i in idx if scores[i] > -np.inf]
            best.sort(key=lambda x: -x[1])
            return [(int(ids[g]), s) for g, s in best[:k]]

    def search_debiased(self, query_vec, anchor_vec, alpha=0.65, k=12):
        """扣除通用背景锚点 Hubness 偏置的余弦检索，返回 [(id, raw_score, adj_score)]。
        adj = raw - alpha * (matrix @ anchor_vec)，按 adj 降序。
        有效消除壁纸/风景照等“万金油枢纽图”在搜任意词时霸榜误报的问题。"""
        import numpy as np
        self._ensure_loaded()
        with self._lock:
            q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
            a = np.asarray(anchor_vec, dtype=np.float32).reshape(-1)
            if q.size == 0 or q.size != a.size:
                return []
            dim = int(q.size)
            slot = (self._by_dim or {}).get(dim)
            if (self._ids is not None and self._matrix is not None
                    and self._matrix.ndim == 2 and self._matrix.shape[1] == dim
                    and (slot is None or self._ids is not slot[0])):
                slot = (self._ids, self._matrix)
            if slot is None:
                return []
            ids, matrix = slot
            if len(ids) == 0:
                return []
            qn = np.linalg.norm(q)
            an = np.linalg.norm(a)
            if qn == 0 or an == 0:
                return []
            q = q / qn
            a = a / an
            a_key = a.tobytes()
            cached = self._hub_cache.get(dim)
            if cached is not None and cached[0] == a_key and len(cached[1]) == len(ids):
                hub = cached[1]
            else:
                hub = matrix @ a
                self._hub_cache[dim] = (a_key, hub)
            k = min(k, len(ids))
            best = []
            step = 8192
            for start in range(0, len(ids), step):
                raw = matrix[start:start + step] @ q
                adj = raw - float(alpha) * hub[start:start + step]
                m = len(adj)
                top = min(k, m)
                idx = np.argpartition(-adj, top - 1)[:top]
                best += [(start + int(i), float(raw[i]), float(adj[i])) for i in idx]
            best.sort(key=lambda x: -x[2])
            return [(int(ids[g]), rs, ajs) for g, rs, ajs in best[:k]]


vec_index = VectorIndex("SELECT id, vec FROM chunks WHERE vec IS NOT NULL")
img_vec_index = VectorIndex("SELECT rowid AS id, vec FROM img_index WHERE vec IS NOT NULL")
clip_vec_index = VectorIndex("SELECT rowid AS id, vec FROM img_clip WHERE vec IS NOT NULL")
fact_vec_index = VectorIndex("SELECT id, vec FROM kb_facts WHERE state='active' AND vec IS NOT NULL")


def _ensure_kb_facts_fts(conn):
    """kb_facts_fts（独立 FTS5 表 + 显式触发器，与 chunk_fts 同形态）。"""
    try:
        conn.executescript("""
CREATE VIRTUAL TABLE IF NOT EXISTS kb_facts_fts USING fts5(
    btext, tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS kbf_ai AFTER INSERT ON kb_facts BEGIN
    INSERT INTO kb_facts_fts(rowid, btext) VALUES (new.id, new.btext);
END;
CREATE TRIGGER IF NOT EXISTS kbf_ad AFTER DELETE ON kb_facts BEGIN
    DELETE FROM kb_facts_fts WHERE rowid = old.id;
END;
CREATE TRIGGER IF NOT EXISTS kbf_au AFTER UPDATE ON kb_facts BEGIN
    DELETE FROM kb_facts_fts WHERE rowid = old.id;
    INSERT INTO kb_facts_fts(rowid, btext) VALUES (new.id, new.btext);
END;
""")
    except Exception as e:
        print("kb_facts FTS init skipped:", e)


def _check_kb_facts_fts_consistency(conn):
    try:
        n_f = conn.execute("SELECT COUNT(*) AS c FROM kb_facts").fetchone()["c"]
        n_fts = conn.execute("SELECT COUNT(*) AS c FROM kb_facts_fts").fetchone()["c"]
        if n_f != n_fts:
            conn.execute("DELETE FROM kb_facts_fts")
            rows = conn.execute("SELECT id, btext FROM kb_facts WHERE btext IS NOT NULL").fetchall()
            conn.executemany(
                "INSERT OR REPLACE INTO kb_facts_fts(rowid, btext) VALUES(?,?)",
                [(r["id"], r["btext"]) for r in rows])
            conn.commit()
    except Exception as e:
        print("kb_facts FTS consistency skipped:", e)


def sync_path_moved(old_path, new_path):
    """文件或目录重命名/移动/撤销后，原子同步收藏、标签、知识库专题与知识卡关联路径。
    同时清理旧路径的 doc_content_* 索引（新路径由后续扫描/索引重建）。"""
    if not old_path or not new_path:
        return
    old_abs = os.path.abspath(old_path)
    new_abs = os.path.abspath(new_path)
    if os.path.normcase(old_abs) == os.path.normcase(new_abs) and old_abs == new_abs:
        return
    is_dir = os.path.isdir(new_abs)
    conn = get_conn()
    img_touched = False
    clip_touched = False
    try:
        if is_dir:
            from backend import fileindex as _fi
            prefix = _fi.like_dir_prefix(old_abs)
            old_base = old_abs.rstrip("\\/") + os.sep
            new_base = new_abs.rstrip("\\/") + os.sep
            plen = len(old_base)
            # 1. favorites
            for r in conn.execute(
                    "SELECT path, note, created_at FROM favorites WHERE path LIKE ? ESCAPE '\\'",
                    (prefix,)).fetchall():
                np_ = new_base + r["path"][plen:]
                conn.execute("INSERT OR IGNORE INTO favorites(path,note,created_at) VALUES(?,?,?)",
                             (np_, r["note"], r["created_at"]))
            conn.execute("DELETE FROM favorites WHERE path LIKE ? ESCAPE '\\'", (prefix,))
            # 2. file_tags
            for r in conn.execute(
                    "SELECT path, tag_id FROM file_tags WHERE path LIKE ? ESCAPE '\\'",
                    (prefix,)).fetchall():
                np_ = new_base + r["path"][plen:]
                conn.execute("INSERT OR IGNORE INTO file_tags(path, tag_id) VALUES(?,?)",
                             (np_, r["tag_id"]))
            conn.execute("DELETE FROM file_tags WHERE path LIKE ? ESCAPE '\\'", (prefix,))
            # 3. kb_collection_files
            for r in conn.execute(
                    "SELECT collection_id, path, added_at FROM kb_collection_files "
                    "WHERE path LIKE ? ESCAPE '\\'", (prefix,)).fetchall():
                np_ = new_base + r["path"][plen:]
                conn.execute(
                    "INSERT OR IGNORE INTO kb_collection_files(collection_id,path,added_at) "
                    "VALUES(?,?,?)", (r["collection_id"], np_, r["added_at"]))
            conn.execute("DELETE FROM kb_collection_files WHERE path LIKE ? ESCAPE '\\'", (prefix,))
            # 4. kb_facts / kb_shadow / kb_links
            for r in conn.execute(
                    "SELECT id, src_path FROM kb_facts WHERE src_path LIKE ? ESCAPE '\\'",
                    (prefix,)).fetchall():
                conn.execute("UPDATE kb_facts SET src_path=? WHERE id=?",
                             (new_base + r["src_path"][plen:], r["id"]))
            for r in conn.execute(
                    "SELECT id, src_path FROM kb_shadow WHERE src_path LIKE ? ESCAPE '\\'",
                    (prefix,)).fetchall():
                conn.execute("UPDATE kb_shadow SET src_path=? WHERE id=?",
                             (new_base + r["src_path"][plen:], r["id"]))
            for r in conn.execute(
                    "SELECT id, src_path FROM kb_links WHERE src_path LIKE ? ESCAPE '\\'",
                    (prefix,)).fetchall():
                conn.execute("UPDATE kb_links SET src_path=? WHERE id=?",
                             (new_base + r["src_path"][plen:], r["id"]))
            for r in conn.execute(
                    "SELECT id, dst_path FROM kb_links WHERE dst_path LIKE ? ESCAPE '\\'",
                    (prefix,)).fetchall():
                conn.execute("UPDATE kb_links SET dst_path=? WHERE id=?",
                             (new_base + r["dst_path"][plen:], r["id"]))
            # 5. img_index / img_clip
            for tbl in ("img_index", "img_clip"):
                rows_i = conn.execute(
                    f"SELECT path FROM {tbl} WHERE path LIKE ? ESCAPE '\\'",
                    (prefix,)).fetchall()
                if rows_i:
                    for r in rows_i:
                        np_ = new_base + r["path"][plen:]
                        conn.execute(f"UPDATE OR IGNORE {tbl} SET path=? WHERE path=?",
                                     (np_, r["path"]))
                    conn.execute(f"DELETE FROM {tbl} WHERE path LIKE ? ESCAPE '\\'", (prefix,))
                    if tbl == "img_index":
                        img_touched = True
                    else:
                        clip_touched = True
        else:
            # 1. favorites
            fav = conn.execute("SELECT note, created_at FROM favorites WHERE path=?",
                               (old_abs,)).fetchone()
            if fav:
                conn.execute("INSERT OR IGNORE INTO favorites(path,note,created_at) VALUES(?,?,?)",
                             (new_abs, fav["note"], fav["created_at"]))
                conn.execute("DELETE FROM favorites WHERE path=?", (old_abs,))
            # 2. file_tags
            conn.execute(
                "INSERT OR IGNORE INTO file_tags(path, tag_id) "
                "SELECT ?, tag_id FROM file_tags WHERE path=?", (new_abs, old_abs))
            conn.execute("DELETE FROM file_tags WHERE path=?", (old_abs,))
            # 3. kb_collection_files
            conn.execute(
                "INSERT OR IGNORE INTO kb_collection_files(collection_id, path, added_at) "
                "SELECT collection_id, ?, added_at FROM kb_collection_files WHERE path=?",
                (new_abs, old_abs))
            conn.execute("DELETE FROM kb_collection_files WHERE path=?", (old_abs,))
            # 4. kb_facts / kb_shadow / kb_links
            conn.execute("UPDATE kb_facts SET src_path=? WHERE src_path=?", (new_abs, old_abs))
            conn.execute("UPDATE kb_shadow SET src_path=? WHERE src_path=?", (new_abs, old_abs))
            conn.execute("UPDATE kb_links SET src_path=? WHERE src_path=?", (new_abs, old_abs))
            conn.execute("UPDATE kb_links SET dst_path=? WHERE dst_path=?", (new_abs, old_abs))
            # 5. img_index / img_clip
            c1 = conn.execute("UPDATE OR IGNORE img_index SET path=? WHERE path=?",
                              (new_abs, old_abs)).rowcount
            c1 += conn.execute("DELETE FROM img_index WHERE path=?", (old_abs,)).rowcount
            if c1:
                img_touched = True
            c2 = conn.execute("UPDATE OR IGNORE img_clip SET path=? WHERE path=?",
                              (new_abs, old_abs)).rowcount
            c2 += conn.execute("DELETE FROM img_clip WHERE path=?", (old_abs,)).rowcount
            if c2:
                clip_touched = True
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    if img_touched:
        img_vec_index.invalidate()
    if clip_touched:
        clip_vec_index.invalidate()
    try:
        from backend import contentindex
        if is_dir:
            contentindex.remove_under(old_abs)
        else:
            contentindex.remove_path(old_abs)
    except Exception:
        pass


def sync_path_removed(path):
    """文件被彻底删除或送入回收站后，同步清理 doc_content_*、图片索引与知识库悬空链接/专题条目。"""
    if not path:
        return
    ap = os.path.abspath(path)
    conn = get_conn()
    img_del = 0
    clip_del = 0
    try:
        conn.execute("DELETE FROM kb_collection_files WHERE path=?", (ap,))
        conn.execute("DELETE FROM kb_links WHERE src_path=?", (ap,))
        conn.execute("UPDATE kb_links SET dst_path='' WHERE dst_path=?", (ap,))
        img_del = conn.execute("DELETE FROM img_index WHERE path=?", (ap,)).rowcount
        clip_del = conn.execute("DELETE FROM img_clip WHERE path=?", (ap,)).rowcount
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    if img_del:
        img_vec_index.invalidate()
    if clip_del:
        clip_vec_index.invalidate()
    try:
        from backend import contentindex
        contentindex.remove_path(ap)
    except Exception:
        pass


def sync_dir_removed(dir_path):
    """目录被删除或移走时，同步清理 doc_content_*、图片索引与知识库链接/专题条目。"""
    if not dir_path:
        return
    try:
        from backend import fileindex as _fi
        prefix = _fi.like_dir_prefix(dir_path)
    except Exception:
        return
    conn = get_conn()
    img_del = 0
    clip_del = 0
    try:
        conn.execute("DELETE FROM kb_collection_files WHERE path LIKE ? ESCAPE '\\'", (prefix,))
        conn.execute("DELETE FROM kb_links WHERE src_path LIKE ? ESCAPE '\\'", (prefix,))
        conn.execute("UPDATE kb_links SET dst_path='' WHERE dst_path LIKE ? ESCAPE '\\'", (prefix,))
        img_del = conn.execute("DELETE FROM img_index WHERE path LIKE ? ESCAPE '\\'", (prefix,)).rowcount
        clip_del = conn.execute("DELETE FROM img_clip WHERE path LIKE ? ESCAPE '\\'", (prefix,)).rowcount
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()
    if img_del:
        img_vec_index.invalidate()
    if clip_del:
        clip_vec_index.invalidate()
    try:
        from backend import contentindex
        contentindex.remove_under(dir_path)
    except Exception:
        pass


def img_rows_by_paths(paths):
    if not paths:
        return {}
    out = {}
    conn = get_conn()
    try:
        plist = list(paths)
        for i in range(0, len(plist), 500):
            batch = plist[i:i + 500]
            marks = ",".join("?" * len(batch))
            rows = conn.execute(
                f"SELECT path, mtime, descr, COALESCE(ocr,'') AS ocr FROM img_index WHERE path IN ({marks})",
                batch).fetchall()
            for r in rows:
                out[r["path"]] = dict(r)
        return out
    finally:
        conn.close()


def img_rows_by_rowids(rowids):
    """向量检索结果（rowid）→ {rowid: {path, descr, ocr}}。"""
    conn = get_conn()
    try:
        marks = ",".join("?" * len(rowids))
        rows = conn.execute(
            f"SELECT rowid, path, COALESCE(descr,'') AS descr, COALESCE(ocr,'') AS ocr FROM img_index "
            f"WHERE rowid IN ({marks})", list(rowids)).fetchall()
        return {r["rowid"]: {"path": r["path"], "descr": r["descr"], "ocr": r["ocr"]}
                for r in rows}
    finally:
        conn.close()


def img_keyword_search(query, k=4):
    """降级模式：图片描述/OCR 文字的关键词匹配。"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT path, COALESCE(descr,'') AS descr, COALESCE(ocr,'') AS ocr FROM img_index "
            "WHERE descr LIKE ? OR ocr LIKE ? LIMIT ?",
            (f"%{query}%", f"%{query}%", k)).fetchall()
        return [{"path": r["path"], "descr": r["descr"], "ocr": r["ocr"]} for r in rows]
    finally:
        conn.close()


def upsert_img(path, mtime, size, descr, vec, ocr=""):
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO img_index(path,mtime,size,descr,ocr,vec) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, "
            "descr=excluded.descr, ocr=excluded.ocr, vec=excluded.vec",
            (path, mtime, size, descr, ocr,
             encode_vec(vec) if vec is not None else None))
        conn.commit()
    finally:
        conn.close()


def clip_rows_by_rowids(rowids):
    """Chinese-CLIP 向量检索结果（rowid）→ {rowid: {path, mtime, size}}。"""
    if not rowids:
        return {}
    conn = get_conn()
    try:
        marks = ",".join("?" * len(rowids))
        rows = conn.execute(
            f"SELECT rowid, path, mtime, size FROM img_clip WHERE rowid IN ({marks})",
            list(rowids),
        ).fetchall()
        return {r["rowid"]: {"path": r["path"], "mtime": r["mtime"], "size": r["size"]}
                for r in rows}
    finally:
        conn.close()


def clip_rows_by_paths(paths):
    """按路径批量查 img_clip 已有记录，返回 {path: {mtime, size}}。"""
    if not paths:
        return {}
    out = {}
    conn = get_conn()
    try:
        for i in range(0, len(paths), 500):
            batch = paths[i:i + 500]
            marks = ",".join("?" * len(batch))
            rows = conn.execute(
                f"SELECT path, mtime, size FROM img_clip WHERE path IN ({marks})",
                batch,
            ).fetchall()
            for r in rows:
                out[r["path"]] = {"mtime": r["mtime"], "size": r["size"]}
        return out
    finally:
        conn.close()


def upsert_clip_img(path, mtime, size, vec):
    upsert_clip_img_batch([(path, mtime, size, vec)])


def upsert_clip_img_batch(items):
    """批量写入/更新 img_clip（单事务 commit + SQLite 锁冲突退避重试，避免机械盘逐条 fsync 与锁表中断）。
    items: [(path, mtime, size, vec_or_none), ...]"""
    if not items:
        return
    import time as _t
    payload = [
        (p, mt, sz, encode_vec(v) if v is not None else None)
        for p, mt, sz, v in items
    ]
    last_err = None
    for attempt in range(6):
        conn = get_conn()
        try:
            conn.executemany(
                "INSERT INTO img_clip(path,mtime,size,vec) VALUES(?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, vec=excluded.vec",
                payload,
            )
            conn.commit()
            return
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            last_err = e
            if ("locked" in msg or "busy" in msg) and attempt < 5:
                try:
                    conn.rollback()
                except Exception:
                    pass
                _t.sleep(0.15 * (2 ** attempt))
                continue
            raise
        finally:
            conn.close()
    if last_err:
        raise last_err


def remove_clip_img(path):
    conn = get_conn()
    try:
        conn.execute("DELETE FROM img_clip WHERE path=?", (path,))
        conn.commit()
    finally:
        conn.close()
    clip_vec_index.invalidate()


# ---------- 磁盘水位与智能选盘 ----------

DISK_WARN_DEFAULT_GB = 10.0
DISK_CRITICAL_DEFAULT_GB = 3.0


def _system_drive_letter():
    sd = os.environ.get("SystemDrive", "C:").rstrip("\\/").upper()
    return sd[0] if sd else "C"


def disk_watermark_status(path=None):
    """检测数据目录所在磁盘的剩余空间与水位状态（ok / warn / critical）。"""
    import shutil as _shutil
    target = os.path.abspath(path or get_data_dir())
    check_path = target
    while check_path and not os.path.exists(check_path):
        parent = os.path.dirname(check_path)
        if parent == check_path:
            break
        check_path = parent
    try:
        usage = _shutil.disk_usage(check_path or ".")
        total, free = int(usage.total), int(usage.free)
    except OSError:
        total, free = 0, 0
    free_gb = round(free / (1024 ** 3), 2) if free else 0.0
    try:
        warn_gb = float(get_setting("disk_warn_gb", str(DISK_WARN_DEFAULT_GB)) or DISK_WARN_DEFAULT_GB)
    except (TypeError, ValueError):
        warn_gb = DISK_WARN_DEFAULT_GB
    try:
        crit_gb = float(get_setting("disk_critical_gb", str(DISK_CRITICAL_DEFAULT_GB)) or DISK_CRITICAL_DEFAULT_GB)
    except (TypeError, ValueError):
        crit_gb = DISK_CRITICAL_DEFAULT_GB
    warn_gb = max(1.0, warn_gb)
    crit_gb = max(0.5, min(crit_gb, warn_gb))
    drive = os.path.splitdrive(target)[0].upper()
    letter = drive[0] if drive else ""
    if total > 0 and free_gb < crit_gb:
        level = "critical"
    elif total > 0 and free_gb < warn_gb:
        level = "warn"
    else:
        level = "ok"
    return {
        "path": target,
        "drive": drive,
        "total": total,
        "free": free,
        "free_gb": free_gb,
        "warn_gb": warn_gb,
        "critical_gb": crit_gb,
        "level": level,
        "is_system_drive": bool(letter and letter == _system_drive_letter()),
    }


def is_disk_critical(path=None):
    """数据盘是否已跌破熔断红线。"""
    return disk_watermark_status(path).get("level") == "critical"


def list_fixed_disks():
    """枚举本机固定磁盘并给出非系统盘的推荐数据目录。"""
    import shutil as _shutil
    import string as _string
    import sys as _sys
    sys_letter = _system_drive_letter()
    disks = []
    get_drive_type = None
    if _sys.platform == "win32":
        try:
            import ctypes as _ctypes
            get_drive_type = _ctypes.windll.kernel32.GetDriveTypeW
        except Exception:
            get_drive_type = None
    for letter in _string.ascii_uppercase:
        root = f"{letter}:\\"
        if not os.path.isdir(root):
            continue
        if get_drive_type is not None:
            try:
                if int(get_drive_type(root)) != 3:  # DRIVE_FIXED = 3
                    continue
            except Exception:
                continue
        try:
            u = _shutil.disk_usage(root)
        except OSError:
            continue
        disks.append({
            "letter": letter,
            "drive": f"{letter}:",
            "root": root,
            "total": int(u.total),
            "free": int(u.free),
            "free_gb": round(u.free / (1024 ** 3), 1),
            "total_gb": round(u.total / (1024 ** 3), 1),
            "is_system": letter == sys_letter,
        })
    non_sys = [d for d in disks if not d["is_system"] and d["free_gb"] >= 20.0]
    recommended_dir = ""
    if non_sys:
        best = max(non_sys, key=lambda d: d["free"])
        recommended_dir = f"{best['letter']}:\\FileButlerData"
    return {
        "disks": disks,
        "current_dir": get_data_dir(),
        "current_on_system": disk_watermark_status().get("is_system_drive", False),
        "recommended_dir": recommended_dir,
    }


# ---------- 数据库备份 ----------

BACKUP_KEEP = 5
# 备份总占用上限：份数之外再套一层体积预算，避免大库把 5 份变成 5GB
BACKUP_MAX_TOTAL = 2 * 1024 ** 3


def backup_dir():
    return os.path.join(get_data_dir(), "backups")


def backup_db(only_if_changed=False, compress=True):
    """在线备份到 backups/（官方 sqlite3 backup API：活库/WAL 下安全，
    见 docs.python.org sqlite3.Connection.backup），保留最近 BACKUP_KEEP 份
    且总占用不超过 BACKUP_MAX_TOTAL（至少留最新一份）。
    compress=True（默认）会将快照流式压缩为 .db.gz（节省约 60%~75% 空间）。
    数据盘跌破熔断红线（is_disk_critical）时自动跳过备份返回 None。"""
    import gzip as _gzip
    import shutil as _shutil
    import time as _time
    if is_disk_critical():
        return None
    if only_if_changed:
        sig_file = _backup_sig_file()
        try:
            with open(sig_file, encoding="utf-8") as f:
                last = f.read().strip()
        except OSError:
            last = ""
        if last and last == _db_change_sig():
            return None
    bdir = backup_dir()
    os.makedirs(bdir, exist_ok=True)
    stamp = _time.strftime("%Y%m%d-%H%M%S")
    ext = ".db.gz" if compress else ".db"
    n = 0
    while True:
        suffix = f"-{n}" if n else ""
        dst = os.path.join(bdir, f"filebutler-{stamp}{suffix}{ext}")
        if not os.path.exists(dst):
            break
        n += 1
    # 先写临时文件再改名：备份可能在退出/关闭时被中断，半截文件
    # 不能顶着正式名字混进备份列表
    tmp = dst + ".tmp"
    src = _connect()
    target = sqlite3.connect(tmp)
    try:
        src.backup(target)  # 在线备份：含 WAL 未 checkpoint 的内容，页级一致快照
    except Exception:
        target.close()
        _close_direct(src)
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    finally:
        try:
            target.close()
        except Exception:
            pass
        _close_direct(src)
    if compress:
        gz_tmp = dst + ".gztmp"
        try:
            with open(tmp, "rb") as f_in, _gzip.open(gz_tmp, "wb", compresslevel=6) as f_out:
                _shutil.copyfileobj(f_in, f_out, length=1024 * 1024)
            os.replace(gz_tmp, dst)
        except Exception:
            for p in (gz_tmp, tmp):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass
            raise
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
    else:
        os.replace(tmp, dst)
    try:
        with open(_backup_sig_file(), "w", encoding="utf-8") as f:
            f.write(_db_change_sig())
    except OSError:
        pass
    # 轮转：既限份数也限总体积（见 rotate_backups）
    rotate_backups(bdir)
    return dst


def rotate_backups(bdir=None):
    """按「份数 + 总体积」双预算轮转备份，返回保留下来的文件名列表。

    同时兼容历史 .db 与新压缩 .db.gz 备份。
    """
    import re as _re
    bdir = bdir or backup_dir()
    if not os.path.isdir(bdir):
        return []
    backups = sorted(f for f in os.listdir(bdir)
                     if _re.fullmatch(r"filebutler-\d{8}-\d{6}(-\d+)?\.db(\.gz)?", f))
    kept, kept_bytes = [], 0
    for i, name in enumerate(reversed(backups)):      # 升序列表，倒着走 = 新→旧
        path = os.path.join(bdir, name)
        try:
            sz = os.path.getsize(path)
        except OSError:
            continue
        if i and (i >= BACKUP_KEEP or kept_bytes + sz > BACKUP_MAX_TOTAL):
            try:
                os.remove(path)
            except OSError:
                kept.append(name)     # 删不掉就当留着，别让计数骗人
        else:
            kept.append(name)
            kept_bytes += sz
    return kept


def _backup_sig_file():
    return os.path.join(backup_dir(), "last_backup.sig")


def _db_change_sig():
    """库是否被写过的粗粒度信号：主文件与 WAL 文件的 (size, mtime) 拼接。"""
    parts = []
    for suffix in ("", "-wal"):
        p = DB_PATH + suffix
        try:
            st = os.stat(p)
            parts.append(f"{st.st_size}:{int(st.st_mtime)}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


def vacuum(on_done=None):
    """压缩数据库（VACUUM + WAL checkpoint 截断）。
    官方文档：VACUUM 需要约 2 倍库大小的空闲磁盘（整库拷到临时文件再回写）；
    WAL 模式下变更先写 WAL，checkpoint 后主文件才真正缩小。
    on_done(result_dict) 在完成/失败时回调。返回 {"ok", "before", "after", "error"}。"""
    import shutil as _shutil

    def _size():
        try:
            return os.path.getsize(DB_PATH)
        except OSError:
            return 0

    before = _size()
    result = None
    try:
        free = _shutil.disk_usage(os.path.dirname(DB_PATH) or ".").free
        if free < before * 2:
            result = {"ok": False, "before": before, "after": before,
                      "error": f"磁盘空闲空间不足（VACUUM 需约 2 倍库大小："
                               f"{before * 2 // 1048576} MB）"}
        else:
            # SQLite 不截断「仍被某个连接内存映射着」的库文件。_connect() 开 256MB mmap 换
            # 2.5-3.5 倍读加速，而连接是按线程长期缓存的（UI / watcher / 预热线程各一条），
            # vacuum_db 又跑在后台新线程上——只关自己那条没用。所以先撤掉所有活连接的映射，
            # VACUUM 完再恢复。
            suspended = _suspend_mmap()
            conn = _connect()
            try:
                conn.execute("PRAGMA mmap_size=0")
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.commit()
            finally:
                _close_direct(conn)
                _resume_mmap(suspended)
            # 结构已重写，作废"未变更跳过"标记，让下次退出备份必定执行
            try:
                os.remove(_backup_sig_file())
            except OSError:
                pass
            after = _size()
            result = {"ok": True, "before": before, "after": after}
            if after >= before:
                result["note"] = ("页已重组但文件没缩小：多半是监控/扫描线程还持有映射连接，"
                                  "等它们下次取连接后再压缩一次")
    except Exception as e:
        result = {"ok": False, "before": before, "after": _size(), "error": str(e)}
    if on_done:
        try:
            on_done(result)
        except Exception:
            pass
    return result


def db_file_sizes():
    """主库与 WAL 文件当前大小（字节）。"""
    out = {}
    for key, suffix in (("db", ""), ("wal", "-wal")):
        try:
            out[key] = os.path.getsize(DB_PATH + suffix)
        except OSError:
            out[key] = 0
    return out


def db_fragmentation():
    """巡检数据库空洞率（freelist_count / page_count），供设置页温和提示一键 VACUUM。"""
    try:
        conn = get_conn()
        try:
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
        finally:
            conn.close()
        ratio = (freelist / page_count) if page_count > 0 else 0.0
        waste_bytes = freelist * page_size
        db_bytes = page_count * page_size
        # 仅当空洞占比 >= 40% 且总库 >= 50MB 时温和提示，避免小库打扰
        suggest = ratio >= 0.40 and db_bytes >= 50 * 1024 * 1024
        return {
            "page_count": page_count,
            "freelist_count": freelist,
            "waste_bytes": waste_bytes,
            "waste_ratio": round(ratio, 4),
            "suggest_vacuum": suggest,
        }
    except Exception:
        return {
            "page_count": 0,
            "freelist_count": 0,
            "waste_bytes": 0,
            "waste_ratio": 0.0,
            "suggest_vacuum": False,
        }


def list_backups():
    bdir = backup_dir()
    if not os.path.isdir(bdir):
        return []
    # 清理被中断的备份残留（写一半的 .tmp / .gztmp；留 1 小时缓冲防误删正在写的）
    import time as _tn
    for f in os.listdir(bdir):
        if f.endswith((".db.tmp", ".db.gz.tmp", ".db.gz.gztmp")):
            p = os.path.join(bdir, f)
            try:
                if _tn.time() - os.path.getmtime(p) > 3600:
                    os.remove(p)
            except OSError:
                pass
    out = []
    for f in sorted(os.listdir(bdir), reverse=True):
        if f.startswith("filebutler-") and (f.endswith(".db") or f.endswith(".db.gz")):
            p = os.path.join(bdir, f)
            try:
                out.append({"file": f, "path": p,
                            "size": os.path.getsize(p),
                            "mtime": os.path.getmtime(p)})
            except OSError:
                pass
    return out


def restore_backup(backup_path):
    """用备份覆盖当前库（需重启生效）。当前库先另存一份以防万一。

    覆盖用 SQLite 在线 backup API（pages=-1 单步全量，一次持锁完成），
    不再用文件复制：复制途中其他线程写库会产生撕裂副本，删 WAL 还可能
    损坏仍开着的连接；backup API 对其他连接是原子的。调用方应先停掉
    watcher / 扫描等写入源（api._stop_background_writers），否则恢复期间
    的写入会随页覆盖丢失。
    """
    if not os.path.isfile(backup_path):
        return {"ok": False, "error": "备份文件不存在"}
    with _conn_lock:
        conn = _connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            _close_direct(conn)
        safety = DB_PATH + ".pre-restore"
        shutil.copy2(DB_PATH, safety)
        raw_src_path = backup_path
        tmp_unzipped = None
        import zlib as _zlib
        try:
            if backup_path.lower().endswith(".gz"):
                import gzip as _gzip
                tmp_unzipped = DB_PATH + ".restore-tmp"
                with _gzip.open(backup_path, "rb") as fin, open(tmp_unzipped, "wb") as fout:
                    shutil.copyfileobj(fin, fout, length=1024 * 1024)
                raw_src_path = tmp_unzipped
            src = sqlite3.connect(raw_src_path)
            try:
                dst = _connect()
                try:
                    src.backup(dst, pages=-1)
                finally:
                    _close_direct(dst)
            finally:
                src.close()
        except (sqlite3.Error, OSError, EOFError, _zlib.error) as e:
            # 单步 backup 失败时目标库可能处于中间态，尽力把安全副本滚回去
            try:
                shutil.copy2(safety, DB_PATH)
            except OSError:
                pass
            return {"ok": False,
                    "error": f"恢复失败，已回滚（安全副本：{os.path.basename(safety)}）：{e}"}
        finally:
            if tmp_unzipped and os.path.exists(tmp_unzipped):
                try:
                    os.remove(tmp_unzipped)
                except OSError:
                    pass
        vec_index.invalidate()
        img_vec_index.invalidate()
        clip_vec_index.invalidate()
        fact_vec_index.invalidate()
        try:
            from backend.memindex import mem_index as _mem_idx
            _mem_idx.invalidate()
        except Exception:
            pass
        close_all_conns()  # 覆盖了库内容，缓存连接必须失效（配合 need_restart）
    return {"ok": True, "need_restart": True, "safety_copy": safety}


def remove_img(path):
    conn = get_conn()
    try:
        conn.execute("DELETE FROM img_index WHERE path=?", (path,))
        conn.commit()
    finally:
        conn.close()


def img_index_stats():
    conn = get_conn()
    try:
        return conn.execute("SELECT COUNT(*) c FROM img_index").fetchone()["c"]
    finally:
        conn.close()


def search_chunks_by_ids(ids):
    conn = get_conn()
    try:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT c.id, c.file_id, c.seq, c.text, f.path AS file_path "
            f"FROM chunks c JOIN kb_files f ON f.id=c.file_id "
            f"WHERE c.id IN ({marks})", list(ids)).fetchall()
        return {r["id"]: dict(r) for r in rows}
    finally:
        conn.close()


def neighbor_chunks(file_id, seqs):
    """按 file_id 与目标 seq 列表取相邻文本块（补齐上下文断句）。"""
    if not file_id or not seqs:
        return []
    clean = sorted({int(s) for s in seqs if int(s) >= 0})
    if not clean:
        return []
    conn = get_conn()
    try:
        marks = ",".join("?" * len(clean))
        rows = conn.execute(
            f"SELECT c.id, c.file_id, c.seq, c.text, f.path AS file_path "
            f"FROM chunks c JOIN kb_files f ON f.id=c.file_id "
            f"WHERE c.file_id=? AND c.seq IN ({marks}) ORDER BY c.seq",
            [int(file_id), *clean]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def kb_file_paths(folder_id=None, limit=2000):
    """知识库已索引成功的文件路径（问答范围选择用）。"""
    conn = get_conn()
    try:
        if folder_id:
            rows = conn.execute(
                "SELECT path FROM kb_files WHERE status='ok' AND folder_id=? "
                "ORDER BY path LIMIT ?", (int(folder_id), limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT path FROM kb_files WHERE status='ok' "
                "ORDER BY path LIMIT ?", (limit,)).fetchall()
        return [r["path"] for r in rows]
    finally:
        conn.close()


def keyword_search(query, k=8, scope=None):
    """降级检索：Ollama 不可用时用 LIKE 全文匹配。scope 传知识库范围，同其他通道。"""
    where, wparams = _scope_where(scope, "c.id")
    sql = ("SELECT c.id, c.seq, c.text, f.path AS file_path FROM chunks c "
           "JOIN kb_files f ON f.id=c.file_id WHERE c.text LIKE ?")
    if where:
        sql += " AND " + where
    sql += " LIMIT ?"
    conn = get_conn()
    try:
        rows = conn.execute(sql, [f"%{query}%", *wparams, k]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


_kb_stats_cache = [0.0, None]


def stats():
    """KB 计数（15s 进程缓存）：首屏 get_status 不每次全表 COUNT。"""
    now = time.time()
    if _kb_stats_cache[1] is not None and now - _kb_stats_cache[0] < 15:
        return _kb_stats_cache[1]
    conn = get_conn()
    try:
        n_files = conn.execute("SELECT COUNT(*) c FROM kb_files").fetchone()["c"]
        n_chunks = conn.execute("SELECT COUNT(*) c FROM chunks").fetchone()["c"]
        n_folders = conn.execute("SELECT COUNT(*) c FROM kb_folders").fetchone()["c"]
        n_ops = conn.execute("SELECT COUNT(*) c FROM operations").fetchone()["c"]
        out = {"files": n_files, "chunks": n_chunks, "folders": n_folders, "operations": n_ops,
               "db_path": DB_PATH}
        _kb_stats_cache[0] = time.time()
        _kb_stats_cache[1] = out
        return out
    finally:
        conn.close()

def file_in_any_kb_folder(path):
    """判断文件是否在某个 KB 文件夹（手动或 auto）内。用于自动 KB 钩子过滤。"""
    conn = get_conn()
    try:
        rows = conn.execute("SELECT path FROM kb_folders").fetchall()
    finally:
        conn.close()
    norm = os.path.normcase(os.path.normpath(path))
    for r in rows:
        kb = os.path.normcase(os.path.normpath(r["path"]))
        if norm == kb or norm.startswith(kb.rstrip("/\\") + os.sep):
            return True
    return False
