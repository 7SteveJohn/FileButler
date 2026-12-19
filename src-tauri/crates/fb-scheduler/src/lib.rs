//! FileButler v2.0.0 统一后台任务调度器（`fb-scheduler`）。
//!
//! 模块划分：
//! - [`error`]：统一错误定义 [`SchedulerError`] 与 [`SchedulerResult`]
//! - [`idle`]：Win32 `GetLastInputInfo` 真实系统空闲毫秒数读取与纯逻辑阈值判定
//! - [`model`]：优先级 [`Priority`]、任务状态 [`JobStatus`]、性能档位 [`PerfProfile`]、快照 [`JobSnapshot`] 与事件 [`JobEvent`]
//! - [`scheduler`]：基于 `tokio` 的 [`JobScheduler`]、层级取消令牌 [`CancelToken`] 与磁盘水位联动

pub mod error;
pub mod idle;
pub mod model;
pub mod scheduler;

pub use error::{SchedulerError, SchedulerResult};
pub use idle::{
    clamp_idle_threshold_secs, elapsed_since_last_input_ms, evaluate_idle_policy, is_idle_ms,
    system_idle_duration, system_idle_ms, AtomicIdleProvider, IdleDecision, IdleProvider,
    SystemIdleProvider, DEFAULT_IDLE_THRESHOLD_SECS, MAX_IDLE_THRESHOLD_SECS,
    MIN_IDLE_THRESHOLD_SECS,
};
pub use model::{
    JobEvent, JobSnapshot, JobSpec, JobStatus, PerfProfile, PerfProfileParams, Priority,
    SchedulerConfig,
};
pub use scheduler::{
    BoxJobFuture, CancelToken, DiskWatermarkProvider, JobContext, JobHandle, JobScheduler,
    MockDiskProvider, StorageDiskProvider,
};

/// 调度器版本号。
pub const SCHEDULER_VERSION: &str = "2.0.0";
