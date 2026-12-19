//! 安全移入系统回收站（Win32 `SHFileOperationW` + 可注入 `TrashExecutor` trait）。
//!
//! 关键安全与数据一致性保障：
//! - 严禁直接硬删用户文件，一律使用 `FO_DELETE` + `FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI`；
//! - 严格构造双 NUL 结尾 UTF-16 `pFrom` 缓冲区，并剥离 `\\?\` 扩展前缀（避免 `SHFileOperationW` 报 0x402）；
//! - **删除前探测并记录 `is_dir`**（对齐 v1.6.0 `trash_files` 修复）：避免删除后再探测导致目录被误判为普通文件、
//!   从而漏清 `catalog.db` / `sync_outbox(DirRemoved)` 的历史缺陷。

use std::fs;
use std::path::{Path, PathBuf};

use fb_storage::{OutboxKind, UserRepo};
use serde::{Deserialize, Serialize};
use tracing::warn;

use crate::error::{FsOpsError, FsOpsResult};
use crate::path_util::{new_batch_id, to_abs_clean};

/// Win32 `SHFileOperationW`：`FO_DELETE`。
pub const SH_FO_DELETE: u32 = 0x0003;
/// Win32 `SHFileOperationW`：`FOF_SILENT`。
pub const SH_FOF_SILENT: u16 = 0x0004;
/// Win32 `SHFileOperationW`：`FOF_NOCONFIRMATION`。
pub const SH_FOF_NOCONFIRMATION: u16 = 0x0010;
/// Win32 `SHFileOperationW`：`FOF_ALLOWUNDO`（送入回收站而非永久删除）。
pub const SH_FOF_ALLOWUNDO: u16 = 0x0040;
/// Win32 `SHFileOperationW`：`FOF_NOERRORUI`。
pub const SH_FOF_NOERRORUI: u16 = 0x0400;

/// 默认安全回收站标志组合。
pub const DEFAULT_TRASH_FLAGS: u16 =
    SH_FOF_ALLOWUNDO | SH_FOF_NOCONFIRMATION | SH_FOF_SILENT | SH_FOF_NOERRORUI;

/// 构造给 Win32 `SHFileOperationW` 的只读参数快照（便于离线单测校验双 NUL UTF-16 与标志位）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ShFileOpParams {
    pub w_func: u32,
    pub f_flags: u16,
    /// 双 NUL 结尾 UTF-16LE `pFrom` 缓冲区（`[..., 0, 0]`）。
    pub p_from: Vec<u16>,
}

/// 构造 Win32 `SHFileOperationW` 要求的双 NUL 结尾 UTF-16 `pFrom` 缓冲区。
///
/// 规则：
/// - 至少包含 1 个有效路径；
/// - 每个路径规范化为不含 `\\?\` 前缀的绝对路径，且禁止包含内嵌 NUL (`\0`) 字符；
/// - 每个路径末尾追加单个 `0u16`，全部路径结束后再追加 1 个终止 `0u16`（双 NUL 结尾）。
pub fn encode_shfileop_pfrom<P: AsRef<Path>>(paths: &[P]) -> FsOpsResult<Vec<u16>> {
    if paths.is_empty() {
        return Err(FsOpsError::InvalidInput("回收站路径列表不能为空".into()));
    }
    let mut buf: Vec<u16> = Vec::new();
    for p in paths {
        let abs = to_abs_clean(p.as_ref())?;
        let units = encode_path_utf16(&abs)?;
        if units.is_empty() {
            return Err(FsOpsError::InvalidInput("回收站路径不能为空".into()));
        }
        buf.extend_from_slice(&units);
        buf.push(0);
    }
    // 终止列表的第二个 NUL
    buf.push(0);
    Ok(buf)
}

/// 为单个路径构造 `SHFileOperationW` 参数快照（含双 NUL UTF-16 `pFrom` 与 `FO_DELETE` 标志）。
pub fn build_shfileop_params(path: impl AsRef<Path>) -> FsOpsResult<ShFileOpParams> {
    let p_from = encode_shfileop_pfrom(&[path.as_ref()])?;
    Ok(ShFileOpParams {
        w_func: SH_FO_DELETE,
        f_flags: DEFAULT_TRASH_FLAGS,
        p_from,
    })
}

fn encode_path_utf16(path: &Path) -> FsOpsResult<Vec<u16>> {
    #[cfg(windows)]
    let units: Vec<u16> = {
        use std::os::windows::ffi::OsStrExt;
        path.as_os_str().encode_wide().collect()
    };
    #[cfg(not(windows))]
    let units: Vec<u16> = path.to_string_lossy().encode_utf16().collect();

    if units.contains(&0) {
        return Err(FsOpsError::InvalidInput(
            "路径包含非法 NUL 字符，拒绝传入 SHFileOperationW".into(),
        ));
    }
    Ok(units)
}

/// 可注入的回收站执行器抽象，方便离线单测完全隔离系统真实回收站。
pub trait TrashExecutor: Send + Sync {
    /// 将单个已存在的文件或目录安全移入回收站。
    fn send_to_recycle_bin(&self, path: &Path) -> FsOpsResult<()>;
}

/// 真实 Windows 系统回收站执行器（基于 `shell32::SHFileOperationW`）。
#[derive(Debug, Default, Clone, Copy)]
pub struct Win32TrashExecutor;

impl TrashExecutor for Win32TrashExecutor {
    fn send_to_recycle_bin(&self, path: &Path) -> FsOpsResult<()> {
        let abs = to_abs_clean(path)?;
        if fs::symlink_metadata(&abs).is_err() {
            return Err(FsOpsError::NotFound(abs.to_string_lossy().into_owned()));
        }
        let params = build_shfileop_params(&abs)?;
        invoke_shfileop_delete(&params)
    }
}

#[cfg(windows)]
fn invoke_shfileop_delete(params: &ShFileOpParams) -> FsOpsResult<()> {
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{BOOL, HWND};
    use windows::Win32::UI::Shell::{SHFileOperationW, SHFILEOPSTRUCTW};

    // 防御性校验：保证传入 Win32 的缓冲区严格以双 NUL 结尾。
    if params.p_from.len() < 3
        || params.p_from[params.p_from.len() - 1] != 0
        || params.p_from[params.p_from.len() - 2] != 0
    {
        return Err(FsOpsError::InvalidInput(
            "SHFileOperationW pFrom 未以双 NUL 结尾".into(),
        ));
    }

    let mut op = SHFILEOPSTRUCTW {
        hwnd: HWND::default(),
        wFunc: params.w_func,
        pFrom: PCWSTR(params.p_from.as_ptr()),
        pTo: PCWSTR::null(),
        fFlags: params.f_flags,
        fAnyOperationsAborted: BOOL(0),
        hNameMappings: std::ptr::null_mut(),
        lpszProgressTitle: PCWSTR::null(),
    };

    // SAFETY: `params.p_from` 在本次同步调用期间存活且严格以双 NUL 结尾；
    // `pTo` / `lpszProgressTitle` 为空指针（`FO_DELETE` 不读取目标路径）。
    let ret = unsafe { SHFileOperationW(&mut op) };
    if ret != 0 {
        return Err(FsOpsError::TrashFailed {
            code: ret,
            message: format!("SHFileOperationW 返回非零错误码 {ret}"),
        });
    }
    if op.fAnyOperationsAborted.as_bool() {
        return Err(FsOpsError::TrashAborted);
    }
    Ok(())
}

#[cfg(not(windows))]
fn invoke_shfileop_delete(_params: &ShFileOpParams) -> FsOpsResult<()> {
    Err(FsOpsError::Other(anyhow::anyhow!(
        "Win32TrashExecutor 仅支持 Windows 平台"
    )))
}

/// 使用默认 Win32 执行器将单个路径送入系统回收站。
pub fn send_to_recycle_bin(path: impl AsRef<Path>) -> FsOpsResult<()> {
    Win32TrashExecutor.send_to_recycle_bin(path.as_ref())
}

/// 单个文件/目录移入回收站的执行结果（对齐 `backend/api.py::trash_files`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrashItemResult {
    pub path: String,
    pub ok: bool,
    /// 删除前探测记录是否为目录（供调用方同步清理 `catalog.db` / `sync_outbox`）。
    pub is_dir: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// 批量移入回收站返回值（对齐 `backend/api.py::trash_files`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TrashFilesResponse {
    pub batch_id: String,
    pub results: Vec<TrashItemResult>,
}

/// 批量将文件/目录移入系统回收站（默认使用 [`Win32TrashExecutor`]），
/// 记录 `operations` 与 `sync_outbox`（按删除前探测的 `is_dir` 精准写入 `DirRemoved` 或 `PathRemoved`）。
pub fn trash_files<P: AsRef<Path>>(
    paths: &[P],
    user_repo: Option<&UserRepo>,
) -> TrashFilesResponse {
    trash_files_with_executor(paths, user_repo, &Win32TrashExecutor)
}

/// 使用可注入 [`TrashExecutor`] 批量移入回收站。
pub fn trash_files_with_executor<P: AsRef<Path>, E: TrashExecutor>(
    paths: &[P],
    user_repo: Option<&UserRepo>,
    executor: &E,
) -> TrashFilesResponse {
    let batch_id = new_batch_id();
    let mut results = Vec::with_capacity(paths.len());

    for raw in paths {
        let abs: PathBuf = match to_abs_clean(raw.as_ref()) {
            Ok(p) => p,
            Err(e) => {
                results.push(TrashItemResult {
                    path: raw.as_ref().to_string_lossy().into_owned(),
                    ok: false,
                    is_dir: false,
                    error: Some(e.to_string()),
                });
                continue;
            }
        };
        let path_str = abs.to_string_lossy().into_owned();

        // 关键：在调用回收站 API 删除之前记录 is_dir！
        // 删后路径已从磁盘消失，若事后探测会误判为 false 导致目录索引漏清。
        let meta = match fs::symlink_metadata(&abs) {
            Ok(m) => m,
            Err(_) => {
                results.push(TrashItemResult {
                    path: path_str,
                    ok: false,
                    is_dir: false,
                    error: Some("文件或目录不存在".into()),
                });
                continue;
            }
        };
        let is_dir = meta.is_dir();

        match executor.send_to_recycle_bin(&abs) {
            Ok(()) => {
                if let Some(repo) = user_repo {
                    if let Err(e) = repo.log_operation(&batch_id, "trash", &path_str, "回收站") {
                        warn!(path = %path_str, error = %e, "trash_files log_operation 失败");
                    }
                    let outbox_kind = if is_dir {
                        OutboxKind::DirRemoved
                    } else {
                        OutboxKind::PathRemoved
                    };
                    if let Err(e) = repo.enqueue_outbox(outbox_kind, &path_str, "") {
                        warn!(path = %path_str, error = %e, "trash_files enqueue_outbox 失败");
                    }
                }
                results.push(TrashItemResult {
                    path: path_str,
                    ok: true,
                    is_dir,
                    error: None,
                });
            }
            Err(e) => {
                results.push(TrashItemResult {
                    path: path_str,
                    ok: false,
                    is_dir,
                    error: Some(e.to_string()),
                });
            }
        }
    }

    TrashFilesResponse { batch_id, results }
}
