//! `fb-catalog` 统一错误类型。

use thiserror::Error;

/// `fb-catalog` 错误定义。
#[derive(Debug, Error)]
pub enum CatalogError {
    /// 扫描任务被主动取消。
    #[error("扫描已取消")]
    Cancelled,

    /// 无效参数或路径。
    #[error("无效输入：{0}")]
    InvalidInput(String),

    /// `catalog_mem.bin` 快照魔数/结构/边界损坏，调用方应回退从 `catalog.db` 重建。
    #[error("内存索引快照损坏：{0}")]
    SnapshotCorrupt(String),

    /// `catalog_mem.bin` 快照格式版本不兼容。
    #[error("内存索引快照版本不兼容：期望 v{expected}，实际 v{actual}")]
    SnapshotVersionMismatch { expected: u32, actual: u32 },

    /// `catalog_mem.bin` 快照 CRC32 校验失败。
    #[error("内存索引快照 CRC32 校验失败：期望 0x{expected:08x}，实际 0x{actual:08x}")]
    SnapshotChecksumMismatch { expected: u32, actual: u32 },

    /// 文件系统 I/O 错误。
    #[error("I/O 错误：{0}")]
    Io(#[from] std::io::Error),

    /// 目录监控器错误。
    #[error("目录监控错误：{0}")]
    Notify(#[from] notify::Error),

    /// 存储层错误。
    #[error("存储层错误：{0}")]
    Storage(#[from] fb_storage::StorageError),

    /// SQLite 错误。
    #[error("SQLite 错误：{0}")]
    Sqlite(#[from] rusqlite::Error),

    /// JSON 序列化/反序列化错误。
    #[error("JSON 错误：{0}")]
    Json(#[from] serde_json::Error),

    /// 通用上下文错误。
    #[error(transparent)]
    Other(#[from] anyhow::Error),
}

pub type CatalogResult<T> = std::result::Result<T, CatalogError>;
