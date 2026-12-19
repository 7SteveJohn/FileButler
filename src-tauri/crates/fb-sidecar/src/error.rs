//! Sidecar 客户端与 JSON-RPC 2.0 协议错误类型定义。
//!
//! 错误码与 `worker/rpc.py` 及 `contracts/rpc-protocol-v2.json` 保持字节级一致。

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;
use thiserror::Error;

/// 标准 JSON-RPC 2.0 错误码。
pub const ERR_PARSE: i64 = -32700;
pub const ERR_INVALID_REQUEST: i64 = -32600;
pub const ERR_METHOD_NOT_FOUND: i64 = -32601;
pub const ERR_INVALID_PARAMS: i64 = -32602;
pub const ERR_INTERNAL: i64 = -32603;

/// FileButler 应用扩展错误码（对齐 `worker/rpc.py`）。
pub const ERR_UNAUTHORIZED: i64 = -32001;
pub const ERR_CANCELLED: i64 = -32002;
pub const ERR_HANDSHAKE_FAILED: i64 = -32003;

/// 服务端返回的结构化 JSON-RPC 2.0 错误对象。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RpcError {
    pub code: i64,
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub data: Option<Value>,
}

impl RpcError {
    pub fn new(code: i64, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            data: None,
        }
    }

    pub fn with_data(code: i64, message: impl Into<String>, data: Value) -> Self {
        Self {
            code,
            message: message.into(),
            data: Some(data),
        }
    }

    pub fn is_cancelled(&self) -> bool {
        self.code == ERR_CANCELLED
    }

    pub fn is_unauthorized(&self) -> bool {
        self.code == ERR_UNAUTHORIZED
    }

    pub fn is_method_not_found(&self) -> bool {
        self.code == ERR_METHOD_NOT_FOUND
    }
}

impl fmt::Display for RpcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "JSON-RPC error {}: {}", self.code, self.message)
    }
}

impl std::error::Error for RpcError {}

/// `fb-sidecar` 统一错误枚举。
#[derive(Debug, Error)]
pub enum SidecarError {
    /// 服务端返回的业务或协议错误。
    #[error("{0}")]
    Rpc(#[from] RpcError),

    /// 命名管道断开、对端崩溃或 EOF（在途请求可安全重试）。
    #[error("sidecar pipe disconnected: {0}")]
    PipeDisconnected(String),

    /// 5 分钟窗口内崩溃重启次数超限，触发熔断保护。
    #[error("sidecar circuit breaker open ({restarts_in_window}/{max_restarts} restarts within window, retry after ~{retry_after_secs}s)")]
    CircuitOpen {
        restarts_in_window: usize,
        max_restarts: usize,
        retry_after_secs: u64,
    },

    /// 启动、连接、握手、调用或关闭超时。
    #[error("sidecar timeout: {0}")]
    Timeout(String),

    /// `$/handshake` 鉴权或协议版本校验失败。
    #[error("sidecar handshake failed: {0}")]
    HandshakeFailed(String),

    /// 拉起 Sidecar 子进程或投递 Token 失败。
    #[error("failed to spawn sidecar process: {0}")]
    SpawnFailed(String),

    /// Win32 Job Object 创建、配置或进程绑定失败。
    #[error("win32 job object error: {0}")]
    JobObject(String),

    /// Named Pipe 连接、读取或写入 I/O 失败。
    #[error("named pipe I/O error: {0}")]
    PipeIo(String),

    /// NDJSON 帧超长、非法 UTF-8 或 JSON-RPC 结构不符合契约。
    #[error("protocol error: {0}")]
    Protocol(String),

    /// 配置参数非法（如空的管道名或无效参数形态）。
    #[error("invalid sidecar configuration: {0}")]
    InvalidConfig(String),

    /// Sidecar 正在关闭，拒绝新请求。
    #[error("sidecar is shutting down")]
    ShuttingDown,
}

impl SidecarError {
    /// 返回该错误是否属于可重试的瞬态连接/进程中断故障。
    pub fn is_retryable(&self) -> bool {
        matches!(self, Self::PipeDisconnected(_))
    }

    /// 返回是否为熔断拒绝错误。
    pub fn is_circuit_open(&self) -> bool {
        matches!(self, Self::CircuitOpen { .. })
    }

    /// 便捷转换为 [`anyhow::Error`]，便于上层 Tauri 命令与集成胶水层统一返回错误上下文。
    pub fn into_anyhow(self) -> anyhow::Error {
        anyhow::Error::new(self)
    }
}
