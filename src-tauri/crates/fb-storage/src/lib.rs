//! FileButler v2.0.0 四库存储与用户资产仓储层（`fb-storage`）。
//!
//! 模块划分：
//! - [`error`]：统一错误定义（含单写者越权拦截 [`StorageError::ReadOnly`]）
//! - [`schema`]：编译期嵌入 `contracts/schema-v2.sql` 四段契约解析与四库初始化
//! - [`datadir`]：`datadir.txt` 指针读写、失效探测与 Win32 `GetDiskFreeSpaceExW` 水位检测
//! - [`pool`]：单写者 Actor（[`SingleWriterDb`]）、只读 WAL 池、Host 四库管理器（[`MultiDbManager`]）、安全 `VACUUM` 与 `.db.gz` 在线备份轮转
//! - [`user_repo`]：`user.db` 全表用户资产 CRUD 与 `sync_outbox` 跨库路径同步发件箱

pub mod datadir;
pub mod error;
pub mod pool;
pub mod schema;
pub mod user_repo;

pub use datadir::{
    disk_status, disk_status_with_thresholds, evaluate_disk_status, get_data_dir, pointer_issue,
    set_data_dir, DataDirStore, DiskStatus, ResolvedDataDir, DATADIR_MARKER_FILE,
    DISK_CRITICAL_DEFAULT_GB, DISK_WARN_DEFAULT_GB,
};
pub use error::{StorageError, StorageResult};
pub use pool::{
    backup_user_db, backup_user_db_with_keep, list_user_backups, rotate_user_backups, BackupEntry,
    DbSizeInfo, MultiDbManager, ReadOnlyPool, SingleWriterDb, VacuumResult,
    DEFAULT_BUSY_TIMEOUT_MS, DEFAULT_CACHE_SIZE, DEFAULT_MMAP_SIZE, DEFAULT_READ_POOL_SIZE,
    USER_BACKUP_KEEP,
};
pub use schema::{
    embedded_schema_sections, get_schema_version, init_all, init_db, parse_schema_sections,
    schema_sections_count, DbKind, SCHEMA_V2_SQL, SCHEMA_VERSION,
};
pub use user_repo::{
    CustomRule, ExcludeRule, FavoriteItem, OperationBatchSummary, OperationRecord,
    OrganizeTemplate, OutboxKind, QaMessage, QaSessionSummary, SavedSearch, SyncOutboxEvent,
    TagItem, TagWithCount, UserRepo, WeeklyReport, UI_STATE_KEYS,
};

#[cfg(test)]
mod tests;
