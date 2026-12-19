//! Sidecar 进程托管与并发多路复用 JSON-RPC 2.0 客户端。
//!
//! 核心能力：
//! - **懒启动**：构造 [`SidecarManager`] 时不拉起子进程，首次 `call()` / `ensure_started()` 才冷启；
//! - **安全鉴权**：生成 256-bit 密码学随机 hex Token，仅通过 stdin 管道首行投递并立即关闭 stdin，
//!   绝不出现在 CLI 参数、环境变量或日志中；随后在 Named Pipe 上完成 `$/handshake`；
//! - **进程树托管**：`CREATE_NO_WINDOW` 无黑框拉起子进程并立即绑定 [`JobGuard`]（`KILL_ON_JOB_CLOSE`）；
//! - **并发多路复用**：单连接全双工读写分离，自增 `id` 映射 `HashMap<u64, oneshot::Sender>`，
//!   同步向 `tokio::sync::broadcast` 与可选回调分发 `$/event`；
//! - **空闲自动回收**：后台监控 `last_activity` 与 `active_requests`，连续空闲超阈值且无在途请求时
//!   优雅执行 `$/shutdown("idle_recycle")`，下次调用自动透明冷启；
//! - **崩溃自愈与熔断**：非预期断连立即以可重试错误失败所有在途请求，记录 5 分钟滑窗内重启次数，
//!   超上限（默认 3 次）触发熔断并支持 [`SidecarManager::reset_circuit_breaker`]。

use crate::error::SidecarError;
use crate::job::{is_process_alive, JobGuard};
use crate::pipe::{
    connect_named_pipe, generate_pipe_name, split_pipe, PipeReader, PipeWriter,
    DEFAULT_MAX_FRAME_BYTES,
};
use crate::protocol::{
    cancel_params, parse_incoming_frame, shutdown_params, sync_outbox_params, validate_rpc_params,
    HandshakeResult, IncomingFrame, PingResult, RpcNotification, RpcRequest, ShutdownResult,
    SidecarEvent, SyncOutboxResult, WorkerReadySignal, METHOD_CANCEL, METHOD_HANDSHAKE,
    METHOD_PING, METHOD_SHUTDOWN, METHOD_SYNC_OUTBOX,
};
use crate::PROTOCOL_VERSION;
use rand::rngs::OsRng;
use rand::RngCore;
use serde::de::DeserializeOwned;
use serde_json::{json, Value};
use std::collections::{HashMap, VecDeque};
use std::fmt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock, Weak};
use std::time::{Duration, Instant};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::{broadcast, oneshot, Mutex as AsyncMutex, Notify};
use tracing::{debug, info, warn};
use windows::Win32::System::Threading::CREATE_NO_WINDOW;

/// 默认空闲回收阈值（900 秒 = 15 分钟，对齐 `contracts/rpc-protocol-v2.json`）。
pub const DEFAULT_IDLE_RECYCLE_SECS: u64 = 900;
/// 默认 5 分钟窗口内最大崩溃重启次数（对齐 `contracts/rpc-protocol-v2.json`）。
pub const DEFAULT_MAX_RESTARTS_PER_5M: usize = 3;
/// 默认熔断滑动窗口（300 秒 = 5 分钟）。
pub const DEFAULT_RESTART_WINDOW_SECS: u64 = 300;
/// 默认启动与握手超时。
pub const DEFAULT_STARTUP_TIMEOUT_SECS: u64 = 20;
/// 默认优雅停机等待超时。
pub const DEFAULT_SHUTDOWN_TIMEOUT_SECS: u64 = 5;
/// 默认事件广播通道容量。
pub const DEFAULT_EVENT_CHANNEL_CAPACITY: usize = 256;

/// 事件回调函数签名。
pub type EventCallback = Arc<dyn Fn(SidecarEvent) + Send + Sync + 'static>;

/// 256-bit 一次性会话密钥（`Debug` 脱敏，`Drop` 时内存清零）。
struct SessionToken {
    hex: String,
}

impl SessionToken {
    fn generate() -> Self {
        let mut raw = [0u8; 32];
        OsRng.fill_bytes(&mut raw);
        let hex = hex::encode(raw);
        // 立刻清除栈上原始随机字节
        for byte in &mut raw {
            unsafe {
                std::ptr::write_volatile(byte, 0);
            }
        }
        Self { hex }
    }

    fn as_str(&self) -> &str {
        &self.hex
    }
}

impl fmt::Debug for SessionToken {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<redacted-session-token>")
    }
}

impl Drop for SessionToken {
    fn drop(&mut self) {
        // SAFETY: 将 UTF-8 字符串底层字节覆写为 ASCII '0'（合法 UTF-8）并清空。
        unsafe {
            for b in self.hex.as_bytes_mut() {
                std::ptr::write_volatile(b, b'0');
            }
        }
        self.hex.clear();
    }
}

/// Sidecar 可执行命令配置（支持独立打包的 `fb-ai-worker.exe` 或 `python.exe -m worker`）。
#[derive(Debug, Clone)]
pub struct SidecarCommand {
    /// 可执行文件路径（如 `fb-ai-worker.exe` 或 `.venv\Scripts\python.exe`）。
    pub program: PathBuf,
    /// 启动程序紧随的固定参数（如 Python 模式下的 `["-m", "worker"]`）。
    pub args: Vec<String>,
}

impl SidecarCommand {
    /// 使用独立 Sidecar 可执行文件（如 `fb-ai-worker.exe`）。
    pub fn executable(program: impl Into<PathBuf>) -> Self {
        Self {
            program: program.into(),
            args: Vec::new(),
        }
    }

    /// 使用 Python 解释器以 `python -m worker` 方式启动。
    pub fn python_worker(python_exe: impl Into<PathBuf>) -> Self {
        Self {
            program: python_exe.into(),
            args: vec!["-m".into(), "worker".into()],
        }
    }

    /// 自定义可执行文件与前置参数（适合测试脚本或自定义 worker）。
    pub fn custom(program: impl Into<PathBuf>, args: Vec<String>) -> Self {
        Self {
            program: program.into(),
            args,
        }
    }
}

/// [`SidecarManager`] 配置。
#[derive(Debug, Clone)]
pub struct SidecarConfig {
    /// Sidecar 启动命令。
    pub command: SidecarCommand,
    /// 子进程工作目录（Python 模式下通常为仓库根目录）。
    pub working_dir: Option<PathBuf>,
    /// 隔离数据目录（通过 `--data-dir` 与 `$/handshake.data_dir` 同步传入）。
    pub data_dir: PathBuf,
    /// 附加环境变量（会覆盖默认注入的 `PYTHONUTF8` / `PYTHONIOENCODING`）。
    pub env: Vec<(String, String)>,
    /// 附加命令行参数（追加在 `--pipe --data-dir --token-stdin` 之后，如 `--no-api`）。
    pub extra_args: Vec<String>,
    /// 空闲回收阈值（秒）。默认 `900`；设为 `0` 禁用自动空闲回收。
    pub idle_recycle_secs: u64,
    /// 空闲巡检间隔；若为 `None` 则按 `idle_recycle_secs` 自动推导。
    pub idle_check_interval: Option<Duration>,
    /// 滑动窗口内最大崩溃重启次数（默认 `3`，超限后进入熔断态）。
    pub max_restarts_per_5m: usize,
    /// 熔断统计滑动窗口时长（默认 5 分钟）。
    pub restart_window: Duration,
    /// 子进程冷启 + 管道连接 + 握手总超时（默认 20 秒）。
    pub startup_timeout: Duration,
    /// 优雅 `$/shutdown` 等待进程退出超时（默认 5 秒，超时后通过 Job Object 强杀）。
    pub shutdown_timeout: Duration,
    /// 默认单次 RPC 请求超时（`None` 表示不强制限时，由调用方按需传参或 `$/cancel` 控制）。
    pub request_timeout: Option<Duration>,
    /// 单条 NDJSON 帧允许的最大字节数（默认 32 MiB）。
    pub max_frame_bytes: usize,
    /// `$/event` 广播通道缓冲区容量（默认 256）。
    pub event_channel_capacity: usize,
}

impl SidecarConfig {
    /// 创建带默认契约参数的 [`SidecarConfig`]。
    pub fn new(command: SidecarCommand, data_dir: impl Into<PathBuf>) -> Self {
        Self {
            command,
            working_dir: None,
            data_dir: data_dir.into(),
            env: Vec::new(),
            extra_args: Vec::new(),
            idle_recycle_secs: DEFAULT_IDLE_RECYCLE_SECS,
            idle_check_interval: None,
            max_restarts_per_5m: DEFAULT_MAX_RESTARTS_PER_5M,
            restart_window: Duration::from_secs(DEFAULT_RESTART_WINDOW_SECS),
            startup_timeout: Duration::from_secs(DEFAULT_STARTUP_TIMEOUT_SECS),
            shutdown_timeout: Duration::from_secs(DEFAULT_SHUTDOWN_TIMEOUT_SECS),
            request_timeout: None,
            max_frame_bytes: DEFAULT_MAX_FRAME_BYTES,
            event_channel_capacity: DEFAULT_EVENT_CHANNEL_CAPACITY,
        }
    }

    /// 便捷构造 Python Worker 配置（`python.exe -m worker`，自动设置工作目录）。
    pub fn python_worker(
        python_exe: impl Into<PathBuf>,
        repo_root: impl Into<PathBuf>,
        data_dir: impl Into<PathBuf>,
    ) -> Self {
        let mut cfg = Self::new(SidecarCommand::python_worker(python_exe), data_dir);
        cfg.working_dir = Some(repo_root.into());
        cfg
    }

    /// 设置工作目录。
    pub fn with_working_dir(mut self, dir: impl Into<PathBuf>) -> Self {
        self.working_dir = Some(dir.into());
        self
    }

    /// 设置空闲回收秒数（`0` 表示禁用）。
    pub fn with_idle_recycle_secs(mut self, secs: u64) -> Self {
        self.idle_recycle_secs = secs;
        self
    }

    /// 设置 5 分钟窗口最大崩溃重启次数。
    pub fn with_max_restarts_per_5m(mut self, max_restarts: usize) -> Self {
        self.max_restarts_per_5m = max_restarts;
        self
    }

    /// 追加一条环境变量。
    pub fn with_env(mut self, key: impl Into<String>, value: impl Into<String>) -> Self {
        self.env.push((key.into(), value.into()));
        self
    }

    /// 追加一条命令行参数。
    pub fn with_extra_arg(mut self, arg: impl Into<String>) -> Self {
        self.extra_args.push(arg.into());
        self
    }

    fn effective_idle_check_interval(&self) -> Duration {
        if let Some(custom) = self.idle_check_interval {
            return custom.max(Duration::from_millis(50));
        }
        if self.idle_recycle_secs == 0 {
            return Duration::from_secs(60);
        }
        let half_ms = (self.idle_recycle_secs.saturating_mul(1000)) / 4;
        Duration::from_millis(half_ms.clamp(100, 10_000))
    }
}

/// [`SidecarManager`] 当前运行状态快照（便于监控与断言）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SidecarStatus {
    pub running: bool,
    pub worker_pid: Option<u32>,
    pub launcher_pid: Option<u32>,
    pub pipe_name: Option<String>,
    pub active_requests: usize,
    pub circuit_open: bool,
    pub recent_restarts: usize,
    pub generation: u64,
}

/// 5 分钟滑动窗口熔断器。
#[derive(Debug)]
struct CircuitBreaker {
    restart_timestamps: VecDeque<Instant>,
    max_restarts: usize,
    window: Duration,
    was_crashed: bool,
    tripped: bool,
}

impl CircuitBreaker {
    fn new(max_restarts: usize, window: Duration) -> Self {
        Self {
            restart_timestamps: VecDeque::new(),
            max_restarts,
            window,
            was_crashed: false,
            tripped: false,
        }
    }

    fn prune(&mut self, now: Instant) {
        while let Some(&front) = self.restart_timestamps.front() {
            if now.saturating_duration_since(front) >= self.window {
                self.restart_timestamps.pop_front();
            } else {
                break;
            }
        }
        if self.tripped && self.restart_timestamps.len() < self.max_restarts {
            self.tripped = false;
        }
    }

    fn retry_after_secs(&self, now: Instant) -> u64 {
        if let Some(&front) = self.restart_timestamps.front() {
            let elapsed = now.saturating_duration_since(front);
            self.window
                .saturating_sub(elapsed)
                .as_secs()
                .max(1)
        } else {
            self.window.as_secs().max(1)
        }
    }

    fn mark_unexpected_disconnect(&mut self) {
        self.was_crashed = true;
    }

    /// 启动前校验并按需记录崩溃后的重启时间戳。
    /// 返回 `Ok(true)` 表示本次启动已计入 1 次崩溃恢复重启；`Ok(false)` 表示冷启动或优雅回收后的正常启动。
    fn before_start(&mut self, now: Instant) -> Result<bool, SidecarError> {
        self.prune(now);

        if self.tripped {
            return Err(SidecarError::CircuitOpen {
                restarts_in_window: self.restart_timestamps.len(),
                max_restarts: self.max_restarts,
                retry_after_secs: self.retry_after_secs(now),
            });
        }

        if self.was_crashed {
            if self.restart_timestamps.len() >= self.max_restarts {
                self.tripped = true;
                return Err(SidecarError::CircuitOpen {
                    restarts_in_window: self.restart_timestamps.len(),
                    max_restarts: self.max_restarts,
                    retry_after_secs: self.retry_after_secs(now),
                });
            }
            self.restart_timestamps.push_back(now);
            self.was_crashed = false;
            return Ok(true);
        }

        Ok(false)
    }

    /// 当启动或握手本身失败时记录故障，防止坏镜像陷入无限拉起死循环。
    fn record_startup_failure(&mut self, now: Instant, already_counted: bool) {
        self.prune(now);
        if !already_counted {
            self.restart_timestamps.push_back(now);
        }
        self.was_crashed = true;
        if self.restart_timestamps.len() >= self.max_restarts {
            self.tripped = true;
        }
    }

    fn reset(&mut self) {
        self.restart_timestamps.clear();
        self.was_crashed = false;
        self.tripped = false;
    }

    fn snapshot(&mut self, now: Instant) -> (bool, usize) {
        self.prune(now);
        (self.tripped, self.restart_timestamps.len())
    }
}

/// 单次活跃 Sidecar 进程与 Named Pipe 会话。
struct ActiveSession {
    generation: u64,
    pipe_name: String,
    launcher_pid: Option<u32>,
    worker_pid: AtomicU32,
    next_id: AtomicU64,
    writer: AsyncMutex<Option<PipeWriter>>,
    pending: Mutex<HashMap<u64, oneshot::Sender<Result<Value, SidecarError>>>>,
    active_requests: AtomicUsize,
    started_at: Instant,
    last_activity_ms: AtomicU64,
    graceful_shutdown: AtomicBool,
    closed: AtomicBool,
    closed_notify: Notify,
    child: AsyncMutex<Option<Child>>,
    job: Mutex<Option<JobGuard>>,
}

impl ActiveSession {
    fn new(
        generation: u64,
        pipe_name: String,
        launcher_pid: Option<u32>,
        writer: PipeWriter,
        child: Child,
        job: JobGuard,
    ) -> Self {
        Self {
            generation,
            pipe_name,
            launcher_pid,
            worker_pid: AtomicU32::new(0),
            next_id: AtomicU64::new(1),
            writer: AsyncMutex::new(Some(writer)),
            pending: Mutex::new(HashMap::new()),
            active_requests: AtomicUsize::new(0),
            started_at: Instant::now(),
            last_activity_ms: AtomicU64::new(0),
            graceful_shutdown: AtomicBool::new(false),
            closed: AtomicBool::new(false),
            closed_notify: Notify::new(),
            child: AsyncMutex::new(Some(child)),
            job: Mutex::new(Some(job)),
        }
    }

    fn touch_activity(&self) {
        let elapsed = self.started_at.elapsed().as_millis();
        let ms = u64::try_from(elapsed).unwrap_or(u64::MAX);
        self.last_activity_ms.store(ms, Ordering::Relaxed);
    }

    fn idle_duration(&self) -> Duration {
        let now_ms = u64::try_from(self.started_at.elapsed().as_millis()).unwrap_or(u64::MAX);
        let last_ms = self.last_activity_ms.load(Ordering::Relaxed);
        Duration::from_millis(now_ms.saturating_sub(last_ms))
    }

    fn worker_pid_opt(&self) -> Option<u32> {
        let pid = self.worker_pid.load(Ordering::Relaxed);
        if pid > 0 {
            Some(pid)
        } else {
            self.launcher_pid
        }
    }

    fn is_closed(&self) -> bool {
        self.closed.load(Ordering::Acquire)
    }

    fn is_graceful_shutdown(&self) -> bool {
        self.graceful_shutdown.load(Ordering::Acquire)
    }

    fn is_closing_or_closed(&self) -> bool {
        self.is_closed() || self.is_graceful_shutdown()
    }

    fn alloc_request_id(&self) -> u64 {
        self.next_id.fetch_add(1, Ordering::Relaxed)
    }

    fn register_pending(
        &self,
        id: u64,
    ) -> Result<oneshot::Receiver<Result<Value, SidecarError>>, SidecarError> {
        if self.is_closed() {
            return Err(SidecarError::PipeDisconnected(
                "session already closed".into(),
            ));
        }
        let (tx, rx) = oneshot::channel();
        let mut map = self
            .pending
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if self.is_closed() {
            return Err(SidecarError::PipeDisconnected(
                "session closed before request registration".into(),
            ));
        }
        map.insert(id, tx);
        Ok(rx)
    }

    fn remove_pending(&self, id: u64) -> Option<oneshot::Sender<Result<Value, SidecarError>>> {
        let mut map = self
            .pending
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        map.remove(&id)
    }

    fn fail_all_pending(&self, reason: &str, shutting_down: bool) {
        self.closed.store(true, Ordering::Release);
        let drained: Vec<_> = {
            let mut map = self
                .pending
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            map.drain().collect()
        };
        for (_id, tx) in drained {
            let err = if shutting_down {
                SidecarError::ShuttingDown
            } else {
                SidecarError::PipeDisconnected(reason.to_owned())
            };
            let _ = tx.send(Err(err));
        }
        self.closed_notify.notify_waiters();
    }

    async fn send_request_frame(
        &self,
        id: u64,
        method: &str,
        params: Option<&Value>,
    ) -> Result<(), SidecarError> {
        let req = RpcRequest::new(id, method, params);
        let mut guard = self.writer.lock().await;
        let writer = guard.as_mut().ok_or_else(|| {
            SidecarError::PipeDisconnected("pipe writer has been closed".into())
        })?;
        writer.send_json(&req).await?;
        self.touch_activity();
        Ok(())
    }

    async fn send_notification_frame(
        &self,
        method: &str,
        params: Option<&Value>,
    ) -> Result<(), SidecarError> {
        let notif = RpcNotification::new(method, params);
        let mut guard = self.writer.lock().await;
        let writer = guard.as_mut().ok_or_else(|| {
            SidecarError::PipeDisconnected("pipe writer has been closed".into())
        })?;
        writer.send_json(&notif).await?;
        self.touch_activity();
        Ok(())
    }

    async fn close_writer(&self) {
        let mut guard = self.writer.lock().await;
        let _ = guard.take();
    }

    fn close_job(&self) {
        let job = self
            .job
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        if let Some(j) = job {
            j.close();
        }
    }

    /// 内部直接发送单次请求（供 `$/handshake` 与 `$/shutdown` 使用，不经过 `active_requests` 外层逻辑）。
    async fn call_internal(
        &self,
        method: &str,
        params: Value,
        timeout: Duration,
    ) -> Result<Value, SidecarError> {
        let id = self.alloc_request_id();
        let rx = self.register_pending(id)?;
        if let Err(err) = self.send_request_frame(id, method, Some(&params)).await {
            let _ = self.remove_pending(id);
            return Err(err);
        }

        match tokio::time::timeout(timeout, rx).await {
            Ok(Ok(res)) => {
                self.touch_activity();
                res
            }
            Ok(Err(_)) => Err(SidecarError::PipeDisconnected(format!(
                "response channel closed while waiting for {method}"
            ))),
            Err(_) => {
                let _ = self.remove_pending(id);
                Err(SidecarError::Timeout(format!(
                    "timed out waiting for {method} response after {:?}",
                    timeout
                )))
            }
        }
    }
}

/// 活跃请求 RAII 守卫：确保在任何退出路径（完成、错误、超时或 Future 被 drop）都正确递减 `active_requests`
/// 并清理未完成请求的 pending 条目。
struct ActiveRequestGuard {
    session: Arc<ActiveSession>,
    request_id: Option<u64>,
}

impl ActiveRequestGuard {
    fn new(session: Arc<ActiveSession>) -> Self {
        session.active_requests.fetch_add(1, Ordering::AcqRel);
        session.touch_activity();
        Self {
            session,
            request_id: None,
        }
    }

    fn bind_request_id(&mut self, id: u64) {
        self.request_id = Some(id);
    }

    fn disarm_request_id(&mut self) {
        self.request_id = None;
    }
}

impl Drop for ActiveRequestGuard {
    fn drop(&mut self) {
        if let Some(id) = self.request_id.take() {
            let _ = self.session.remove_pending(id);
        }
        self.session.active_requests.fetch_sub(1, Ordering::AcqRel);
        self.session.touch_activity();
    }
}

/// 已发出但尚未等待完成的在途 RPC 请求句柄（支持拿到 `request_id` 后调用 [`SidecarManager::cancel`]）。
pub struct PendingCall {
    request_id: u64,
    method: String,
    rx: oneshot::Receiver<Result<Value, SidecarError>>,
    guard: ActiveRequestGuard,
    default_timeout: Option<Duration>,
}

impl PendingCall {
    /// 获取本次 JSON-RPC 请求的唯一数字 `id`（可传给 [`SidecarManager::cancel`]）。
    pub fn request_id(&self) -> u64 {
        self.request_id
    }

    /// 等待请求完成（遵循 [`SidecarConfig::request_timeout`]）。
    pub async fn wait(self) -> Result<Value, SidecarError> {
        match self.default_timeout {
            Some(dur) => self.wait_timeout(dur).await,
            None => self.wait_inner().await,
        }
    }

    /// 在指定超时内等待请求完成；超时自动清理 pending 表项并返回 [`SidecarError::Timeout`]。
    pub async fn wait_timeout(mut self, timeout: Duration) -> Result<Value, SidecarError> {
        match tokio::time::timeout(timeout, &mut self.rx).await {
            Ok(Ok(res)) => {
                self.guard.disarm_request_id();
                res
            }
            Ok(Err(_)) => {
                self.guard.disarm_request_id();
                Err(SidecarError::PipeDisconnected(format!(
                    "sidecar disconnected while waiting for {}",
                    self.method
                )))
            }
            Err(_) => Err(SidecarError::Timeout(format!(
                "RPC method {} (id={}) timed out after {:?}",
                self.method, self.request_id, timeout
            ))),
        }
    }

    async fn wait_inner(mut self) -> Result<Value, SidecarError> {
        let res = self.rx.await;
        self.guard.disarm_request_id();
        match res {
            Ok(v) => v,
            Err(_) => Err(SidecarError::PipeDisconnected(format!(
                "sidecar disconnected while waiting for {}",
                self.method
            ))),
        }
    }
}

struct ManagerInner {
    config: SidecarConfig,
    lifecycle_lock: AsyncMutex<()>,
    session: RwLock<Option<Arc<ActiveSession>>>,
    generation_seq: AtomicU64,
    breaker: Mutex<CircuitBreaker>,
    event_tx: broadcast::Sender<SidecarEvent>,
    event_callback: RwLock<Option<EventCallback>>,
}

impl Drop for ManagerInner {
    fn drop(&mut self) {
        // 兜底释放：无论是否显式调用 shutdown，只要最后一个引用释放，立刻关闭 JobGuard 杜绝僵尸进程。
        let session = self
            .session
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        if let Some(sess) = session {
            sess.graceful_shutdown.store(true, Ordering::SeqCst);
            sess.fail_all_pending("sidecar manager dropped", true);
            sess.close_job();
        }
    }
}

/// FileButler v2.0.0 Sidecar 进程与 Named Pipe JSON-RPC 2.0 管理器。
///
/// 内部由 `Arc` 支撑，可廉价 `Clone` 并在多个异步任务或 Tauri 全局状态中并发共享。
#[derive(Clone)]
pub struct SidecarManager {
    inner: Arc<ManagerInner>,
}

impl fmt::Debug for SidecarManager {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SidecarManager")
            .field("status", &self.status())
            .finish()
    }
}

impl SidecarManager {
    /// 懒创建管理器：**绝不**在构造阶段拉起子进程或创建 Named Pipe。
    pub fn new(config: SidecarConfig) -> Self {
        let cap = config.event_channel_capacity.max(16);
        let (event_tx, _) = broadcast::channel(cap);
        let breaker = CircuitBreaker::new(config.max_restarts_per_5m, config.restart_window);
        Self {
            inner: Arc::new(ManagerInner {
                config,
                lifecycle_lock: AsyncMutex::new(()),
                session: RwLock::new(None),
                generation_seq: AtomicU64::new(0),
                breaker: Mutex::new(breaker),
                event_tx,
                event_callback: RwLock::new(None),
            }),
        }
    }

    /// 获取当前配置的只读引用。
    pub fn config(&self) -> &SidecarConfig {
        &self.inner.config
    }

    /// 订阅 Sidecar 推送的 `$/event` 事件流。
    pub fn subscribe_events(&self) -> broadcast::Receiver<SidecarEvent> {
        self.inner.event_tx.subscribe()
    }

    /// 注册或清除同步事件回调（每次收到 `$/event` 时调用；回调应保持轻量不阻塞读循环）。
    pub fn set_event_callback(&self, cb: Option<EventCallback>) {
        let mut slot = self
            .inner
            .event_callback
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *slot = cb;
    }

    /// 查询当前 Sidecar 运行状态快照（不会触发懒启动）。
    pub fn status(&self) -> SidecarStatus {
        let sess_opt = self.current_session();
        let (circuit_open, recent_restarts) = {
            let mut b = self
                .inner
                .breaker
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            b.snapshot(Instant::now())
        };
        let generation = self.inner.generation_seq.load(Ordering::Acquire);

        match sess_opt {
            Some(sess) if !sess.is_closed() => SidecarStatus {
                running: true,
                worker_pid: sess.worker_pid_opt(),
                launcher_pid: sess.launcher_pid,
                pipe_name: Some(sess.pipe_name.clone()),
                active_requests: sess.active_requests.load(Ordering::Acquire),
                circuit_open,
                recent_restarts,
                generation: sess.generation,
            },
            _ => SidecarStatus {
                running: false,
                worker_pid: None,
                launcher_pid: None,
                pipe_name: None,
                active_requests: 0,
                circuit_open,
                recent_restarts,
                generation,
            },
        }
    }

    /// 返回 Sidecar 当前是否处于存活连接状态（不会触发懒启动）。
    pub fn is_running(&self) -> bool {
        self.current_session()
            .map(|s| !s.is_closed())
            .unwrap_or(false)
    }

    /// 重置 5 分钟重启窗口与熔断状态，允许立即重新拉起 Sidecar。
    pub fn reset_circuit_breaker(&self) {
        let mut b = self
            .inner
            .breaker
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        b.reset();
        info!("sidecar circuit breaker reset");
    }

    /// 确保 Sidecar 已启动并完成 `$/handshake`；若已在运行则直接返回当前会话状态。
    pub async fn ensure_started(&self) -> Result<SidecarStatus, SidecarError> {
        let _ = self.ensure_session().await?;
        Ok(self.status())
    }

    /// 发出 JSON-RPC 2.0 请求并立即返回 [`PendingCall`]（携带 `request_id`，便于并发取消）。
    ///
    /// `params` 支持 `Value::Null`（无参）、`Value::Array`（位置参数）与 `Value::Object`（关键字参数）。
    pub async fn start_call(
        &self,
        method: &str,
        params: Value,
    ) -> Result<PendingCall, SidecarError> {
        if method.is_empty() {
            return Err(SidecarError::InvalidConfig(
                "RPC method name must not be empty".into(),
            ));
        }
        validate_rpc_params(&params)?;

        // 最多重试 1 次以平滑跨越恰好在调用瞬间发生的空闲自动回收边界。
        for attempt in 0..2 {
            let session = self.ensure_session().await?;
            let mut guard = ActiveRequestGuard::new(Arc::clone(&session));

            if session.is_closing_or_closed() {
                let was_graceful = session.is_graceful_shutdown();
                drop(guard);
                if was_graceful && attempt == 0 {
                    continue;
                }
                return Err(SidecarError::PipeDisconnected(
                    "sidecar session closed before sending request".into(),
                ));
            }

            let req_id = session.alloc_request_id();
            let rx = match session.register_pending(req_id) {
                Ok(rx) => rx,
                Err(err) => {
                    let was_graceful = session.is_graceful_shutdown();
                    drop(guard);
                    if was_graceful && attempt == 0 {
                        continue;
                    }
                    return Err(err);
                }
            };
            guard.bind_request_id(req_id);

            let send_params = if params.is_null() {
                None
            } else {
                Some(&params)
            };
            if let Err(err) = session.send_request_frame(req_id, method, send_params).await {
                let was_graceful = session.is_graceful_shutdown();
                drop(guard);
                if was_graceful && attempt == 0 {
                    continue;
                }
                return Err(err);
            }

            return Ok(PendingCall {
                request_id: req_id,
                method: method.to_owned(),
                rx,
                guard,
                default_timeout: self.inner.config.request_timeout,
            });
        }

        Err(SidecarError::PipeDisconnected(
            "failed to acquire active sidecar session".into(),
        ))
    }

    /// 调用任意业务或控制 JSON-RPC 2.0 方法（自动懒启动）。
    pub async fn call(&self, method: &str, params: Value) -> Result<Value, SidecarError> {
        self.start_call(method, params).await?.wait().await
    }

    /// 带自定义超时的 JSON-RPC 2.0 调用（自动懒启动）。
    pub async fn call_with_timeout(
        &self,
        method: &str,
        params: Value,
        timeout: Duration,
    ) -> Result<Value, SidecarError> {
        self.start_call(method, params)
            .await?
            .wait_timeout(timeout)
            .await
    }

    /// 向当前运行中的 Sidecar 发送 `$/cancel` 通知（不触发懒启动）。
    pub async fn cancel(&self, request_id: u64) -> Result<(), SidecarError> {
        let Some(session) = self.current_session() else {
            return Ok(());
        };
        if session.is_closing_or_closed() {
            return Ok(());
        }
        let params = cancel_params(request_id);
        session
            .send_notification_frame(METHOD_CANCEL, Some(&params))
            .await
    }

    /// 发送 `$/ping` 健康探针（若未启动则先懒启动），返回真实 PID、RSS 与活跃任务数。
    pub async fn ping(&self) -> Result<PingResult, SidecarError> {
        let val = self.call(METHOD_PING, Value::Null).await?;
        parse_typed_result(METHOD_PING, val)
    }

    /// 仅当 Sidecar 已在运行时发送 `$/ping`（不会触发懒启动）。
    pub async fn ping_if_running(&self) -> Result<Option<PingResult>, SidecarError> {
        let Some(session) = self.current_session() else {
            return Ok(None);
        };
        if session.is_closing_or_closed() {
            return Ok(None);
        }
        let timeout = self
            .inner
            .config
            .request_timeout
            .unwrap_or(Duration::from_secs(5));
        let val = session
            .call_internal(METHOD_PING, Value::Null, timeout)
            .await?;
        Ok(Some(parse_typed_result(METHOD_PING, val)?))
    }

    /// 发送 `$/sync_outbox` 同步增量事件水位。
    pub async fn sync_outbox(&self, max_id: u64) -> Result<SyncOutboxResult, SidecarError> {
        let val = self
            .call(METHOD_SYNC_OUTBOX, sync_outbox_params(max_id))
            .await?;
        parse_typed_result(METHOD_SYNC_OUTBOX, val)
    }

    /// 优雅关闭当前运行中的 Sidecar（发送 `$/shutdown`，等待退出，超时后经 Job Object 强杀）。
    ///
    /// 若当前无运行中的 Sidecar，直接返回 `Ok(())`（不会先启动进程）。
    pub async fn shutdown(&self, reason: &str) -> Result<(), SidecarError> {
        let _life = self.inner.lifecycle_lock.lock().await;
        let session = {
            let mut slot = self
                .inner
                .session
                .write()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            slot.take()
        };

        let Some(session) = session else {
            return Ok(());
        };

        self.shutdown_session(session, reason).await;
        Ok(())
    }

    // ---------- 内部实现 ----------

    fn current_session(&self) -> Option<Arc<ActiveSession>> {
        self.inner
            .session
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone()
    }

    async fn ensure_session(&self) -> Result<Arc<ActiveSession>, SidecarError> {
        // 快路径：无锁检查当前会话是否健康存活。
        if let Some(sess) = self.current_session() {
            if !sess.is_closing_or_closed() {
                return Ok(sess);
            }
        }

        // 慢路径：串行化冷启，避免并发调用惊群拉起多个子进程。
        let _life = self.inner.lifecycle_lock.lock().await;

        if let Some(sess) = self.current_session() {
            if !sess.is_closing_or_closed() {
                return Ok(sess);
            }
            // 清理已死亡的旧会话句柄，确保释放 JobGuard。
            let stale = {
                let mut slot = self
                    .inner
                    .session
                    .write()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                slot.take()
            };
            if let Some(s) = stale {
                s.close_job();
            }
        }

        let now = Instant::now();
        let counted_as_restart = {
            let mut b = self
                .inner
                .breaker
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            b.before_start(now)?
        };

        match self.spawn_and_handshake().await {
            Ok(session) => {
                {
                    let mut slot = self
                        .inner
                        .session
                        .write()
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                    *slot = Some(Arc::clone(&session));
                }
                self.spawn_idle_monitor(Arc::clone(&session));
                Ok(session)
            }
            Err(err) => {
                let mut b = self
                    .inner
                    .breaker
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                b.record_startup_failure(Instant::now(), counted_as_restart);
                Err(err)
            }
        }
    }

    async fn spawn_and_handshake(&self) -> Result<Arc<ActiveSession>, SidecarError> {
        let cfg = &self.inner.config;
        let startup_deadline = tokio::time::Instant::now() + cfg.startup_timeout;

        tokio::fs::create_dir_all(&cfg.data_dir)
            .await
            .map_err(|e| {
                SidecarError::SpawnFailed(format!(
                    "failed to create data_dir {:?}: {e}",
                    cfg.data_dir
                ))
            })?;

        let data_dir_str = cfg.data_dir.to_string_lossy().to_string();
        let pipe_name = generate_pipe_name();
        let token = SessionToken::generate();
        let generation = self.inner.generation_seq.fetch_add(1, Ordering::AcqRel) + 1;

        let job = JobGuard::new()?;

        let mut cmd = Command::new(&cfg.command.program);
        cmd.args(&cfg.command.args)
            .arg("--pipe")
            .arg(&pipe_name)
            .arg("--data-dir")
            .arg(&data_dir_str)
            .arg("--token-stdin")
            .args(&cfg.extra_args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .env_remove("FB_WORKER_TOKEN")
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .creation_flags(CREATE_NO_WINDOW.0)
            .kill_on_drop(true);

        if let Some(ref dir) = cfg.working_dir {
            cmd.current_dir(dir);
        }
        for (k, v) in &cfg.env {
            cmd.env(k, v);
        }

        let mut child = cmd.spawn().map_err(|e| {
            SidecarError::SpawnFailed(format!(
                "unable to spawn {:?}: {e}",
                cfg.command.program
            ))
        })?;

        let launcher_pid = child.id();

        // 立刻绑定 Win32 Job Object（必须在写入 Token 之前完成，确保完整覆盖进程树）。
        if let Some(raw_handle) = child.raw_handle() {
            if let Err(err) = job.assign_raw_handle(raw_handle) {
                let _ = child.kill().await;
                return Err(err);
            }
        } else if let Some(pid) = launcher_pid {
            if let Err(err) = job.assign_pid(pid) {
                let _ = child.kill().await;
                return Err(err);
            }
        } else {
            let _ = child.kill().await;
            return Err(SidecarError::JobObject(
                "spawned child has neither raw handle nor pid".into(),
            ));
        }

        // 通过 stdin 首行投递 256-bit hex Token 并立即关闭 stdin 写端（绝不进入 CLI 参数或日志）。
        {
            let mut stdin = child.stdin.take().ok_or_else(|| {
                SidecarError::SpawnFailed("child stdin pipe unavailable".into())
            })?;
            let write_res: Result<(), std::io::Error> = async {
                stdin.write_all(token.as_str().as_bytes()).await?;
                stdin.write_all(b"\n").await?;
                stdin.flush().await?;
                stdin.shutdown().await?;
                Ok(())
            }
            .await;
            drop(stdin);
            if let Err(e) = write_res {
                job.close();
                let _ = child.kill().await;
                return Err(SidecarError::SpawnFailed(format!(
                    "failed to deliver session token via stdin: {e}"
                )));
            }
        }

        // 启动 stderr 排空与诊断缓冲任务（防子进程写满 stderr 管道死锁）。
        let stderr_tail: Arc<Mutex<VecDeque<String>>> = Arc::new(Mutex::new(VecDeque::new()));
        if let Some(stderr) = child.stderr.take() {
            let tail = Arc::clone(&stderr_tail);
            tokio::spawn(async move {
                let mut lines = BufReader::new(stderr).lines();
                while let Ok(Some(line)) = lines.next_line().await {
                    debug!(target: "fb_sidecar::stderr", "{line}");
                    let mut buf = tail.lock().unwrap_or_else(|p| p.into_inner());
                    if buf.len() >= 24 {
                        buf.pop_front();
                    }
                    buf.push_back(line);
                }
            });
        }

        // 启动 stdout 排空任务，捕获 `worker/__main__.py` 的就绪信号或早期退出 EOF。
        let (early_eof_tx, mut early_eof_rx) = oneshot::channel::<Option<WorkerReadySignal>>();
        if let Some(stdout) = child.stdout.take() {
            tokio::spawn(async move {
                let mut lines = BufReader::new(stdout).lines();
                let mut early_tx = Some(early_eof_tx);
                while let Ok(Some(line)) = lines.next_line().await {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    if let Ok(sig) = serde_json::from_str::<WorkerReadySignal>(trimmed) {
                        if sig.ready {
                            debug!(
                                target: "fb_sidecar::stdout",
                                pid = sig.pid,
                                security_applied = sig.security_applied,
                                "worker reported ready signal"
                            );
                            if let Some(tx) = early_tx.take() {
                                let _ = tx.send(Some(sig));
                            }
                            continue;
                        }
                    }
                    debug!(target: "fb_sidecar::stdout", "{trimmed}");
                }
                if let Some(tx) = early_tx.take() {
                    let _ = tx.send(None);
                }
            });
        } else {
            let _ = early_eof_tx.send(None);
        }

        // 等待 Named Pipe 可连接；若子进程在就绪前即退出则提前中止等待并返回 stderr 诊断。
        let connect_timeout = startup_deadline.saturating_duration_since(tokio::time::Instant::now());
        let pipe_client = {
            let connect_fut = connect_named_pipe(&pipe_name, connect_timeout);
            tokio::pin!(connect_fut);
            let mut ready_seen = false;
            loop {
                tokio::select! {
                    res = &mut connect_fut => {
                        match res {
                            Ok(client) => break client,
                            Err(err) => {
                                job.close();
                                let _ = child.kill().await;
                                let diag = collect_stderr_tail(&stderr_tail);
                                return Err(append_stderr_diag(err, &diag));
                            }
                        }
                    }
                    sig_res = &mut early_eof_rx, if !ready_seen => {
                        ready_seen = true;
                        if matches!(sig_res, Ok(None) | Err(_)) {
                            // 给子进程极短时间退出以便拿到 exit status 与最后一行 stderr
                            tokio::time::sleep(Duration::from_millis(50)).await;
                            if let Ok(Some(status)) = child.try_wait() {
                                job.close();
                                let diag = collect_stderr_tail(&stderr_tail);
                                return Err(SidecarError::SpawnFailed(format!(
                                    "sidecar exited prematurely with {status} before opening pipe{diag}"
                                )));
                            }
                        }
                    }
                }
            }
        };

        let (reader, writer) = split_pipe(pipe_client, cfg.max_frame_bytes);
        let session = Arc::new(ActiveSession::new(
            generation,
            pipe_name.clone(),
            launcher_pid,
            writer,
            child,
            job,
        ));

        // 启动全双工读循环（在 `$/handshake` 之前就绪，以便接收握手响应）。
        let reader_session = Arc::clone(&session);
        let manager_weak = Arc::downgrade(&self.inner);
        tokio::spawn(async move {
            run_reader_loop(reader_session, reader, manager_weak).await;
        });

        // 执行 `$/handshake` 鉴权握手。
        let hs_timeout = startup_deadline
            .saturating_duration_since(tokio::time::Instant::now())
            .max(Duration::from_secs(2));
        let hs_params = json!({
            "token": token.as_str(),
            "data_dir": data_dir_str,
            "protocol_version": PROTOCOL_VERSION,
        });

        let hs_val = match session
            .call_internal(METHOD_HANDSHAKE, hs_params, hs_timeout)
            .await
        {
            Ok(v) => v,
            Err(err) => {
                // Token 在离开作用域时自动内存清零；强杀未认证成功的子进程。
                session.graceful_shutdown.store(true, Ordering::SeqCst);
                session.close_writer().await;
                session.close_job();
                session.fail_all_pending("handshake failed", true);
                let diag = collect_stderr_tail(&stderr_tail);
                return Err(SidecarError::HandshakeFailed(format!("{err}{diag}")));
            }
        };

        // 握手完成后立即显式销毁并清零 Token。
        drop(token);

        let hs_result: HandshakeResult =
            match parse_typed_result::<HandshakeResult>(METHOD_HANDSHAKE, hs_val) {
            Ok(r) if r.ok => r,
            Ok(r) => {
                session.graceful_shutdown.store(true, Ordering::SeqCst);
                session.close_writer().await;
                session.close_job();
                session.fail_all_pending("handshake rejected", true);
                return Err(SidecarError::HandshakeFailed(format!(
                    "worker rejected handshake (ok=false, version={})",
                    r.version
                )));
            }
            Err(err) => {
                session.graceful_shutdown.store(true, Ordering::SeqCst);
                session.close_writer().await;
                session.close_job();
                session.fail_all_pending("invalid handshake result", true);
                return Err(SidecarError::HandshakeFailed(err.to_string()));
            }
        };

        session.worker_pid.store(hs_result.pid, Ordering::Release);
        // 若 `.venv\Scripts\python.exe` stub 启动了不同 PID 的真实解释器，也确保其归属 Job Object
        // （正常已由内核自动继承，若因环境差异尚未纳入则补绑定，已纳入时 Windows 返回 ERROR_ACCESS_DENIED 可安全忽略）。
        if Some(hs_result.pid) != launcher_pid {
            let job_guard = session
                .job
                .lock()
                .unwrap_or_else(|p| p.into_inner());
            if let Some(ref j) = *job_guard {
                let _ = j.assign_pid(hs_result.pid);
            }
        }

        session.touch_activity();
        info!(
            generation,
            worker_pid = hs_result.pid,
            protocol = %hs_result.version,
            pipe = %pipe_name,
            "sidecar started and authenticated"
        );

        Ok(session)
    }

    fn spawn_idle_monitor(&self, session: Arc<ActiveSession>) {
        let idle_secs = self.inner.config.idle_recycle_secs;
        if idle_secs == 0 {
            return;
        }
        let idle_limit = Duration::from_secs(idle_secs);
        let interval = self.inner.config.effective_idle_check_interval();
        let manager_weak = Arc::downgrade(&self.inner);
        let generation = session.generation;

        tokio::spawn(async move {
            loop {
                tokio::select! {
                    _ = tokio::time::sleep(interval) => {}
                    _ = session.closed_notify.notified() => {
                        break;
                    }
                }

                if session.is_closing_or_closed() {
                    break;
                }

                if session.active_requests.load(Ordering::Acquire) == 0
                    && session.idle_duration() >= idle_limit
                {
                    let Some(inner) = manager_weak.upgrade() else {
                        break;
                    };
                    let mgr = SidecarManager { inner };
                    if mgr.try_idle_recycle(generation, idle_limit).await {
                        break;
                    }
                }
            }
        });
    }

    /// 双检后执行空闲自动回收；返回 `true` 表示该 generation 会话已终止或已被替换。
    async fn try_idle_recycle(&self, expected_generation: u64, idle_limit: Duration) -> bool {
        let _life = self.inner.lifecycle_lock.lock().await;
        let current = self.current_session();
        let Some(sess) = current else {
            return true;
        };
        if sess.generation != expected_generation {
            return true;
        }
        if sess.is_closing_or_closed() {
            return true;
        }
        if sess.active_requests.load(Ordering::Acquire) > 0 || sess.idle_duration() < idle_limit {
            return false;
        }

        // 先设置 graceful_shutdown 并从当前槽摘除，阻止新请求继续打向该会话。
        sess.graceful_shutdown.store(true, Ordering::SeqCst);
        {
            let mut slot = self
                .inner
                .session
                .write()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if slot
                .as_ref()
                .map(|s| s.generation == expected_generation)
                .unwrap_or(false)
            {
                slot.take();
            }
        }

        info!(
            generation = expected_generation,
            idle_secs = sess.idle_duration().as_secs(),
            "recycling idle sidecar"
        );
        self.shutdown_session(sess, "idle_recycle").await;
        true
    }

    async fn shutdown_session(&self, session: Arc<ActiveSession>, reason: &str) {
        session.graceful_shutdown.store(true, Ordering::SeqCst);
        let shutdown_timeout = self.inner.config.shutdown_timeout;

        // 1. 若连接仍开启，先发送优雅 `$/shutdown` 并等待简短确认。
        if !session.is_closed() {
            let rpc_timeout = shutdown_timeout.min(Duration::from_secs(2));
            let res = session
                .call_internal(METHOD_SHUTDOWN, shutdown_params(reason), rpc_timeout)
                .await;
            match res {
                Ok(v) => {
                    let parsed: Result<ShutdownResult, _> = parse_typed_result(METHOD_SHUTDOWN, v);
                    debug!(
                        generation = session.generation,
                        reason,
                        ack = ?parsed,
                        "received $/shutdown acknowledgment"
                    );
                }
                Err(err) => {
                    debug!(
                        generation = session.generation,
                        reason,
                        error = %err,
                        "$/shutdown ack skipped or pipe already closed"
                    );
                }
            }
        }

        // 2. 释放管道写端并失败任何残留等待者。
        session.close_writer().await;
        session.fail_all_pending("sidecar shutting down", true);

        // 3. 等待子进程在 `shutdown_timeout` 内自然退出；超时则由 JobGuard 强杀。
        let deadline = tokio::time::Instant::now() + shutdown_timeout;
        let mut child_opt = session.child.lock().await.take();
        if let Some(mut child) = child_opt.take() {
            let wait_dur = deadline.saturating_duration_since(tokio::time::Instant::now());
            match tokio::time::timeout(wait_dur, child.wait()).await {
                Ok(Ok(status)) => {
                    debug!(
                        generation = session.generation,
                        %status,
                        "sidecar child process exited cleanly"
                    );
                }
                Ok(Err(e)) => {
                    warn!(
                        generation = session.generation,
                        error = %e,
                        "error waiting for sidecar child exit; forcing termination"
                    );
                    session.close_job();
                    let _ = child.kill().await;
                    let _ = child.wait().await;
                }
                Err(_) => {
                    warn!(
                        generation = session.generation,
                        reason,
                        "sidecar did not exit within shutdown timeout; terminating via Job Object"
                    );
                    session.close_job();
                    let _ = child.kill().await;
                    let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
                }
            }
        }

        // 4. 若实际 worker PID 与 launcher PID 不同（如 venvlauncher），确认真实 worker PID 已退出。
        if let Some(wpid) = session.worker_pid_opt() {
            while is_process_alive(wpid) && tokio::time::Instant::now() < deadline {
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
            if is_process_alive(wpid) {
                warn!(
                    generation = session.generation,
                    worker_pid = wpid,
                    "worker descendant still alive after shutdown timeout; closing Job Object"
                );
                session.close_job();
                // 给内核极短时间完成 Job 终止收尾
                let kill_deadline = tokio::time::Instant::now() + Duration::from_secs(2);
                while is_process_alive(wpid) && tokio::time::Instant::now() < kill_deadline {
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            }
        }

        // 5. 最终始终关闭 Job Object 句柄，彻底清理任何孤儿后代进程并回收内核句柄。
        session.close_job();
    }
}

/// 单连接全双工读循环：持续接收响应帧与 `$/event` 推送，断连时统一触发失败回传与崩溃登记。
async fn run_reader_loop(
    session: Arc<ActiveSession>,
    mut reader: PipeReader,
    manager_weak: Weak<ManagerInner>,
) {
    let disconnect_reason = loop {
        match reader.recv_value().await {
            Ok(Some(val)) => {
                session.touch_activity();
                match parse_incoming_frame(val) {
                    Ok(IncomingFrame::Response { id, result }) => {
                        if let Some(tx) = session.remove_pending(id) {
                            let _ = tx.send(Ok(result));
                        } else {
                            debug!(
                                generation = session.generation,
                                id,
                                "ignoring response for unknown or timed-out request id"
                            );
                        }
                    }
                    Ok(IncomingFrame::ErrorResponse { id: Some(id), error }) => {
                        if let Some(tx) = session.remove_pending(id) {
                            let _ = tx.send(Err(SidecarError::Rpc(error)));
                        } else {
                            debug!(
                                generation = session.generation,
                                id,
                                error = %error,
                                "ignoring error response for unknown or timed-out request id"
                            );
                        }
                    }
                    Ok(IncomingFrame::ErrorResponse { id: None, error }) => {
                        warn!(
                            generation = session.generation,
                            error = %error,
                            "received unattributed JSON-RPC error frame"
                        );
                    }
                    Ok(IncomingFrame::Event(event)) => {
                        if let Some(inner) = manager_weak.upgrade() {
                            let _ = inner.event_tx.send(event.clone());
                            let cb = inner
                                .event_callback
                                .read()
                                .unwrap_or_else(|p| p.into_inner())
                                .clone();
                            if let Some(cb) = cb {
                                cb(event);
                            }
                        }
                    }
                    Ok(IncomingFrame::Notification { method, .. }) => {
                        debug!(
                            generation = session.generation,
                            method = %method,
                            "ignoring non-event notification from sidecar"
                        );
                    }
                    Err(err) => {
                        warn!(
                            generation = session.generation,
                            error = %err,
                            "malformed JSON-RPC frame from sidecar"
                        );
                    }
                }
            }
            Ok(None) => break "named pipe closed by peer (EOF)".to_owned(),
            Err(SidecarError::Protocol(msg)) => {
                warn!(
                    generation = session.generation,
                    error = %msg,
                    "protocol decode error on sidecar pipe"
                );
                continue;
            }
            Err(err) => break err.to_string(),
        }
    };

    let graceful = session.is_graceful_shutdown();
    session.fail_all_pending(&disconnect_reason, graceful);

    if let Some(inner) = manager_weak.upgrade() {
        // 仅清理仍指向本 generation 的会话槽，避免误删已经新建的下一代会话。
        let removed = {
            let mut slot = inner
                .session
                .write()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if slot
                .as_ref()
                .map(|s| s.generation == session.generation)
                .unwrap_or(false)
            {
                slot.take()
            } else {
                None
            }
        };

        if !graceful {
            warn!(
                generation = session.generation,
                reason = %disconnect_reason,
                "sidecar disconnected unexpectedly; marking for self-healing restart"
            );
            {
                let mut breaker = inner
                    .breaker
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                breaker.mark_unexpected_disconnect();
            }
            // 关闭旧会话的 Job Object，确保异常断连的残留进程被彻底清理。
            if let Some(old) = removed {
                old.close_job();
            } else {
                session.close_job();
            }
        }
    }
}

fn parse_typed_result<T: DeserializeOwned>(method: &str, value: Value) -> Result<T, SidecarError> {
    serde_json::from_value(value).map_err(|e| {
        SidecarError::Protocol(format!("failed to decode {method} result payload: {e}"))
    })
}

fn collect_stderr_tail(buf: &Arc<Mutex<VecDeque<String>>>) -> String {
    let lines: Vec<String> = buf
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .iter()
        .cloned()
        .collect();
    if lines.is_empty() {
        String::new()
    } else {
        format!("; stderr tail: {}", lines.join(" | "))
    }
}

fn append_stderr_diag(err: SidecarError, diag: &str) -> SidecarError {
    if diag.is_empty() {
        return err;
    }
    match err {
        SidecarError::Timeout(msg) => SidecarError::Timeout(format!("{msg}{diag}")),
        SidecarError::PipeIo(msg) => SidecarError::PipeIo(format!("{msg}{diag}")),
        SidecarError::SpawnFailed(msg) => SidecarError::SpawnFailed(format!("{msg}{diag}")),
        other => other,
    }
}

/// 按当前 crate 路径推导工作区根目录与 `.venv\Scripts\python.exe`（支持常规仓库与 git worktree）。
pub fn resolve_workspace_python_and_root(manifest_dir: &Path) -> Option<(PathBuf, PathBuf)> {
    // 从任意 workspace crate 目录向上查找包含 `worker/__main__.py` 的仓库根
    let repo_root = manifest_dir
        .ancestors()
        .find(|p| p.join("worker").join("__main__.py").is_file())?
        .to_path_buf();
    let venv_python = repo_root.join(".venv").join("Scripts").join("python.exe");
    if venv_python.is_file() {
        return Some((venv_python, repo_root));
    }

    // 若当前位于 git worktree，`.git` 文件包含 `gitdir: <main_repo>/.git/worktrees/<name>`
    let dot_git = repo_root.join(".git");
    if dot_git.is_file() {
        if let Ok(content) = std::fs::read_to_string(&dot_git) {
            if let Some(gitdir_raw) = content
                .lines()
                .find_map(|line| line.trim().strip_prefix("gitdir:"))
            {
                let gitdir = PathBuf::from(gitdir_raw.trim());
                let abs_gitdir = if gitdir.is_absolute() {
                    gitdir
                } else {
                    repo_root.join(gitdir)
                };
                // `<main_repo>/.git/worktrees/<name>` -> 上溯 3 级得到 `<main_repo>`
                if let Some(main_repo) = abs_gitdir
                    .parent()
                    .and_then(|p| p.parent())
                    .and_then(|p| p.parent())
                {
                    let main_venv = main_repo.join(".venv").join("Scripts").join("python.exe");
                    if main_venv.is_file() {
                        return Some((main_venv, repo_root));
                    }
                }
            }
        }
    }

    // 兜底：环境变量显式指定的解释器（禁止硬编码本机路径）
    if let Ok(env_py) = std::env::var("FB_PYTHON_EXE") {
        let p = PathBuf::from(env_py.trim());
        if p.is_file() {
            return Some((p, repo_root));
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn circuit_breaker_tracks_5m_window_and_resets() {
        let mut cb = CircuitBreaker::new(3, Duration::from_secs(300));
        let t0 = Instant::now();

        // 首次冷启动不计入重启次数
        assert!(!cb.before_start(t0).unwrap());

        // 崩溃 1 -> 允许重启 #1
        cb.mark_unexpected_disconnect();
        assert!(cb.before_start(t0 + Duration::from_secs(10)).unwrap());

        // 崩溃 2 -> 允许重启 #2
        cb.mark_unexpected_disconnect();
        assert!(cb.before_start(t0 + Duration::from_secs(20)).unwrap());

        // 崩溃 3 -> 允许重启 #3
        cb.mark_unexpected_disconnect();
        assert!(cb.before_start(t0 + Duration::from_secs(30)).unwrap());

        // 崩溃 4（窗口内已满 3 次重启）-> 熔断！
        cb.mark_unexpected_disconnect();
        let err = cb.before_start(t0 + Duration::from_secs(40)).unwrap_err();
        assert!(err.is_circuit_open(), "expected CircuitOpen, got {err:?}");

        // 滑窗未过期仍保持熔断
        assert!(cb.before_start(t0 + Duration::from_secs(100)).is_err());

        // 显式 reset 后立即恢复
        cb.reset();
        assert!(!cb.before_start(t0 + Duration::from_secs(101)).unwrap());

        // 再次打满 3 次并验证超过 300s 窗口后自动恢复
        for i in 1..=3 {
            cb.mark_unexpected_disconnect();
            assert!(cb
                .before_start(t0 + Duration::from_secs(110 + i * 5))
                .is_ok());
        }
        cb.mark_unexpected_disconnect();
        assert!(cb.before_start(t0 + Duration::from_secs(130)).is_err());
        assert!(cb.before_start(t0 + Duration::from_secs(430)).is_ok());
    }

    #[test]
    fn session_token_is_256_bit_hex_and_redacted_in_debug() {
        let tok = SessionToken::generate();
        assert_eq!(tok.as_str().len(), 64);
        assert!(tok.as_str().chars().all(|c| c.is_ascii_hexdigit()));
        let dbg = format!("{tok:?}");
        assert!(!dbg.contains(tok.as_str()));
        assert!(dbg.contains("redacted"));
    }
}
