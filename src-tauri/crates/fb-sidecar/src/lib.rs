//! FileButler v2.0.0 Python Sidecar 进程托管、Win32 Job Object 绑定与 Named Pipe JSON-RPC 2.0 客户端。
//!
//! 模块划分：
//! - [`job`]：Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) 进程树守卫；
//! - [`pipe`]：Windows Named Pipe 异步全双工连接与 NDJSON UTF-8 帧读写；
//! - [`protocol`]：JSON-RPC 2.0 控制面与业务面帧结构（对齐 `contracts/rpc-protocol-v2.json`）；
//! - [`error`]：结构化 JSON-RPC 错误码与客户端可重试/熔断错误模型；
//! - [`client`]：[`SidecarManager`] 懒启动、并发多路复用、事件广播、空闲自动回收与崩溃熔断自愈。

pub const PROTOCOL_VERSION: &str = "2.0.0";

pub mod client;
pub mod error;
pub mod job;
pub mod pipe;
pub mod protocol;

#[cfg(test)]
mod e2e_tests;

pub use client::{
    resolve_workspace_python_and_root, EventCallback, PendingCall, SidecarCommand, SidecarConfig,
    SidecarManager, SidecarStatus, DEFAULT_EVENT_CHANNEL_CAPACITY, DEFAULT_IDLE_RECYCLE_SECS,
    DEFAULT_MAX_RESTARTS_PER_5M, DEFAULT_RESTART_WINDOW_SECS, DEFAULT_SHUTDOWN_TIMEOUT_SECS,
    DEFAULT_STARTUP_TIMEOUT_SECS,
};
pub use error::{
    RpcError, SidecarError, ERR_CANCELLED, ERR_HANDSHAKE_FAILED, ERR_INTERNAL,
    ERR_INVALID_PARAMS, ERR_INVALID_REQUEST, ERR_METHOD_NOT_FOUND, ERR_PARSE, ERR_UNAUTHORIZED,
};
pub use job::{is_process_alive, JobGuard};
pub use pipe::{
    connect_named_pipe, generate_pipe_name, normalize_pipe_name, split_pipe, PipeReader,
    PipeWriter, DEFAULT_MAX_FRAME_BYTES, PIPE_PREFIX,
};
pub use protocol::{
    HandshakeResult, IncomingFrame, PingResult, ShutdownResult, SidecarEvent, SyncOutboxResult,
    WorkerReadySignal, METHOD_CANCEL, METHOD_EVENT, METHOD_HANDSHAKE, METHOD_PING, METHOD_SHUTDOWN,
    METHOD_SYNC_OUTBOX,
};
