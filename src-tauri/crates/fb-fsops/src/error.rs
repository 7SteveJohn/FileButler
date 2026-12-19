//! `fb-fsops` 统一错误定义。

use thiserror::Error;

/// 文件操作与本地整理引擎统一错误类型。
#[derive(Debug, Error)]
pub enum FsOpsError {
    /// 输入参数非法（如路径为空、不支持的算法或越界批次名）。
    #[error("无效输入：{0}")]
    InvalidInput(String),

    /// 目标文件或目录不存在。
    #[error("路径不存在：{0}")]
    NotFound(String),

    /// 文件系统 I/O 错误。
    #[error("文件系统 I/O 错误：{0}")]
    Io(#[from] std::io::Error),

    /// `fb-storage` 数据库持久化错误。
    #[error("存储层错误：{0}")]
    Storage(#[from] fb_storage::StorageError),

    /// Windows 回收站 `SHFileOperationW` 返回非零错误码。
    #[error("回收站操作失败（错误码 {code}）：{message}")]
    TrashFailed { code: i32, message: String },

    /// Windows 回收站操作被系统或用户中止。
    #[error("回收站操作被系统中止")]
    TrashAborted,

    /// 图像解码或处理错误。
    #[error("图像处理错误：{0}")]
    Image(String),

    /// 其他上下文错误（桥接 `anyhow::Error`）。
    #[error(transparent)]
    Other(#[from] anyhow::Error),
}

pub type FsOpsResult<T> = std::result::Result<T, FsOpsError>;
