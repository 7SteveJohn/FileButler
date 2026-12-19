//! 异步只读 Windows Named Pipe 服务端（`UsnPipeServer`）与客户端（`UsnClient`）。
//!
//! 特性：
//! - 服务端通过 `UsnDataSource` trait 抽象底层 NTFS/USN 读取，支持免管理员权限下注入 Mock 进行 100% 端到端测试；
//! - 强制启用 `reject_remote_clients(true)`，阻断远程 SMB 管道连接；
//! - 支持可选 SDDL DACL（服务以 LocalSystem 运行时允许本地 `Authenticated Users` 读写该只读协议管道）；
//! - 严格受限的行读取（`read_bounded_line`），防止恶意无换行大帧导致 OOM；
//! - 客户端在服务未安装、管道不存在、权限拒绝、超时或连接断开时统一返回 `UsnClientError::Unavailable`，
//!   便于主引擎无缝回退到免提权并行扫描。

use std::ffi::OsStr;
use std::io;
use std::mem::size_of;
use std::os::windows::ffi::OsStrExt;
use std::sync::Arc;
use std::time::{Duration, Instant};

use thiserror::Error;
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::windows::named_pipe::{ClientOptions, NamedPipeClient, NamedPipeServer, PipeMode, ServerOptions};
use tokio::sync::{mpsc, watch};
use tokio::task::JoinSet;
use tracing::{debug, warn};
use windows::core::PCWSTR;
use windows::Win32::Foundation::{
    LocalFree, BOOL, ERROR_ACCESS_DENIED, ERROR_BROKEN_PIPE, ERROR_FILE_NOT_FOUND, ERROR_NO_DATA,
    ERROR_PIPE_BUSY, ERROR_PIPE_NOT_CONNECTED, HLOCAL,
};
use windows::Win32::Security::Authorization::{
    ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
};
use windows::Win32::Security::{PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES};
use windows::Win32::System::Com::CoCreateGuid;

use crate::ntfs::{
    self, UsnDeltaResult, UsnError, VolumeProbeInfo,
};
use crate::protocol::{
    decode_request_line, decode_response_line, encode_frame, normalize_drive, ProtocolError,
    UsnEntry, UsnRequest, UsnResponse, DEFAULT_PIPE_NAME, ERR_FRAME_TOO_LARGE, ERR_INVALID_REQUEST,
    ERR_IO, MAX_FRAME_BYTES, MAX_REQUEST_BYTES, PROTOCOL_VERSION,
};

/// 仅允许 SYSTEM 全权、Administrators 全权、本地已认证用户（Authenticated Users）读写管道。
/// 配合 `reject_remote_clients(true)` 阻断远程访问。
const SERVICE_PIPE_SDDL: &str = "D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;GRGW;;;AU)";

/// 默认 MFT 流式单批条目数。
pub const DEFAULT_MFT_BATCH_SIZE: usize = 1024;

/// 默认客户端连接超时。
pub const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(2);

/// 默认客户端单次 I/O 超时。
pub const DEFAULT_IO_TIMEOUT: Duration = Duration::from_secs(30);

/// 严格只读的 USN 数据源抽象。
///
/// 生产环境使用 [`RealUsnDataSource`]；无管理员权限的测试环境可注入内存 Mock。
pub trait UsnDataSource: Send + Sync + 'static {
    /// 服务端进程是否处于提权上下文。
    fn is_elevated(&self) -> bool;

    /// 查询卷文件系统与 USN Journal 元信息。
    fn volume_info(&self, drive: &str) -> Result<VolumeProbeInfo, UsnError>;

    /// 分批流式枚举指定卷的 MFT 元数据条目。
    fn enum_mft_stream(
        &self,
        drive: &str,
        batch_size: usize,
        on_batch: &mut dyn FnMut(Vec<UsnEntry>) -> Result<(), UsnError>,
    ) -> Result<(), UsnError>;

    /// 读取指定 `journal_id` 与 `start_usn` 之后的增量 USN 变更。
    fn read_usn_since(
        &self,
        drive: &str,
        journal_id: u64,
        start_usn: i64,
    ) -> Result<UsnDeltaResult, UsnError>;
}

/// 基于真实 Win32 只读 API / IOCTL 的 [`UsnDataSource`] 实现。
#[derive(Debug, Default, Clone, Copy)]
pub struct RealUsnDataSource;

impl UsnDataSource for RealUsnDataSource {
    fn is_elevated(&self) -> bool {
        ntfs::is_process_elevated()
    }

    fn volume_info(&self, drive: &str) -> Result<VolumeProbeInfo, UsnError> {
        ntfs::probe_volume_with_journal(drive)
    }

    fn enum_mft_stream(
        &self,
        drive: &str,
        batch_size: usize,
        on_batch: &mut dyn FnMut(Vec<UsnEntry>) -> Result<(), UsnError>,
    ) -> Result<(), UsnError> {
        ntfs::enum_mft_batched(drive, batch_size, on_batch)
    }

    fn read_usn_since(
        &self,
        drive: &str,
        journal_id: u64,
        start_usn: i64,
    ) -> Result<UsnDeltaResult, UsnError> {
        ntfs::read_usn_since(drive, journal_id, start_usn)
    }
}

/// Named Pipe 服务端配置。
#[derive(Debug, Clone)]
pub struct PipeServerConfig {
    pub pipe_name: String,
    pub mft_batch_size: usize,
    /// 为 `true` 时附加 SDDL DACL，允许本地普通用户进程连接到以 LocalSystem 运行的服务端。
    pub allow_authenticated_users: bool,
}

impl Default for PipeServerConfig {
    fn default() -> Self {
        Self {
            pipe_name: DEFAULT_PIPE_NAME.to_string(),
            mft_batch_size: DEFAULT_MFT_BATCH_SIZE,
            allow_authenticated_users: false,
        }
    }
}

impl PipeServerConfig {
    /// Windows Service 生产默认配置（开启本地 Authenticated Users DACL）。
    pub fn service_default() -> Self {
        Self {
            pipe_name: DEFAULT_PIPE_NAME.to_string(),
            mft_batch_size: DEFAULT_MFT_BATCH_SIZE,
            allow_authenticated_users: true,
        }
    }

    /// 使用自定义管道名构造（适用于 `--console-test` 或随机管道端到端测试）。
    pub fn with_pipe_name(pipe_name: impl Into<String>) -> Self {
        Self {
            pipe_name: pipe_name.into(),
            ..Self::default()
        }
    }
}

/// 异步只读 Named Pipe 服务端。
pub struct UsnPipeServer {
    config: PipeServerConfig,
    source: Arc<dyn UsnDataSource>,
    initial_instance: NamedPipeServer,
}

impl UsnPipeServer {
    /// 立即创建首个监听管道实例（`first_pipe_instance = true`）。
    ///
    /// 返回 `Ok` 时管道已就绪，客户端可直接连接，无需 sleep 等待。
    pub fn bind(config: PipeServerConfig, source: Arc<dyn UsnDataSource>) -> io::Result<Self> {
        let initial_instance = create_pipe_instance(&config, true)?;
        Ok(Self {
            config,
            source,
            initial_instance,
        })
    }

    /// 返回当前监听的管道名。
    pub fn pipe_name(&self) -> &str {
        &self.config.pipe_name
    }

    /// 运行多客户端并发 accept 循环，直到 `shutdown` 变为 `true`。
    pub async fn run(self, mut shutdown: watch::Receiver<bool>) -> io::Result<()> {
        let mut current = self.initial_instance;
        let mut tasks: JoinSet<()> = JoinSet::new();

        loop {
            if *shutdown.borrow() {
                break;
            }

            tokio::select! {
                biased;
                changed = shutdown.changed() => {
                    if changed.is_err() || *shutdown.borrow() {
                        break;
                    }
                }
                accept_res = current.connect() => {
                    // 清理已完成的连接任务，避免 JoinSet 增长
                    while tasks.try_join_next().is_some() {}

                    match accept_res {
                        Ok(()) => {
                            let connected = current;
                            match create_pipe_instance(&self.config, false) {
                                Ok(next_instance) => {
                                    current = next_instance;
                                }
                                Err(err) => {
                                    warn!("failed to create next pipe instance: {err}");
                                    let _ = handle_connection(
                                        connected,
                                        Arc::clone(&self.source),
                                        self.config.mft_batch_size,
                                        shutdown.clone(),
                                    ).await;
                                    return Err(err);
                                }
                            }

                            let src = Arc::clone(&self.source);
                            let batch_size = self.config.mft_batch_size;
                            let conn_shutdown = shutdown.clone();
                            tasks.spawn(async move {
                                if let Err(err) = handle_connection(connected, src, batch_size, conn_shutdown).await {
                                    debug!("pipe client session ended: {err}");
                                }
                            });
                        }
                        Err(err) => {
                            warn!("pipe accept error: {err}");
                            current = create_pipe_instance(&self.config, false)?;
                        }
                    }
                }
            }
        }

        // 释放监听实例，并等待活跃会话在短超时内优雅退出
        drop(current);
        let drain = tokio::time::timeout(Duration::from_secs(2), async {
            while tasks.join_next().await.is_some() {}
        })
        .await;
        if drain.is_err() {
            tasks.abort_all();
            while tasks.join_next().await.is_some() {}
        }

        Ok(())
    }
}

async fn handle_connection(
    pipe: NamedPipeServer,
    source: Arc<dyn UsnDataSource>,
    mft_batch_size: usize,
    mut shutdown: watch::Receiver<bool>,
) -> io::Result<()> {
    let (read_half, mut write_half) = tokio::io::split(pipe);
    let mut reader = BufReader::with_capacity(16 * 1024, read_half);
    let mut line_buf = Vec::with_capacity(512);

    loop {
        if *shutdown.borrow() {
            break;
        }

        let read_result = tokio::select! {
            biased;
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    break;
                }
                continue;
            }
            res = read_bounded_line(&mut reader, &mut line_buf, MAX_REQUEST_BYTES) => res,
        };

        match read_result {
            Ok(0) => break, // 客户端正常关闭
            Ok(_) => {}
            Err(ReadLineError::TooLarge { limit }) => {
                let err_resp = UsnResponse::Error {
                    code: ERR_FRAME_TOO_LARGE.to_string(),
                    message: format!("request exceeds maximum size of {limit} bytes"),
                };
                let _ = write_response(&mut write_half, &err_resp).await;
                break;
            }
            Err(ReadLineError::Io(err)) => {
                if is_unavailable_io_err(&err) {
                    break;
                }
                return Err(err);
            }
        }

        let req = match decode_request_line(&line_buf) {
            Ok(req) => req,
            Err(ProtocolError::EmptyFrame) => continue,
            Err(ProtocolError::FrameTooLarge { size, limit }) => {
                write_response(
                    &mut write_half,
                    &UsnResponse::Error {
                        code: ERR_FRAME_TOO_LARGE.to_string(),
                        message: format!("frame size {size} exceeds {limit}"),
                    },
                )
                .await?;
                break;
            }
            Err(err) => {
                write_response(
                    &mut write_half,
                    &UsnResponse::Error {
                        code: ERR_INVALID_REQUEST.to_string(),
                        message: err.to_string(),
                    },
                )
                .await?;
                continue;
            }
        };

        match req {
            UsnRequest::Ping => {
                let resp = UsnResponse::Pong {
                    version: PROTOCOL_VERSION.to_string(),
                    elevated: source.is_elevated(),
                };
                write_response(&mut write_half, &resp).await?;
            }
            UsnRequest::VolumeInfo { drive } => {
                let normalized = match normalize_drive(&drive) {
                    Ok(d) => d,
                    Err(err) => {
                        write_usn_error(&mut write_half, err.into()).await?;
                        continue;
                    }
                };
                let src = Arc::clone(&source);
                let res = tokio::task::spawn_blocking(move || src.volume_info(&normalized)).await;
                match res {
                    Ok(Ok(info)) => {
                        let resp = UsnResponse::VolumeInfo {
                            drive: info.drive,
                            fs_name: info.fs_name,
                            is_ntfs: info.is_ntfs,
                            journal_id: info.journal_id,
                            next_usn: info.next_usn,
                            fallback_required: info.fallback_required,
                        };
                        write_response(&mut write_half, &resp).await?;
                    }
                    Ok(Err(err)) => write_usn_error(&mut write_half, err).await?,
                    Err(join_err) => {
                        write_response(
                            &mut write_half,
                            &UsnResponse::Error {
                                code: ERR_IO.to_string(),
                                message: format!("worker task failed: {join_err}"),
                            },
                        )
                        .await?;
                    }
                }
            }
            UsnRequest::EnumMft { drive } => {
                let normalized = match normalize_drive(&drive) {
                    Ok(d) => d,
                    Err(err) => {
                        write_usn_error(&mut write_half, err.into()).await?;
                        continue;
                    }
                };
                stream_mft_batches(&mut write_half, Arc::clone(&source), normalized, mft_batch_size)
                    .await?;
            }
            UsnRequest::ReadUsnSince {
                drive,
                journal_id,
                start_usn,
            } => {
                let normalized = match normalize_drive(&drive) {
                    Ok(d) => d,
                    Err(err) => {
                        write_usn_error(&mut write_half, err.into()).await?;
                        continue;
                    }
                };
                let src = Arc::clone(&source);
                let res = tokio::task::spawn_blocking(move || {
                    src.read_usn_since(&normalized, journal_id, start_usn)
                })
                .await;
                match res {
                    Ok(Ok(delta)) => {
                        let resp = UsnResponse::UsnDelta {
                            next_usn: delta.next_usn,
                            journal_id: delta.journal_id,
                            entries: delta.entries,
                            journal_reset: delta.journal_reset,
                        };
                        write_response(&mut write_half, &resp).await?;
                    }
                    Ok(Err(err)) => write_usn_error(&mut write_half, err).await?,
                    Err(join_err) => {
                        write_response(
                            &mut write_half,
                            &UsnResponse::Error {
                                code: ERR_IO.to_string(),
                                message: format!("worker task failed: {join_err}"),
                            },
                        )
                        .await?;
                    }
                }
            }
        }
    }

    Ok(())
}

async fn stream_mft_batches<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    source: Arc<dyn UsnDataSource>,
    drive: String,
    batch_size: usize,
) -> io::Result<()> {
    let (tx, mut rx) = mpsc::channel::<Result<Vec<UsnEntry>, UsnError>>(8);
    let worker = tokio::task::spawn_blocking(move || {
        let mut send_err = false;
        let res = source.enum_mft_stream(&drive, batch_size, &mut |batch| {
            if batch.is_empty() {
                return Ok(());
            }
            if tx.blocking_send(Ok(batch)).is_err() {
                send_err = true;
                return Err(UsnError::Io {
                    context: "pipe stream closed",
                    source: io::Error::new(io::ErrorKind::BrokenPipe, "client disconnected"),
                });
            }
            Ok(())
        });
        if let Err(err) = res {
            if !send_err {
                let _ = tx.blocking_send(Err(err));
            }
        }
    });

    // 单批次 lookahead：前 k-1 批标记 done = false，最后一批标记 done = true；若空卷则发空帧 done = true。
    let mut pending: Option<Vec<UsnEntry>> = None;
    let mut had_error = false;

    while let Some(item) = rx.recv().await {
        match item {
            Ok(batch) => {
                if let Some(prev) = pending.replace(batch) {
                    write_mft_batch_chunked(writer, prev, false).await?;
                }
            }
            Err(err) => {
                if let Some(prev) = pending.take() {
                    write_mft_batch_chunked(writer, prev, false).await?;
                }
                write_usn_error(writer, err).await?;
                had_error = true;
                break;
            }
        }
    }

    if !had_error {
        let last = pending.take().unwrap_or_default();
        write_mft_batch_chunked(writer, last, true).await?;
    }

    drop(rx);
    let _ = worker.await;
    Ok(())
}

/// 若单批序列化后超出 `MAX_FRAME_BYTES`，自动二分拆帧，保证不会因长文件名触发超限。
async fn write_mft_batch_chunked<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    entries: Vec<UsnEntry>,
    done: bool,
) -> io::Result<()> {
    let mut queue = vec![entries];
    while let Some(chunk) = queue.pop() {
        let is_last = done && queue.is_empty();
        let resp = UsnResponse::MftBatch {
            entries: chunk,
            done: is_last,
        };
        match encode_frame(&resp, MAX_FRAME_BYTES) {
            Ok(bytes) => {
                writer.write_all(&bytes).await?;
                writer.flush().await?;
            }
            Err(ProtocolError::FrameTooLarge { .. }) => {
                if let UsnResponse::MftBatch { mut entries, .. } = resp {
                    if entries.len() <= 1 {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            "single USN entry exceeds MAX_FRAME_BYTES",
                        ));
                    }
                    let mid = entries.len() / 2;
                    let right = entries.split_off(mid);
                    queue.push(right);
                    queue.push(entries);
                }
            }
            Err(err) => {
                return Err(io::Error::new(io::ErrorKind::InvalidData, err));
            }
        }
    }
    Ok(())
}

async fn write_usn_error<W: AsyncWriteExt + Unpin>(writer: &mut W, err: UsnError) -> io::Result<()> {
    write_response(
        writer,
        &UsnResponse::Error {
            code: err.error_code().to_string(),
            message: err.to_string(),
        },
    )
    .await
}

async fn write_response<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    resp: &UsnResponse,
) -> io::Result<()> {
    let bytes = encode_frame(resp, MAX_FRAME_BYTES)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    writer.write_all(&bytes).await?;
    writer.flush().await
}

struct SecurityDescriptorGuard(PSECURITY_DESCRIPTOR);

impl Drop for SecurityDescriptorGuard {
    fn drop(&mut self) {
        if !self.0 .0.is_null() {
            unsafe {
                let _ = LocalFree(HLOCAL(self.0 .0));
            }
        }
    }
}

fn create_pipe_instance(config: &PipeServerConfig, first: bool) -> io::Result<NamedPipeServer> {
    let mut opts = ServerOptions::new();
    opts.pipe_mode(PipeMode::Byte)
        .access_inbound(true)
        .access_outbound(true)
        .reject_remote_clients(true)
        .in_buffer_size(64 * 1024)
        .out_buffer_size(256 * 1024)
        .first_pipe_instance(first);

    if config.allow_authenticated_users {
        let wide_sddl: Vec<u16> = OsStr::new(SERVICE_PIPE_SDDL)
            .encode_wide()
            .chain(Some(0))
            .collect();
        let mut sd = PSECURITY_DESCRIPTOR::default();
        unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                PCWSTR(wide_sddl.as_ptr()),
                SDDL_REVISION_1,
                &mut sd,
                None,
            )
            .map_err(|e| io::Error::from_raw_os_error((e.code().0 as u32 & 0xFFFF) as i32))?;
        }
        let _sd_guard = SecurityDescriptorGuard(sd);
        let mut sa = SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: sd.0,
            bInheritHandle: BOOL(0),
        };
        unsafe {
            opts.create_with_security_attributes_raw(
                &config.pipe_name,
                (&mut sa as *mut SECURITY_ATTRIBUTES).cast(),
            )
        }
    } else {
        opts.create(&config.pipe_name)
    }
}

/// `Ping` 响应的结构化返回值。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PongInfo {
    pub version: String,
    pub elevated: bool,
}

/// 异步客户端错误类型。
///
/// 主引擎只需检测 `UsnClientError::Unavailable { .. }` 即可触发自动回退到免提权并行扫描。
#[derive(Debug, Error)]
pub enum UsnClientError {
    #[error("USN service unavailable on pipe {pipe_name}: {reason}")]
    Unavailable { pipe_name: String, reason: String },
    #[error("remote USN service error [{code}]: {message}")]
    RemoteError { code: String, message: String },
    #[error("protocol error: {0}")]
    Protocol(#[from] ProtocolError),
    #[error("USN request timed out")]
    Timeout,
    #[error("unexpected io error: {0}")]
    Io(io::Error),
}

impl UsnClientError {
    /// 是否应触发主引擎回退至免提权常规扫描。
    pub fn should_fallback(&self) -> bool {
        matches!(self, UsnClientError::Unavailable { .. } | UsnClientError::Timeout)
    }
}

/// 供主进程使用的异步只读 Named Pipe 客户端。
#[derive(Debug, Clone)]
pub struct UsnClient {
    pipe_name: String,
    connect_timeout: Duration,
    io_timeout: Duration,
}

impl Default for UsnClient {
    fn default() -> Self {
        Self::new()
    }
}

impl UsnClient {
    /// 使用默认管道 `\\.\pipe\filebutler-usn-v2` 创建客户端。
    pub fn new() -> Self {
        Self::with_pipe_name(DEFAULT_PIPE_NAME)
    }

    /// 使用自定义管道名创建客户端。
    pub fn with_pipe_name(pipe_name: impl Into<String>) -> Self {
        Self {
            pipe_name: pipe_name.into(),
            connect_timeout: DEFAULT_CONNECT_TIMEOUT,
            io_timeout: DEFAULT_IO_TIMEOUT,
        }
    }

    /// 配置连接超时与单次请求 I/O 超时。
    pub fn with_timeouts(mut self, connect_timeout: Duration, io_timeout: Duration) -> Self {
        self.connect_timeout = connect_timeout;
        self.io_timeout = io_timeout;
        self
    }

    /// 建立一个可复用的异步管道长连接；服务未装或不可达时返回 `UsnClientError::Unavailable`。
    pub async fn connect(&self) -> Result<UsnConnection, UsnClientError> {
        let deadline = Instant::now() + self.connect_timeout;
        let mut backoff = Duration::from_millis(5);

        loop {
            match ClientOptions::new().read(true).write(true).open(&self.pipe_name) {
                Ok(client) => {
                    return Ok(UsnConnection::new(
                        self.pipe_name.clone(),
                        client,
                        self.io_timeout,
                    ));
                }
                Err(err) if err.raw_os_error() == Some(ERROR_PIPE_BUSY.0 as i32) => {
                    if Instant::now() >= deadline {
                        return Err(UsnClientError::Unavailable {
                            pipe_name: self.pipe_name.clone(),
                            reason: "pipe busy timeout".to_string(),
                        });
                    }
                    tokio::time::sleep(backoff).await;
                    backoff = (backoff * 2).min(Duration::from_millis(50));
                }
                Err(err) if is_unavailable_io_err(&err) => {
                    return Err(UsnClientError::Unavailable {
                        pipe_name: self.pipe_name.clone(),
                        reason: err.to_string(),
                    });
                }
                Err(err) => return Err(UsnClientError::Io(err)),
            }
        }
    }

    /// 探活。
    pub async fn ping(&self) -> Result<PongInfo, UsnClientError> {
        let mut conn = self.connect().await?;
        conn.ping().await
    }

    /// 查询卷信息与是否需要回退。
    pub async fn volume_info(&self, drive: &str) -> Result<VolumeProbeInfo, UsnClientError> {
        let mut conn = self.connect().await?;
        conn.volume_info(drive).await
    }

    /// 流式接收指定卷的全部 MFT 元数据批次。
    pub async fn enum_mft_stream<F>(&self, drive: &str, on_batch: F) -> Result<(), UsnClientError>
    where
        F: FnMut(Vec<UsnEntry>),
    {
        let mut conn = self.connect().await?;
        conn.enum_mft_stream(drive, on_batch).await
    }

    /// 收集指定卷的全部 MFT 元数据条目。
    pub async fn enum_mft(&self, drive: &str) -> Result<Vec<UsnEntry>, UsnClientError> {
        let mut all = Vec::new();
        self.enum_mft_stream(drive, |batch| all.extend(batch)).await?;
        Ok(all)
    }

    /// 读取增量 USN 变更。
    pub async fn read_usn_since(
        &self,
        drive: &str,
        journal_id: u64,
        start_usn: i64,
    ) -> Result<UsnDeltaResult, UsnClientError> {
        let mut conn = self.connect().await?;
        conn.read_usn_since(drive, journal_id, start_usn).await
    }
}

/// 已建立的可复用 Named Pipe 客户端连接。
pub struct UsnConnection {
    pipe_name: String,
    reader: BufReader<tokio::io::ReadHalf<NamedPipeClient>>,
    writer: tokio::io::WriteHalf<NamedPipeClient>,
    io_timeout: Duration,
    line_buf: Vec<u8>,
}

impl UsnConnection {
    fn new(pipe_name: String, client: NamedPipeClient, io_timeout: Duration) -> Self {
        let (read_half, write_half) = tokio::io::split(client);
        Self {
            pipe_name,
            reader: BufReader::with_capacity(64 * 1024, read_half),
            writer: write_half,
            io_timeout,
            line_buf: Vec::with_capacity(4096),
        }
    }

    /// 发送 `Ping`。
    pub async fn ping(&mut self) -> Result<PongInfo, UsnClientError> {
        self.send_request(&UsnRequest::Ping).await?;
        match self.recv_response().await? {
            UsnResponse::Pong { version, elevated } => Ok(PongInfo { version, elevated }),
            UsnResponse::Error { code, message } => Err(UsnClientError::RemoteError { code, message }),
            other => Err(self.unexpected_response("pong", &other)),
        }
    }

    /// 发送 `VolumeInfo`。
    pub async fn volume_info(&mut self, drive: &str) -> Result<VolumeProbeInfo, UsnClientError> {
        let normalized = normalize_drive(drive)?;
        self.send_request(&UsnRequest::VolumeInfo { drive: normalized })
            .await?;
        match self.recv_response().await? {
            UsnResponse::VolumeInfo {
                drive,
                fs_name,
                is_ntfs,
                journal_id,
                next_usn,
                fallback_required,
            } => Ok(VolumeProbeInfo {
                drive,
                fs_name,
                is_ntfs,
                journal_id,
                next_usn,
                fallback_required,
            }),
            UsnResponse::Error { code, message } => Err(UsnClientError::RemoteError { code, message }),
            other => Err(self.unexpected_response("volume_info", &other)),
        }
    }

    /// 发送 `EnumMft` 并逐批回调。
    pub async fn enum_mft_stream<F>(
        &mut self,
        drive: &str,
        mut on_batch: F,
    ) -> Result<(), UsnClientError>
    where
        F: FnMut(Vec<UsnEntry>),
    {
        let normalized = normalize_drive(drive)?;
        self.send_request(&UsnRequest::EnumMft { drive: normalized })
            .await?;

        loop {
            match self.recv_response().await? {
                UsnResponse::MftBatch { entries, done } => {
                    if !entries.is_empty() {
                        on_batch(entries);
                    }
                    if done {
                        return Ok(());
                    }
                }
                UsnResponse::Error { code, message } => {
                    return Err(UsnClientError::RemoteError { code, message });
                }
                other => return Err(self.unexpected_response("mft_batch", &other)),
            }
        }
    }

    /// 发送 `ReadUsnSince`。
    pub async fn read_usn_since(
        &mut self,
        drive: &str,
        journal_id: u64,
        start_usn: i64,
    ) -> Result<UsnDeltaResult, UsnClientError> {
        let normalized = normalize_drive(drive)?;
        self.send_request(&UsnRequest::ReadUsnSince {
            drive: normalized,
            journal_id,
            start_usn,
        })
        .await?;
        match self.recv_response().await? {
            UsnResponse::UsnDelta {
                next_usn,
                journal_id,
                entries,
                journal_reset,
            } => Ok(UsnDeltaResult {
                next_usn,
                journal_id,
                entries,
                journal_reset,
            }),
            UsnResponse::Error { code, message } => Err(UsnClientError::RemoteError { code, message }),
            other => Err(self.unexpected_response("usn_delta", &other)),
        }
    }

    async fn send_request(&mut self, req: &UsnRequest) -> Result<(), UsnClientError> {
        let bytes = encode_frame(req, MAX_REQUEST_BYTES)?;
        let write_fut = async {
            self.writer.write_all(&bytes).await?;
            self.writer.flush().await
        };
        match tokio::time::timeout(self.io_timeout, write_fut).await {
            Ok(Ok(())) => Ok(()),
            Ok(Err(err)) => Err(self.map_io_err(err)),
            Err(_) => Err(UsnClientError::Timeout),
        }
    }

    async fn recv_response(&mut self) -> Result<UsnResponse, UsnClientError> {
        let read_res = tokio::time::timeout(
            self.io_timeout,
            read_bounded_line(&mut self.reader, &mut self.line_buf, MAX_FRAME_BYTES),
        )
        .await;

        match read_res {
            Ok(Ok(0)) => Err(UsnClientError::Unavailable {
                pipe_name: self.pipe_name.clone(),
                reason: "pipe closed by server (EOF)".to_string(),
            }),
            Ok(Ok(_)) => Ok(decode_response_line(&self.line_buf)?),
            Ok(Err(ReadLineError::TooLarge { limit })) => Err(UsnClientError::Protocol(
                ProtocolError::FrameTooLarge {
                    size: limit + 1,
                    limit,
                },
            )),
            Ok(Err(ReadLineError::Io(err))) => Err(self.map_io_err(err)),
            Err(_) => Err(UsnClientError::Timeout),
        }
    }

    fn map_io_err(&self, err: io::Error) -> UsnClientError {
        if is_unavailable_io_err(&err) {
            UsnClientError::Unavailable {
                pipe_name: self.pipe_name.clone(),
                reason: err.to_string(),
            }
        } else {
            UsnClientError::Io(err)
        }
    }

    fn unexpected_response(&self, expected: &str, actual: &UsnResponse) -> UsnClientError {
        UsnClientError::RemoteError {
            code: ERR_INVALID_REQUEST.to_string(),
            message: format!("expected {expected} response, got {actual:?}"),
        }
    }
}

enum ReadLineError {
    TooLarge { limit: usize },
    Io(io::Error),
}

/// 带字节上限的异步行读取，防止无 `\n` 的恶意大帧引发内存耗尽。
async fn read_bounded_line<R: AsyncBufRead + Unpin>(
    reader: &mut R,
    out: &mut Vec<u8>,
    max_bytes: usize,
) -> Result<usize, ReadLineError> {
    out.clear();
    loop {
        let available = reader.fill_buf().await.map_err(ReadLineError::Io)?;
        if available.is_empty() {
            return Ok(out.len());
        }

        if let Some(newline_pos) = available.iter().position(|&b| b == b'\n') {
            let take = newline_pos + 1;
            if out.len() + take > max_bytes {
                reader.consume(take);
                return Err(ReadLineError::TooLarge { limit: max_bytes });
            }
            out.extend_from_slice(&available[..take]);
            reader.consume(take);
            return Ok(out.len());
        }

        let len = available.len();
        if out.len() + len > max_bytes {
            reader.consume(len);
            return Err(ReadLineError::TooLarge { limit: max_bytes });
        }
        out.extend_from_slice(available);
        reader.consume(len);
    }
}

fn is_unavailable_io_err(err: &io::Error) -> bool {
    if matches!(
        err.kind(),
        io::ErrorKind::NotFound
            | io::ErrorKind::BrokenPipe
            | io::ErrorKind::ConnectionReset
            | io::ErrorKind::ConnectionAborted
            | io::ErrorKind::UnexpectedEof
            | io::ErrorKind::PermissionDenied
    ) {
        return true;
    }

    matches!(
        err.raw_os_error().map(|c| c as u32),
        Some(c)
            if c == ERROR_FILE_NOT_FOUND.0
                || c == ERROR_ACCESS_DENIED.0
                || c == ERROR_BROKEN_PIPE.0
                || c == ERROR_PIPE_BUSY.0
                || c == ERROR_NO_DATA.0
                || c == ERROR_PIPE_NOT_CONNECTED.0
    )
}

/// 生成基于 Win32 `CoCreateGuid` 的隔离随机 Named Pipe 名称（用于端到端测试）。
pub fn generate_test_pipe_name() -> String {
    let guid = unsafe { CoCreateGuid() }.expect("CoCreateGuid failed");
    let d4 = guid.data4;
    format!(
        r"\\.\pipe\filebutler-usn-test-{:08x}-{:04x}-{:04x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        guid.data1,
        guid.data2,
        guid.data3,
        d4[0],
        d4[1],
        d4[2],
        d4[3],
        d4[4],
        d4[5],
        d4[6],
        d4[7],
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    struct MockUsnDataSource {
        elevated: bool,
        mft_entries: Vec<UsnEntry>,
        current_journal_id: u64,
        first_usn: i64,
        next_usn: i64,
        delta_entries: Vec<UsnEntry>,
    }

    impl MockUsnDataSource {
        fn sample() -> Self {
            Self {
                elevated: true,
                mft_entries: vec![
                    UsnEntry {
                        file_ref: 10,
                        parent_ref: 5,
                        name: "工作区".to_string(),
                        is_dir: true,
                        attributes: 0x10,
                        reason: 0,
                        usn: 100,
                    },
                    UsnEntry {
                        file_ref: 11,
                        parent_ref: 10,
                        name: "方案.md".to_string(),
                        is_dir: false,
                        attributes: 0x20,
                        reason: 0,
                        usn: 200,
                    },
                    UsnEntry {
                        file_ref: 12,
                        parent_ref: 10,
                        name: "预算.xlsx".to_string(),
                        is_dir: false,
                        attributes: 0x20,
                        reason: 0,
                        usn: 300,
                    },
                    UsnEntry {
                        file_ref: 13,
                        parent_ref: 10,
                        name: "合同.pdf".to_string(),
                        is_dir: false,
                        attributes: 0x20,
                        reason: 0,
                        usn: 400,
                    },
                    UsnEntry {
                        file_ref: 14,
                        parent_ref: 10,
                        name: "归档.zip".to_string(),
                        is_dir: false,
                        attributes: 0x20,
                        reason: 0,
                        usn: 500,
                    },
                ],
                current_journal_id: 0xAABB_CCDD_1122_3344,
                first_usn: 100,
                next_usn: 900,
                delta_entries: vec![
                    UsnEntry {
                        file_ref: 15,
                        parent_ref: 10,
                        name: "新增报告.docx".to_string(),
                        is_dir: false,
                        attributes: 0x20,
                        reason: 0x100,
                        usn: 600,
                    },
                    UsnEntry {
                        file_ref: 12,
                        parent_ref: 10,
                        name: "预算-定稿.xlsx".to_string(),
                        is_dir: false,
                        attributes: 0x20,
                        reason: 0x2000,
                        usn: 800,
                    },
                ],
            }
        }
    }

    impl UsnDataSource for MockUsnDataSource {
        fn is_elevated(&self) -> bool {
            self.elevated
        }

        fn volume_info(&self, drive: &str) -> Result<VolumeProbeInfo, UsnError> {
            match drive {
                "C:" => Ok(VolumeProbeInfo {
                    drive: "C:".to_string(),
                    fs_name: "NTFS".to_string(),
                    is_ntfs: true,
                    journal_id: Some(self.current_journal_id),
                    next_usn: Some(self.next_usn),
                    fallback_required: false,
                }),
                "E:" => Ok(VolumeProbeInfo {
                    drive: "E:".to_string(),
                    fs_name: "exFAT".to_string(),
                    is_ntfs: false,
                    journal_id: None,
                    next_usn: None,
                    fallback_required: true,
                }),
                "D:" => Ok(VolumeProbeInfo {
                    drive: "D:".to_string(),
                    fs_name: "NTFS".to_string(),
                    is_ntfs: true,
                    journal_id: None,
                    next_usn: None,
                    fallback_required: true,
                }),
                other => Err(UsnError::VolumeNotFound {
                    drive: other.to_string(),
                    source: io::Error::new(io::ErrorKind::NotFound, "mock drive missing"),
                }),
            }
        }

        fn enum_mft_stream(
            &self,
            drive: &str,
            batch_size: usize,
            on_batch: &mut dyn FnMut(Vec<UsnEntry>) -> Result<(), UsnError>,
        ) -> Result<(), UsnError> {
            match drive {
                "C:" => {
                    for chunk in self.mft_entries.chunks(batch_size.max(1)) {
                        on_batch(chunk.to_vec())?;
                    }
                    Ok(())
                }
                "E:" => Err(UsnError::NotNtfs {
                    drive: "E:".to_string(),
                    fs_name: "exFAT".to_string(),
                }),
                "Z:" => Ok(()), // 空卷
                other => Err(UsnError::AccessDenied {
                    drive: other.to_string(),
                }),
            }
        }

        fn read_usn_since(
            &self,
            drive: &str,
            journal_id: u64,
            start_usn: i64,
        ) -> Result<UsnDeltaResult, UsnError> {
            if drive != "C:" {
                return Err(UsnError::NotNtfs {
                    drive: drive.to_string(),
                    fs_name: "exFAT".to_string(),
                });
            }
            if journal_id != self.current_journal_id || start_usn < self.first_usn {
                return Ok(UsnDeltaResult {
                    next_usn: self.next_usn,
                    journal_id: self.current_journal_id,
                    entries: Vec::new(),
                    journal_reset: true,
                });
            }
            let entries = self
                .delta_entries
                .iter()
                .filter(|e| e.usn >= start_usn)
                .cloned()
                .collect();
            Ok(UsnDeltaResult {
                next_usn: self.next_usn,
                journal_id: self.current_journal_id,
                entries,
                journal_reset: false,
            })
        }
    }

    #[tokio::test]
    async fn named_pipe_e2e_roundtrip_streaming_delta_and_fallback() {
        let pipe_name = generate_test_pipe_name();
        let mut config = PipeServerConfig::with_pipe_name(&pipe_name);
        config.mft_batch_size = 2; // 强制将 5 条拆成 3 个流式批次（2 + 2 + 1）

        let source = Arc::new(MockUsnDataSource::sample());
        let expected_journal_id = source.current_journal_id;
        let server = UsnPipeServer::bind(config, source).expect("bind random test pipe");
        let (shutdown_tx, shutdown_rx) = watch::channel(false);
        let server_task = tokio::spawn(async move { server.run(shutdown_rx).await });

        let client = UsnClient::with_pipe_name(&pipe_name)
            .with_timeouts(Duration::from_secs(2), Duration::from_secs(5));

        // 1. Ping
        let pong = client.ping().await.expect("ping failed");
        assert_eq!(pong.version, PROTOCOL_VERSION);
        assert!(pong.elevated);

        // 2. VolumeInfo（NTFS 正常 + exFAT 非 NTFS 回退 + NTFS 无权回退）
        let vol_c = client.volume_info("c:\\").await.expect("volume C");
        assert_eq!(vol_c.drive, "C:");
        assert_eq!(vol_c.fs_name, "NTFS");
        assert!(vol_c.is_ntfs);
        assert!(!vol_c.fallback_required);
        assert_eq!(vol_c.journal_id, Some(expected_journal_id));
        assert_eq!(vol_c.next_usn, Some(900));

        let vol_e = client.volume_info("E:").await.expect("volume E");
        assert_eq!(vol_e.fs_name, "exFAT");
        assert!(!vol_e.is_ntfs);
        assert!(vol_e.fallback_required);
        assert_eq!(vol_e.journal_id, None);

        let vol_d = client.volume_info("D:").await.expect("volume D");
        assert!(vol_d.is_ntfs);
        assert!(vol_d.fallback_required);

        // 3. EnumMft 多批次流式接收（5 条拆 3 批：2, 2, 1）
        let mut batch_sizes = Vec::new();
        let mut collected = Vec::new();
        client
            .enum_mft_stream("C:", |batch| {
                batch_sizes.push(batch.len());
                collected.extend(batch);
            })
            .await
            .expect("enum_mft_stream C:");
        assert_eq!(batch_sizes, vec![2, 2, 1]);
        assert_eq!(collected.len(), 5);
        assert_eq!(collected[0].name, "工作区");
        assert_eq!(collected[4].name, "归档.zip");

        // 空卷流式枚举正常完成
        let empty = client.enum_mft("Z:").await.expect("empty volume Z:");
        assert!(empty.is_empty());

        // 非 NTFS 枚举返回结构化 NOT_NTFS 错误
        let err = client.enum_mft("E:").await.unwrap_err();
        assert!(matches!(
            err,
            UsnClientError::RemoteError { ref code, .. } if code == crate::protocol::ERR_NOT_NTFS
        ));

        // 4. ReadUsnSince 正常增量与 journal_reset 检测
        let delta = client
            .read_usn_since("C:", expected_journal_id, 550)
            .await
            .expect("delta normal");
        assert!(!delta.journal_reset);
        assert_eq!(delta.next_usn, 900);
        assert_eq!(delta.entries.len(), 2);
        assert_eq!(delta.entries[0].name, "新增报告.docx");

        // 4a. Journal ID 变化 -> journal_reset = true
        let reset_by_id = client
            .read_usn_since("C:", 0xDEAD_BEEF, 550)
            .await
            .expect("delta reset by journal id");
        assert!(reset_by_id.journal_reset);
        assert!(reset_by_id.entries.is_empty());
        assert_eq!(reset_by_id.journal_id, expected_journal_id);

        // 4b. start_usn 早于 first_usn（日志环回覆盖）-> journal_reset = true
        let reset_by_usn = client
            .read_usn_since("C:", expected_journal_id, 10)
            .await
            .expect("delta reset by wrapped usn");
        assert!(reset_by_usn.journal_reset);
        assert!(reset_by_usn.entries.is_empty());

        // 5. 保持长连接期间服务端优雅停机 -> 客户端自动返回 Unavailable
        let mut live_conn = client.connect().await.expect("open persistent conn");
        assert!(live_conn.ping().await.is_ok());

        let _ = shutdown_tx.send(true);
        server_task
            .await
            .expect("server join")
            .expect("server clean shutdown");

        let disc_err = live_conn.ping().await.unwrap_err();
        assert!(
            matches!(disc_err, UsnClientError::Unavailable { .. }),
            "expected Unavailable on disconnected pipe, got {disc_err:?}"
        );
        assert!(disc_err.should_fallback());

        // 服务端关闭后重新连接也返回 Unavailable
        let reconnect_err = client.ping().await.unwrap_err();
        assert!(
            matches!(reconnect_err, UsnClientError::Unavailable { .. }),
            "expected Unavailable on closed pipe, got {reconnect_err:?}"
        );
    }

    #[tokio::test]
    async fn client_returns_unavailable_when_service_not_running() {
        let missing_pipe = generate_test_pipe_name();
        let client = UsnClient::with_pipe_name(&missing_pipe)
            .with_timeouts(Duration::from_millis(200), Duration::from_secs(1));
        let err = client.ping().await.unwrap_err();
        assert!(matches!(err, UsnClientError::Unavailable { .. }));
        assert!(err.should_fallback());
    }

    #[tokio::test]
    async fn server_rejects_non_readonly_ops_and_oversized_requests() {
        let pipe_name = generate_test_pipe_name();
        let config = PipeServerConfig::with_pipe_name(&pipe_name);
        let server =
            UsnPipeServer::bind(config, Arc::new(MockUsnDataSource::sample())).expect("bind pipe");
        let (shutdown_tx, shutdown_rx) = watch::channel(false);
        let server_task = tokio::spawn(async move { server.run(shutdown_rx).await });

        // 原始客户端尝试发送未授权写操作与非法盘符
        let raw = ClientOptions::new()
            .read(true)
            .write(true)
            .open(&pipe_name)
            .expect("open raw pipe");
        let (r, mut w) = tokio::io::split(raw);
        let mut reader = BufReader::new(r);
        let mut line = Vec::new();

        w.write_all(b"{\"op\":\"delete_file\",\"path\":\"C:\\\\secret.txt\"}\n")
            .await
            .unwrap();
        w.flush().await.unwrap();
        read_bounded_line(&mut reader, &mut line, MAX_FRAME_BYTES)
            .await
            .ok()
            .unwrap();
        let resp = decode_response_line(&line).unwrap();
        assert!(matches!(
            resp,
            UsnResponse::Error { ref code, .. } if code == ERR_INVALID_REQUEST
        ));

        // 同一连接随后发非法盘符 VolumeInfo -> 返回 INVALID_DRIVE
        w.write_all(b"{\"op\":\"volume_info\",\"drive\":\"\\\\\\\\server\\\\share\"}\n")
            .await
            .unwrap();
        w.flush().await.unwrap();
        read_bounded_line(&mut reader, &mut line, MAX_FRAME_BYTES)
            .await
            .ok()
            .unwrap();
        let resp = decode_response_line(&line).unwrap();
        assert!(matches!(
            resp,
            UsnResponse::Error { ref code, .. } if code == crate::protocol::ERR_INVALID_DRIVE
        ));

        // 超长帧 -> 返回 FRAME_TOO_LARGE 并断开保护内存
        let mut oversized = vec![b'x'; MAX_REQUEST_BYTES + 128];
        oversized.push(b'\n');
        let _ = w.write_all(&oversized).await;
        let _ = w.flush().await;
        if let Ok(n) = read_bounded_line(&mut reader, &mut line, MAX_FRAME_BYTES).await {
            if n > 0 {
                let resp = decode_response_line(&line).unwrap();
                assert!(matches!(
                    resp,
                    UsnResponse::Error { ref code, .. } if code == ERR_FRAME_TOO_LARGE
                ));
            }
        }

        let _ = shutdown_tx.send(true);
        server_task.await.unwrap().unwrap();
    }
}
