//! FileButler v2.0.0 可选 NTFS MFT / USN Journal 极速只读服务（`FileButlerUsnSvc`）。
//!
//! 本 crate 严格保持**只读元数据**边界：
//! - [`protocol`]：Named Pipe NDJSON 只读帧协议与盘符规范化校验；
//! - [`ntfs`]：免提权卷探测、`USN_RECORD_V2`/`V3` 零 `unsafe` 边界安全解析、只读 Win32 IOCTL 封装与防环路径重建；
//! - [`pipe`]：异步只读 Named Pipe 服务端（可注入 [`UsnDataSource`]）与自动回退客户端 [`UsnClient`]；
//! - [`service`]：基于 `windows-service` v0.8 的标准 Windows Service 生命周期、免提权只读状态查询与安装/卸载命令辅助。

pub mod ntfs;
pub mod pipe;
pub mod protocol;
pub mod service;

pub use ntfs::{
    decode_usn_buffer, enum_mft_batched, fold_file_id_128, is_process_elevated, probe_volume,
    probe_volume_with_journal, query_usn_journal, read_usn_since, resolve_full_paths,
    resolve_paths, ResolvedPath, UsnDeltaResult, UsnError, UsnJournalInfo, VolumeProbeInfo,
};
pub use pipe::{
    PipeServerConfig, PongInfo, RealUsnDataSource, UsnClient, UsnClientError, UsnConnection,
    UsnDataSource, UsnPipeServer,
};
pub use protocol::{
    normalize_drive, ProtocolError, UsnEntry, UsnRequest, UsnResponse, DEFAULT_PIPE_NAME,
    PROTOCOL_VERSION,
};
pub use service::{
    build_failure_actions, build_inno_setup_entries, build_install_command, build_service_info,
    build_status_command, build_uninstall_command, dispatch_service, install_service,
    parse_cli_args, query_service_status, query_service_status_by_name, run_console_test,
    uninstall_service, ElevationCommandSpec, InnoSetupEntries, ServiceCommand, ServiceError,
    ServiceInstallState, ServiceStatusReport, SERVICE_DESCRIPTION, SERVICE_DISPLAY_NAME,
    SERVICE_NAME,
};

/// 默认只读 Named Pipe 名称（保留顶层导出兼容）。
pub const USN_PIPE_NAME: &str = protocol::DEFAULT_PIPE_NAME;
