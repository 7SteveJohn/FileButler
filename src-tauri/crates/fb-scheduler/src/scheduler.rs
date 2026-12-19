//! 统一异步后台任务调度器（`JobScheduler`）与层级取消令牌（`CancelToken`）。
//!
//! 核心保障：
//! 1. **严格优先级排队**：`P0Realtime > P1Manual > P2Watcher > P3Background`，同优先级 FIFO；
//! 2. **同类任务互斥**：默认按 `JobSpec::kind` 去重，阻止重复点击手动扫描叠跑；
//! 3. **统一 `CancelToken`**：支持单任务取消与父→子级联取消（`cancel_all` / `shutdown` 优雅停机）；
//! 4. **铁律**：`P0Realtime` / `P1Manual` 强制 `respect_idle = false`（绝不因用户动鼠标停等）；
//!    `P2Watcher` / `P3Background` 按 `idle_only` 等待空闲，并在 `fb_storage::disk_status` 触发
//!    `critical` 时自动转入 `PausedDiskLow`，**暂停期间主动释放并发槽位**避免饿死前台任务；
//! 5. **事件流 + 快照恢复**：`subscribe()` 广播 `JobEvent`，`snapshots()` 返回全部活跃与近期历史快照。

use std::cmp::{Ordering, Reverse};
use std::collections::{BinaryHeap, HashMap, VecDeque};
use std::future::Future;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, Ordering as AtomicOrdering};
use std::sync::{Arc, Mutex, RwLock, Weak};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use fb_storage::{disk_status, evaluate_disk_status, DiskStatus, DISK_CRITICAL_DEFAULT_GB, DISK_WARN_DEFAULT_GB};
use tokio::sync::{broadcast, oneshot, watch, Notify};
use tracing::{debug, warn};
use uuid::Uuid;

use crate::error::{SchedulerError, SchedulerResult};
use crate::idle::{clamp_idle_threshold_secs, evaluate_idle_policy, IdleProvider, SystemIdleProvider};
use crate::model::{
    compute_progress_pct, JobEvent, JobSnapshot, JobSpec, JobStatus, PerfProfile, Priority,
    SchedulerConfig,
};

const BYTES_PER_GB: f64 = 1024.0 * 1024.0 * 1024.0;

// ---------- 统一层级取消令牌 ----------

#[derive(Debug)]
struct CancelInner {
    cancelled: AtomicBool,
    tx: watch::Sender<bool>,
    children: Mutex<Vec<Weak<CancelInner>>>,
}

impl CancelInner {
    fn new(already_cancelled: bool) -> Arc<Self> {
        let (tx, _rx) = watch::channel(already_cancelled);
        Arc::new(Self {
            cancelled: AtomicBool::new(already_cancelled),
            tx,
            children: Mutex::new(Vec::new()),
        })
    }

    fn cancel_tree(&self) {
        if self.cancelled.swap(true, AtomicOrdering::SeqCst) {
            return;
        }
        let _ = self.tx.send(true);
        let live_children: Vec<Arc<CancelInner>> = {
            let mut guard = self.children.lock().unwrap_or_else(|e| e.into_inner());
            let mut live = Vec::new();
            guard.retain(|w| match w.upgrade() {
                Some(arc) => {
                    live.push(arc);
                    true
                }
                None => false,
            });
            live
        };
        for child in live_children {
            child.cancel_tree();
        }
    }
}

/// 轻量层级取消令牌（支持单任务取消与父令牌级联取消，无额外后台转发 task）。
#[derive(Debug, Clone)]
pub struct CancelToken {
    inner: Arc<CancelInner>,
}

impl Default for CancelToken {
    fn default() -> Self {
        Self::new()
    }
}

impl CancelToken {
    /// 创建一个新的未取消令牌。
    pub fn new() -> Self {
        Self {
            inner: CancelInner::new(false),
        }
    }

    /// 派生子令牌：父令牌取消时自动同步取消所有子令牌；子令牌取消不影响父令牌。
    pub fn child_token(&self) -> Self {
        if self.is_cancelled() {
            return Self {
                inner: CancelInner::new(true),
            };
        }
        let child = CancelInner::new(false);
        {
            let mut guard = self.inner.children.lock().unwrap_or_else(|e| e.into_inner());
            guard.retain(|w| w.strong_count() > 0);
            guard.push(Arc::downgrade(&child));
        }
        // 双重检查，消除登记瞬间父令牌并发取消的竞态
        if self.is_cancelled() {
            child.cancel_tree();
        }
        Self { inner: child }
    }

    /// 触发取消（幂等，级联通知所有子令牌）。
    pub fn cancel(&self) {
        self.inner.cancel_tree();
    }

    /// 是否已取消。
    pub fn is_cancelled(&self) -> bool {
        self.inner.cancelled.load(AtomicOrdering::SeqCst)
    }

    /// 异步等待直到该令牌被取消（若已取消则立即返回）。
    pub async fn cancelled(&self) {
        if self.is_cancelled() {
            return;
        }
        let mut rx = self.inner.tx.subscribe();
        while !*rx.borrow_and_update() {
            if rx.changed().await.is_err() {
                break;
            }
        }
    }
}

// ---------- 磁盘水位探测抽象 ----------

/// 磁盘水位提供器（生产调用 `fb_storage::disk_status`，测试可注入 [`MockDiskProvider`]）。
pub trait DiskWatermarkProvider: Send + Sync {
    /// 检测当前数据目录所在卷的磁盘水位状态。
    fn check_disk(&self) -> Result<DiskStatus, String>;
}

/// 基于 `fb_storage::disk_status`（Win32 `GetDiskFreeSpaceExW`）的真实磁盘水位探测器。
#[derive(Debug, Clone)]
pub struct StorageDiskProvider {
    data_dir: PathBuf,
    warn_gb: f64,
    critical_gb: f64,
}

impl StorageDiskProvider {
    /// 使用默认阈值（10 GB 预警 / 3 GB 熔断红线）构造。
    pub fn new(data_dir: impl Into<PathBuf>) -> Self {
        Self {
            data_dir: data_dir.into(),
            warn_gb: DISK_WARN_DEFAULT_GB,
            critical_gb: DISK_CRITICAL_DEFAULT_GB,
        }
    }

    /// 使用自定义预警/红线阈值构造。
    pub fn with_thresholds(
        data_dir: impl Into<PathBuf>,
        warn_gb: f64,
        critical_gb: f64,
    ) -> Self {
        Self {
            data_dir: data_dir.into(),
            warn_gb,
            critical_gb,
        }
    }

    /// 返回监控的数据目录路径。
    pub fn data_dir(&self) -> &Path {
        &self.data_dir
    }
}

impl DiskWatermarkProvider for StorageDiskProvider {
    fn check_disk(&self) -> Result<DiskStatus, String> {
        if (self.warn_gb - DISK_WARN_DEFAULT_GB).abs() < f64::EPSILON
            && (self.critical_gb - DISK_CRITICAL_DEFAULT_GB).abs() < f64::EPSILON
        {
            disk_status(&self.data_dir).map_err(|e| e.to_string())
        } else {
            fb_storage::disk_status_with_thresholds(&self.data_dir, self.warn_gb, self.critical_gb)
                .map_err(|e| e.to_string())
        }
    }
}

/// 未指定 `data_dir` 时的默认安全水位提供器（不触发真实盘符报错）。
#[derive(Debug, Default, Clone, Copy)]
struct AlwaysOkDiskProvider;

impl DiskWatermarkProvider for AlwaysOkDiskProvider {
    fn check_disk(&self) -> Result<DiskStatus, String> {
        Ok(evaluate_disk_status(
            Path::new("."),
            0,
            0,
            DISK_WARN_DEFAULT_GB,
            DISK_CRITICAL_DEFAULT_GB,
        ))
    }
}

/// 可动态切换磁盘剩余空间的模拟水位提供器（直接复用 `fb_storage::evaluate_disk_status` 计算规则）。
#[derive(Debug)]
pub struct MockDiskProvider {
    state: Mutex<DiskStatus>,
    path: PathBuf,
    warn_gb: f64,
    critical_gb: f64,
}

impl MockDiskProvider {
    /// 以指定的总容量/剩余容量（GB）初始化模拟状态（默认 10 GB / 3 GB 阈值）。
    pub fn new(total_gb: f64, free_gb: f64) -> Self {
        let path = PathBuf::from(r"Z:\mock_data_dir");
        let status = evaluate_disk_status(
            &path,
            gb_to_bytes(total_gb),
            gb_to_bytes(free_gb),
            DISK_WARN_DEFAULT_GB,
            DISK_CRITICAL_DEFAULT_GB,
        );
        Self {
            state: Mutex::new(status),
            path,
            warn_gb: DISK_WARN_DEFAULT_GB,
            critical_gb: DISK_CRITICAL_DEFAULT_GB,
        }
    }

    /// 实时更新模拟的磁盘剩余容量（如设为 `1.5` 触发 `critical = true`，设为 `50.0` 恢复正常）。
    pub fn set_free_gb(&self, total_gb: f64, free_gb: f64) {
        let next = evaluate_disk_status(
            &self.path,
            gb_to_bytes(total_gb),
            gb_to_bytes(free_gb),
            self.warn_gb,
            self.critical_gb,
        );
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        *guard = next;
    }
}

impl DiskWatermarkProvider for MockDiskProvider {
    fn check_disk(&self) -> Result<DiskStatus, String> {
        Ok(self.state.lock().unwrap_or_else(|e| e.into_inner()).clone())
    }
}

fn gb_to_bytes(gb: f64) -> u64 {
    (gb.max(0.0) * BYTES_PER_GB).round() as u64
}

// ---------- 严格优先级并发槽位池 ----------

struct PriorityWaiter {
    key: Reverse<(u8, u64)>,
    tx: oneshot::Sender<()>,
}

impl PartialEq for PriorityWaiter {
    fn eq(&self, other: &Self) -> bool {
        self.key == other.key
    }
}

impl Eq for PriorityWaiter {}

impl PartialOrd for PriorityWaiter {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for PriorityWaiter {
    fn cmp(&self, other: &Self) -> Ordering {
        self.key.cmp(&other.key)
    }
}

struct SlotPoolState {
    available: usize,
    seq: u64,
    waiters: BinaryHeap<PriorityWaiter>,
}

struct PrioritySlotPool {
    state: Mutex<SlotPoolState>,
}

impl PrioritySlotPool {
    fn new(capacity: usize) -> Self {
        Self {
            state: Mutex::new(SlotPoolState {
                available: capacity.max(1),
                seq: 0,
                waiters: BinaryHeap::new(),
            }),
        }
    }

    async fn acquire(
        self: &Arc<Self>,
        priority: Priority,
        cancel: &CancelToken,
    ) -> SchedulerResult<PriorityPermit> {
        if cancel.is_cancelled() {
            return Err(SchedulerError::Cancelled);
        }

        let maybe_rx = {
            let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
            if guard.available > 0 && guard.waiters.is_empty() {
                guard.available -= 1;
                None
            } else {
                let seq = guard.seq;
                guard.seq = guard.seq.wrapping_add(1);
                let (tx, rx) = oneshot::channel();
                guard.waiters.push(PriorityWaiter {
                    key: Reverse((priority.rank(), seq)),
                    tx,
                });
                Some(rx)
            }
        };

        let Some(mut rx) = maybe_rx else {
            return Ok(PriorityPermit {
                pool: Arc::clone(self),
            });
        };

        tokio::select! {
            biased;
            _ = cancel.cancelled() => {
                // 防止取消与 release 刚好同时发送 slot 导致槽位泄漏
                rx.close();
                if rx.try_recv().is_ok() {
                    self.release_one();
                }
                Err(SchedulerError::Cancelled)
            }
            res = &mut rx => {
                match res {
                    Ok(()) => {
                        if cancel.is_cancelled() {
                            self.release_one();
                            Err(SchedulerError::Cancelled)
                        } else {
                            Ok(PriorityPermit {
                                pool: Arc::clone(self),
                            })
                        }
                    }
                    Err(_) => Err(SchedulerError::Cancelled),
                }
            }
        }
    }

    fn release_one(&self) {
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        while let Some(waiter) = guard.waiters.pop() {
            if waiter.tx.send(()).is_ok() {
                return;
            }
            // 等待者已被取消/drop，继续唤醒下一位最高优先级等待者
        }
        guard.available += 1;
    }
}

struct PriorityPermit {
    pool: Arc<PrioritySlotPool>,
}

impl Drop for PriorityPermit {
    fn drop(&mut self) {
        self.pool.release_one();
    }
}

// ---------- 调度器内部状态 ----------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct IdlePolicy {
    idle_only: bool,
    threshold_secs: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum PauseReason {
    Idle { remaining_ms: u64, threshold_secs: u64 },
    DiskLow { free_gb: String, critical_gb: String },
}

impl PauseReason {
    fn status(&self) -> JobStatus {
        match self {
            Self::Idle { .. } => JobStatus::PausedIdle,
            Self::DiskLow { .. } => JobStatus::PausedDiskLow,
        }
    }

    fn message(&self) -> String {
        match self {
            Self::Idle {
                remaining_ms,
                threshold_secs,
            } => format!(
                "等待电脑空闲（阈值 {threshold_secs}s，剩余约 {}s）",
                remaining_ms.div_ceil(1000)
            ),
            Self::DiskLow {
                free_gb,
                critical_gb,
            } => format!("数据盘剩余空间不足（仅剩 {free_gb} GB，红线 {critical_gb} GB），已自动暂停"),
        }
    }
}

struct ActiveJobRecord {
    enqueue_seq: u64,
    snapshot: JobSnapshot,
    cancel: CancelToken,
    exclusive: bool,
}

struct Registry {
    active: HashMap<String, ActiveJobRecord>,
    /// 互斥 `kind -> active_job_id` 映射。
    exclusive_kinds: HashMap<String, String>,
    /// 近期已完成/取消/失败任务快照（队头最新）。
    recent: VecDeque<JobSnapshot>,
    max_recent: usize,
}

impl Registry {
    fn new(max_recent: usize) -> Self {
        Self {
            active: HashMap::new(),
            exclusive_kinds: HashMap::new(),
            recent: VecDeque::new(),
            max_recent,
        }
    }
}

struct SchedulerInner {
    registry: RwLock<Registry>,
    slots: Arc<PrioritySlotPool>,
    events_tx: broadcast::Sender<JobEvent>,
    root_cancel: CancelToken,
    shutting_down: AtomicBool,
    idle_provider: Arc<dyn IdleProvider>,
    disk_provider: Arc<dyn DiskWatermarkProvider>,
    idle_policy: RwLock<IdlePolicy>,
    perf_profile: AtomicU8,
    poll_interval: Duration,
    policy_notify: Notify,
    drain_notify: Notify,
    seq_counter: AtomicU64,
}

impl SchedulerInner {
    fn emit(&self, event: JobEvent) {
        let _ = self.events_tx.send(event);
    }

    fn perf_profile(&self) -> PerfProfile {
        match self.perf_profile.load(AtomicOrdering::SeqCst) {
            0 => PerfProfile::Low,
            2 => PerfProfile::Fast,
            _ => PerfProfile::Balanced,
        }
    }

    fn set_perf_profile(&self, profile: PerfProfile) {
        let code = match profile {
            PerfProfile::Low => 0,
            PerfProfile::Balanced => 1,
            PerfProfile::Fast => 2,
        };
        self.perf_profile.store(code, AtomicOrdering::SeqCst);
    }

    fn check_pause_reason(
        &self,
        respect_idle: bool,
        respect_disk_watermark: bool,
    ) -> Option<PauseReason> {
        // 1. 磁盘红线优先级高于空闲检测，防止写爆磁盘
        if respect_disk_watermark {
            match self.disk_provider.check_disk() {
                Ok(status) if status.critical => {
                    return Some(PauseReason::DiskLow {
                        free_gb: format!("{:.2}", status.free_gb),
                        critical_gb: format!("{:.2}", status.critical_gb),
                    });
                }
                Ok(_) => {}
                Err(err) => {
                    warn!(error = %err, "磁盘水位探测失败，跳过本轮红线拦截");
                }
            }
        }

        // 2. 系统空闲策略（P0Realtime / P1Manual 的 respect_idle 恒为 false）
        if respect_idle {
            let policy = *self.idle_policy.read().unwrap_or_else(|e| e.into_inner());
            if policy.idle_only {
                let idle_ms = self.idle_provider.idle_ms();
                let decision = evaluate_idle_policy(
                    true,
                    policy.idle_only,
                    idle_ms,
                    policy.threshold_secs,
                );
                if decision.should_pause {
                    return Some(PauseReason::Idle {
                        remaining_ms: decision.remaining_ms,
                        threshold_secs: clamp_idle_threshold_secs(policy.threshold_secs),
                    });
                }
            }
        }

        None
    }

    fn transition_active(
        &self,
        job_id: &str,
        to: JobStatus,
        message: Option<String>,
    ) -> Option<(JobStatus, JobSnapshot, bool)> {
        let mut reg = self.registry.write().unwrap_or_else(|e| e.into_inner());
        let rec = reg.active.get_mut(job_id)?;
        let from = rec.snapshot.status;
        let now = now_unix_ms();
        let mut first_start = false;
        if to == JobStatus::Running && rec.snapshot.started_at_ms.is_none() {
            rec.snapshot.started_at_ms = Some(now);
            first_start = true;
        }
        rec.snapshot.status = to;
        rec.snapshot.updated_at_ms = now;
        if let Some(msg) = message {
            rec.snapshot.message = msg;
        }
        let snap = rec.snapshot.clone();
        drop(reg);

        if first_start {
            self.emit(JobEvent::Started {
                snapshot: snap.clone(),
            });
        }
        if from != to {
            self.emit(JobEvent::StatusChanged {
                from,
                to,
                snapshot: snap.clone(),
            });
        }
        Some((from, snap, first_start))
    }

    fn finish_job(
        &self,
        job_id: &str,
        final_status: JobStatus,
        message: Option<String>,
        error: Option<String>,
    ) -> Option<JobSnapshot> {
        let (from, snap, is_empty) = {
            let mut reg = self.registry.write().unwrap_or_else(|e| e.into_inner());
            let mut rec = reg.active.remove(job_id)?;
            if rec.exclusive {
                let remove_kind = reg
                    .exclusive_kinds
                    .get(&rec.snapshot.kind)
                    .is_some_and(|id| id == job_id);
                if remove_kind {
                    reg.exclusive_kinds.remove(&rec.snapshot.kind);
                }
            }
            let from = rec.snapshot.status;
            let now = now_unix_ms();
            rec.snapshot.status = final_status;
            rec.snapshot.updated_at_ms = now;
            rec.snapshot.finished_at_ms = Some(now);
            if final_status == JobStatus::Done && rec.snapshot.progress_total > 0 {
                rec.snapshot.progress_done = rec.snapshot.progress_total;
                rec.snapshot.progress_pct = 100;
            }
            if let Some(msg) = message {
                rec.snapshot.message = msg;
            }
            rec.snapshot.error = error.clone();
            let snap = rec.snapshot.clone();

            if reg.max_recent > 0 {
                reg.recent.push_front(snap.clone());
                while reg.recent.len() > reg.max_recent {
                    reg.recent.pop_back();
                }
            }
            (from, snap, reg.active.is_empty())
        };

        if from != final_status {
            self.emit(JobEvent::StatusChanged {
                from,
                to: final_status,
                snapshot: snap.clone(),
            });
        }
        match final_status {
            JobStatus::Done => self.emit(JobEvent::Completed {
                snapshot: snap.clone(),
            }),
            JobStatus::Cancelled => self.emit(JobEvent::Cancelled {
                snapshot: snap.clone(),
            }),
            JobStatus::Failed => self.emit(JobEvent::Failed {
                error: error.unwrap_or_else(|| "未知错误".to_string()),
                snapshot: snap.clone(),
            }),
            _ => {}
        }

        if is_empty {
            self.drain_notify.notify_waiters();
        }
        Some(snap)
    }
}

// ---------- 任务运行上下文与句柄 ----------

/// 传递给任务执行闭包的上下文：提供取消检查、进度上报、性能档位读取与统一暂停检查点。
#[derive(Clone)]
pub struct JobContext {
    job_id: String,
    priority: Priority,
    respect_idle: bool,
    respect_disk_watermark: bool,
    cancel: CancelToken,
    inner: Arc<SchedulerInner>,
    permit: Arc<tokio::sync::Mutex<Option<PriorityPermit>>>,
}

impl JobContext {
    /// 当前任务唯一 ID。
    pub fn job_id(&self) -> &str {
        &self.job_id
    }

    /// 当前任务优先级。
    pub fn priority(&self) -> Priority {
        self.priority
    }

    /// 当前任务实际生效的 `respect_idle`（`P0Realtime` / `P1Manual` 恒为 `false`）。
    pub fn respect_idle(&self) -> bool {
        self.respect_idle
    }

    /// 当前任务实际生效的 `respect_disk_watermark`。
    pub fn respect_disk_watermark(&self) -> bool {
        self.respect_disk_watermark
    }

    /// 获取本任务专属取消令牌。
    pub fn cancel_token(&self) -> &CancelToken {
        &self.cancel
    }

    /// 快速判断是否已被取消。
    pub fn is_cancelled(&self) -> bool {
        self.cancel.is_cancelled()
    }

    /// 读取调度器当前实时性能档位。
    pub fn perf_profile(&self) -> PerfProfile {
        self.inner.perf_profile()
    }

    /// 上报执行进度并广播 [`JobEvent::Progress`]。
    pub fn report_progress(&self, done: u64, total: u64, message: impl Into<String>) {
        let msg = message.into();
        let snap = {
            let mut reg = self.inner.registry.write().unwrap_or_else(|e| e.into_inner());
            let Some(rec) = reg.active.get_mut(&self.job_id) else {
                return;
            };
            rec.snapshot.progress_done = done;
            rec.snapshot.progress_total = total;
            rec.snapshot.progress_pct = compute_progress_pct(done, total);
            rec.snapshot.message = msg;
            rec.snapshot.updated_at_ms = now_unix_ms();
            rec.snapshot.clone()
        };
        self.inner.emit(JobEvent::Progress { snapshot: snap });
    }

    /// 统一协作检查点（建议任务在每批处理前调用）：
    /// 1. 若已取消，立刻返回 `Err(SchedulerError::Cancelled)`；
    /// 2. 若命中磁盘红线或 `idle_only` 等待条件，**先释放并发槽位**并切换为 `PausedDiskLow` / `PausedIdle`，
    ///    直到条件解除或被取消；
    /// 3. 条件解除后按优先级重新获取并发槽位并切回 `Running`。
    pub async fn checkpoint(&self) -> SchedulerResult<()> {
        loop {
            if self.cancel.is_cancelled() {
                return Err(SchedulerError::Cancelled);
            }

            if let Some(reason) = self
                .inner
                .check_pause_reason(self.respect_idle, self.respect_disk_watermark)
            {
                // 暂停期间主动释放并发槽位，绝不饿死 P0/P1 前台任务
                {
                    let mut p = self.permit.lock().await;
                    p.take();
                }
                self.inner
                    .transition_active(&self.job_id, reason.status(), Some(reason.message()));

                tokio::select! {
                    biased;
                    _ = self.cancel.cancelled() => return Err(SchedulerError::Cancelled),
                    _ = self.inner.policy_notify.notified() => {}
                    _ = tokio::time::sleep(self.inner.poll_interval) => {}
                }
                continue;
            }

            // 当前无需暂停：确保已持有并发执行槽位
            let has_permit = self.permit.lock().await.is_some();
            if !has_permit {
                let acquired = self.inner.slots.acquire(self.priority, &self.cancel).await?;
                // 拿到槽位后再复核一次是否刚触发暂停条件
                if let Some(reason) = self
                    .inner
                    .check_pause_reason(self.respect_idle, self.respect_disk_watermark)
                {
                    drop(acquired);
                    self.inner.transition_active(
                        &self.job_id,
                        reason.status(),
                        Some(reason.message()),
                    );
                    tokio::select! {
                        biased;
                        _ = self.cancel.cancelled() => return Err(SchedulerError::Cancelled),
                        _ = self.inner.policy_notify.notified() => {}
                        _ = tokio::time::sleep(self.inner.poll_interval) => {}
                    }
                    continue;
                }
                *self.permit.lock().await = Some(acquired);
            }

            // 切回 Running（若是首次启动会自动触发 Started 事件）
            let need_running = {
                let reg = self.inner.registry.read().unwrap_or_else(|e| e.into_inner());
                reg.active
                    .get(&self.job_id)
                    .is_some_and(|r| r.snapshot.status != JobStatus::Running)
            };
            if need_running {
                self.inner
                    .transition_active(&self.job_id, JobStatus::Running, None);
            }
            return Ok(());
        }
    }

    async fn release_permit(&self) {
        let mut p = self.permit.lock().await;
        p.take();
    }
}

/// 提交任务后返回的句柄，可用于单任务取消与等待终态快照。
#[derive(Debug)]
pub struct JobHandle {
    id: String,
    cancel: CancelToken,
    done_rx: oneshot::Receiver<JobSnapshot>,
}

impl JobHandle {
    /// 返回任务 ID。
    pub fn id(&self) -> &str {
        &self.id
    }

    /// 获取该任务的取消令牌。
    pub fn cancel_token(&self) -> CancelToken {
        self.cancel.clone()
    }

    /// 取消该任务。
    pub fn cancel(&self) {
        self.cancel.cancel();
    }

    /// 异步等待任务进入终态并返回最终 [`JobSnapshot`]。
    pub async fn wait(self) -> SchedulerResult<JobSnapshot> {
        self.done_rx
            .await
            .map_err(|_| SchedulerError::TaskFailed("任务结果通道意外关闭".into()))
    }
}

/// 任务闭包类型别名。
pub type BoxJobFuture = Pin<Box<dyn Future<Output = SchedulerResult<()>> + Send + 'static>>;

/// 确保即便任务 future 发生 panic 也能清理活跃表与互斥锁的守卫。
struct PanicCleanupGuard {
    inner: Arc<SchedulerInner>,
    job_id: String,
    armed: bool,
    done_tx: Option<oneshot::Sender<JobSnapshot>>,
}

impl Drop for PanicCleanupGuard {
    fn drop(&mut self) {
        if self.armed {
            let err_msg = "任务发生未捕获 panic".to_string();
            if let Some(snap) = self.inner.finish_job(
                &self.job_id,
                JobStatus::Failed,
                Some(err_msg.clone()),
                Some(err_msg),
            ) {
                if let Some(tx) = self.done_tx.take() {
                    let _ = tx.send(snap);
                }
            }
        }
    }
}

// ---------- 统一调度器 ----------

/// FileButler v2.0.0 统一后台任务调度器。
#[derive(Clone)]
pub struct JobScheduler {
    inner: Arc<SchedulerInner>,
}

impl std::fmt::Debug for JobScheduler {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JobScheduler")
            .field("active_count", &self.active_count())
            .field("perf_profile", &self.perf_profile())
            .field("idle_policy", &self.idle_policy())
            .finish()
    }
}

impl JobScheduler {
    /// 使用真实 Win32 空闲探测与 `fb_storage::disk_status`（当配置了 `data_dir`）创建调度器。
    pub fn new(config: SchedulerConfig) -> Self {
        let disk: Arc<dyn DiskWatermarkProvider> = match &config.data_dir {
            Some(dir) => Arc::new(StorageDiskProvider::new(dir)),
            None => Arc::new(AlwaysOkDiskProvider),
        };
        Self::with_providers(config, Arc::new(SystemIdleProvider), disk)
    }

    /// 使用自定义空闲与磁盘水位提供器创建调度器（便于测试与依赖注入）。
    pub fn with_providers(
        config: SchedulerConfig,
        idle_provider: Arc<dyn IdleProvider>,
        disk_provider: Arc<dyn DiskWatermarkProvider>,
    ) -> Self {
        let cap = config.event_channel_capacity.max(16);
        let (events_tx, _) = broadcast::channel(cap);
        let profile_code = match config.perf_profile {
            PerfProfile::Low => 0,
            PerfProfile::Balanced => 1,
            PerfProfile::Fast => 2,
        };
        let inner = Arc::new(SchedulerInner {
            registry: RwLock::new(Registry::new(config.max_recent_history)),
            slots: Arc::new(PrioritySlotPool::new(config.max_concurrent_jobs.max(1))),
            events_tx,
            root_cancel: CancelToken::new(),
            shutting_down: AtomicBool::new(false),
            idle_provider,
            disk_provider,
            idle_policy: RwLock::new(IdlePolicy {
                idle_only: config.idle_only,
                threshold_secs: clamp_idle_threshold_secs(config.idle_threshold_secs),
            }),
            perf_profile: AtomicU8::new(profile_code),
            poll_interval: Duration::from_millis(config.poll_interval_ms.max(5)),
            policy_notify: Notify::new(),
            drain_notify: Notify::new(),
            seq_counter: AtomicU64::new(0),
        });
        Self { inner }
    }

    /// 提交一个异步后台任务。
    ///
    /// - 同类互斥：当 `spec.exclusive == true` 且同 `kind` 已有活跃任务时返回 [`SchedulerError::DuplicateJobKind`]；
    /// - 铁律：`P0Realtime` / `P1Manual` 强制覆写 `respect_idle = false`。
    pub fn submit<F, Fut>(&self, spec: JobSpec, task: F) -> SchedulerResult<JobHandle>
    where
        F: FnOnce(JobContext) -> Fut + Send + 'static,
        Fut: Future<Output = SchedulerResult<()>> + Send + 'static,
    {
        if self.inner.shutting_down.load(AtomicOrdering::SeqCst) {
            return Err(SchedulerError::ShuttingDown);
        }
        let kind = spec.kind.trim().to_string();
        if kind.is_empty() {
            return Err(SchedulerError::InvalidSpec("任务 kind 不能为空".into()));
        }
        let title = if spec.title.trim().is_empty() {
            kind.clone()
        } else {
            spec.title.clone()
        };

        // 核心行为铁律：P0Realtime 与 P1Manual 强制 respect_idle = false
        let effective_respect_idle = spec.effective_respect_idle();
        let respect_disk = spec.respect_disk_watermark;
        let priority = spec.priority;
        let exclusive = spec.exclusive;

        let job_id = Uuid::new_v4().to_string();
        let child_cancel = self.inner.root_cancel.child_token();
        let now = now_unix_ms();
        let seq = self.inner.seq_counter.fetch_add(1, AtomicOrdering::Relaxed);

        let snapshot = JobSnapshot {
            id: job_id.clone(),
            kind: kind.clone(),
            title,
            priority,
            status: JobStatus::Queued,
            respect_idle: effective_respect_idle,
            respect_disk_watermark: respect_disk,
            progress_done: 0,
            progress_total: 0,
            progress_pct: 0,
            message: "排队中".to_string(),
            error: None,
            created_at_ms: now,
            started_at_ms: None,
            updated_at_ms: now,
            finished_at_ms: None,
        };

        {
            let mut reg = self.inner.registry.write().unwrap_or_else(|e| e.into_inner());
            if self.inner.shutting_down.load(AtomicOrdering::SeqCst) {
                return Err(SchedulerError::ShuttingDown);
            }
            if exclusive {
                if let Some(existing_id) = reg.exclusive_kinds.get(&kind) {
                    return Err(SchedulerError::DuplicateJobKind {
                        kind,
                        active_job_id: existing_id.clone(),
                    });
                }
                reg.exclusive_kinds.insert(kind, job_id.clone());
            }
            reg.active.insert(
                job_id.clone(),
                ActiveJobRecord {
                    enqueue_seq: seq,
                    snapshot: snapshot.clone(),
                    cancel: child_cancel.clone(),
                    exclusive,
                },
            );
        }

        self.inner.emit(JobEvent::Enqueued { snapshot });

        let (done_tx, done_rx) = oneshot::channel();
        let ctx = JobContext {
            job_id: job_id.clone(),
            priority,
            respect_idle: effective_respect_idle,
            respect_disk_watermark: respect_disk,
            cancel: child_cancel.clone(),
            inner: Arc::clone(&self.inner),
            permit: Arc::new(tokio::sync::Mutex::new(None)),
        };

        let inner_clone = Arc::clone(&self.inner);
        let id_clone = job_id.clone();
        tokio::spawn(async move {
            let mut guard = PanicCleanupGuard {
                inner: Arc::clone(&inner_clone),
                job_id: id_clone.clone(),
                armed: true,
                done_tx: Some(done_tx),
            };

            let outcome = match ctx.checkpoint().await {
                Ok(()) => task(ctx.clone()).await,
                Err(err) => Err(err),
            };

            ctx.release_permit().await;

            let (final_status, msg, err_opt) = match outcome {
                Ok(()) if ctx.is_cancelled() => {
                    (JobStatus::Cancelled, Some("已取消".to_string()), None)
                }
                Ok(()) => (JobStatus::Done, Some("已完成".to_string()), None),
                Err(SchedulerError::Cancelled) => {
                    (JobStatus::Cancelled, Some("已取消".to_string()), None)
                }
                Err(err) => {
                    let text = err.to_string();
                    debug!(job_id = %id_clone, error = %text, "任务执行失败");
                    (JobStatus::Failed, Some(text.clone()), Some(text))
                }
            };

            guard.armed = false;
            if let Some(final_snap) = inner_clone.finish_job(&id_clone, final_status, msg, err_opt)
            {
                if let Some(tx) = guard.done_tx.take() {
                    let _ = tx.send(final_snap);
                }
            }
        });

        Ok(JobHandle {
            id: job_id,
            cancel: child_cancel,
            done_rx,
        })
    }

    /// 订阅全局 [`JobEvent`] 广播流。
    pub fn subscribe(&self) -> broadcast::Receiver<JobEvent> {
        self.inner.events_tx.subscribe()
    }

    /// 查询所有活跃任务与近期已结束任务快照（活跃任务在前，供切页返回恢复进度条）。
    pub fn snapshots(&self) -> Vec<JobSnapshot> {
        let reg = self.inner.registry.read().unwrap_or_else(|e| e.into_inner());
        let mut active: Vec<(u64, JobSnapshot)> = reg
            .active
            .values()
            .map(|r| (r.enqueue_seq, r.snapshot.clone()))
            .collect();
        active.sort_by(|a, b| {
            a.1.priority
                .rank()
                .cmp(&b.1.priority.rank())
                .then_with(|| a.0.cmp(&b.0))
        });
        let mut out: Vec<JobSnapshot> = active.into_iter().map(|(_, s)| s).collect();
        out.extend(reg.recent.iter().cloned());
        out
    }

    /// 仅返回当前活跃（非终态）任务快照。
    pub fn active_snapshots(&self) -> Vec<JobSnapshot> {
        let reg = self.inner.registry.read().unwrap_or_else(|e| e.into_inner());
        let mut active: Vec<(u64, JobSnapshot)> = reg
            .active
            .values()
            .map(|r| (r.enqueue_seq, r.snapshot.clone()))
            .collect();
        active.sort_by(|a, b| {
            a.1.priority
                .rank()
                .cmp(&b.1.priority.rank())
                .then_with(|| a.0.cmp(&b.0))
        });
        active.into_iter().map(|(_, s)| s).collect()
    }

    /// 按任务 ID 查询单个快照（先查活跃表，再查近期历史）。
    pub fn snapshot(&self, job_id: &str) -> Option<JobSnapshot> {
        let reg = self.inner.registry.read().unwrap_or_else(|e| e.into_inner());
        if let Some(rec) = reg.active.get(job_id) {
            return Some(rec.snapshot.clone());
        }
        reg.recent.iter().find(|s| s.id == job_id).cloned()
    }

    /// 当前活跃任务数量。
    pub fn active_count(&self) -> usize {
        self.inner
            .registry
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .active
            .len()
    }

    /// 取消单个指定任务；若任务处于活跃状态并已发出取消信号返回 `true`。
    pub fn cancel_job(&self, job_id: &str) -> bool {
        let token = {
            let reg = self.inner.registry.read().unwrap_or_else(|e| e.into_inner());
            reg.active.get(job_id).map(|r| r.cancel.clone())
        };
        if let Some(tok) = token {
            tok.cancel();
            true
        } else {
            false
        }
    }

    /// 按 `kind` 取消全部同类活跃任务，返回触发取消的数量。
    pub fn cancel_kind(&self, kind: &str) -> usize {
        let tokens: Vec<CancelToken> = {
            let reg = self.inner.registry.read().unwrap_or_else(|e| e.into_inner());
            reg.active
                .values()
                .filter(|r| r.snapshot.kind == kind)
                .map(|r| r.cancel.clone())
                .collect()
        };
        let count = tokens.len();
        for tok in tokens {
            tok.cancel();
        }
        count
    }

    /// 取消当前所有活跃任务（不关闭调度器，之后仍可提交新任务）。
    pub fn cancel_all(&self) {
        let tokens: Vec<CancelToken> = {
            let reg = self.inner.registry.read().unwrap_or_else(|e| e.into_inner());
            reg.active.values().map(|r| r.cancel.clone()).collect()
        };
        for tok in tokens {
            tok.cancel();
        }
    }

    /// 优雅停机：拒绝后续新任务、级联取消根 `CancelToken`，并等待所有活跃任务退出。
    pub async fn shutdown(&self) {
        self.inner
            .shutting_down
            .store(true, AtomicOrdering::SeqCst);
        self.inner.root_cancel.cancel();
        self.inner.policy_notify.notify_waiters();

        while self.active_count() > 0 {
            let notified = self.inner.drain_notify.notified();
            if self.active_count() == 0 {
                break;
            }
            notified.await;
        }
    }

    /// 动态更新全局空闲策略，并立即唤醒暂停中的后台任务重新评估。
    pub fn set_idle_policy(&self, idle_only: bool, threshold_secs: u64) {
        {
            let mut guard = self
                .inner
                .idle_policy
                .write()
                .unwrap_or_else(|e| e.into_inner());
            guard.idle_only = idle_only;
            guard.threshold_secs = clamp_idle_threshold_secs(threshold_secs);
        }
        self.inner.policy_notify.notify_waiters();
    }

    /// 读取当前全局空闲策略 `(idle_only, threshold_secs)`。
    pub fn idle_policy(&self) -> (bool, u64) {
        let guard = self
            .inner
            .idle_policy
            .read()
            .unwrap_or_else(|e| e.into_inner());
        (guard.idle_only, guard.threshold_secs)
    }

    /// 手动通知暂停中的任务立即重新检测空闲与磁盘水位。
    pub fn wake_paused(&self) {
        self.inner.policy_notify.notify_waiters();
    }

    /// 动态切换性能档位。
    pub fn set_perf_profile(&self, profile: PerfProfile) {
        self.inner.set_perf_profile(profile);
    }

    /// 读取当前性能档位。
    pub fn perf_profile(&self) -> PerfProfile {
        self.inner.perf_profile()
    }

    /// 读取当前磁盘水位状态。
    pub fn disk_status(&self) -> Result<DiskStatus, String> {
        self.inner.disk_provider.check_disk()
    }
}

fn now_unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::AtomicUsize;

    use tempfile::TempDir;
    use tokio::time::{sleep, timeout};

    use super::*;
    use crate::idle::AtomicIdleProvider;

    fn test_config(max_concurrent: usize, idle_only: bool) -> SchedulerConfig {
        SchedulerConfig {
            max_concurrent_jobs: max_concurrent,
            perf_profile: PerfProfile::Balanced,
            idle_only,
            idle_threshold_secs: 60,
            poll_interval_ms: 10,
            max_recent_history: 32,
            event_channel_capacity: 256,
            data_dir: None,
        }
    }

    async fn wait_for_status(sched: &JobScheduler, job_id: &str, expected: JobStatus) {
        timeout(Duration::from_secs(3), async {
            loop {
                if let Some(snap) = sched.snapshot(job_id) {
                    if snap.status == expected {
                        return;
                    }
                }
                sleep(Duration::from_millis(8)).await;
            }
        })
        .await
        .unwrap_or_else(|_| {
            panic!(
                "等待任务 {job_id} 进入状态 {expected:?} 超时，当前快照={:?}",
                sched.snapshot(job_id)
            )
        });
    }

    #[tokio::test]
    async fn priority_ordering_dispatches_highest_first() {
        let idle = Arc::new(AtomicIdleProvider::new(300_000));
        let disk = Arc::new(MockDiskProvider::new(500.0, 200.0));
        let sched = JobScheduler::with_providers(test_config(1, false), idle, disk);

        let started_order = Arc::new(Mutex::new(Vec::<String>::new()));
        let gate_tx = Arc::new(Notify::new());
        let blocker_started = Arc::new(Notify::new());

        // 先用一个占位任务占满唯一并发槽位
        let g = Arc::clone(&gate_tx);
        let bs = Arc::clone(&blocker_started);
        let blocker = sched
            .submit(
                JobSpec::new("blocker", "占位", Priority::P1Manual),
                move |_ctx| async move {
                    bs.notify_one();
                    g.notified().await;
                    Ok(())
                },
            )
            .unwrap();
        blocker_started.notified().await;

        // 依次以倒序提交 P3、P2、P1、P0
        let specs = [
            ("bg", Priority::P3Background),
            ("watch", Priority::P2Watcher),
            ("manual", Priority::P1Manual),
            ("rt", Priority::P0Realtime),
        ];
        let mut handles = Vec::new();
        for (name, prio) in specs {
            let log = Arc::clone(&started_order);
            let label = name.to_string();
            let h = sched
                .submit(JobSpec::new(name, name, prio), move |_ctx| async move {
                    log.lock().unwrap().push(label);
                    Ok(())
                })
                .unwrap();
            handles.push(h);
        }

        // 确保四个任务均已进入 PrioritySlotPool 等待队列
        sleep(Duration::from_millis(40)).await;
        gate_tx.notify_one();
        blocker.wait().await.unwrap();
        for h in handles {
            assert_eq!(h.wait().await.unwrap().status, JobStatus::Done);
        }

        let order = started_order.lock().unwrap().clone();
        assert_eq!(order, vec!["rt", "manual", "watch", "bg"]);
    }

    #[tokio::test]
    async fn exclusive_kind_prevents_duplicate_manual_scan_until_finished() {
        let idle = Arc::new(AtomicIdleProvider::new(300_000));
        let disk = Arc::new(MockDiskProvider::new(500.0, 200.0));
        let sched = JobScheduler::with_providers(test_config(2, false), idle, disk);

        let release = Arc::new(Notify::new());
        let entered = Arc::new(Notify::new());
        let r = Arc::clone(&release);
        let e = Arc::clone(&entered);

        let first = sched
            .submit(
                JobSpec::new("clip_scan", "扫描图片画面", Priority::P1Manual),
                move |_ctx| async move {
                    e.notify_one();
                    r.notified().await;
                    Ok(())
                },
            )
            .unwrap();
        entered.notified().await;

        // 重复提交同类任务应被互斥拦截
        let dup = sched.submit(
            JobSpec::new("clip_scan", "重复扫描", Priority::P1Manual),
            |_ctx| async move { Ok(()) },
        );
        match dup {
            Err(SchedulerError::DuplicateJobKind {
                kind,
                active_job_id,
            }) => {
                assert_eq!(kind, "clip_scan");
                assert_eq!(active_job_id, first.id());
            }
            other => panic!("期望 DuplicateJobKind，实际 {other:?}"),
        }

        // 关闭 exclusive 的任务允许并发叠跑
        let non_excl = sched
            .submit(
                JobSpec::new("clip_scan", "非互斥任务", Priority::P0Realtime)
                    .with_exclusive(false),
                |_ctx| async move { Ok(()) },
            )
            .unwrap();
        assert_eq!(non_excl.wait().await.unwrap().status, JobStatus::Done);

        // 第一个完成后，允许再次提交同类互斥任务
        release.notify_one();
        assert_eq!(first.wait().await.unwrap().status, JobStatus::Done);

        let second = sched
            .submit(
                JobSpec::new("clip_scan", "第二轮扫描", Priority::P1Manual),
                |_ctx| async move { Ok(()) },
            )
            .unwrap();
        assert_eq!(second.wait().await.unwrap().status, JobStatus::Done);
    }

    #[tokio::test]
    async fn p1_manual_ignores_idle_while_p2_watcher_pauses_and_yields_slot() {
        // 模拟用户正在操作电脑（idle = 0ms），且全局开启 idle_only = true，并发槽位仅 1 个
        let idle = Arc::new(AtomicIdleProvider::new(0));
        let disk = Arc::new(MockDiskProvider::new(500.0, 200.0));
        let idle_provider = Arc::clone(&idle) as Arc<dyn IdleProvider>;
        let sched = JobScheduler::with_providers(test_config(1, true), idle_provider, disk);

        // P2Watcher 必须响应 idle_only 进入 PausedIdle，并释放唯一槽位
        let watcher = sched
            .submit(
                JobSpec::new("watcher_clip", "后台增量搜图索引", Priority::P2Watcher),
                |ctx| async move {
                    ctx.report_progress(1, 2, "step1");
                    ctx.checkpoint().await?;
                    ctx.report_progress(2, 2, "step2");
                    Ok(())
                },
            )
            .unwrap();
        wait_for_status(&sched, watcher.id(), JobStatus::PausedIdle).await;
        assert!(sched.snapshot(watcher.id()).unwrap().respect_idle);

        // 铁律验证：即便调用方故意传 with_respect_idle(true)，P1Manual 仍强制 respect_idle = false，
        // 并且在用户正在动鼠标 + P2Watcher 暂停的情况下立刻抢占唯一槽位跑完！
        let manual = sched
            .submit(
                JobSpec::new("manual_clip", "手动扫描图片画面", Priority::P1Manual)
                    .with_respect_idle(true),
                |ctx| async move {
                    assert!(
                        !ctx.respect_idle(),
                        "P1Manual 铁律必须强制 respect_idle = false"
                    );
                    ctx.checkpoint().await?;
                    ctx.report_progress(10, 10, "done");
                    Ok(())
                },
            )
            .unwrap();
        let manual_snap = timeout(Duration::from_secs(2), manual.wait())
            .await
            .expect("P1Manual 绝不能因用户活跃而卡停")
            .unwrap();
        assert_eq!(manual_snap.status, JobStatus::Done);
        assert!(!manual_snap.respect_idle);

        // 此时 P2Watcher 仍在等待空闲
        assert_eq!(
            sched.snapshot(watcher.id()).unwrap().status,
            JobStatus::PausedIdle
        );

        // 模拟用户离开达到空闲阈值（120s >= 60s），P2Watcher 自动恢复并完成
        idle.set_idle_ms(120_000);
        sched.wake_paused();
        let watcher_snap = timeout(Duration::from_secs(2), watcher.wait())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(watcher_snap.status, JobStatus::Done);
    }

    #[tokio::test]
    async fn disk_critical_pauses_background_job_mid_run_and_resumes_on_recovery() {
        let idle = Arc::new(AtomicIdleProvider::new(300_000));
        // 初始磁盘充足（50 GB）
        let disk = Arc::new(MockDiskProvider::new(500.0, 50.0));
        let disk_provider = Arc::clone(&disk) as Arc<dyn DiskWatermarkProvider>;
        let sched = JobScheduler::with_providers(test_config(1, true), idle, disk_provider);

        let step1_done = Arc::new(Notify::new());
        let s1 = Arc::clone(&step1_done);
        let d_clone = Arc::clone(&disk);

        let bg = sched
            .submit(
                JobSpec::new("kb_bg", "后台文档向量化", Priority::P3Background),
                move |ctx| async move {
                    ctx.report_progress(1, 2, "已完成第 1 批");
                    // 运行中途磁盘跌破 3 GB 红线（1.2 GB）
                    d_clone.set_free_gb(500.0, 1.2);
                    s1.notify_one();
                    ctx.checkpoint().await?;
                    ctx.report_progress(2, 2, "已完成第 2 批");
                    Ok(())
                },
            )
            .unwrap();

        step1_done.notified().await;
        wait_for_status(&sched, bg.id(), JobStatus::PausedDiskLow).await;

        let paused_snap = sched.snapshot(bg.id()).unwrap();
        assert_eq!(paused_snap.status, JobStatus::PausedDiskLow);
        assert!(paused_snap.message.contains("1.20 GB"));

        // 恢复磁盘空间到 25 GB -> 自动恢复 Running 并完成
        disk.set_free_gb(500.0, 25.0);
        sched.wake_paused();
        let done_snap = timeout(Duration::from_secs(2), bg.wait())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(done_snap.status, JobStatus::Done);
        assert_eq!(done_snap.progress_pct, 100);
    }

    #[tokio::test]
    async fn single_cancel_and_graceful_shutdown_cascade() {
        let idle = Arc::new(AtomicIdleProvider::new(300_000));
        let disk = Arc::new(MockDiskProvider::new(500.0, 100.0));
        let sched = JobScheduler::with_providers(test_config(4, false), idle, disk);

        // 1. 单任务取消
        let started = Arc::new(Notify::new());
        let st = Arc::clone(&started);
        let single = sched
            .submit(
                JobSpec::new("single_job", "可取消任务", Priority::P1Manual),
                move |ctx| async move {
                    st.notify_one();
                    ctx.cancel_token().cancelled().await;
                    Err(SchedulerError::Cancelled)
                },
            )
            .unwrap();
        started.notified().await;
        assert!(sched.cancel_job(single.id()));
        assert_eq!(single.wait().await.unwrap().status, JobStatus::Cancelled);

        // 2. 全局优雅停机级联取消所有活跃任务并拒绝新提交
        let running_count = Arc::new(AtomicUsize::new(0));
        let all_started = Arc::new(Notify::new());
        let mut handles = Vec::new();
        for i in 0..3 {
            let rc = Arc::clone(&running_count);
            let notify = Arc::clone(&all_started);
            let h = sched
                .submit(
                    JobSpec::new(format!("job_{i}"), "长任务", Priority::P2Watcher),
                    move |ctx| async move {
                        if rc.fetch_add(1, AtomicOrdering::SeqCst) + 1 == 3 {
                            notify.notify_one();
                        }
                        loop {
                            ctx.checkpoint().await?;
                            sleep(Duration::from_millis(15)).await;
                        }
                    },
                )
                .unwrap();
            handles.push(h);
        }
        all_started.notified().await;

        timeout(Duration::from_secs(2), sched.shutdown())
            .await
            .expect("shutdown 应快速优雅完成");
        assert_eq!(sched.active_count(), 0);
        for h in handles {
            assert_eq!(h.wait().await.unwrap().status, JobStatus::Cancelled);
        }

        let after_shutdown = sched.submit(
            JobSpec::new("late", "停机后任务", Priority::P0Realtime),
            |_ctx| async move { Ok(()) },
        );
        assert!(matches!(after_shutdown, Err(SchedulerError::ShuttingDown)));
    }

    #[tokio::test]
    async fn event_broadcast_and_snapshot_recovery_plus_real_disk_status() {
        // 使用隔离 TempDir 校验真实 StorageDiskProvider -> fb_storage::disk_status 集成
        let dir = TempDir::new().unwrap();
        let mut cfg = test_config(2, false);
        cfg.data_dir = Some(dir.path().to_path_buf());
        let sched = JobScheduler::new(cfg);

        let real_ds = sched.disk_status().unwrap();
        assert!(real_ds.total > 0);
        assert!(matches!(real_ds.level.as_str(), "ok" | "warn" | "critical"));

        let mut rx = sched.subscribe();
        let mid_barrier = Arc::new(Notify::new());
        let continue_barrier = Arc::new(Notify::new());
        let mb = Arc::clone(&mid_barrier);
        let cb = Arc::clone(&continue_barrier);

        let handle = sched
            .submit(
                JobSpec::new("index_docs", "索引知识库文档", Priority::P1Manual),
                move |ctx| async move {
                    ctx.report_progress(3, 10, "正在解析 README.md");
                    mb.notify_one();
                    cb.notified().await;
                    ctx.report_progress(10, 10, "全部完成");
                    Ok(())
                },
            )
            .unwrap();

        mid_barrier.notified().await;
        // 模拟前端切页返回：通过 snapshots() 恢复进行中的进度条
        let snaps = sched.snapshots();
        let active = snaps.iter().find(|s| s.id == handle.id()).unwrap();
        assert_eq!(active.status, JobStatus::Running);
        assert_eq!(active.progress_done, 3);
        assert_eq!(active.progress_total, 10);
        assert_eq!(active.progress_pct, 30);
        assert_eq!(active.message, "正在解析 README.md");

        // JSON 序列化契约验证
        let json = serde_json::to_string(active).unwrap();
        let roundtrip: JobSnapshot = serde_json::from_str(&json).unwrap();
        assert_eq!(&roundtrip, active);

        continue_barrier.notify_one();
        let final_snap = handle.wait().await.unwrap();
        assert_eq!(final_snap.status, JobStatus::Done);
        assert_eq!(final_snap.progress_pct, 100);

        // 结束后仍可在 snapshots() 近期历史中查到
        let after = sched.snapshot(&final_snap.id).unwrap();
        assert_eq!(after.status, JobStatus::Done);

        // 校验广播事件序列覆盖 Enqueued -> Started -> Progress -> Completed
        let mut saw_enqueued = false;
        let mut saw_started = false;
        let mut saw_progress = false;
        let mut saw_completed = false;
        while let Ok(ev) = rx.try_recv() {
            if ev.snapshot().id != final_snap.id {
                continue;
            }
            match ev {
                JobEvent::Enqueued { .. } => saw_enqueued = true,
                JobEvent::Started { .. } => saw_started = true,
                JobEvent::Progress { .. } => saw_progress = true,
                JobEvent::Completed { .. } => saw_completed = true,
                _ => {}
            }
        }
        assert!(saw_enqueued && saw_started && saw_progress && saw_completed);

        // 性能档位动态切换与参数校验
        sched.set_perf_profile(PerfProfile::Low);
        assert_eq!(sched.perf_profile(), PerfProfile::Low);
        assert_eq!(PerfProfile::Low.params().batch_size, 6);
        assert_eq!("FAST".parse::<PerfProfile>().unwrap(), PerfProfile::Fast);
        assert_eq!(PerfProfile::Fast.params().sleep_ms, 0);
    }

    #[tokio::test]
    async fn watcher_pauses_mid_run_on_user_input_and_resumes_when_idle_only_disabled() {
        let idle = Arc::new(AtomicIdleProvider::new(120_000));
        let disk = Arc::new(MockDiskProvider::new(500.0, 100.0));
        let idle_provider = Arc::clone(&idle) as Arc<dyn IdleProvider>;
        let sched = JobScheduler::with_providers(test_config(1, true), idle_provider, disk);

        let mid = Arc::new(Notify::new());
        let mid_c = Arc::clone(&mid);
        let idle_c = Arc::clone(&idle);

        let watcher = sched
            .submit(
                JobSpec::new("watcher_mid", "增量索引", Priority::P2Watcher),
                move |ctx| async move {
                    ctx.report_progress(1, 2, "batch1");
                    // 运行中途用户开始移动鼠标
                    idle_c.set_idle_ms(0);
                    mid_c.notify_one();
                    ctx.checkpoint().await?;
                    ctx.report_progress(2, 2, "batch2");
                    Ok(())
                },
            )
            .unwrap();

        mid.notified().await;
        wait_for_status(&sched, watcher.id(), JobStatus::PausedIdle).await;

        // 动态关闭 idle_only，应立即唤醒并完成
        sched.set_idle_policy(false, 60);
        assert_eq!(sched.idle_policy(), (false, 60));
        let snap = timeout(Duration::from_secs(2), watcher.wait())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(snap.status, JobStatus::Done);
    }

    #[tokio::test]
    async fn failed_job_and_cancel_kind_release_exclusive_lock() {
        let idle = Arc::new(AtomicIdleProvider::new(300_000));
        let disk = Arc::new(MockDiskProvider::new(500.0, 100.0));
        let sched = JobScheduler::with_providers(test_config(2, false), idle, disk);
        let mut rx = sched.subscribe();

        // 1. 任务失败后广播 Failed 事件并释放同类互斥锁
        let failed = sched
            .submit(
                JobSpec::new("sync_job", "可能失败的任务", Priority::P1Manual),
                |_ctx| async move { Err(SchedulerError::TaskFailed("boom".into())) },
            )
            .unwrap();
        let failed_snap = failed.wait().await.unwrap();
        assert_eq!(failed_snap.status, JobStatus::Failed);
        assert!(failed_snap.error.as_deref().unwrap_or("").contains("boom"));

        let mut saw_failed = false;
        while let Ok(ev) = rx.try_recv() {
            if let JobEvent::Failed { snapshot, .. } = ev {
                if snapshot.id == failed_snap.id {
                    saw_failed = true;
                }
            }
        }
        assert!(saw_failed);

        // 2. 失败后可立即重提同类任务，并验证 cancel_kind 仅取消目标 kind
        let started = Arc::new(Notify::new());
        let st = Arc::clone(&started);
        let retry = sched
            .submit(
                JobSpec::new("sync_job", "重试任务", Priority::P1Manual),
                move |ctx| async move {
                    st.notify_one();
                    ctx.cancel_token().cancelled().await;
                    Err(SchedulerError::Cancelled)
                },
            )
            .unwrap();
        started.notified().await;

        let other_done = sched
            .submit(
                JobSpec::new("other_job", "无关任务", Priority::P1Manual),
                |_ctx| async move {
                    sleep(Duration::from_millis(30)).await;
                    Ok(())
                },
            )
            .unwrap();

        assert_eq!(sched.cancel_kind("sync_job"), 1);
        assert_eq!(retry.wait().await.unwrap().status, JobStatus::Cancelled);
        assert_eq!(other_done.wait().await.unwrap().status, JobStatus::Done);
    }
}
