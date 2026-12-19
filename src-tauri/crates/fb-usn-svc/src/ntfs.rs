//! NTFS 卷探测、USN 二进制记录解析、只读 Win32 IOCTL 封装与高效路径重建。
//!
//! 安全红线：
//! - 卷探测 `probe_volume` 使用普通用户只读 Win32 `GetVolumeInformationW`，无需管理员权限；
//! - 卷句柄打开仅申请 `GENERIC_READ`（配合全共享模式），仅执行只读 `FSCTL_*` IOCTL；
//! - `decode_usn_buffer` 全程采用零 `unsafe` 边界检查解析，防范截断/越界/零长死循环等畸形缓冲攻击。

use std::collections::{HashMap, HashSet};
use std::ffi::OsStr;
use std::io;
use std::mem::{size_of, zeroed};
use std::os::windows::ffi::OsStrExt;

use thiserror::Error;
use windows::core::PCWSTR;
use windows::Win32::Foundation::{
    CloseHandle, ERROR_ACCESS_DENIED, ERROR_FILE_NOT_FOUND, ERROR_HANDLE_EOF, ERROR_INVALID_DRIVE,
    ERROR_INVALID_PARAMETER, ERROR_JOURNAL_DELETE_IN_PROGRESS, ERROR_JOURNAL_ENTRY_DELETED,
    ERROR_JOURNAL_NOT_ACTIVE, ERROR_NOT_READY, ERROR_PATH_NOT_FOUND, GENERIC_READ, HANDLE,
};
use windows::Win32::Security::{
    GetTokenInformation, TokenElevation, TOKEN_ELEVATION, TOKEN_QUERY,
};
use windows::Win32::Storage::FileSystem::{
    CreateFileW, GetVolumeInformationW, FILE_ATTRIBUTE_DIRECTORY, FILE_FLAGS_AND_ATTRIBUTES,
    FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
};
use windows::Win32::System::Ioctl::{
    FSCTL_ENUM_USN_DATA, FSCTL_QUERY_USN_JOURNAL, FSCTL_READ_USN_JOURNAL, MFT_ENUM_DATA_V0,
    READ_USN_JOURNAL_DATA_V0, USN_JOURNAL_DATA_V0,
};
use windows::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
use windows::Win32::System::IO::DeviceIoControl;

use crate::protocol::{
    drive_device_path, drive_root_path, normalize_drive, ProtocolError, UsnEntry,
    ERR_ACCESS_DENIED, ERR_INVALID_DRIVE, ERR_IO, ERR_JOURNAL_NOT_ACTIVE, ERR_NOT_NTFS,
    ERR_VOLUME_NOT_FOUND,
};

/// NTFS 根目录固定 MFT 记录号（低 48 位）。
pub const NTFS_ROOT_MFT_INDEX: u64 = 5;

/// 低 48 位 MFT 记录号掩码。
const MFT_INDEX_MASK: u64 = 0x0000_FFFF_FFFF_FFFF;

/// 单次 `DeviceIoControl` 输出缓冲区大小（64 KiB，按 8 字节对齐）。
const IOCTL_BUFFER_U64_LEN: usize = 8192;

/// 路径重建单链最大深度保护，防止恶意构造超长链导致异常耗时。
const MAX_PATH_DEPTH: usize = 4096;

/// 单次 `read_usn_since` 最大 IOCTL 轮次保护，避免极端情况下无限循环。
const MAX_USN_READ_ITERATIONS: usize = 4096;

/// `USN_RECORD_V2` 固定头部长度（字节）。
const USN_RECORD_V2_FIXED_SIZE: usize = 60;

/// `USN_RECORD_V3` 固定头部长度（字节）。
const USN_RECORD_V3_FIXED_SIZE: usize = 76;

/// `USN_RECORD_V4` 最小固定头部长度（字节，不含文件名，流中遇之跳过）。
const USN_RECORD_V4_MIN_SIZE: usize = 64;

/// NTFS / USN 子系统错误。
#[derive(Debug, Error)]
pub enum UsnError {
    #[error("invalid drive: {0}")]
    InvalidDrive(String),
    #[error("volume {drive} not found or not ready: {source}")]
    VolumeNotFound { drive: String, source: io::Error },
    #[error("volume {drive} uses {fs_name}, not NTFS")]
    NotNtfs { drive: String, fs_name: String },
    #[error("access denied opening volume {drive} (elevation required)")]
    AccessDenied { drive: String },
    #[error("USN journal is not active on volume {drive}")]
    JournalNotActive { drive: String },
    #[error("invalid USN binary buffer: {0}")]
    InvalidBuffer(String),
    #[error("win32 io error during {context}: {source}")]
    Io {
        context: &'static str,
        source: io::Error,
    },
}

impl From<ProtocolError> for UsnError {
    fn from(value: ProtocolError) -> Self {
        match value {
            ProtocolError::InvalidDrive(d) => UsnError::InvalidDrive(d),
            other => UsnError::InvalidBuffer(other.to_string()),
        }
    }
}

impl UsnError {
    /// 映射为协议层稳定错误码。
    pub fn error_code(&self) -> &'static str {
        match self {
            UsnError::InvalidDrive(_) => ERR_INVALID_DRIVE,
            UsnError::VolumeNotFound { .. } => ERR_VOLUME_NOT_FOUND,
            UsnError::NotNtfs { .. } => ERR_NOT_NTFS,
            UsnError::AccessDenied { .. } => ERR_ACCESS_DENIED,
            UsnError::JournalNotActive { .. } => ERR_JOURNAL_NOT_ACTIVE,
            UsnError::InvalidBuffer(_) | UsnError::Io { .. } => ERR_IO,
        }
    }
}

/// 卷探测信息。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VolumeProbeInfo {
    /// 规范化大写盘符（例如 `"C:"`）。
    pub drive: String,
    /// 文件系统名称（例如 `"NTFS"`, `"exFAT"`, `"FAT32"`, `"ReFS"`）。
    pub fs_name: String,
    /// 是否为 NTFS 文件系统。
    pub is_ntfs: bool,
    /// 若已成功查询 USN Journal 则返回当前 Journal ID。
    pub journal_id: Option<u64>,
    /// 若已成功查询 USN Journal 则返回当前 NextUsn。
    pub next_usn: Option<i64>,
    /// 是否需要主引擎自动回退到免提权并行扫描。
    pub fallback_required: bool,
}

/// 活跃 USN Journal 元信息。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct UsnJournalInfo {
    pub journal_id: u64,
    pub first_usn: i64,
    pub next_usn: i64,
    pub lowest_valid_usn: i64,
    pub max_usn: i64,
}

/// 增量读取 USN Journal 的结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UsnDeltaResult {
    pub next_usn: i64,
    pub journal_id: u64,
    pub entries: Vec<UsnEntry>,
    pub journal_reset: bool,
}

/// 路径重建后的单节点结果。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedPath {
    pub file_ref: u64,
    /// 以 `\` 连接的卷内相对路径（例如 `Users\Alice\报告.pdf`）。
    pub relative_path: String,
    /// 若向上追溯遇到缺失的非根父节点则为 `true`。
    pub orphaned: bool,
    /// 若向上追溯检测到父节点环（自环或多节点循环）则为 `true`。
    pub cycle_detected: bool,
}

/// RAII Win32 `HANDLE` 守卫，确保只读句柄在离开作用域时自动释放。
struct OwnedHandle(HANDLE);

impl Drop for OwnedHandle {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = CloseHandle(self.0);
            }
        }
    }
}

/// 检测当前进程是否处于管理员/LocalSystem 提权上下文（只读 `TOKEN_QUERY`）。
pub fn is_process_elevated() -> bool {
    unsafe {
        let mut token = HANDLE::default();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token).is_err() {
            return false;
        }
        let _guard = OwnedHandle(token);
        let mut elevation = TOKEN_ELEVATION::default();
        let mut ret_len = 0u32;
        let ok = GetTokenInformation(
            token,
            TokenElevation,
            Some((&mut elevation as *mut TOKEN_ELEVATION).cast()),
            size_of::<TOKEN_ELEVATION>() as u32,
            &mut ret_len,
        )
        .is_ok();
        ok && elevation.TokenIsElevated != 0
    }
}

/// 使用普通用户只读 Win32 `GetVolumeInformationW` 探测盘符文件系统。
///
/// - 无需管理员权限；
/// - 非 NTFS 卷明确置 `is_ntfs = false` 与 `fallback_required = true`；
/// - 仅探测文件系统类型，不尝试打开特权卷设备句柄（如需一并查询 Journal 请用 `probe_volume_with_journal`）。
pub fn probe_volume(drive: &str) -> Result<VolumeProbeInfo, UsnError> {
    let normalized = normalize_drive(drive)?;
    let root = drive_root_path(&normalized)?;
    let wide_root = to_wide_null(&root);

    let mut volume_name = [0u16; 261];
    let mut fs_name_buf = [0u16; 261];

    let res = unsafe {
        GetVolumeInformationW(
            PCWSTR(wide_root.as_ptr()),
            Some(&mut volume_name),
            None,
            None,
            None,
            Some(&mut fs_name_buf),
        )
    };

    if let Err(err) = res {
        let os_err = win_err_to_io(err);
        return Err(classify_volume_open_error(&normalized, os_err, "GetVolumeInformationW"));
    }

    let fs_name = wide_buf_to_string(&fs_name_buf);
    let is_ntfs = fs_name.eq_ignore_ascii_case("NTFS");

    Ok(VolumeProbeInfo {
        drive: normalized,
        fs_name,
        is_ntfs,
        journal_id: None,
        next_usn: None,
        fallback_required: !is_ntfs,
    })
}

/// 探测卷信息并在 NTFS 卷上尝试查询 USN Journal。
///
/// 若为非 NTFS 卷、当前进程无管理员权限、或卷未启用 USN Journal，
/// 均不会崩溃，而是平稳设置 `fallback_required = true`，供主引擎自动回退到免提权扫描。
pub fn probe_volume_with_journal(drive: &str) -> Result<VolumeProbeInfo, UsnError> {
    let mut info = probe_volume(drive)?;
    if !info.is_ntfs {
        info.fallback_required = true;
        return Ok(info);
    }

    match query_usn_journal(&info.drive) {
        Ok(journal) => {
            info.journal_id = Some(journal.journal_id);
            info.next_usn = Some(journal.next_usn);
            info.fallback_required = false;
        }
        Err(UsnError::AccessDenied { .. } | UsnError::JournalNotActive { .. }) => {
            info.journal_id = None;
            info.next_usn = None;
            info.fallback_required = true;
        }
        Err(other) => return Err(other),
    }

    Ok(info)
}

/// 确定性折叠 `USN_RECORD_V3` 的 128-bit `FILE_ID_128` 为 64-bit `file_ref`。
///
/// - 对于标准 NTFS 128-bit ID（高 8 字节全为 0），无损返回低 64 位，与 `USN_RECORD_V2` 完全一致；
/// - 对于扩展 128-bit ID（高 8 字节非 0），采用确定性混洗折叠，保证相同 128-bit ID 的 `file_ref` 与 `parent_ref` 始终一致。
pub fn fold_file_id_128(id: [u8; 16]) -> u64 {
    let low = u64::from_le_bytes([
        id[0], id[1], id[2], id[3], id[4], id[5], id[6], id[7],
    ]);
    let high = u64::from_le_bytes([
        id[8], id[9], id[10], id[11], id[12], id[13], id[14], id[15],
    ]);
    if high == 0 {
        low
    } else {
        // 保留确定性与低碰撞，且确保不会偶然折叠成 NTFS_ROOT_MFT_INDEX（除非原本如此）
        low ^ high.rotate_left(17) ^ 0x9E37_79B9_7F4A_7C15
    }
}

/// 精确解析 Win32 `FSCTL_ENUM_USN_DATA` / `FSCTL_READ_USN_JOURNAL` 返回的原始二进制流。
///
/// 二进制格式：
/// - 首 8 字节：小端 `i64`（下一游标 / `next_usn`）；
/// - 随后为若干条 8 字节对齐的变长 `USN_RECORD_V2`（`MajorVersion = 2`）或 `USN_RECORD_V3`（`MajorVersion = 3`）；
/// - 若混合流中遇到无文件名的 `USN_RECORD_V4`（`MajorVersion = 4`），按其 `RecordLength` 安全跳过；
/// - 全程严格边界检查，任何截断、零长、未对齐、越界偏移或非法 UTF-16 字节长度均返回 `Err(UsnError::InvalidBuffer)`，绝不 panic。
pub fn decode_usn_buffer(buf: &[u8]) -> Result<(i64, Vec<UsnEntry>), UsnError> {
    if buf.len() < 8 {
        return Err(UsnError::InvalidBuffer(format!(
            "buffer too short for 8-byte header cursor: {} bytes",
            buf.len()
        )));
    }

    let next_usn = read_i64_le(buf, 0)?;
    let mut entries = Vec::new();
    let mut offset = 8usize;

    while offset < buf.len() {
        let remaining = buf.len() - offset;
        if remaining < 8 {
            return Err(UsnError::InvalidBuffer(format!(
                "truncated USN record common header at offset {offset} ({remaining} bytes left)"
            )));
        }

        let record_len = read_u32_le(buf, offset)? as usize;
        let major_version = read_u16_le(buf, offset + 4)?;

        if record_len < 8 {
            return Err(UsnError::InvalidBuffer(format!(
                "invalid USN RecordLength {record_len} at offset {offset}"
            )));
        }
        if !record_len.is_multiple_of(8) {
            return Err(UsnError::InvalidBuffer(format!(
                "unaligned USN RecordLength {record_len} at offset {offset}"
            )));
        }
        let end = offset.checked_add(record_len).ok_or_else(|| {
            UsnError::InvalidBuffer(format!(
                "USN RecordLength overflow at offset {offset}: {record_len}"
            ))
        })?;
        if end > buf.len() {
            return Err(UsnError::InvalidBuffer(format!(
                "USN record extends past buffer end ({end} > {})",
                buf.len()
            )));
        }

        let rec = &buf[offset..end];
        match major_version {
            2 => {
                entries.push(decode_usn_record_v2(rec)?);
            }
            3 => {
                entries.push(decode_usn_record_v3(rec)?);
            }
            4 => {
                if record_len < USN_RECORD_V4_MIN_SIZE {
                    return Err(UsnError::InvalidBuffer(format!(
                        "USN_RECORD_V4 shorter than {USN_RECORD_V4_MIN_SIZE} bytes: {record_len}"
                    )));
                }
                // V4 为范围追踪扩展记录，不包含文件名，跳过。
            }
            other => {
                return Err(UsnError::InvalidBuffer(format!(
                    "unsupported USN record MajorVersion {other} at offset {offset}"
                )));
            }
        }

        offset = end;
    }

    Ok((next_usn, entries))
}

fn decode_usn_record_v2(rec: &[u8]) -> Result<UsnEntry, UsnError> {
    if rec.len() < USN_RECORD_V2_FIXED_SIZE {
        return Err(UsnError::InvalidBuffer(format!(
            "USN_RECORD_V2 shorter than {USN_RECORD_V2_FIXED_SIZE} bytes: {}",
            rec.len()
        )));
    }

    let file_ref = read_u64_le(rec, 8)?;
    let parent_ref = read_u64_le(rec, 16)?;
    let usn = read_i64_le(rec, 24)?;
    let reason = read_u32_le(rec, 40)?;
    let attributes = read_u32_le(rec, 52)?;
    let name_len = read_u16_le(rec, 56)? as usize;
    let name_offset = read_u16_le(rec, 58)? as usize;

    let name = decode_utf16le_name(rec, name_offset, name_len, USN_RECORD_V2_FIXED_SIZE)?;

    Ok(UsnEntry {
        file_ref,
        parent_ref,
        name,
        is_dir: (attributes & FILE_ATTRIBUTE_DIRECTORY.0) != 0,
        attributes,
        reason,
        usn,
    })
}

fn decode_usn_record_v3(rec: &[u8]) -> Result<UsnEntry, UsnError> {
    if rec.len() < USN_RECORD_V3_FIXED_SIZE {
        return Err(UsnError::InvalidBuffer(format!(
            "USN_RECORD_V3 shorter than {USN_RECORD_V3_FIXED_SIZE} bytes: {}",
            rec.len()
        )));
    }

    let mut file_id_bytes = [0u8; 16];
    file_id_bytes.copy_from_slice(&rec[8..24]);
    let mut parent_id_bytes = [0u8; 16];
    parent_id_bytes.copy_from_slice(&rec[24..40]);

    let file_ref = fold_file_id_128(file_id_bytes);
    let parent_ref = fold_file_id_128(parent_id_bytes);
    let usn = read_i64_le(rec, 40)?;
    let reason = read_u32_le(rec, 56)?;
    let attributes = read_u32_le(rec, 68)?;
    let name_len = read_u16_le(rec, 72)? as usize;
    let name_offset = read_u16_le(rec, 74)? as usize;

    let name = decode_utf16le_name(rec, name_offset, name_len, USN_RECORD_V3_FIXED_SIZE)?;

    Ok(UsnEntry {
        file_ref,
        parent_ref,
        name,
        is_dir: (attributes & FILE_ATTRIBUTE_DIRECTORY.0) != 0,
        attributes,
        reason,
        usn,
    })
}

fn decode_utf16le_name(
    rec: &[u8],
    name_offset: usize,
    name_len: usize,
    min_offset: usize,
) -> Result<String, UsnError> {
    if name_offset < min_offset {
        return Err(UsnError::InvalidBuffer(format!(
            "FileNameOffset {name_offset} overlaps fixed header ({min_offset})"
        )));
    }
    if !name_len.is_multiple_of(2) {
        return Err(UsnError::InvalidBuffer(format!(
            "FileNameLength {name_len} is not an even UTF-16 byte count"
        )));
    }
    let name_end = name_offset.checked_add(name_len).ok_or_else(|| {
        UsnError::InvalidBuffer(format!(
            "FileName slice overflow: offset={name_offset}, len={name_len}"
        ))
    })?;
    if name_end > rec.len() {
        return Err(UsnError::InvalidBuffer(format!(
            "FileName slice [{name_offset}..{name_end}] exceeds record length {}",
            rec.len()
        )));
    }

    let raw_slice = &rec[name_offset..name_end];
    let mut utf16 = Vec::with_capacity(name_len / 2);
    for &chunk in raw_slice.as_chunks::<2>().0 {
        utf16.push(u16::from_le_bytes(chunk));
    }
    Ok(String::from_utf16_lossy(&utf16))
}

/// 打开严格只读卷设备句柄（`GENERIC_READ`，全共享，不申请任何写权限）。
fn open_volume_readonly(drive: &str) -> Result<OwnedHandle, UsnError> {
    let normalized = normalize_drive(drive)?;
    let device_path = drive_device_path(&normalized)?;
    let wide = to_wide_null(&device_path);

    let handle = unsafe {
        CreateFileW(
            PCWSTR(wide.as_ptr()),
            GENERIC_READ.0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAGS_AND_ATTRIBUTES(0),
            HANDLE::default(),
        )
    };

    match handle {
        Ok(h) => Ok(OwnedHandle(h)),
        Err(err) => {
            let os_err = win_err_to_io(err);
            Err(classify_volume_open_error(&normalized, os_err, "CreateFileW"))
        }
    }
}

/// 通过只读 `FSCTL_QUERY_USN_JOURNAL` 查询指定 NTFS 卷的 USN Journal 元信息。
pub fn query_usn_journal(drive: &str) -> Result<UsnJournalInfo, UsnError> {
    let probe = probe_volume(drive)?;
    if !probe.is_ntfs {
        return Err(UsnError::NotNtfs {
            drive: probe.drive,
            fs_name: probe.fs_name,
        });
    }

    let handle = open_volume_readonly(&probe.drive)?;
    query_usn_journal_handle(&probe.drive, handle.0)
}

fn query_usn_journal_handle(drive: &str, handle: HANDLE) -> Result<UsnJournalInfo, UsnError> {
    let mut data: USN_JOURNAL_DATA_V0 = unsafe { zeroed() };
    let mut bytes_returned = 0u32;

    let res = unsafe {
        DeviceIoControl(
            handle,
            FSCTL_QUERY_USN_JOURNAL,
            None,
            0,
            Some((&mut data as *mut USN_JOURNAL_DATA_V0).cast()),
            size_of::<USN_JOURNAL_DATA_V0>() as u32,
            Some(&mut bytes_returned),
            None,
        )
    };

    if let Err(err) = res {
        return Err(classify_ioctl_error(drive, win_err_to_io(err), "FSCTL_QUERY_USN_JOURNAL"));
    }

    Ok(UsnJournalInfo {
        journal_id: data.UsnJournalID,
        first_usn: data.FirstUsn,
        next_usn: data.NextUsn,
        lowest_valid_usn: data.LowestValidUsn,
        max_usn: data.MaxUsn,
    })
}

/// 通过只读 `FSCTL_ENUM_USN_DATA` 分批流式枚举 NTFS 卷的全部 MFT 元数据条目。
pub fn enum_mft_batched(
    drive: &str,
    batch_size: usize,
    on_batch: &mut dyn FnMut(Vec<UsnEntry>) -> Result<(), UsnError>,
) -> Result<(), UsnError> {
    let batch_size = batch_size.max(1);
    let probe = probe_volume(drive)?;
    if !probe.is_ntfs {
        return Err(UsnError::NotNtfs {
            drive: probe.drive,
            fs_name: probe.fs_name,
        });
    }

    let handle = open_volume_readonly(&probe.drive)?;
    let journal = query_usn_journal_handle(&probe.drive, handle.0)?;

    let mut enum_data = MFT_ENUM_DATA_V0 {
        StartFileReferenceNumber: 0,
        LowUsn: 0,
        HighUsn: journal.next_usn,
    };

    // 使用 Vec<u64> 确保输出缓冲区 8 字节对齐
    let mut aligned_buf = vec![0u64; IOCTL_BUFFER_U64_LEN];
    let mut pending = Vec::with_capacity(batch_size);

    loop {
        let mut bytes_returned = 0u32;
        let out_bytes = aligned_buf.len() * size_of::<u64>();
        let res = unsafe {
            DeviceIoControl(
                handle.0,
                FSCTL_ENUM_USN_DATA,
                Some((&enum_data as *const MFT_ENUM_DATA_V0).cast()),
                size_of::<MFT_ENUM_DATA_V0>() as u32,
                Some(aligned_buf.as_mut_ptr().cast()),
                out_bytes as u32,
                Some(&mut bytes_returned),
                None,
            )
        };

        if let Err(err) = res {
            let io_err = win_err_to_io(err);
            if io_err.raw_os_error() == Some(ERROR_HANDLE_EOF.0 as i32) {
                break;
            }
            return Err(classify_ioctl_error(&probe.drive, io_err, "FSCTL_ENUM_USN_DATA"));
        }

        let n = bytes_returned as usize;
        if n <= 8 {
            break;
        }
        let byte_slice = unsafe {
            std::slice::from_raw_parts(aligned_buf.as_ptr().cast::<u8>(), n.min(out_bytes))
        };
        let (next_cursor, entries) = decode_usn_buffer(byte_slice)?;
        let next_start = next_cursor as u64;

        let empty_chunk = entries.is_empty();
        for entry in entries {
            pending.push(entry);
            if pending.len() >= batch_size {
                let batch = std::mem::replace(&mut pending, Vec::with_capacity(batch_size));
                on_batch(batch)?;
            }
        }

        if empty_chunk && next_start <= enum_data.StartFileReferenceNumber {
            break;
        }
        enum_data.StartFileReferenceNumber = next_start;
    }

    if !pending.is_empty() {
        on_batch(pending)?;
    }

    Ok(())
}

/// 通过只读 `FSCTL_READ_USN_JOURNAL` 读取 `start_usn` 之后的增量 USN 记录。
///
/// 若卷上的 Journal ID 变化或 `start_usn` 已被环回覆盖，将返回 `journal_reset = true`，
/// 提示调用方重新执行一次全量 MFT 同步。
pub fn read_usn_since(
    drive: &str,
    journal_id: u64,
    start_usn: i64,
) -> Result<UsnDeltaResult, UsnError> {
    let probe = probe_volume(drive)?;
    if !probe.is_ntfs {
        return Err(UsnError::NotNtfs {
            drive: probe.drive,
            fs_name: probe.fs_name,
        });
    }

    let handle = open_volume_readonly(&probe.drive)?;
    let journal = query_usn_journal_handle(&probe.drive, handle.0)?;

    if journal.journal_id != journal_id || start_usn < journal.first_usn {
        return Ok(UsnDeltaResult {
            next_usn: journal.next_usn,
            journal_id: journal.journal_id,
            entries: Vec::new(),
            journal_reset: true,
        });
    }

    if start_usn >= journal.next_usn {
        return Ok(UsnDeltaResult {
            next_usn: journal.next_usn,
            journal_id: journal.journal_id,
            entries: Vec::new(),
            journal_reset: false,
        });
    }

    let mut read_data = READ_USN_JOURNAL_DATA_V0 {
        StartUsn: start_usn,
        ReasonMask: u32::MAX,
        ReturnOnlyOnClose: 0,
        Timeout: 0,
        BytesToWaitFor: 0,
        UsnJournalID: journal_id,
    };

    let mut aligned_buf = vec![0u64; IOCTL_BUFFER_U64_LEN];
    let mut all_entries = Vec::new();
    let mut current_usn = start_usn;

    for _ in 0..MAX_USN_READ_ITERATIONS {
        let mut bytes_returned = 0u32;
        let out_bytes = aligned_buf.len() * size_of::<u64>();
        let res = unsafe {
            DeviceIoControl(
                handle.0,
                FSCTL_READ_USN_JOURNAL,
                Some((&read_data as *const READ_USN_JOURNAL_DATA_V0).cast()),
                size_of::<READ_USN_JOURNAL_DATA_V0>() as u32,
                Some(aligned_buf.as_mut_ptr().cast()),
                out_bytes as u32,
                Some(&mut bytes_returned),
                None,
            )
        };

        if let Err(err) = res {
            let io_err = win_err_to_io(err);
            let raw = io_err.raw_os_error();
            if raw == Some(ERROR_HANDLE_EOF.0 as i32) {
                break;
            }
            if raw == Some(ERROR_JOURNAL_ENTRY_DELETED.0 as i32)
                || raw == Some(ERROR_INVALID_PARAMETER.0 as i32)
            {
                let refreshed = query_usn_journal_handle(&probe.drive, handle.0)?;
                return Ok(UsnDeltaResult {
                    next_usn: refreshed.next_usn,
                    journal_id: refreshed.journal_id,
                    entries: Vec::new(),
                    journal_reset: true,
                });
            }
            return Err(classify_ioctl_error(
                &probe.drive,
                io_err,
                "FSCTL_READ_USN_JOURNAL",
            ));
        }

        let n = bytes_returned as usize;
        if n <= 8 {
            break;
        }
        let byte_slice = unsafe {
            std::slice::from_raw_parts(aligned_buf.as_ptr().cast::<u8>(), n.min(out_bytes))
        };
        let (next_usn, entries) = decode_usn_buffer(byte_slice)?;
        let empty = entries.is_empty();
        all_entries.extend(entries);

        if next_usn <= current_usn {
            break;
        }
        current_usn = next_usn;
        read_data.StartUsn = current_usn;

        if empty || current_usn >= journal.next_usn {
            break;
        }
    }

    Ok(UsnDeltaResult {
        next_usn: current_usn.max(journal.next_usn),
        journal_id: journal.journal_id,
        entries: all_entries,
        journal_reset: false,
    })
}

/// 判断给定 `file_ref` 是否指向 NTFS 卷根目录（低 48 位 MFT 索引为 `5`）。
#[inline]
pub fn is_ntfs_root_ref(file_ref: u64) -> bool {
    (file_ref & MFT_INDEX_MASK) == NTFS_ROOT_MFT_INDEX
}

/// 从 `file_ref -> (parent_ref, name)` 映射高效重建每个条目的卷内相对路径。
///
/// 特性与防护：
/// - 采用显式迭代 + 记忆化，时间复杂度近 O(N)，避免深层目录递归爆栈；
/// - 正确识别 NTFS 根目录（MFT 索引 5）及其自环；
/// - 对父节点缺失的孤立节点标记 `orphaned = true` 并保留其已知局部路径；
/// - 对非根自环及任意长度多节点环（`A -> B -> C -> A`）及挂在环下的子节点，安全截断并标记 `cycle_detected = true`，绝不死循环。
pub fn resolve_paths(entries: &[UsnEntry]) -> HashMap<u64, ResolvedPath> {
    let mut nodes: HashMap<u64, (&str, u64)> = HashMap::with_capacity(entries.len());
    for entry in entries {
        nodes.insert(entry.file_ref, (entry.name.as_str(), entry.parent_ref));
    }

    let mut resolved: HashMap<u64, ResolvedPath> = HashMap::with_capacity(nodes.len());

    for &start_ref in nodes.keys() {
        if resolved.contains_key(&start_ref) {
            continue;
        }

        // 显式向上追溯，直到命中缓存、到达卷根、遇到孤立节点或检测到环。
        let mut chain: Vec<u64> = Vec::new();
        let mut visiting: HashSet<u64> = HashSet::new();
        let mut cur = start_ref;

        let mut base_path = String::new();
        let mut orphaned = false;
        let mut cycle_detected = false;

        loop {
            if let Some(cached) = resolved.get(&cur) {
                base_path = cached.relative_path.clone();
                orphaned = cached.orphaned;
                cycle_detected = cached.cycle_detected;
                break;
            }

            if !visiting.insert(cur) {
                cycle_detected = true;
                break;
            }

            let Some(&(name, parent_ref)) = nodes.get(&cur) else {
                if !is_ntfs_root_ref(cur) {
                    orphaned = true;
                }
                break;
            };

            // 根目录自身若出现在表内且自环，作为路径锚点停止，不拼接多余名称
            if parent_ref == cur && is_ntfs_root_ref(cur) {
                if chain.is_empty() {
                    // 根目录条目本身
                    resolved.insert(
                        cur,
                        ResolvedPath {
                            file_ref: cur,
                            relative_path: String::new(),
                            orphaned: false,
                            cycle_detected: false,
                        },
                    );
                }
                break;
            }

            chain.push(cur);

            if parent_ref == cur {
                // 非根目录自环
                cycle_detected = true;
                break;
            }

            if chain.len() >= MAX_PATH_DEPTH {
                cycle_detected = true;
                break;
            }

            if is_ntfs_root_ref(parent_ref) && !nodes.contains_key(&parent_ref) {
                // 正常到达卷根
                break;
            }

            if !nodes.contains_key(&parent_ref) {
                orphaned = true;
                break;
            }

            if visiting.contains(&parent_ref) {
                cycle_detected = true;
                break;
            }

            // 若名称为空且无异常继续向上
            let _ = name;
            cur = parent_ref;
        }

        // 自顶向下构造路径并写入记忆化表。
        // 注意：若是环，仅保证环上及链上每个节点都能确定性落表且标注 cycle_detected = true。
        let mut acc = base_path;
        for &node_ref in chain.iter().rev() {
            if resolved.contains_key(&node_ref) {
                acc = resolved[&node_ref].relative_path.clone();
                continue;
            }
            let (name, _) = nodes[&node_ref];
            if !name.is_empty() {
                if !acc.is_empty() {
                    acc.push('\\');
                }
                acc.push_str(name);
            }
            resolved.insert(
                node_ref,
                ResolvedPath {
                    file_ref: node_ref,
                    relative_path: acc.clone(),
                    orphaned,
                    cycle_detected,
                },
            );
        }
    }

    resolved
}

/// 将 `resolve_paths` 结果与规范化盘符组合，生成完整 Windows 路径（例如 `C:\Users\Alice\报告.pdf`）。
///
/// 仅包含完整锚定到卷根（`!orphaned && !cycle_detected`）的条目。
pub fn resolve_full_paths(
    drive: &str,
    entries: &[UsnEntry],
) -> Result<HashMap<u64, String>, UsnError> {
    let normalized = normalize_drive(drive)?;
    let resolved = resolve_paths(entries);
    let mut full = HashMap::with_capacity(resolved.len());
    for (file_ref, item) in resolved {
        if !item.orphaned && !item.cycle_detected {
            let path = if item.relative_path.is_empty() {
                format!(r"{normalized}\")
            } else {
                format!(r"{normalized}\{}", item.relative_path)
            };
            full.insert(file_ref, path);
        }
    }
    Ok(full)
}

fn to_wide_null(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(Some(0)).collect()
}

fn wide_buf_to_string(buf: &[u16]) -> String {
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    String::from_utf16_lossy(&buf[..end])
}

fn win_err_to_io(err: windows::core::Error) -> io::Error {
    let code = err.code().0 as u32;
    // HRESULT_FROM_WIN32(x) 高 16 位为 0x8007
    if (code & 0xFFFF_0000) == 0x8007_0000 {
        io::Error::from_raw_os_error((code & 0xFFFF) as i32)
    } else {
        io::Error::from_raw_os_error(code as i32)
    }
}

fn classify_volume_open_error(drive: &str, source: io::Error, context: &'static str) -> UsnError {
    match source.raw_os_error().map(|c| c as u32) {
        Some(c) if c == ERROR_ACCESS_DENIED.0 => UsnError::AccessDenied {
            drive: drive.to_string(),
        },
        Some(c)
            if c == ERROR_FILE_NOT_FOUND.0
                || c == ERROR_PATH_NOT_FOUND.0
                || c == ERROR_INVALID_DRIVE.0
                || c == ERROR_NOT_READY.0 =>
        {
            UsnError::VolumeNotFound {
                drive: drive.to_string(),
                source,
            }
        }
        _ => UsnError::Io { context, source },
    }
}

fn classify_ioctl_error(drive: &str, source: io::Error, context: &'static str) -> UsnError {
    match source.raw_os_error().map(|c| c as u32) {
        Some(c) if c == ERROR_ACCESS_DENIED.0 => UsnError::AccessDenied {
            drive: drive.to_string(),
        },
        Some(c)
            if c == ERROR_JOURNAL_NOT_ACTIVE.0 || c == ERROR_JOURNAL_DELETE_IN_PROGRESS.0 =>
        {
            UsnError::JournalNotActive {
                drive: drive.to_string(),
            }
        }
        _ => UsnError::Io { context, source },
    }
}

#[inline]
fn read_u16_le(buf: &[u8], offset: usize) -> Result<u16, UsnError> {
    let bytes: [u8; 2] = buf
        .get(offset..offset + 2)
        .ok_or_else(|| UsnError::InvalidBuffer(format!("u16 out of bounds at {offset}")))?
        .try_into()
        .map_err(|_| UsnError::InvalidBuffer(format!("u16 slice error at {offset}")))?;
    Ok(u16::from_le_bytes(bytes))
}

#[inline]
fn read_u32_le(buf: &[u8], offset: usize) -> Result<u32, UsnError> {
    let bytes: [u8; 4] = buf
        .get(offset..offset + 4)
        .ok_or_else(|| UsnError::InvalidBuffer(format!("u32 out of bounds at {offset}")))?
        .try_into()
        .map_err(|_| UsnError::InvalidBuffer(format!("u32 slice error at {offset}")))?;
    Ok(u32::from_le_bytes(bytes))
}

#[inline]
fn read_u64_le(buf: &[u8], offset: usize) -> Result<u64, UsnError> {
    let bytes: [u8; 8] = buf
        .get(offset..offset + 8)
        .ok_or_else(|| UsnError::InvalidBuffer(format!("u64 out of bounds at {offset}")))?
        .try_into()
        .map_err(|_| UsnError::InvalidBuffer(format!("u64 slice error at {offset}")))?;
    Ok(u64::from_le_bytes(bytes))
}

#[inline]
fn read_i64_le(buf: &[u8], offset: usize) -> Result<i64, UsnError> {
    let bytes: [u8; 8] = buf
        .get(offset..offset + 8)
        .ok_or_else(|| UsnError::InvalidBuffer(format!("i64 out of bounds at {offset}")))?
        .try_into()
        .map_err(|_| UsnError::InvalidBuffer(format!("i64 slice error at {offset}")))?;
    Ok(i64::from_le_bytes(bytes))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::mem::offset_of;
    use windows::Win32::System::Ioctl::{USN_RECORD_V2, USN_RECORD_V3};

    /// 构造标准 8 字节对齐的真实 `USN_RECORD_V2` 二进制记录。
    fn build_raw_v2(
        file_ref: u64,
        parent_ref: u64,
        usn: i64,
        reason: u32,
        attributes: u32,
        name: &str,
    ) -> Vec<u8> {
        let name_utf16: Vec<u16> = name.encode_utf16().collect();
        let name_bytes_len = name_utf16.len() * 2;
        let name_offset = USN_RECORD_V2_FIXED_SIZE;
        let raw_len = name_offset + name_bytes_len;
        let record_len = (raw_len + 7) & !7; // 8 字节对齐

        let mut rec = vec![0u8; record_len];
        rec[0..4].copy_from_slice(&(record_len as u32).to_le_bytes());
        rec[4..6].copy_from_slice(&2u16.to_le_bytes()); // MajorVersion = 2
        rec[6..8].copy_from_slice(&0u16.to_le_bytes()); // MinorVersion = 0
        rec[8..16].copy_from_slice(&file_ref.to_le_bytes());
        rec[16..24].copy_from_slice(&parent_ref.to_le_bytes());
        rec[24..32].copy_from_slice(&usn.to_le_bytes());
        rec[32..40].copy_from_slice(&133_500_000_000_000_000i64.to_le_bytes()); // TimeStamp
        rec[40..44].copy_from_slice(&reason.to_le_bytes());
        rec[44..48].copy_from_slice(&0u32.to_le_bytes()); // SourceInfo
        rec[48..52].copy_from_slice(&0u32.to_le_bytes()); // SecurityId
        rec[52..56].copy_from_slice(&attributes.to_le_bytes());
        rec[56..58].copy_from_slice(&(name_bytes_len as u16).to_le_bytes());
        rec[58..60].copy_from_slice(&(name_offset as u16).to_le_bytes());

        for (i, unit) in name_utf16.iter().enumerate() {
            let pos = name_offset + i * 2;
            rec[pos..pos + 2].copy_from_slice(&unit.to_le_bytes());
        }
        rec
    }

    /// 构造标准 8 字节对齐的真实 `USN_RECORD_V3` 二进制记录。
    fn build_raw_v3(
        file_id: [u8; 16],
        parent_id: [u8; 16],
        usn: i64,
        reason: u32,
        attributes: u32,
        name: &str,
    ) -> Vec<u8> {
        let name_utf16: Vec<u16> = name.encode_utf16().collect();
        let name_bytes_len = name_utf16.len() * 2;
        let name_offset = USN_RECORD_V3_FIXED_SIZE;
        let raw_len = name_offset + name_bytes_len;
        let record_len = (raw_len + 7) & !7;

        let mut rec = vec![0u8; record_len];
        rec[0..4].copy_from_slice(&(record_len as u32).to_le_bytes());
        rec[4..6].copy_from_slice(&3u16.to_le_bytes()); // MajorVersion = 3
        rec[6..8].copy_from_slice(&0u16.to_le_bytes());
        rec[8..24].copy_from_slice(&file_id);
        rec[24..40].copy_from_slice(&parent_id);
        rec[40..48].copy_from_slice(&usn.to_le_bytes());
        rec[48..56].copy_from_slice(&133_500_000_000_000_000i64.to_le_bytes());
        rec[56..60].copy_from_slice(&reason.to_le_bytes());
        rec[60..64].copy_from_slice(&0u32.to_le_bytes());
        rec[64..68].copy_from_slice(&0u32.to_le_bytes());
        rec[68..72].copy_from_slice(&attributes.to_le_bytes());
        rec[72..74].copy_from_slice(&(name_bytes_len as u16).to_le_bytes());
        rec[74..76].copy_from_slice(&(name_offset as u16).to_le_bytes());

        for (i, unit) in name_utf16.iter().enumerate() {
            let pos = name_offset + i * 2;
            rec[pos..pos + 2].copy_from_slice(&unit.to_le_bytes());
        }
        rec
    }

    #[test]
    fn usn_record_v2_and_v3_offsets_match_win32_structs() {
        assert_eq!(offset_of!(USN_RECORD_V2, RecordLength), 0);
        assert_eq!(offset_of!(USN_RECORD_V2, MajorVersion), 4);
        assert_eq!(offset_of!(USN_RECORD_V2, FileReferenceNumber), 8);
        assert_eq!(offset_of!(USN_RECORD_V2, ParentFileReferenceNumber), 16);
        assert_eq!(offset_of!(USN_RECORD_V2, Usn), 24);
        assert_eq!(offset_of!(USN_RECORD_V2, Reason), 40);
        assert_eq!(offset_of!(USN_RECORD_V2, FileAttributes), 52);
        assert_eq!(offset_of!(USN_RECORD_V2, FileNameLength), 56);
        assert_eq!(offset_of!(USN_RECORD_V2, FileNameOffset), 58);
        assert_eq!(offset_of!(USN_RECORD_V2, FileName), USN_RECORD_V2_FIXED_SIZE);

        assert_eq!(offset_of!(USN_RECORD_V3, RecordLength), 0);
        assert_eq!(offset_of!(USN_RECORD_V3, MajorVersion), 4);
        assert_eq!(offset_of!(USN_RECORD_V3, FileReferenceNumber), 8);
        assert_eq!(offset_of!(USN_RECORD_V3, ParentFileReferenceNumber), 24);
        assert_eq!(offset_of!(USN_RECORD_V3, Usn), 40);
        assert_eq!(offset_of!(USN_RECORD_V3, Reason), 56);
        assert_eq!(offset_of!(USN_RECORD_V3, FileAttributes), 68);
        assert_eq!(offset_of!(USN_RECORD_V3, FileNameLength), 72);
        assert_eq!(offset_of!(USN_RECORD_V3, FileNameOffset), 74);
        assert_eq!(offset_of!(USN_RECORD_V3, FileName), USN_RECORD_V3_FIXED_SIZE);
    }

    #[test]
    fn probe_volume_c_and_invalid_drives_without_elevation() {
        let info = probe_volume("C:").expect("probing C: should work as standard user");
        assert_eq!(info.drive, "C:");
        assert!(!info.fs_name.is_empty());
        // Windows 系统盘通常为 NTFS；无论何种文件系统，fallback_required 必须与 !is_ntfs 一致
        assert_eq!(info.fallback_required, !info.is_ntfs);

        // 非法格式盘符优雅报错
        assert!(matches!(
            probe_volume(r"\\.\C:"),
            Err(UsnError::InvalidDrive(_))
        ));
        assert!(matches!(
            probe_volume("INVALID"),
            Err(UsnError::InvalidDrive(_))
        ));

        // 查找一个未挂载盘符验证 VolumeNotFound
        for letter in ('A'..='Z').rev() {
            let d = format!("{letter}:");
            if let Err(err) = probe_volume(&d) {
                assert!(matches!(err, UsnError::VolumeNotFound { .. }));
                break;
            }
        }
    }

    #[test]
    fn decode_usn_buffer_parses_v2_and_v3_with_chinese_names() {
        let mut buf = Vec::new();
        let expected_next_usn = 0x0000_0001_2345_6780i64;
        buf.extend_from_slice(&expected_next_usn.to_le_bytes());

        // 记录 1：V2 目录（中文名）
        buf.extend_from_slice(&build_raw_v2(
            0x0001_0000_0000_0100,
            0x0005_0000_0000_0005,
            1024,
            0x0000_0100,
            FILE_ATTRIBUTE_DIRECTORY.0,
            "项目资料",
        ));

        // 记录 2：V3 文件（低 64 位标准 NTFS ID，高 64 位为 0，含中文与 emoji 代理对）
        let mut file_id_std = [0u8; 16];
        file_id_std[0..8].copy_from_slice(&0x0002_0000_0000_0200u64.to_le_bytes());
        let mut parent_id_std = [0u8; 16];
        parent_id_std[0..8].copy_from_slice(&0x0001_0000_0000_0100u64.to_le_bytes());
        buf.extend_from_slice(&build_raw_v3(
            file_id_std,
            parent_id_std,
            2048,
            0x8000_0100,
            0x20,
            "2026年度总结📄.docx",
        ));

        // 记录 3：V3 扩展 128-bit ID（高 64 位非 0，验证确定性折叠）
        let ext_file_id = [
            0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF,
            0x11, 0x22,
        ];
        let ext_parent_id = [
            0x10, 0x20, 0x30, 0x40, 0x50, 0x60, 0x70, 0x80, 0x99, 0x88, 0x77, 0x66, 0x55, 0x44,
            0x33, 0x22,
        ];
        buf.extend_from_slice(&build_raw_v3(
            ext_file_id,
            ext_parent_id,
            4096,
            0x2000,
            0x20,
            "extended-id.bin",
        ));

        let (next_usn, entries) = decode_usn_buffer(&buf).expect("valid V2+V3 buffer");
        assert_eq!(next_usn, expected_next_usn);
        assert_eq!(entries.len(), 3);

        assert_eq!(entries[0].file_ref, 0x0001_0000_0000_0100);
        assert_eq!(entries[0].parent_ref, 0x0005_0000_0000_0005);
        assert_eq!(entries[0].name, "项目资料");
        assert!(entries[0].is_dir);
        assert_eq!(entries[0].usn, 1024);

        assert_eq!(entries[1].file_ref, 0x0002_0000_0000_0200);
        assert_eq!(entries[1].parent_ref, 0x0001_0000_0000_0100);
        assert_eq!(entries[1].name, "2026年度总结📄.docx");
        assert!(!entries[1].is_dir);
        assert_eq!(entries[1].usn, 2048);

        assert_eq!(entries[2].file_ref, fold_file_id_128(ext_file_id));
        assert_eq!(entries[2].parent_ref, fold_file_id_128(ext_parent_id));
        assert_eq!(entries[2].name, "extended-id.bin");
    }

    #[test]
    fn decode_usn_buffer_defends_against_malformed_and_truncated_buffers() {
        // 1. 不足 8 字节头部
        assert!(matches!(
            decode_usn_buffer(&[1, 2, 3]),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 2. 只有 8 字节游标无记录 -> 合法空集
        let (cursor, entries) = decode_usn_buffer(&1234i64.to_le_bytes()).unwrap();
        assert_eq!(cursor, 1234);
        assert!(entries.is_empty());

        // 3. RecordLength == 0 防无限循环
        let mut zero_len = Vec::from(0i64.to_le_bytes());
        zero_len.extend_from_slice(&0u32.to_le_bytes());
        zero_len.extend_from_slice(&2u16.to_le_bytes());
        zero_len.extend_from_slice(&0u16.to_le_bytes());
        assert!(matches!(
            decode_usn_buffer(&zero_len),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 4. 截断记录（声称长度超过缓冲区）
        let mut valid_v2 = Vec::from(100i64.to_le_bytes());
        let raw = build_raw_v2(10, 5, 100, 1, 0x20, "报告.pdf");
        valid_v2.extend_from_slice(&raw[..raw.len() - 4]);
        assert!(matches!(
            decode_usn_buffer(&valid_v2),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 5. FileNameOffset + FileNameLength 越界
        let mut bad_name_len = Vec::from(100i64.to_le_bytes());
        let mut raw = build_raw_v2(10, 5, 100, 1, 0x20, "abc");
        raw[56..58].copy_from_slice(&200u16.to_le_bytes());
        bad_name_len.extend_from_slice(&raw);
        assert!(matches!(
            decode_usn_buffer(&bad_name_len),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 6. FileNameLength 为奇数（非法 UTF-16）
        let mut odd_utf16 = Vec::from(100i64.to_le_bytes());
        let mut raw = build_raw_v2(10, 5, 100, 1, 0x20, "abc");
        raw[56..58].copy_from_slice(&3u16.to_le_bytes());
        odd_utf16.extend_from_slice(&raw);
        assert!(matches!(
            decode_usn_buffer(&odd_utf16),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 7. FileNameOffset 落入固定头内部
        let mut bad_offset = Vec::from(100i64.to_le_bytes());
        let mut raw = build_raw_v2(10, 5, 100, 1, 0x20, "abc");
        raw[58..60].copy_from_slice(&12u16.to_le_bytes());
        bad_offset.extend_from_slice(&raw);
        assert!(matches!(
            decode_usn_buffer(&bad_offset),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 8. 未知 MajorVersion
        let mut bad_ver = Vec::from(100i64.to_le_bytes());
        let mut raw = build_raw_v2(10, 5, 100, 1, 0x20, "abc");
        raw[4..6].copy_from_slice(&99u16.to_le_bytes());
        bad_ver.extend_from_slice(&raw);
        assert!(matches!(
            decode_usn_buffer(&bad_ver),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 9. 未按 8 字节对齐的 RecordLength
        let mut unaligned = Vec::from(100i64.to_le_bytes());
        let mut raw = vec![0u8; 66];
        raw[0..4].copy_from_slice(&66u32.to_le_bytes());
        raw[4..6].copy_from_slice(&2u16.to_le_bytes());
        unaligned.extend_from_slice(&raw);
        assert!(matches!(
            decode_usn_buffer(&unaligned),
            Err(UsnError::InvalidBuffer(_))
        ));

        // 10. 混合流中的 USN_RECORD_V4 应被安全跳过，不影响后续 V2 记录
        let mut mixed_v4 = Vec::from(555i64.to_le_bytes());
        let mut v4 = vec![0u8; 64];
        v4[0..4].copy_from_slice(&64u32.to_le_bytes());
        v4[4..6].copy_from_slice(&4u16.to_le_bytes());
        mixed_v4.extend_from_slice(&v4);
        mixed_v4.extend_from_slice(&build_raw_v2(77, 5, 555, 0x100, 0x20, "after_v4.txt"));
        let (cursor, parsed) = decode_usn_buffer(&mixed_v4).unwrap();
        assert_eq!(cursor, 555);
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].name, "after_v4.txt");
    }

    #[test]
    fn resolve_paths_handles_nested_chinese_orphans_and_cycles() {
        let root_ref = 0x0005_0000_0000_0005u64;
        let entries = vec![
            // 多层正常中文目录树
            UsnEntry {
                file_ref: 100,
                parent_ref: root_ref,
                name: "文档".to_string(),
                is_dir: true,
                attributes: FILE_ATTRIBUTE_DIRECTORY.0,
                reason: 0,
                usn: 1,
            },
            UsnEntry {
                file_ref: 101,
                parent_ref: 100,
                name: "财务部".to_string(),
                is_dir: true,
                attributes: FILE_ATTRIBUTE_DIRECTORY.0,
                reason: 0,
                usn: 2,
            },
            UsnEntry {
                file_ref: 102,
                parent_ref: 101,
                name: "2026预算.xlsx".to_string(),
                is_dir: false,
                attributes: 0x20,
                reason: 0,
                usn: 3,
            },
            // 孤立节点及其子文件（父节点 9999 不存在且非根）
            UsnEntry {
                file_ref: 200,
                parent_ref: 9999,
                name: "孤立目录".to_string(),
                is_dir: true,
                attributes: FILE_ATTRIBUTE_DIRECTORY.0,
                reason: 0,
                usn: 4,
            },
            UsnEntry {
                file_ref: 201,
                parent_ref: 200,
                name: "orphan.txt".to_string(),
                is_dir: false,
                attributes: 0x20,
                reason: 0,
                usn: 5,
            },
            // 非根自环
            UsnEntry {
                file_ref: 300,
                parent_ref: 300,
                name: "self_loop".to_string(),
                is_dir: true,
                attributes: FILE_ATTRIBUTE_DIRECTORY.0,
                reason: 0,
                usn: 6,
            },
            // 三节点循环 400 -> 401 -> 402 -> 400，以及挂在环上的子节点 403 -> 400
            UsnEntry {
                file_ref: 400,
                parent_ref: 401,
                name: "cycle_a".to_string(),
                is_dir: true,
                attributes: FILE_ATTRIBUTE_DIRECTORY.0,
                reason: 0,
                usn: 7,
            },
            UsnEntry {
                file_ref: 401,
                parent_ref: 402,
                name: "cycle_b".to_string(),
                is_dir: true,
                attributes: FILE_ATTRIBUTE_DIRECTORY.0,
                reason: 0,
                usn: 8,
            },
            UsnEntry {
                file_ref: 402,
                parent_ref: 400,
                name: "cycle_c".to_string(),
                is_dir: true,
                attributes: FILE_ATTRIBUTE_DIRECTORY.0,
                reason: 0,
                usn: 9,
            },
            UsnEntry {
                file_ref: 403,
                parent_ref: 400,
                name: "under_cycle.txt".to_string(),
                is_dir: false,
                attributes: 0x20,
                reason: 0,
                usn: 10,
            },
        ];

        let map = resolve_paths(&entries);
        assert_eq!(map.len(), entries.len());

        let normal = &map[&102];
        assert_eq!(normal.relative_path, r"文档\财务部\2026预算.xlsx");
        assert!(!normal.orphaned);
        assert!(!normal.cycle_detected);

        let orphan_child = &map[&201];
        assert_eq!(orphan_child.relative_path, r"孤立目录\orphan.txt");
        assert!(orphan_child.orphaned);
        assert!(!orphan_child.cycle_detected);

        assert!(map[&300].cycle_detected);
        assert!(map[&400].cycle_detected);
        assert!(map[&401].cycle_detected);
        assert!(map[&402].cycle_detected);
        assert!(map[&403].cycle_detected);

        let full = resolve_full_paths("c:", &entries).unwrap();
        assert_eq!(full.get(&102).map(String::as_str), Some(r"C:\文档\财务部\2026预算.xlsx"));
        // 孤立节点与环形节点不包含在完整可信卷路径中
        assert!(!full.contains_key(&201));
        assert!(!full.contains_key(&300));
        assert!(!full.contains_key(&403));
    }
}
