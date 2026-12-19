//! JSON-RPC 2.0 协议模型与控制面类型定义。
//!
//! 严格对齐 `contracts/rpc-protocol-v2.json` 与 `worker/rpc.py`：
//! - 请求帧：`{"jsonrpc":"2.0","id":<u64>,"method":<str>,"params":<optional>}`
//! - 通知帧：`{"jsonrpc":"2.0","method":<str>,"params":<optional>}`（无 `id` 字段）
//! - 响应帧：`{"jsonrpc":"2.0","id":<u64>,"result":<any>}` 或 `{"jsonrpc":"2.0","id":<u64|null>,"error":{...}}`
//! - 推送事件：`{"jsonrpc":"2.0","method":"$/event","params":{"name":<str>,"payload":<any>}}`

use crate::error::{RpcError, SidecarError};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

/// 控制面 JSON-RPC 方法常量。
pub const METHOD_HANDSHAKE: &str = "$/handshake";
pub const METHOD_PING: &str = "$/ping";
pub const METHOD_CANCEL: &str = "$/cancel";
pub const METHOD_EVENT: &str = "$/event";
pub const METHOD_SYNC_OUTBOX: &str = "$/sync_outbox";
pub const METHOD_SHUTDOWN: &str = "$/shutdown";

/// 出站 JSON-RPC 2.0 请求帧（带请求 `id`）。
#[derive(Debug, Serialize)]
pub struct RpcRequest<'a> {
    pub jsonrpc: &'static str,
    pub id: u64,
    pub method: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub params: Option<&'a Value>,
}

impl<'a> RpcRequest<'a> {
    pub fn new(id: u64, method: &'a str, params: Option<&'a Value>) -> Self {
        let params = match params {
            Some(Value::Null) | None => None,
            other => other,
        };
        Self {
            jsonrpc: "2.0",
            id,
            method,
            params,
        }
    }
}

/// 出站 JSON-RPC 2.0 通知帧（严格省略 `id` 字段）。
#[derive(Debug, Serialize)]
pub struct RpcNotification<'a> {
    pub jsonrpc: &'static str,
    pub method: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub params: Option<&'a Value>,
}

impl<'a> RpcNotification<'a> {
    pub fn new(method: &'a str, params: Option<&'a Value>) -> Self {
        let params = match params {
            Some(Value::Null) | None => None,
            other => other,
        };
        Self {
            jsonrpc: "2.0",
            method,
            params,
        }
    }
}

/// Sidecar 主动向宿主推送的事件负载（对应 `$/event`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SidecarEvent {
    pub name: String,
    #[serde(default)]
    pub payload: Value,
}

/// `$/handshake` 响应结构。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HandshakeResult {
    pub ok: bool,
    pub pid: u32,
    pub version: String,
}

/// `$/ping` 响应结构（兼容契约字段与 `worker/rpc.py` 返回的 `pid` 字段）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PingResult {
    pub ok: bool,
    #[serde(default)]
    pub pid: Option<u32>,
    #[serde(default)]
    pub rss_mb: f64,
    #[serde(default)]
    pub active_jobs: u64,
}

/// `$/sync_outbox` 响应结构。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct SyncOutboxResult {
    pub acked: u64,
}

/// `$/shutdown` 响应结构。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ShutdownResult {
    pub ok: bool,
}

/// `worker/__main__.py` 监听就绪后写入原始 stdout 的单行 JSON 信号（绝不含 Token）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkerReadySignal {
    #[serde(default)]
    pub ready: bool,
    #[serde(default)]
    pub pid: u32,
    #[serde(default)]
    pub pipe: String,
    #[serde(default)]
    pub security_applied: bool,
}

/// 解析后的入站 JSON-RPC 2.0 帧。
#[derive(Debug, Clone, PartialEq)]
pub enum IncomingFrame {
    /// 对应某个请求 `id` 的成功响应。
    Response { id: u64, result: Value },
    /// 对应某个请求（或无 `id` 解析错误）的错误响应。
    ErrorResponse { id: Option<u64>, error: RpcError },
    /// Worker 推送的 `$/event` 通知。
    Event(SidecarEvent),
    /// 其他服务端通知。
    Notification { method: String, params: Value },
}

/// 校验客户端调用参数的合法性（仅允许 `Null`、`Array` 或 `Object`）。
pub fn validate_rpc_params(params: &Value) -> Result<(), SidecarError> {
    match params {
        Value::Null | Value::Array(_) | Value::Object(_) => Ok(()),
        other => Err(SidecarError::InvalidConfig(format!(
            "JSON-RPC params must be null, array, or object, got {}",
            value_type_name(other)
        ))),
    }
}

fn value_type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "null",
        Value::Bool(_) => "bool",
        Value::Number(_) => "number",
        Value::String(_) => "string",
        Value::Array(_) => "array",
        Value::Object(_) => "object",
    }
}

/// 构造 `$/cancel` 通知参数。
pub fn cancel_params(request_id: u64) -> Value {
    json!({ "id": request_id })
}

/// 构造 `$/sync_outbox` 参数。
pub fn sync_outbox_params(max_id: u64) -> Value {
    json!({ "max_id": max_id })
}

/// 构造 `$/shutdown` 参数。
pub fn shutdown_params(reason: &str) -> Value {
    json!({ "reason": reason })
}

/// 将单帧 JSON `Value` 解析为结构化的 [`IncomingFrame`]。
pub fn parse_incoming_frame(mut value: Value) -> Result<IncomingFrame, SidecarError> {
    let Some(obj) = value.as_object_mut() else {
        return Err(SidecarError::Protocol(
            "expected JSON object frame from sidecar".into(),
        ));
    };

    // 1. 服务端主动推送的通知（含 `method` 字段且无 `result`/`error`）
    if let Some(method_val) = obj.remove("method") {
        let method = method_val
            .as_str()
            .ok_or_else(|| SidecarError::Protocol("notification method must be string".into()))?
            .to_owned();
        let params = obj.remove("params").unwrap_or(Value::Null);
        if method == METHOD_EVENT {
            let event: SidecarEvent = serde_json::from_value(params).map_err(|e| {
                SidecarError::Protocol(format!("invalid $/event params payload: {e}"))
            })?;
            return Ok(IncomingFrame::Event(event));
        }
        return Ok(IncomingFrame::Notification { method, params });
    }

    // 2. 响应帧（`result` 或 `error`）
    let id = match obj.remove("id") {
        None | Some(Value::Null) => None,
        Some(Value::Number(n)) => {
            let id_u64 = n.as_u64().ok_or_else(|| {
                SidecarError::Protocol(format!("response id is not unsigned integer: {n}"))
            })?;
            Some(id_u64)
        }
        Some(other) => {
            return Err(SidecarError::Protocol(format!(
                "unsupported response id type: {}",
                value_type_name(&other)
            )));
        }
    };

    if let Some(err_val) = obj.remove("error") {
        let error: RpcError = serde_json::from_value(err_val).map_err(|e| {
            SidecarError::Protocol(format!("invalid JSON-RPC error object: {e}"))
        })?;
        return Ok(IncomingFrame::ErrorResponse { id, error });
    }

    if let Some(result) = obj.remove("result") {
        let req_id = id.ok_or_else(|| {
            SidecarError::Protocol("JSON-RPC result response missing numeric id".into())
        })?;
        return Ok(IncomingFrame::Response { id: req_id, result });
    }

    Err(SidecarError::Protocol(
        "incoming JSON-RPC frame has neither method, result, nor error".into(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::ERR_UNAUTHORIZED;

    #[test]
    fn request_and_notification_serialization() {
        let arr = json!(["tag_a"]);
        let req = RpcRequest::new(7, "add_tag", Some(&arr));
        let raw = serde_json::to_value(&req).unwrap();
        assert_eq!(raw["jsonrpc"], "2.0");
        assert_eq!(raw["id"], 7);
        assert_eq!(raw["method"], "add_tag");
        assert_eq!(raw["params"], json!(["tag_a"]));

        let cancel_p = cancel_params(7);
        let notif = RpcNotification::new(METHOD_CANCEL, Some(&cancel_p));
        let nraw = serde_json::to_value(&notif).unwrap();
        assert_eq!(nraw["jsonrpc"], "2.0");
        assert!(nraw.get("id").is_none());
        assert_eq!(nraw["method"], "$/cancel");
        assert_eq!(nraw["params"]["id"], 7);
    }

    #[test]
    fn parse_response_error_and_event_frames() {
        let ok_frame = parse_incoming_frame(json!({
            "jsonrpc": "2.0",
            "id": 42,
            "result": {"ok": true, "pid": 1234, "rss_mb": 25.5, "active_jobs": 0}
        }))
        .unwrap();
        assert!(matches!(ok_frame, IncomingFrame::Response { id: 42, .. }));

        let err_frame = parse_incoming_frame(json!({
            "jsonrpc": "2.0",
            "id": 9,
            "error": {"code": ERR_UNAUTHORIZED, "message": "Unauthorized"}
        }))
        .unwrap();
        match err_frame {
            IncomingFrame::ErrorResponse { id: Some(9), error } => {
                assert!(error.is_unauthorized());
            }
            other => panic!("unexpected frame: {other:?}"),
        }

        let ev_frame = parse_incoming_frame(json!({
            "jsonrpc": "2.0",
            "method": "$/event",
            "params": {"name": "kb_index_progress", "payload": {"i": 1, "n": 5}}
        }))
        .unwrap();
        assert_eq!(
            ev_frame,
            IncomingFrame::Event(SidecarEvent {
                name: "kb_index_progress".into(),
                payload: json!({"i": 1, "n": 5}),
            })
        );
    }
}
