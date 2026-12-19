//! Windows Named Pipe 异步全双工客户端与 NDJSON UTF-8 帧收发层。
//!
//! 特性：
//! - 重试连接：`ERROR_FILE_NOT_FOUND` (2) 与 `ERROR_PIPE_BUSY` (231) 自动退避等待直至超时，`ERROR_ACCESS_DENIED` (5) 立即失败；
//! - 安全标识：设置 `SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION`，防止服务端越权模拟宿主凭据；
//! - 读写分离：通过 `tokio::io::split` 拆分为独立的 [`PipeReader`] 与 [`PipeWriter`]；
//! - 防半包与大消息：基于 `BufReader` 逐段扫描 `\n`，安全支持多 MB JSON 响应（默认 32 MiB 上限，对齐 `worker/pipe_server.py`）。

use crate::error::SidecarError;
use serde::Serialize;
use serde_json::Value;
use std::time::Duration;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader, ReadHalf, WriteHalf};
use tokio::net::windows::named_pipe::{ClientOptions, NamedPipeClient};
use tokio::time::Instant;
use uuid::Uuid;

/// Windows Named Pipe 规范前缀。
pub const PIPE_PREFIX: &str = r"\\.\pipe\";

/// 默认单帧上限（32 MiB，对齐 `worker/pipe_server.py::MAX_FRAME_BYTES`）。
pub const DEFAULT_MAX_FRAME_BYTES: usize = 32 * 1024 * 1024;

/// 读缓冲容量（64 KiB，对齐 `worker/pipe_server.py::DEFAULT_BUFFER_SIZE`）。
const PIPE_BUF_CAPACITY: usize = 64 * 1024;

const WIN_ERROR_FILE_NOT_FOUND: i32 = 2;
const WIN_ERROR_ACCESS_DENIED: i32 = 5;
const WIN_ERROR_PIPE_BUSY: i32 = 231;

const SECURITY_SQOS_PRESENT: u32 = 0x0010_0000;
const SECURITY_IDENTIFICATION: u32 = 0x0001_0000;

/// 规范化 Named Pipe 名称为 `\\.\pipe\<name>`（与 `worker/pipe_server.py::normalize_pipe_name` 一致）。
pub fn normalize_pipe_name(pipe_name: &str) -> Result<String, SidecarError> {
    let trimmed = pipe_name.trim();
    if trimmed.is_empty() {
        return Err(SidecarError::InvalidConfig(
            "pipe_name must not be empty".into(),
        ));
    }

    let suffix = if trimmed.len() >= PIPE_PREFIX.len()
        && trimmed[..PIPE_PREFIX.len()].eq_ignore_ascii_case(PIPE_PREFIX)
    {
        &trimmed[PIPE_PREFIX.len()..]
    } else {
        trimmed.trim_start_matches('\\')
    };

    if suffix.is_empty() || suffix.contains('\\') {
        return Err(SidecarError::InvalidConfig(format!(
            "invalid Windows Named Pipe name: {pipe_name:?}"
        )));
    }

    Ok(format!("{PIPE_PREFIX}{suffix}"))
}

/// 生成契约格式 `\\.\pipe\filebutler-worker-<pid>-<nonce>` 的随机唯一 Named Pipe 名称。
pub fn generate_pipe_name() -> String {
    let pid = std::process::id();
    let nonce = Uuid::new_v4().simple();
    format!("{PIPE_PREFIX}filebutler-worker-{pid}-{nonce}")
}

/// 异步连接到目标 Windows Named Pipe，在 `timeout` 内自动重试 `ERROR_FILE_NOT_FOUND` 与 `ERROR_PIPE_BUSY`。
pub async fn connect_named_pipe(
    pipe_name: &str,
    timeout: Duration,
) -> Result<NamedPipeClient, SidecarError> {
    let full_name = normalize_pipe_name(pipe_name)?;
    let deadline = Instant::now() + timeout.max(Duration::from_millis(50));

    let mut opts = ClientOptions::new();
    opts.security_qos_flags(SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION);

    loop {
        match opts.open(&full_name) {
            Ok(client) => return Ok(client),
            Err(err) => {
                let raw = err.raw_os_error();

                match raw {
                    Some(WIN_ERROR_ACCESS_DENIED) => {
                        return Err(SidecarError::PipeIo(format!(
                            "access denied connecting to named pipe {full_name}: {err}"
                        )));
                    }
                    Some(WIN_ERROR_FILE_NOT_FOUND) | Some(WIN_ERROR_PIPE_BUSY) => {
                        let now = Instant::now();
                        if now >= deadline {
                            return Err(SidecarError::Timeout(format!(
                                "timed out connecting to named pipe {full_name} (last winerr={raw:?})"
                            )));
                        }
                        let sleep_dur = Duration::from_millis(20).min(deadline - now);
                        tokio::time::sleep(sleep_dur).await;
                    }
                    _ => {
                        return Err(SidecarError::PipeIo(format!(
                            "failed to open named pipe {full_name} (winerr={raw:?}): {err}"
                        )));
                    }
                }
            }
        }
    }
}

/// 将全双工 [`NamedPipeClient`] 拆分为独立的 NDJSON [`PipeReader`] 和 [`PipeWriter`]。
pub fn split_pipe(client: NamedPipeClient, max_frame_bytes: usize) -> (PipeReader, PipeWriter) {
    let (read_half, write_half) = tokio::io::split(client);
    (
        PipeReader::new(read_half, max_frame_bytes),
        PipeWriter::new(write_half),
    )
}

/// NDJSON UTF-8 读半部（防半包 + 单帧上限保护）。
pub struct PipeReader {
    reader: BufReader<ReadHalf<NamedPipeClient>>,
    max_frame_bytes: usize,
    line_buf: Vec<u8>,
}

impl PipeReader {
    pub fn new(read_half: ReadHalf<NamedPipeClient>, max_frame_bytes: usize) -> Self {
        Self {
            reader: BufReader::with_capacity(PIPE_BUF_CAPACITY, read_half),
            max_frame_bytes: max_frame_bytes.max(4096),
            line_buf: Vec::with_capacity(4096),
        }
    }

    /// 读取下一条非空原始 NDJSON 行（去除尾部 `\r`/`\n`）。管道正常关闭或对端断开返回 `Ok(None)`。
    pub async fn recv_line_bytes(&mut self) -> Result<Option<Vec<u8>>, SidecarError> {
        loop {
            self.line_buf.clear();
            let mut oversized = false;

            loop {
                let available = match self.reader.fill_buf().await {
                    Ok(buf) => buf,
                    Err(e) => {
                        if is_pipe_eof_error(&e) {
                            return Ok(None);
                        }
                        return Err(SidecarError::PipeDisconnected(format!(
                            "named pipe read error: {e}"
                        )));
                    }
                };

                if available.is_empty() {
                    // EOF：若缓冲中残留无换行结尾的尾帧，仍交付解析；否则表示连接结束。
                    if oversized {
                        return Err(SidecarError::Protocol(format!(
                            "incoming NDJSON frame exceeded limit of {} bytes",
                            self.max_frame_bytes
                        )));
                    }
                    trim_trailing_cr(&mut self.line_buf);
                    if self.line_buf.is_empty() {
                        return Ok(None);
                    }
                    return Ok(Some(std::mem::take(&mut self.line_buf)));
                }

                if let Some(nl_pos) = available.iter().position(|&b| b == b'\n') {
                    let seg = &available[..nl_pos];
                    if !oversized {
                        if self.line_buf.len() + seg.len() > self.max_frame_bytes {
                            oversized = true;
                            self.line_buf.clear();
                        } else {
                            self.line_buf.extend_from_slice(seg);
                        }
                    }
                    self.reader.consume(nl_pos + 1);
                    break;
                } else {
                    let len = available.len();
                    if !oversized {
                        if self.line_buf.len() + len > self.max_frame_bytes {
                            oversized = true;
                            self.line_buf.clear();
                        } else {
                            self.line_buf.extend_from_slice(available);
                        }
                    }
                    self.reader.consume(len);
                }
            }

            if oversized {
                return Err(SidecarError::Protocol(format!(
                    "incoming NDJSON frame exceeded limit of {} bytes",
                    self.max_frame_bytes
                )));
            }

            trim_trailing_cr(&mut self.line_buf);
            if !self.line_buf.is_empty() {
                return Ok(Some(std::mem::take(&mut self.line_buf)));
            }
            // 空行自动跳过，继续读取下一帧
        }
    }

    /// 读取并解析下一条 UTF-8 JSON 帧；管道关闭返回 `Ok(None)`。
    pub async fn recv_value(&mut self) -> Result<Option<Value>, SidecarError> {
        let Some(raw) = self.recv_line_bytes().await? else {
            return Ok(None);
        };
        let val: Value = serde_json::from_slice(&raw)
            .map_err(|e| SidecarError::Protocol(format!("NDJSON decode error: {e}")))?;
        Ok(Some(val))
    }
}

/// NDJSON UTF-8 写半部（整帧序列化后原子写出）。
pub struct PipeWriter {
    writer: WriteHalf<NamedPipeClient>,
}

impl PipeWriter {
    pub fn new(write_half: WriteHalf<NamedPipeClient>) -> Self {
        Self { writer: write_half }
    }

    /// 将对象序列化为单行紧凑 UTF-8 NDJSON 帧并立即刷出。
    pub async fn send_json<T: Serialize>(&mut self, payload: &T) -> Result<(), SidecarError> {
        let mut buf = serde_json::to_vec(payload)
            .map_err(|e| SidecarError::Protocol(format!("JSON encode error: {e}")))?;
        buf.push(b'\n');
        self.send_raw_bytes(&buf).await
    }

    /// 发送原始字节块并立即刷出。
    pub async fn send_raw_bytes(&mut self, bytes: &[u8]) -> Result<(), SidecarError> {
        self.writer
            .write_all(bytes)
            .await
            .map_err(|e| map_write_err(e, "write_all"))?;
        self.writer
            .flush()
            .await
            .map_err(|e| map_write_err(e, "flush"))?;
        Ok(())
    }
}

fn trim_trailing_cr(buf: &mut Vec<u8>) {
    while buf.last() == Some(&b'\r') {
        buf.pop();
    }
}

fn is_pipe_eof_error(err: &std::io::Error) -> bool {
    // 109 = ERROR_BROKEN_PIPE, 232 = ERROR_NO_DATA, 995 = ERROR_OPERATION_ABORTED
    matches!(err.raw_os_error(), Some(109) | Some(232) | Some(995))
        || matches!(
            err.kind(),
            std::io::ErrorKind::BrokenPipe
                | std::io::ErrorKind::UnexpectedEof
                | std::io::ErrorKind::ConnectionReset
        )
}

fn map_write_err(err: std::io::Error, op: &str) -> SidecarError {
    if is_pipe_eof_error(&err) {
        SidecarError::PipeDisconnected(format!("named pipe closed during {op}: {err}"))
    } else {
        SidecarError::PipeIo(format!("named pipe {op} failed: {err}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
    use tokio::net::windows::named_pipe::ServerOptions;

    #[test]
    fn normalize_and_generate_pipe_names() {
        assert_eq!(
            normalize_pipe_name("my-pipe").unwrap(),
            r"\\.\pipe\my-pipe"
        );
        assert_eq!(
            normalize_pipe_name(r"\\.\pipe\filebutler-worker-1-abc").unwrap(),
            r"\\.\pipe\filebutler-worker-1-abc"
        );
        assert!(normalize_pipe_name("").is_err());
        assert!(normalize_pipe_name(r"\\.\pipe\a\b").is_err());

        let generated = generate_pipe_name();
        assert!(generated.starts_with(r"\\.\pipe\filebutler-worker-"));
    }

    #[tokio::test]
    async fn pipe_handles_fragmented_and_multi_megabyte_ndjson_frames() {
        let pipe_name = format!(r"\\.\pipe\filebutler-test-pipe-{}", Uuid::new_v4().simple());
        let server = ServerOptions::new()
            .first_pipe_instance(true)
            .create(&pipe_name)
            .expect("create test named pipe server");

        let server_task = tokio::spawn(async move {
            server.connect().await.expect("accept client");
            let (sr, mut sw) = tokio::io::split(server);
            let mut sr = BufReader::new(sr);

            // 1. 读取客户端发来的请求并故意分片（半包）回发响应
            let mut req_line = String::new();
            sr.read_line(&mut req_line).await.unwrap();
            assert!(req_line.contains("hello-frag"));

            let frag_resp = r#"{"jsonrpc":"2.0","id":1,"result":{"msg":"你好分片"}}"#;
            sw.write_all(&frag_resp.as_bytes()[..15]).await.unwrap();
            sw.flush().await.unwrap();
            tokio::time::sleep(Duration::from_millis(20)).await;
            sw.write_all(&frag_resp.as_bytes()[15..]).await.unwrap();
            sw.write_all(b"\r\n").await.unwrap();
            sw.flush().await.unwrap();

            // 2. 回发一个 >3 MiB 的超大 JSON 响应验证大消息零截断
            let big_blob = "A".repeat(3 * 1024 * 1024 + 12345);
            let big_resp = serde_json::json!({
                "jsonrpc": "2.0",
                "id": 2,
                "result": { "blob": big_blob }
            });
            let mut raw = serde_json::to_vec(&big_resp).unwrap();
            raw.push(b'\n');
            sw.write_all(&raw).await.unwrap();
            sw.flush().await.unwrap();
        });

        let client = connect_named_pipe(&pipe_name, Duration::from_secs(3))
            .await
            .expect("connect to test pipe");
        let (mut reader, mut writer) = split_pipe(client, DEFAULT_MAX_FRAME_BYTES);

        writer
            .send_json(&serde_json::json!({"jsonrpc": "2.0", "id": 1, "method": "hello-frag"}))
            .await
            .unwrap();

        let f1 = reader.recv_value().await.unwrap().unwrap();
        assert_eq!(f1["result"]["msg"], "你好分片");

        let f2 = reader.recv_value().await.unwrap().unwrap();
        let blob = f2["result"]["blob"].as_str().unwrap();
        assert_eq!(blob.len(), 3 * 1024 * 1024 + 12345);

        server_task.await.unwrap();
    }
}
