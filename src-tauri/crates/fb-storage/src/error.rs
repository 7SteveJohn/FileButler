//! 存储层统一错误定义。

use thiserror::Error;

use crate::schema::DbKind;

/// FileButler v2.0.0 存储层错误类型。
#[derive(Debug, Error)]
pub enum StorageError {
    /// 违反 Single-Writer per DB 铁律（例如 Host 尝试写入 content.db 或 knowledge.db）。
    #[error("单写者拦截：角色 {role} 无权写入只读库 {db}")]
    ReadOnly { db: DbKind, role: &'static str },

    /// 未知数据库名称。
    #[error("未知数据库名：{0}")]
    UnknownDb(String),

    /// Schema 契约解析或校验失败。
    #[error("Schema 契约无效：{0}")]
    InvalidSchema(String),

    /// 参数或输入校验失败。
    #[error("无效输入：{0}")]
    InvalidInput(String),

    /// SQLite 底层错误。
    #[error("SQLite 错误：{0}")]
    Sqlite(#[from] rusqlite::Error),

    /// 文件系统 I/O 错误。
    #[error("I/O 错误：{0}")]
    Io(#[from] std::io::Error),

    /// JSON 序列化/反序列化错误。
    #[error("JSON 错误：{0}")]
    Json(#[from] serde_json::Error),

    /// 专职写线程 Actor 通道已关闭。
    #[error("写线程通道已关闭，数据库可能已释放")]
    WriterChannelClosed,

    /// 磁盘剩余空间不足（如 VACUUM 预检或红线熔断）。
    #[error("磁盘剩余空间不足：需要至少 {required_bytes} 字节，当前可用 {free_bytes} 字节")]
    DiskSpaceInsufficient {
        required_bytes: u64,
        free_bytes: u64,
    },

    /// Win32 API 或其他系统错误。
    #[error("系统调用失败：{0}")]
    System(String),

    /// 其他上下文错误（桥接 `anyhow::Error`）。
    #[error(transparent)]
    Other(#[from] anyhow::Error),
}

pub type StorageResult<T> = std::result::Result<T, StorageError>;
