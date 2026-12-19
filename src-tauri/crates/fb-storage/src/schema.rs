//! FileButler v2.0.0 四库 Schema 契约解析与初始化。
//!
//! 单一真相源（SSOT）：编译期嵌入仓库根 `contracts/schema-v2.sql`，
//! 按 `-- @db:<name>` 分段解析并初始化四个业务数据库：
//! - `user.db`      （仅 Rust Host 写）
//! - `catalog.db`   （仅 Rust Host 写）
//! - `content.db`   （仅 Python Sidecar 写）
//! - `knowledge.db` （仅 Python Sidecar 写）

use std::collections::HashMap;
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde::{Deserialize, Serialize};
use tracing::debug;

use crate::error::{StorageError, StorageResult};

/// 编译期嵌入的 v2.0.0 四库建表契约 SQL。
pub const SCHEMA_V2_SQL: &str = include_str!("../../../../contracts/schema-v2.sql");

/// 当前四库契约版本号（写入各库 `schema_meta('schema_version', '2.0.0')`）。
pub const SCHEMA_VERSION: &str = "2.0.0";

const INIT_BUSY_TIMEOUT_MS: u64 = 15_000;

/// FileButler v2.0.0 四个业务数据库枚举。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum DbKind {
    User,
    Catalog,
    Content,
    Knowledge,
}

impl DbKind {
    /// 全部四个业务数据库（按契约声明顺序）。
    pub const ALL: [DbKind; 4] = [
        DbKind::User,
        DbKind::Catalog,
        DbKind::Content,
        DbKind::Knowledge,
    ];

    /// 对应的数据库文件名（如 `"user.db"`）。
    pub const fn filename(self) -> &'static str {
        match self {
            DbKind::User => "user.db",
            DbKind::Catalog => "catalog.db",
            DbKind::Content => "content.db",
            DbKind::Knowledge => "knowledge.db",
        }
    }

    /// 简短逻辑名（如 `"user"`）。
    pub const fn short_name(self) -> &'static str {
        match self {
            DbKind::User => "user",
            DbKind::Catalog => "catalog",
            DbKind::Content => "content",
            DbKind::Knowledge => "knowledge",
        }
    }

    /// Host（Rust 主进程）是否拥有写权限。
    pub const fn is_host_writable(self) -> bool {
        matches!(self, DbKind::User | DbKind::Catalog)
    }

    /// Worker（Python Sidecar）是否拥有写权限。
    pub const fn is_worker_writable(self) -> bool {
        matches!(self, DbKind::Content | DbKind::Knowledge)
    }

    /// 拼接在指定数据目录下的完整数据库路径。
    pub fn db_path(self, data_dir: impl AsRef<Path>) -> PathBuf {
        data_dir.as_ref().join(self.filename())
    }

    /// 从 `"user.db"` 或 `"user"` 解析 `DbKind`。
    pub fn from_name(name: &str) -> StorageResult<Self> {
        let trimmed = name.trim();
        match trimmed {
            "user" | "user.db" => Ok(DbKind::User),
            "catalog" | "catalog.db" => Ok(DbKind::Catalog),
            "content" | "content.db" => Ok(DbKind::Content),
            "knowledge" | "knowledge.db" => Ok(DbKind::Knowledge),
            _ => Err(StorageError::UnknownDb(name.to_string())),
        }
    }
}

impl fmt::Display for DbKind {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.filename())
    }
}

/// 解析 `-- @db:<name>` 标记的 DDL 文本，拆分为四库建表脚本映射。
pub fn parse_schema_sections(sql: &str) -> StorageResult<HashMap<DbKind, String>> {
    let mut sections: HashMap<DbKind, String> = HashMap::with_capacity(4);
    let mut current: Option<DbKind> = None;
    let mut buf: Vec<&str> = Vec::new();

    for line in sql.lines() {
        let trimmed = line.trim();
        if let Some(rest) = trimmed.strip_prefix("--") {
            let after_comment = rest.trim_start();
            if let Some(tag) = after_comment.strip_prefix("@db:") {
                if let Some(prev) = current.take() {
                    let body = buf.join("\n").trim().to_string();
                    if body.is_empty() {
                        return Err(StorageError::InvalidSchema(format!(
                            "分段 {prev} 的 DDL 为空"
                        )));
                    }
                    sections.insert(prev, body);
                    buf.clear();
                }
                let kind = DbKind::from_name(tag.trim())?;
                if sections.contains_key(&kind) {
                    return Err(StorageError::InvalidSchema(format!(
                        "重复的数据库分段：{kind}"
                    )));
                }
                current = Some(kind);
                continue;
            }
        }
        if current.is_some() {
            buf.push(line);
        }
    }

    if let Some(last) = current {
        let body = buf.join("\n").trim().to_string();
        if body.is_empty() {
            return Err(StorageError::InvalidSchema(format!(
                "分段 {last} 的 DDL 为空"
            )));
        }
        sections.insert(last, body);
    }

    for kind in DbKind::ALL {
        if !sections.contains_key(&kind) {
            return Err(StorageError::InvalidSchema(format!(
                "契约 SQL 缺少数据库分段：{kind}"
            )));
        }
    }

    Ok(sections)
}

/// 获取编译期嵌入的 `SCHEMA_V2_SQL` 解析结果（进程级缓存）。
pub fn embedded_schema_sections() -> StorageResult<&'static HashMap<DbKind, String>> {
    static CACHE: OnceLock<Result<HashMap<DbKind, String>, String>> = OnceLock::new();
    let res = CACHE.get_or_init(|| {
        parse_schema_sections(SCHEMA_V2_SQL).map_err(|e| e.to_string())
    });
    match res {
        Ok(map) => Ok(map),
        Err(msg) => Err(StorageError::InvalidSchema(msg.clone())),
    }
}

/// 统计契约 SQL 中 `-- @db:` 分段数量。
pub fn schema_sections_count() -> usize {
    SCHEMA_V2_SQL
        .lines()
        .filter(|l| l.trim().starts_with("-- @db:"))
        .count()
}

/// 按契约初始化单个业务库（幂等），并写入 `schema_meta('schema_version', '2.0.0')`。
pub fn init_db(data_dir: impl AsRef<Path>, kind: DbKind) -> StorageResult<PathBuf> {
    let dir = data_dir.as_ref();
    std::fs::create_dir_all(dir)?;

    let sections = embedded_schema_sections()?;
    let ddl = sections
        .get(&kind)
        .ok_or_else(|| StorageError::InvalidSchema(format!("缺少分段 {kind}")))?;

    let target = kind.db_path(dir);
    let conn = Connection::open_with_flags(
        &target,
        OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;

    conn.busy_timeout(std::time::Duration::from_millis(INIT_BUSY_TIMEOUT_MS))?;
    // 仅在尚未处于 WAL 时切换，规避与并发连接相撞导致的瞬态只读竞态。
    let mode: String = conn.pragma_query_value(None, "journal_mode", |r| r.get(0))?;
    if !mode.eq_ignore_ascii_case("wal") {
        let _: String = conn.pragma_update_and_check(None, "journal_mode", "WAL", |r| r.get(0))?;
    }
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    conn.pragma_update(None, "foreign_keys", "ON")?;

    conn.execute_batch(ddl)?;
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?1) \
         ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [SCHEMA_VERSION],
    )?;

    debug!(db = %kind, path = %target.display(), version = SCHEMA_VERSION, "initialized v2 database");
    Ok(target)
}

/// 按契约初始化全部四个业务数据库（幂等），返回 `{DbKind: PathBuf}` 映射。
pub fn init_all(data_dir: impl AsRef<Path>) -> StorageResult<HashMap<DbKind, PathBuf>> {
    let dir = data_dir.as_ref();
    let mut paths = HashMap::with_capacity(DbKind::ALL.len());
    for kind in DbKind::ALL {
        let path = init_db(dir, kind)?;
        paths.insert(kind, path);
    }
    Ok(paths)
}

/// 读取连接所在库的 `schema_meta.schema_version`（若表或键不存在返回 `Ok(None)`）。
pub fn get_schema_version(conn: &Connection) -> StorageResult<Option<String>> {
    match conn
        .query_row(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'",
            [],
            |row| row.get::<_, String>(0),
        )
        .optional()
    {
        Ok(v) => Ok(v),
        Err(rusqlite::Error::SqliteFailure(_, Some(ref msg))) if msg.contains("no such table") => {
            Ok(None)
        }
        Err(e) => Err(StorageError::Sqlite(e)),
    }
}
