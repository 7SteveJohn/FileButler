//! 数据目录指针（`datadir.txt`）管理与 Win32 磁盘水位检测。
//!
//! 严格对齐既有 `backend/db.py` 语义：
//! - 默认目录固定存放指针文件 `datadir.txt`（绝不在测试中硬编码污染 `%APPDATA%\FileButler`）；
//! - 支持通过 [`DataDirStore::new`] 显式注入 `default_dir`；
//! - `pointer_issue()` 探测指针指向但已不存在/非目录的异常路径，并自动回落到 `default_dir`；
//! - `disk_status(data_dir)` 调用 Win32 `GetDiskFreeSpaceExW`，计算剩余/总容量及
//!   10 GB 预警（`warning`）与 3 GB 红线熔断（`critical`）标志。

use std::ffi::OsStr;
use std::os::windows::ffi::OsStrExt;
use std::path::{Component, Path, PathBuf};

use serde::{Deserialize, Serialize};
use tracing::warn;
use windows::core::PCWSTR;
use windows::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;

use crate::error::{StorageError, StorageResult};

/// 指针文件名（存放在 `default_dir` 下，与 v1 100% 兼容）。
pub const DATADIR_MARKER_FILE: &str = "datadir.txt";

/// 默认磁盘预警阈值（GB）。
pub const DISK_WARN_DEFAULT_GB: f64 = 10.0;

/// 默认磁盘熔断红线阈值（GB）。
pub const DISK_CRITICAL_DEFAULT_GB: f64 = 3.0;

const BYTES_PER_GB: f64 = 1024.0 * 1024.0 * 1024.0;

const UNSAFE_SYSTEM_DIRS: &[&str] = &[
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
];

/// 数据目录解析结果。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ResolvedDataDir {
    /// 当前实际生效的数据目录（指针失效时回落为 `default_dir`）。
    pub current: PathBuf,
    /// 默认基准目录（`datadir.txt` 所在目录）。
    pub default_dir: PathBuf,
    /// 当前目录是否等于默认目录。
    pub is_default: bool,
    /// 若 `datadir.txt` 指向了不存在或非目录的路径，记录原始指针字符串；正常为 `None`。
    pub pointer_issue: Option<String>,
}

/// 磁盘空间与水位状态（对齐 `disk_watermark_status` 并提供布尔预警/熔断标志）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DiskStatus {
    /// 检测的目标目录绝对路径。
    pub path: String,
    /// 所在盘符（如 `"C:"` / `"D:"`）。
    pub drive: String,
    /// 磁盘总容量（字节）。
    pub total: u64,
    /// 当前调用者可用剩余容量（字节）。
    pub free: u64,
    /// 磁盘总容量（GB，保留 2 位小数）。
    pub total_gb: f64,
    /// 剩余可用容量（GB，保留 2 位小数）。
    pub free_gb: f64,
    /// 生效的预警阈值（GB，默认 10.0）。
    pub warn_gb: f64,
    /// 生效的熔断红线阈值（GB，默认 3.0）。
    pub critical_gb: f64,
    /// 是否达到预警水位（`free_gb < warn_gb`）。
    pub warning: bool,
    /// 是否跌破熔断红线（`free_gb < critical_gb`）。
    pub critical: bool,
    /// 水位级别：`"ok"` | `"warn"` | `"critical"`。
    pub level: String,
    /// 是否位于 Windows 系统盘（`%SystemDrive%`）。
    pub is_system_drive: bool,
}

/// 可注入默认基准目录的数据目录指针管理器。
#[derive(Debug, Clone)]
pub struct DataDirStore {
    default_dir: PathBuf,
}

impl DataDirStore {
    /// 使用显式 `default_dir` 构造管理器（测试与隔离环境首选，绝不触碰真实 `%APPDATA%`）。
    pub fn new(default_dir: impl Into<PathBuf>) -> Self {
        Self {
            default_dir: default_dir.into(),
        }
    }

    /// 生产环境使用系统默认目录 `%APPDATA%\FileButler`（仅返回路径对象，不做磁盘写操作）。
    pub fn from_system_default() -> Self {
        let base = std::env::var_os("APPDATA")
            .map(PathBuf::from)
            .or_else(|| std::env::var_os("USERPROFILE").map(PathBuf::from))
            .unwrap_or_else(|| PathBuf::from("."));
        Self::new(base.join("FileButler"))
    }

    /// 返回默认基准目录。
    pub fn default_dir(&self) -> &Path {
        &self.default_dir
    }

    /// 返回 `datadir.txt` 指针文件路径。
    pub fn marker_path(&self) -> PathBuf {
        self.default_dir.join(DATADIR_MARKER_FILE)
    }

    /// 解析当前生效数据目录及指针健康状态。
    pub fn resolve(&self) -> ResolvedDataDir {
        let marker = self.marker_path();
        let raw_opt = match std::fs::read_to_string(&marker) {
            Ok(content) => {
                let cleaned = content.trim_start_matches('\u{feff}').trim();
                if cleaned.is_empty() {
                    None
                } else {
                    Some(cleaned.to_string())
                }
            }
            Err(_) => None,
        };

        let Some(raw) = raw_opt else {
            return ResolvedDataDir {
                current: self.default_dir.clone(),
                default_dir: self.default_dir.clone(),
                is_default: true,
                pointer_issue: None,
            };
        };

        let candidate = PathBuf::from(&raw);
        if candidate.is_dir() {
            let is_default = paths_equal_case_insensitive(&candidate, &self.default_dir);
            return ResolvedDataDir {
                current: candidate,
                default_dir: self.default_dir.clone(),
                is_default,
                pointer_issue: None,
            };
        }

        warn!(
            marker = %marker.display(),
            pointed = %raw,
            fallback = %self.default_dir.display(),
            "datadir.txt points to missing or non-directory path; falling back to default_dir"
        );
        ResolvedDataDir {
            current: self.default_dir.clone(),
            default_dir: self.default_dir.clone(),
            is_default: true,
            pointer_issue: Some(raw),
        }
    }

    /// 读取指针返回当前实际数据目录；无指针或指针失效时回落为 `default_dir`。
    pub fn get_data_dir(&self) -> PathBuf {
        self.resolve().current
    }

    /// 探测失效指针：若 `datadir.txt` 指向的目录不存在或不是目录，返回该原始路径；正常返回 `None`。
    pub fn pointer_issue(&self) -> Option<String> {
        self.resolve().pointer_issue
    }

    /// 写入或清除 `datadir.txt` 指针。
    ///
    /// - `target = None`：移除 `datadir.txt`，恢复使用 `default_dir`；
    /// - `target = Some(path)`：安全校验 → 创建目录并试写探针 `.fb_write_test` → 写入规范绝对路径到 `datadir.txt`。
    pub fn set_data_dir(&self, target: Option<&Path>) -> StorageResult<PathBuf> {
        std::fs::create_dir_all(&self.default_dir)?;
        let marker = self.marker_path();

        let Some(raw_path) = target else {
            if marker.exists() {
                std::fs::remove_file(&marker)?;
            }
            return Ok(self.default_dir.clone());
        };

        let abs_path = validate_and_normalize_data_dir(raw_path)?;

        // 先创建目标目录并试写探针，确保指针绝不指向不可写或失效位置。
        std::fs::create_dir_all(&abs_path).map_err(|e| {
            StorageError::InvalidInput(format!("数据目录不可用：{}（{e}）", abs_path.display()))
        })?;
        let probe = abs_path.join(".fb_write_test");
        std::fs::write(&probe, b"ok").map_err(|e| {
            StorageError::InvalidInput(format!("数据目录不可写：{}（{e}）", abs_path.display()))
        })?;
        let _ = std::fs::remove_file(&probe);

        let text = abs_path.to_string_lossy().into_owned();
        std::fs::write(&marker, text.as_bytes())?;
        Ok(abs_path)
    }
}

/// 便捷函数：使用显式 `default_dir` 读取当前生效数据目录。
pub fn get_data_dir(default_dir: impl AsRef<Path>) -> PathBuf {
    DataDirStore::new(default_dir.as_ref()).get_data_dir()
}

/// 便捷函数：使用显式 `default_dir` 探测失效指针。
pub fn pointer_issue(default_dir: impl AsRef<Path>) -> Option<String> {
    DataDirStore::new(default_dir.as_ref()).pointer_issue()
}

/// 便捷函数：使用显式 `default_dir` 写入或清空 `datadir.txt`。
pub fn set_data_dir(
    default_dir: impl AsRef<Path>,
    target: Option<&Path>,
) -> StorageResult<PathBuf> {
    DataDirStore::new(default_dir.as_ref()).set_data_dir(target)
}

/// 安全校验目标数据目录：拒绝空路径、`..`、盘根及 Windows 系统目录。
pub fn validate_and_normalize_data_dir(path: &Path) -> StorageResult<PathBuf> {
    let raw = path.to_string_lossy();
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(StorageError::InvalidInput("目录不能为空".into()));
    }

    let cleaned = Path::new(trimmed);
    for comp in cleaned.components() {
        if matches!(comp, Component::ParentDir) {
            return Err(StorageError::InvalidInput("目录路径不能包含 ..".into()));
        }
    }

    let abs = if cleaned.is_absolute() {
        cleaned.to_path_buf()
    } else {
        std::env::current_dir()?.join(cleaned)
    };

    // 规范化（去除冗余 `.` 与尾部多余分隔符）
    let mut normalized = PathBuf::new();
    let mut normal_parts: Vec<String> = Vec::new();
    for comp in abs.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                return Err(StorageError::InvalidInput("目录路径不能包含 ..".into()));
            }
            Component::Normal(seg) => {
                normal_parts.push(seg.to_string_lossy().into_owned());
                normalized.push(seg);
            }
            other => normalized.push(other.as_os_str()),
        }
    }

    if normal_parts.is_empty() {
        return Err(StorageError::InvalidInput(
            "不能使用盘根（如 D:\\）作为数据目录".into(),
        ));
    }

    let first_lower = normal_parts[0].to_ascii_lowercase();
    if UNSAFE_SYSTEM_DIRS.contains(&first_lower.as_str()) {
        return Err(StorageError::InvalidInput(
            "不能使用系统目录作为数据目录".into(),
        ));
    }

    Ok(normalized)
}

/// 使用 Win32 `GetDiskFreeSpaceExW` 查询 `data_dir` 所在磁盘的空间与默认水位（10 GB / 3 GB）。
pub fn disk_status(data_dir: impl AsRef<Path>) -> StorageResult<DiskStatus> {
    disk_status_with_thresholds(data_dir, DISK_WARN_DEFAULT_GB, DISK_CRITICAL_DEFAULT_GB)
}

/// 使用 Win32 `GetDiskFreeSpaceExW` 查询 `data_dir` 所在磁盘空间，支持自定义预警/熔断阈值。
pub fn disk_status_with_thresholds(
    data_dir: impl AsRef<Path>,
    warn_gb: f64,
    critical_gb: f64,
) -> StorageResult<DiskStatus> {
    let raw = data_dir.as_ref();
    let target = if raw.is_absolute() {
        raw.to_path_buf()
    } else {
        std::env::current_dir()?.join(raw)
    };

    // 若目录尚未创建，向上回溯到最近存在的祖先目录供 GetDiskFreeSpaceExW 查询。
    let mut probe = target.as_path();
    while !probe.exists() {
        match probe.parent() {
            Some(parent) if parent != probe => probe = parent,
            _ => break,
        }
    }

    let (free_bytes, total_bytes) = query_disk_space_win32(probe)?;
    Ok(evaluate_disk_status(
        &target,
        total_bytes,
        free_bytes,
        warn_gb,
        critical_gb,
    ))
}

/// 调用 Win32 `GetDiskFreeSpaceExW` 获取指定路径所在卷的 `(free_available_bytes, total_bytes)`。
pub(crate) fn query_disk_space_win32(path: &Path) -> StorageResult<(u64, u64)> {
    let wide = to_wide_null(path.as_os_str());
    let mut free_available: u64 = 0;
    let mut total_bytes: u64 = 0;
    let mut total_free: u64 = 0;

    // SAFETY: `wide` 以 NUL 结尾且在本调用生命周期内保持有效，三个输出指针均指向有效的栈变量。
    let res = unsafe {
        GetDiskFreeSpaceExW(
            PCWSTR::from_raw(wide.as_ptr()),
            Some(&mut free_available),
            Some(&mut total_bytes),
            Some(&mut total_free),
        )
    };

    res.map_err(|e| {
        StorageError::System(format!(
            "GetDiskFreeSpaceExW({}) 失败：{}",
            path.display(),
            e
        ))
    })?;

    Ok((free_available, total_bytes))
}

/// 纯函数计算磁盘水位与熔断状态（便于精确单元测试 10 GB / 3 GB 边界）。
pub fn evaluate_disk_status(
    target: &Path,
    total: u64,
    free: u64,
    warn_gb: f64,
    critical_gb: f64,
) -> DiskStatus {
    let safe_warn = if warn_gb.is_finite() {
        warn_gb.max(1.0)
    } else {
        DISK_WARN_DEFAULT_GB
    };
    let safe_crit = if critical_gb.is_finite() {
        critical_gb.clamp(0.5, safe_warn)
    } else {
        DISK_CRITICAL_DEFAULT_GB.min(safe_warn)
    };

    let free_gb = round2(free as f64 / BYTES_PER_GB);
    let total_gb = round2(total as f64 / BYTES_PER_GB);

    let critical = total > 0 && free_gb < safe_crit;
    let warning = total > 0 && free_gb < safe_warn;
    let level = if critical {
        "critical"
    } else if warning {
        "warn"
    } else {
        "ok"
    };

    let target_str = target.to_string_lossy().into_owned();
    let drive = extract_drive(&target_str);
    let sys_drive = system_drive_prefix();
    let is_system_drive = !drive.is_empty() && drive.eq_ignore_ascii_case(&sys_drive);

    DiskStatus {
        path: target_str,
        drive,
        total,
        free,
        total_gb,
        free_gb,
        warn_gb: safe_warn,
        critical_gb: safe_crit,
        warning,
        critical,
        level: level.to_string(),
        is_system_drive,
    }
}

fn round2(v: f64) -> f64 {
    (v * 100.0).round() / 100.0
}

fn to_wide_null(s: &OsStr) -> Vec<u16> {
    s.encode_wide().chain(std::iter::once(0)).collect()
}

fn extract_drive(path: &str) -> String {
    let trimmed = path.strip_prefix(r"\\?\").unwrap_or(path);
    let bytes = trimmed.as_bytes();
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        format!("{}:", (bytes[0] as char).to_ascii_uppercase())
    } else {
        String::new()
    }
}

fn system_drive_prefix() -> String {
    let raw = std::env::var("SystemDrive").unwrap_or_else(|_| "C:".to_string());
    let cleaned = raw.trim().trim_end_matches(['\\', '/']);
    let bytes = cleaned.as_bytes();
    if !bytes.is_empty() && bytes[0].is_ascii_alphabetic() {
        format!("{}:", (bytes[0] as char).to_ascii_uppercase())
    } else {
        "C:".to_string()
    }
}

fn paths_equal_case_insensitive(a: &Path, b: &Path) -> bool {
    let norm = |p: &Path| {
        p.to_string_lossy()
            .replace('/', "\\")
            .trim_end_matches('\\')
            .to_ascii_lowercase()
    };
    norm(a) == norm(b)
}
