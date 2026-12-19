//! 严格只读的 Named Pipe NDJSON 帧协议定义。
//!
//! 安全边界：
//! - 协议仅支持只读元数据查询（`Ping`、`VolumeInfo`、`EnumMft`、`ReadUsnSince`）；
//! - 严禁扩展任何文件写入、删除、改名、命令执行或任意路径文件内容读取操作；
//! - 所有请求类型均启用 `#[serde(deny_unknown_fields)]` 并受单帧字节上限保护。

use serde::{Deserialize, Serialize};
use thiserror::Error;

/// 服务与协议版本。
pub const PROTOCOL_VERSION: &str = env!("CARGO_PKG_VERSION");

/// 默认只读 Named Pipe 名称。
pub const DEFAULT_PIPE_NAME: &str = r"\\.\pipe\filebutler-usn-v2";

/// 单条请求帧最大字节数（64 KiB），防止畸形大帧耗尽服务端内存。
pub const MAX_REQUEST_BYTES: usize = 64 * 1024;

/// 单条响应帧最大字节数（4 MiB），用于容纳 MFT / USN 批量条目。
pub const MAX_FRAME_BYTES: usize = 4 * 1024 * 1024;

/// 协议级标准错误码。
pub const ERR_INVALID_REQUEST: &str = "INVALID_REQUEST";
pub const ERR_INVALID_DRIVE: &str = "INVALID_DRIVE";
pub const ERR_NOT_NTFS: &str = "NOT_NTFS";
pub const ERR_ACCESS_DENIED: &str = "ACCESS_DENIED";
pub const ERR_JOURNAL_NOT_ACTIVE: &str = "JOURNAL_NOT_ACTIVE";
pub const ERR_VOLUME_NOT_FOUND: &str = "VOLUME_NOT_FOUND";
pub const ERR_FRAME_TOO_LARGE: &str = "FRAME_TOO_LARGE";
pub const ERR_IO: &str = "IO_ERROR";

/// 协议编解码与校验错误。
#[derive(Debug, Error)]
pub enum ProtocolError {
    #[error("invalid drive specifier: {0:?}")]
    InvalidDrive(String),
    #[error("frame size {size} exceeds maximum allowed {limit} bytes")]
    FrameTooLarge { size: usize, limit: usize },
    #[error("empty frame")]
    EmptyFrame,
    #[error("unexpected field {field:?} in {op:?} request")]
    UnexpectedField { op: String, field: String },
    #[error("unsupported or non-readonly operation {0:?}")]
    UnsupportedOp(String),
    #[error("request frame must be a JSON object with string field \"op\"")]
    InvalidEnvelope,
    #[error("json codec error: {0}")]
    Json(#[from] serde_json::Error),
}

/// 校验并规范化 Windows 盘符为大写 `"X:"` 形式。
///
/// 仅接受单 ASCII 字母盘符，例如 `"C"`, `"c:"`, `"C:\\"`, `"C:/"`；
/// 显式拒绝 UNC 路径、相对路径、设备路径、路径遍历等非法输入。
pub fn normalize_drive(drive: &str) -> Result<String, ProtocolError> {
    let trimmed = drive.trim();
    let bytes = trimmed.as_bytes();
    let valid = match bytes {
        [letter] => letter.is_ascii_alphabetic(),
        [letter, b':'] => letter.is_ascii_alphabetic(),
        [letter, b':', b'\\'] | [letter, b':', b'/'] => letter.is_ascii_alphabetic(),
        _ => false,
    };

    if !valid {
        return Err(ProtocolError::InvalidDrive(drive.to_string()));
    }

    let letter = (bytes[0] as char).to_ascii_uppercase();
    Ok(format!("{letter}:"))
}

/// 将盘符规范化为卷根路径（例如 `"C:\\"`），供 `GetVolumeInformationW` 使用。
pub fn drive_root_path(drive: &str) -> Result<String, ProtocolError> {
    let normalized = normalize_drive(drive)?;
    Ok(format!(r"{normalized}\"))
}

/// 将盘符规范化为 Win32 只读卷设备路径（例如 `r"\\.\C:"`），供 `CreateFileW` 使用。
pub fn drive_device_path(drive: &str) -> Result<String, ProtocolError> {
    let normalized = normalize_drive(drive)?;
    Ok(format!(r"\\.\{normalized}"))
}

/// 单条 MFT / USN 只读元数据记录。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UsnEntry {
    /// 文件在卷内的 MFT / File Reference Number（V3 128-bit ID 经确定性折叠）。
    pub file_ref: u64,
    /// 父目录的 File Reference Number。
    pub parent_ref: u64,
    /// 文件或目录的基名（不含路径分隔符）。
    pub name: String,
    /// 是否为目录（对应 `FILE_ATTRIBUTE_DIRECTORY`）。
    pub is_dir: bool,
    /// 原始 Win32 `FileAttributes` 位标志。
    #[serde(default)]
    pub attributes: u32,
    /// USN 变更原因位标志（`USN_REASON_*`）。
    pub reason: u32,
    /// 该条记录对应的 USN 序号。
    pub usn: i64,
}

/// 客户端发往 `FileButlerUsnSvc` 的严格只读请求枚举。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum UsnRequest {
    /// 探活并查询服务版本与提权状态。
    Ping,
    /// 查询卷文件系统类型与 USN Journal 元信息。
    VolumeInfo { drive: String },
    /// 流式只读枚举指定 NTFS 卷的全部 MFT 元数据。
    EnumMft { drive: String },
    /// 只读拉取指定 `journal_id` 与 `start_usn` 之后的增量 USN 变更。
    ReadUsnSince {
        drive: String,
        journal_id: u64,
        start_usn: i64,
    },
}

/// `FileButlerUsnSvc` 返回给客户端的响应枚举。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum UsnResponse {
    /// `Ping` 响应。
    Pong { version: String, elevated: bool },
    /// `VolumeInfo` 响应；非 NTFS 或无权限时 `fallback_required = true`。
    VolumeInfo {
        drive: String,
        fs_name: String,
        is_ntfs: bool,
        journal_id: Option<u64>,
        next_usn: Option<i64>,
        fallback_required: bool,
    },
    /// `EnumMft` 的流式批次响应，直到 `done == true` 结束。
    MftBatch { entries: Vec<UsnEntry>, done: bool },
    /// `ReadUsnSince` 增量响应；若日志重建或被截断则 `journal_reset == true`。
    UsnDelta {
        next_usn: i64,
        journal_id: u64,
        entries: Vec<UsnEntry>,
        journal_reset: bool,
    },
    /// 结构化错误响应。
    Error { code: String, message: String },
}

/// 将任意协议消息编码为单行 NDJSON 帧（以 `\n` 结尾）。
pub fn encode_frame<T: Serialize>(value: &T, max_bytes: usize) -> Result<Vec<u8>, ProtocolError> {
    let mut bytes = serde_json::to_vec(value)?;
    bytes.push(b'\n');
    if bytes.len() > max_bytes {
        return Err(ProtocolError::FrameTooLarge {
            size: bytes.len(),
            limit: max_bytes,
        });
    }
    Ok(bytes)
}

/// 解码单行客户端请求帧（严格校验只读 `op` 与字段白名单，规避 serde unit variant 忽略多余字段的行为）。
pub fn decode_request_line(line: &[u8]) -> Result<UsnRequest, ProtocolError> {
    if line.len() > MAX_REQUEST_BYTES {
        return Err(ProtocolError::FrameTooLarge {
            size: line.len(),
            limit: MAX_REQUEST_BYTES,
        });
    }
    let trimmed = trim_line_endings(line);
    if trimmed.is_empty() {
        return Err(ProtocolError::EmptyFrame);
    }

    let value: serde_json::Value = serde_json::from_slice(trimmed)?;
    let Some(obj) = value.as_object() else {
        return Err(ProtocolError::InvalidEnvelope);
    };
    let Some(op) = obj.get("op").and_then(serde_json::Value::as_str) else {
        return Err(ProtocolError::InvalidEnvelope);
    };

    let allowed_fields: &[&str] = match op {
        "ping" => &["op"],
        "volume_info" | "enum_mft" => &["op", "drive"],
        "read_usn_since" => &["op", "drive", "journal_id", "start_usn"],
        _ => return Err(ProtocolError::UnsupportedOp(op.to_string())),
    };

    for key in obj.keys() {
        if !allowed_fields.contains(&key.as_str()) {
            return Err(ProtocolError::UnexpectedField {
                op: op.to_string(),
                field: key.clone(),
            });
        }
    }

    Ok(serde_json::from_value(value)?)
}

/// 解码单行服务端响应帧。
pub fn decode_response_line(line: &[u8]) -> Result<UsnResponse, ProtocolError> {
    if line.len() > MAX_FRAME_BYTES {
        return Err(ProtocolError::FrameTooLarge {
            size: line.len(),
            limit: MAX_FRAME_BYTES,
        });
    }
    let trimmed = trim_line_endings(line);
    if trimmed.is_empty() {
        return Err(ProtocolError::EmptyFrame);
    }
    Ok(serde_json::from_slice(trimmed)?)
}

fn trim_line_endings(mut slice: &[u8]) -> &[u8] {
    while let Some(&last) = slice.last() {
        if last == b'\n' || last == b'\r' {
            slice = &slice[..slice.len() - 1];
        } else {
            break;
        }
    }
    slice
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalize_drive_accepts_valid_and_rejects_injection() {
        assert_eq!(normalize_drive("c").unwrap(), "C:");
        assert_eq!(normalize_drive("C:").unwrap(), "C:");
        assert_eq!(normalize_drive("d:\\").unwrap(), "D:");
        assert_eq!(normalize_drive(" e:/ ").unwrap(), "E:");
        assert_eq!(drive_root_path("c:").unwrap(), r"C:\");
        assert_eq!(drive_device_path("c:\\").unwrap(), r"\\.\C:");

        for bad in [
            "",
            "1:",
            "CD:",
            r"C:\Windows",
            r"\\.\C:",
            r"\\server\share",
            r"C:\..\D:",
            r"Z:\nested\dir\",
        ] {
            assert!(
                normalize_drive(bad).is_err(),
                "expected invalid drive for {bad:?}"
            );
        }
    }

    #[test]
    fn request_and_response_ndjson_roundtrip() {
        let reqs = vec![
            UsnRequest::Ping,
            UsnRequest::VolumeInfo {
                drive: "C:".to_string(),
            },
            UsnRequest::EnumMft {
                drive: "D:".to_string(),
            },
            UsnRequest::ReadUsnSince {
                drive: "C:".to_string(),
                journal_id: 0x1122_3344_5566_7788,
                start_usn: 4096,
            },
        ];

        for req in reqs {
            let frame = encode_frame(&req, MAX_REQUEST_BYTES).unwrap();
            assert!(frame.ends_with(b"\n"));
            assert!(!frame[..frame.len() - 1].contains(&b'\n'));
            let decoded = decode_request_line(&frame).unwrap();
            assert_eq!(decoded, req);
        }

        let resp = UsnResponse::UsnDelta {
            next_usn: 8192,
            journal_id: 99,
            entries: vec![UsnEntry {
                file_ref: 42,
                parent_ref: 5,
                name: "财务报表.xlsx".to_string(),
                is_dir: false,
                attributes: 0x20,
                reason: 0x100,
                usn: 8000,
            }],
            journal_reset: false,
        };
        let frame = encode_frame(&resp, MAX_FRAME_BYTES).unwrap();
        let decoded = decode_response_line(&frame).unwrap();
        assert_eq!(decoded, resp);
    }

    #[test]
    fn rejects_unknown_op_unknown_fields_and_oversized_frames() {
        // 拒绝任何非只读操作或未声明字段
        let write_attempt = br#"{"op":"delete_file","path":"C:\\test.txt"}"#;
        assert!(decode_request_line(write_attempt).is_err());

        let unknown_field = br#"{"op":"ping","extra":true}"#;
        assert!(matches!(
            decode_request_line(unknown_field),
            Err(ProtocolError::UnexpectedField { .. })
        ));

        let unknown_vol_field = br#"{"op":"volume_info","drive":"C:","write":true}"#;
        assert!(matches!(
            decode_request_line(unknown_vol_field),
            Err(ProtocolError::UnexpectedField { .. })
        ));

        let non_object = br#"["ping"]"#;
        assert!(matches!(
            decode_request_line(non_object),
            Err(ProtocolError::InvalidEnvelope)
        ));

        let oversized = vec![b'a'; MAX_REQUEST_BYTES + 1];
        assert!(matches!(
            decode_request_line(&oversized),
            Err(ProtocolError::FrameTooLarge { .. })
        ));

        assert!(matches!(
            decode_request_line(b"\r\n"),
            Err(ProtocolError::EmptyFrame)
        ));
    }
}
