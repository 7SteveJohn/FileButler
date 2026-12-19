//! `fb-scheduler` 统一错误定义。

use thiserror::Error;

/// FileButler v2.0.0 后台任务调度器错误类型。
#[derive(Debug, Error)]
pub enum SchedulerError {
    /// 同类互斥任务正在排队/运行/暂停中，拒绝叠跑。
    #[error("同类任务 '{kind}' 已在执行中（active_job_id={active_job_id}）")]
    DuplicateJobKind {
        kind: String,
        active_job_id: String,
    },

    /// 任务描述非法（如 `kind` 为空）。
    #[error("无效的任务定义：{0}")]
    InvalidSpec(String),

    /// 未找到指定 ID 的任务。
    #[error("未找到任务：{0}")]
    JobNotFound(String),

    /// 调度器已进入停机状态，不再接收新任务。
    #[error("调度器已停止接收新任务")]
    ShuttingDown,

    /// 任务被取消（单任务取消或全局优雅停机）。
    #[error("任务已取消")]
    Cancelled,

    /// 任务内部执行失败。
    #[error("任务执行失败：{0}")]
    TaskFailed(String),

    /// 磁盘水位检测失败。
    #[error("磁盘水位检测失败：{0}")]
    DiskCheckFailed(String),

    /// 存储层错误。
    #[error("存储层错误：{0}")]
    Storage(#[from] fb_storage::StorageError),

    /// 其他上下文错误（桥接 `anyhow::Error`）。
    #[error(transparent)]
    Other(#[from] anyhow::Error),
}

pub type SchedulerResult<T> = std::result::Result<T, SchedulerError>;
