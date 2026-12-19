-- ============================================================================
-- FileButler v2.0.0 四库存储契约 (contracts/schema-v2.sql)
-- 单写者铁律 (Single-Writer per DB):
--   1. user.db       : 仅 Rust 主进程写入；Python Sidecar 只读 WAL
--   2. catalog.db    : 仅 Rust 主进程写入；Python Sidecar 只读 WAL
--   3. content.db    : 仅 Python Sidecar 写入；Rust 主进程只读 WAL
--   4. knowledge.db  : 仅 Python Sidecar 写入；Rust 主进程只读 WAL
--   5. shihai/memory.db : 上游识海原生托管（不在此文件定义）
-- ============================================================================

-- @db:user.db
-- ==================== 1. user.db (核心用户资产，仅 Rust 写) ====================
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL,
    category TEXT NOT NULL,
    sub TEXT,
    enabled INTEGER DEFAULT 1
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

CREATE TABLE IF NOT EXISTS organize_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE,
    target_root TEXT,
    images_by_year INTEGER DEFAULT 1,
    created_at REAL
);

CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    ts REAL,
    action TEXT,
    src TEXT,
    dst TEXT,
    undone INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS weekly_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week_start TEXT UNIQUE,
    created_at REAL,
    data TEXT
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

-- 跨库路径同步发件箱：Rust 移动/删除文件后落盘，Sidecar 在线即时消费或启动补齐
CREATE TABLE IF NOT EXISTS sync_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,          -- path_moved | path_removed | dir_removed
    src_path TEXT NOT NULL,
    dst_path TEXT DEFAULT '',
    ts REAL NOT NULL,
    acked_by_worker INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_qam_session ON qa_messages(session_id);
CREATE INDEX IF NOT EXISTS idx_ops_batch ON operations(batch_id);
CREATE INDEX IF NOT EXISTS idx_filetags_tag ON file_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_sync_outbox_pending ON sync_outbox(acked_by_worker, id);


-- @db:catalog.db
-- ==================== 2. catalog.db (百万级全盘文件索引，仅 Rust 写) ====================
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watch_roots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    label TEXT,
    enabled INTEGER DEFAULT 1,
    added_at REAL
);

CREATE TABLE IF NOT EXISTS file_index (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_id INTEGER,
    path TEXT UNIQUE NOT NULL,
    name TEXT,
    ext TEXT,
    category TEXT,
    size INTEGER,
    mtime REAL,
    pinyin TEXT,
    pinyin_ini TEXT,
    photo_time REAL,
    parent_name TEXT
);

-- NTFS USN Journal 极速服务检查点（按盘符记录 journal_id 与 next_usn）
CREATE TABLE IF NOT EXISTS usn_checkpoints (
    drive TEXT PRIMARY KEY,      -- 例如 'C:' / 'D:'
    journal_id INTEGER NOT NULL,
    next_usn INTEGER NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fi_root ON file_index(root_id);
CREATE INDEX IF NOT EXISTS idx_fi_category ON file_index(category);
CREATE INDEX IF NOT EXISTS idx_fi_stats ON file_index(category, size, mtime);
CREATE INDEX IF NOT EXISTS idx_fi_mtime ON file_index(mtime);
CREATE INDEX IF NOT EXISTS idx_fi_size ON file_index(size);
CREATE INDEX IF NOT EXISTS idx_fi_name ON file_index(name);

-- 独立 FTS5 表 + 显式触发器（规避外部内容表 rebuild 损坏历史坑）
CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5(
    name, parent_name, pinyin, pinyin_ini, tokenize='trigram'
);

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


-- @db:content.db
-- ==================== 3. content.db (全盘文档正文 FTS，仅 Python 写) ====================
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc_content_state (
    path TEXT PRIMARY KEY,
    size INTEGER,
    mtime REAL,
    chars INTEGER,
    bytes INTEGER,
    err TEXT,
    fts_rowid INTEGER,
    indexed_at REAL,
    parse_ver TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS doc_content_fts USING fts5(
    body, tokenize='trigram'
);

-- 记录 Sidecar 已消费的 sync_outbox 游标（免写 user.db）
CREATE TABLE IF NOT EXISTS sync_cursor (
    key TEXT PRIMARY KEY,
    last_outbox_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);


-- @db:knowledge.db
-- ==================== 4. knowledge.db (知识库 2.0 + 搜图向量，仅 Python 写) ====================
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 多模态向量空间隔离元表（彻底杜绝换模型混检）
CREATE TABLE IF NOT EXISTS vector_spaces (
    space_id TEXT PRIMARY KEY,   -- 例如 'ollama:qwen3-embedding:0.6b:1024'
    modality TEXT NOT NULL,      -- text_chunk | img_descr | img_clip | kb_fact | unified
    provider TEXT NOT NULL,      -- ollama | openai | onnx
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    norm TEXT DEFAULT 'l2',
    index_file TEXT DEFAULT '',  -- 对应 vectors/*.v<N>.usearch 文件名
    active INTEGER DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    added_at REAL,
    last_index_at REAL,
    source TEXT DEFAULT 'manual'
);

CREATE TABLE IF NOT EXISTS kb_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    folder_id INTEGER NOT NULL,
    path TEXT UNIQUE NOT NULL,
    mtime REAL,
    size INTEGER,
    hash TEXT,
    status TEXT DEFAULT 'ok',
    parse_ver TEXT,
    err TEXT,
    embed_model TEXT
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
    tier TEXT DEFAULT 'note',
    text TEXT NOT NULL,
    btext TEXT,
    quote TEXT DEFAULT '',
    src_path TEXT DEFAULT '',
    locator TEXT DEFAULT '',
    pinned INTEGER DEFAULT 0,
    state TEXT DEFAULT 'active',
    superseded_by TEXT DEFAULT '',
    mentions INTEGER DEFAULT 1,
    created_at REAL,
    updated_at REAL,
    vec BLOB
);

CREATE TABLE IF NOT EXISTS kb_fact_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fid TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_shadow (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    topic TEXT DEFAULT '通用',
    tier TEXT DEFAULT 'note',
    text TEXT NOT NULL,
    quote TEXT DEFAULT '',
    src_path TEXT DEFAULT '',
    locator TEXT DEFAULT '',
    target_fid TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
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

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL,
    seq INTEGER,
    text TEXT,
    btext TEXT,
    vec BLOB,
    FOREIGN KEY(file_id) REFERENCES kb_files(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS img_index (
    path TEXT PRIMARY KEY,
    mtime REAL,
    size INTEGER,
    descr TEXT,
    ocr TEXT,
    vec BLOB
);

CREATE TABLE IF NOT EXISTS img_clip (
    path TEXT PRIMARY KEY,
    mtime REAL,
    size INTEGER,
    vec BLOB,
    space_id TEXT DEFAULT 'onnx:chinese-clip-vit-b16:512'
);

CREATE TABLE IF NOT EXISTS sync_cursor (
    key TEXT PRIMARY KEY,
    last_outbox_id INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id);
CREATE INDEX IF NOT EXISTS idx_kblinks_src ON kb_links(src_path);
CREATE INDEX IF NOT EXISTS idx_kblinks_dst ON kb_links(dst_path);
CREATE INDEX IF NOT EXISTS idx_kbmanuallinks_src ON kb_manual_links(src_id);
CREATE INDEX IF NOT EXISTS idx_kbmanuallinks_dst ON kb_manual_links(dst_id);
CREATE INDEX IF NOT EXISTS idx_kbfacts_state ON kb_facts(state);
CREATE INDEX IF NOT EXISTS idx_kbfacts_topic ON kb_facts(topic);
CREATE INDEX IF NOT EXISTS idx_kbevents_fid ON kb_fact_events(fid);
CREATE INDEX IF NOT EXISTS idx_kbshadow_status ON kb_shadow(status);

CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
    btext, tokenize='unicode61'
);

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

CREATE VIRTUAL TABLE IF NOT EXISTS kb_facts_fts USING fts5(
    btext, tokenize='unicode61'
);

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
