//! 任务调度核心数据模型：优先级、状态、性能档位、快照与事件。

use std::path::PathBuf;
use std::str::FromStr;

use serde::{Deserialize, Serialize};

use crate::idle::DEFAULT_IDLE_THRESHOLD_SECS;

/// 任务调度优先级（数值越小优先级越高：`P0Realtime > P1Manual > P2Watcher > P3Background`）。
#[repr(u8)]
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Priority {
    /// 实时交互任务（如即时搜索、预览、单图 OCR）：最高优先级，绝不等待空闲。
    P0Realtime = 0,
    /// 用户手动触发任务（如点击「扫描图片画面」「重建索引」）：铁律强制 `respect_idle = false`。
    P1Manual = 1,
    /// 文件监听增量任务（Watcher 自动触发）：默认遵循 `idle_only` 与磁盘红线。
    P2Watcher = 2,
    /// 低优先后台整理/补建任务（存量巡检、压缩、备份等）：默认遵循 `idle_only` 与磁盘红线。
    P3Background = 3,
}

impl Priority {
    /// 返回数字秩（`0` 最高，`3` 最低）。
    pub fn rank(self) -> u8 {
        self as u8
    }

    /// 判断 `self` 是否严格高于 `other`。
    pub fn is_higher_than(self, other: Self) -> bool {
        self.rank() < other.rank()
    }

    /// 是否强制忽略系统空闲检测。
    ///
    /// 核心铁律：`P0Realtime` 与 `P1Manual` 绝不因用户动鼠标而停等。
    pub fn forces_ignore_idle(self) -> bool {
        matches!(self, Self::P0Realtime | Self::P1Manual)
    }

    /// 该优先级默认的 `respect_idle` 开关。
    pub fn default_respect_idle(self) -> bool {
        matches!(self, Self::P2Watcher | Self::P3Background)
    }

    /// 该优先级默认的磁盘红线暂停开关。
    pub fn default_respect_disk_watermark(self) -> bool {
        matches!(self, Self::P2Watcher | Self::P3Background)
    }
}

/// 任务生命周期状态。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum JobStatus {
    /// 已入队，等待并发槽位。
    Queued,
    /// 正在执行。
    Running,
    /// 因用户正在操作且开启了 `idle_only` 而暂停等待空闲（已释放执行槽位）。
    PausedIdle,
    /// 因数据盘剩余空间低于红线（`DiskStatus.critical`）而暂停（已释放执行槽位）。
    PausedDiskLow,
    /// 正常完成。
    Done,
    /// 已被用户取消或随停机取消。
    Cancelled,
    /// 执行失败。
    Failed,
}

impl JobStatus {
    /// 是否已到达终态。
    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Done | Self::Cancelled | Self::Failed)
    }

    /// 是否仍处于活跃生命周期（含排队、运行与暂停）。
    pub fn is_active(self) -> bool {
        !self.is_terminal()
    }

    /// 是否处于自动暂停状态。
    pub fn is_paused(self) -> bool {
        matches!(self, Self::PausedIdle | Self::PausedDiskLow)
    }
}

/// 索引与后台处理性能档位（对齐 `backend/ollama_client.py:INDEX_PERF_PROFILES`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PerfProfile {
    /// 省电/安静档：小批量 + 较长错峰休眠 + 批后卸载模型。
    Low,
    /// 均衡档（默认）：中等批量 + 短间歇。
    #[default]
    Balanced,
    /// 全速档：大批量零间歇。
    Fast,
}

/// 各性能档位对应的具体运行参数。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct PerfProfileParams {
    /// 文本/通用批处理大小。
    pub batch_size: usize,
    /// 批次间休眠毫秒数。
    pub sleep_ms: u64,
    /// 图片编码批次间休眠毫秒数。
    pub img_sleep_ms: u64,
    /// 单批结束后是否主动卸载模型释放显存/内存。
    pub unload_after_batch: bool,
    /// 推荐最大后台并发任务数。
    pub recommended_concurrency: usize,
}

impl PerfProfile {
    /// 返回规范小写名称。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Low => "low",
            Self::Balanced => "balanced",
            Self::Fast => "fast",
        }
    }

    /// 返回该档位对应的运行参数（与 v1 `INDEX_PERF_PROFILES` 保持一致）。
    pub fn params(self) -> PerfProfileParams {
        match self {
            Self::Low => PerfProfileParams {
                batch_size: 6,
                sleep_ms: 350,
                img_sleep_ms: 500,
                unload_after_batch: true,
                recommended_concurrency: 1,
            },
            Self::Balanced => PerfProfileParams {
                batch_size: 16,
                sleep_ms: 100,
                img_sleep_ms: 150,
                unload_after_batch: false,
                recommended_concurrency: 2,
            },
            Self::Fast => PerfProfileParams {
                batch_size: 32,
                sleep_ms: 0,
                img_sleep_ms: 0,
                unload_after_batch: false,
                recommended_concurrency: 4,
            },
        }
    }
}

impl FromStr for PerfProfile {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "low" => Ok(Self::Low),
            "balanced" => Ok(Self::Balanced),
            "fast" => Ok(Self::Fast),
            other => Err(format!("无效的性能档位：{other}")),
        }
    }
}

/// 提交任务时的规格说明。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JobSpec {
    /// 同类互斥键（例如 `"scan_library"` / `"clip_index"` / `"kb_index"`）。
    pub kind: String,
    /// 面向 UI 展示的任务标题。
    pub title: String,
    /// 任务优先级。
    pub priority: Priority,
    /// 是否遵循系统空闲策略（注意：`P0Realtime` / `P1Manual` 会被调度器强制覆写为 `false`）。
    pub respect_idle: bool,
    /// 是否在数据盘跌破红线时自动进入 `PausedDiskLow`。
    pub respect_disk_watermark: bool,
    /// 是否启用同类 `kind` 互斥（默认 `true`，防止重复点击叠跑）。
    pub exclusive: bool,
}

impl JobSpec {
    /// 按指定类型、标题与优先级创建任务规格（自动填入合理默认策略）。
    pub fn new(kind: impl Into<String>, title: impl Into<String>, priority: Priority) -> Self {
        Self {
            kind: kind.into(),
            title: title.into(),
            priority,
            respect_idle: priority.default_respect_idle(),
            respect_disk_watermark: priority.default_respect_disk_watermark(),
            exclusive: true,
        }
    }

    /// 显式设置 `respect_idle`（对 `P0Realtime` / `P1Manual` 仍受铁律约束强制为 `false`）。
    pub fn with_respect_idle(mut self, respect_idle: bool) -> Self {
        self.respect_idle = respect_idle;
        self
    }

    /// 显式设置是否遵循磁盘红线熔断。
    pub fn with_respect_disk_watermark(mut self, respect: bool) -> Self {
        self.respect_disk_watermark = respect;
        self
    }

    /// 显式设置是否启用同类互斥。
    pub fn with_exclusive(mut self, exclusive: bool) -> Self {
        self.exclusive = exclusive;
        self
    }

    /// 计算最终生效的 `respect_idle` 标志：
    /// **`P0Realtime` 与 `P1Manual` 强制返回 `false`**。
    pub fn effective_respect_idle(&self) -> bool {
        if self.priority.forces_ignore_idle() {
            false
        } else {
            self.respect_idle
        }
    }
}

/// 单个任务的只读状态快照（供 `snapshots()` 与切页返回恢复进度条使用）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JobSnapshot {
    /// 全局唯一任务 ID（UUID v4）。
    pub id: String,
    /// 任务类型 / 互斥键。
    pub kind: String,
    /// 展示标题。
    pub title: String,
    /// 调度优先级。
    pub priority: Priority,
    /// 当前状态。
    pub status: JobStatus,
    /// 实际生效的是否遵循空闲策略（`P1Manual` 恒为 `false`）。
    pub respect_idle: bool,
    /// 实际生效的是否遵循磁盘红线策略。
    pub respect_disk_watermark: bool,
    /// 已完成计数。
    pub progress_done: u64,
    /// 总计数（`0` 表示未知/不定长）。
    pub progress_total: u64,
    /// 百分比进度（`0..=100`）。
    pub progress_pct: u8,
    /// 最新进度/暂停说明文案。
    pub message: String,
    /// 失败时的错误详情。
    pub error: Option<String>,
    /// 入队 Unix 毫秒时间戳。
    pub created_at_ms: u64,
    /// 首次进入 `Running` 的 Unix 毫秒时间戳。
    pub started_at_ms: Option<u64>,
    /// 最近一次状态或进度更新的 Unix 毫秒时间戳。
    pub updated_at_ms: u64,
    /// 进入终态的 Unix 毫秒时间戳。
    pub finished_at_ms: Option<u64>,
}

/// 广播给前端/监听者的任务生命周期事件。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum JobEvent {
    /// 任务已入队。
    Enqueued { snapshot: JobSnapshot },
    /// 任务首次开始执行。
    Started { snapshot: JobSnapshot },
    /// 任务进度更新。
    Progress { snapshot: JobSnapshot },
    /// 任务状态迁移（如 `Running -> PausedIdle`、`PausedDiskLow -> Running`）。
    StatusChanged {
        from: JobStatus,
        to: JobStatus,
        snapshot: JobSnapshot,
    },
    /// 任务正常完成。
    Completed { snapshot: JobSnapshot },
    /// 任务已取消。
    Cancelled { snapshot: JobSnapshot },
    /// 任务失败结束。
    Failed { error: String, snapshot: JobSnapshot },
}

impl JobEvent {
    /// 返回事件携带的最新任务快照。
    pub fn snapshot(&self) -> &JobSnapshot {
        match self {
            Self::Enqueued { snapshot }
            | Self::Started { snapshot }
            | Self::Progress { snapshot }
            | Self::StatusChanged { snapshot, .. }
            | Self::Completed { snapshot }
            | Self::Cancelled { snapshot }
            | Self::Failed { snapshot, .. } => snapshot,
        }
    }
}

/// 调度器初始化配置。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SchedulerConfig {
    /// 最大并发执行任务数（最小自动钳位为 1，默认 2）。
    pub max_concurrent_jobs: usize,
    /// 初始性能档位（默认 `Balanced`）。
    pub perf_profile: PerfProfile,
    /// 是否开启「仅电脑空闲时运行后台任务」（默认 `false`，支持运行时动态切换）。
    pub idle_only: bool,
    /// 判定为空闲的最小无操作秒数（默认 120 秒，范围 `15..=3600`）。
    pub idle_threshold_secs: u64,
    /// 暂停状态下重新探测空闲/磁盘水位的轮询间隔（毫秒，默认 500ms）。
    pub poll_interval_ms: u64,
    /// 保留的近期已结束任务快照上限（默认 64）。
    pub max_recent_history: usize,
    /// 事件广播通道容量（默认 256）。
    pub event_channel_capacity: usize,
    /// 数据目录路径（用于默认通过 `fb_storage::disk_status` 检测磁盘红线）。
    pub data_dir: Option<PathBuf>,
}

impl Default for SchedulerConfig {
    fn default() -> Self {
        Self {
            max_concurrent_jobs: 2,
            perf_profile: PerfProfile::Balanced,
            idle_only: false,
            idle_threshold_secs: DEFAULT_IDLE_THRESHOLD_SECS,
            poll_interval_ms: 500,
            max_recent_history: 64,
            event_channel_capacity: 256,
            data_dir: None,
        }
    }
}

/// 计算 0..=100 整数百分比进度。
pub(crate) fn compute_progress_pct(done: u64, total: u64) -> u8 {
    if total == 0 {
        return 0;
    }
    let clamped = done.min(total);
    let pct = (u128::from(clamped) * 100) / u128::from(total);
    pct.min(100) as u8
}
