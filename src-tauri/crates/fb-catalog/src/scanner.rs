//! 基于 `rayon` 并行 + Win32 `FindFirstFileExW` 的高速全盘/目录扫描引擎。
//!
//! 核心特性：
//! - 使用 `FindExInfoBasic` + `FIND_FIRST_EX_LARGE_FETCH` 批量拉取目录项并免去 8.3 短名开销；
//! - 严格跳过重解析点（`FILE_ATTRIBUTE_REPARSE_POINT`：junction / symlink，防循环与误入库）；
//! - 跳过 Windows 保留设备名、系统/缓存跳过目录、临时文件与用户自定义排除路径前缀；
//! - 跨多根目录 / 切盘持续累计 `scanned` 总数与单调不降估值 `estimated_total`，并按
//!   `500 文件 / 350ms` 节流推送进度回调；
//! - 支持 `Arc<AtomicBool>` 随时抢占式取消，并支持流式分批回调降低扫描期峰值内存。

use std::ffi::OsString;
use std::os::windows::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use tracing::debug;
use windows::core::PCWSTR;
use windows::Win32::Foundation::{HANDLE, INVALID_HANDLE_VALUE};
use windows::Win32::Storage::FileSystem::{
    FindClose, FindExInfoBasic, FindExSearchNameMatch, FindFirstFileExW, FindNextFileW,
    GetDriveTypeW, GetLogicalDrives, FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
    FIND_FIRST_EX_LARGE_FETCH, WIN32_FIND_DATAW,
};

use crate::error::{CatalogError, CatalogResult};
use crate::rules::{
    extract_ext_lower, is_skip_dir_name, is_temp_file, is_win_reserved_name,
    normalize_path_for_prefix, normalize_str_for_prefix, path_matches_prefix,
};

/// 默认节流阈值：每扫描 500 个文件触发一次进度回调。
pub const DEFAULT_THROTTLE_FILES: usize = 500;

/// 默认节流阈值：距上次回调超过 350ms 时触发一次进度回调。
pub const DEFAULT_THROTTLE_MS: u64 = 350;

/// 默认最大扫描文件上限。
pub const DEFAULT_MAX_FILES: usize = 2_000_000;

/// 防止极端路径深度栈溢出的递归深度上限。
const MAX_SCAN_DEPTH: usize = 128;

/// Windows FILETIME (1601-01-01) 到 Unix Epoch (1970-01-01) 的 100ns tick 差值。
const WINDOWS_TO_UNIX_EPOCH_100NS: u64 = 116_444_736_000_000_000;

const DRIVE_FIXED: u32 = 3;

/// 待扫描的根目录描述。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScanRoot {
    pub root_id: i64,
    pub path: PathBuf,
    pub label: String,
}

impl ScanRoot {
    pub fn new(root_id: i64, path: impl Into<PathBuf>, label: impl Into<String>) -> Self {
        Self {
            root_id,
            path: path.into(),
            label: label.into(),
        }
    }
}

/// 扫描配置。
#[derive(Debug, Clone)]
pub struct ScanConfig {
    pub roots: Vec<ScanRoot>,
    pub excludes: Vec<String>,
    pub skip_hidden: bool,
    pub max_files: usize,
    pub estimated_total: usize,
    pub throttle_files: usize,
    pub throttle_ms: u64,
}

impl Default for ScanConfig {
    fn default() -> Self {
        Self {
            roots: Vec::new(),
            excludes: Vec::new(),
            skip_hidden: true,
            max_files: DEFAULT_MAX_FILES,
            estimated_total: 0,
            throttle_files: DEFAULT_THROTTLE_FILES,
            throttle_ms: DEFAULT_THROTTLE_MS,
        }
    }
}

/// 扫描阶段。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScanStage {
    Scanning,
    Indexing,
    Cleaning,
    Done,
}

/// 节流后的扫描进度快照。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScanProgress {
    pub stage: ScanStage,
    pub scanned: usize,
    pub estimated_total: usize,
    pub current_root: String,
    pub detail: String,
}

/// 单个扫描到的文件元数据。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ScannedFile {
    pub root_id: i64,
    pub path: String,
    pub name: String,
    pub ext: String,
    pub size: u64,
    pub mtime: f64,
}

/// 扫描结果汇总。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ScanSummary {
    pub total: usize,
    pub skipped_reparse: usize,
    pub skipped_temp: usize,
    pub skipped_dirs: usize,
    pub roots_scanned: usize,
}

/// `FindFirstFileExW` 句柄 RAII 守卫，保证任意提前返回或 panic 均释放 Win32 句柄。
struct FindHandleGuard(HANDLE);

impl Drop for FindHandleGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() && self.0 != INVALID_HANDLE_VALUE {
            // SAFETY: `self.0` 是由 `FindFirstFileExW` 返回的有效搜索句柄且仅在此释放一次。
            let _ = unsafe { FindClose(self.0) };
        }
    }
}

struct ThrottleState {
    last_count: usize,
    last_emit: Instant,
}

struct ScanRuntime<'a, F>
where
    F: Fn(ScanProgress) + Sync,
{
    normalized_excludes: Vec<String>,
    skip_hidden: bool,
    max_files: usize,
    initial_estimate: usize,
    throttle_files: usize,
    throttle_interval: Duration,
    cancel: Arc<AtomicBool>,
    total_scanned: AtomicUsize,
    skipped_reparse: AtomicUsize,
    skipped_temp: AtomicUsize,
    skipped_dirs: AtomicUsize,
    throttle: Mutex<ThrottleState>,
    progress_cb: Option<&'a F>,
}

impl<F> ScanRuntime<'_, F>
where
    F: Fn(ScanProgress) + Sync,
{
    #[inline]
    fn is_cancelled(&self) -> bool {
        self.cancel.load(Ordering::Relaxed)
    }

    fn emit_forced(&self, stage: ScanStage, root_label: &str, detail: &str) {
        let Some(cb) = self.progress_cb else {
            return;
        };
        let scanned = self.total_scanned.load(Ordering::Relaxed);
        if let Ok(mut guard) = self.throttle.lock() {
            guard.last_count = scanned;
            guard.last_emit = Instant::now();
        }
        cb(ScanProgress {
            stage,
            scanned,
            estimated_total: self.initial_estimate.max(scanned),
            current_root: root_label.to_string(),
            detail: detail.to_string(),
        });
    }

    fn maybe_emit_progress(&self, scanned: usize, root_label: &str, detail: &str) {
        let Some(cb) = self.progress_cb else {
            return;
        };
        let should_emit = if let Ok(mut guard) = self.throttle.lock() {
            let now = Instant::now();
            if scanned.saturating_sub(guard.last_count) >= self.throttle_files
                || now.duration_since(guard.last_emit) >= self.throttle_interval
            {
                guard.last_count = scanned;
                guard.last_emit = now;
                true
            } else {
                false
            }
        } else {
            false
        };

        if should_emit {
            cb(ScanProgress {
                stage: ScanStage::Scanning,
                scanned,
                estimated_total: self.initial_estimate.max(scanned),
                current_root: root_label.to_string(),
                detail: detail.to_string(),
            });
        }
    }
}

/// 枚举全部本地固定盘根路径（`DRIVE_FIXED = 3`，跳过光驱/网络盘/移动盘）。
pub fn enumerate_fixed_drives() -> Vec<PathBuf> {
    // SAFETY: `GetLogicalDrives` 无指针参数，返回 26 位盘符位掩码。
    let mask = unsafe { GetLogicalDrives() };
    let mut drives = Vec::new();
    for i in 0..26_u32 {
        if (mask & (1 << i)) == 0 {
            continue;
        }
        let letter = (b'A' + i as u8) as char;
        let root_str = format!("{letter}:\\");
        let wide: Vec<u16> = root_str.encode_utf16().chain(std::iter::once(0)).collect();
        // SAFETY: `wide` 是 NUL 结尾的有效 UTF-16 盘根路径。
        let dtype = unsafe { GetDriveTypeW(PCWSTR(wide.as_ptr())) };
        if dtype == DRIVE_FIXED {
            let path = PathBuf::from(&root_str);
            if path.is_dir() {
                drives.push(path);
            }
        }
    }
    drives
}

fn filetime_to_unix_secs(low: u32, high: u32) -> f64 {
    let ticks = (u64::from(high) << 32) | u64::from(low);
    if ticks >= WINDOWS_TO_UNIX_EPOCH_100NS {
        (ticks - WINDOWS_TO_UNIX_EPOCH_100NS) as f64 / 10_000_000.0
    } else {
        0.0
    }
}

fn decode_find_filename(buf: &[u16]) -> String {
    let len = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    OsString::from_wide(&buf[..len])
        .to_string_lossy()
        .into_owned()
}

/// 构造 `FindFirstFileExW` 的 UTF-16 NUL 结尾搜索通配符（超过 240 字符自动附加 `\\?\` 长路径前缀）。
fn build_win32_search_pattern(dir: &Path) -> Vec<u16> {
    let raw = dir.to_string_lossy();
    let mut s = raw.replace('/', "\\");
    if !s.ends_with('\\') {
        s.push('\\');
    }
    if s.len() >= 240 && !s.starts_with(r"\\?\") {
        if let Some(unc_rest) = s.strip_prefix(r"\\") {
            s = format!(r"\\?\UNC\{unc_rest}");
        } else if s.len() >= 2 && s.as_bytes()[1] == b':' {
            s = format!(r"\\?\{s}");
        }
    }
    s.push('*');
    OsString::from(s)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

fn join_clean_path(dir: &Path, name: &str) -> String {
    let base = dir.to_string_lossy();
    if base.ends_with('\\') || base.ends_with('/') {
        format!("{base}{name}")
    } else {
        format!("{base}\\{name}")
    }
}

/// 扫描单个目录（非递归），返回直接文件列表与待继续递归的子目录列表。
fn scan_single_dir_win32<F>(
    dir: &Path,
    root_id: i64,
    root_label: &str,
    rt: &ScanRuntime<'_, F>,
) -> CatalogResult<(Vec<ScannedFile>, Vec<PathBuf>)>
where
    F: Fn(ScanProgress) + Sync,
{
    if rt.is_cancelled() {
        return Err(CatalogError::Cancelled);
    }

    let pattern = build_win32_search_pattern(dir);
    let mut find_data = WIN32_FIND_DATAW::default();

    // SAFETY: `pattern` 为 NUL 结尾 UTF-16 字符串，`find_data` 为栈上有效可写 `WIN32_FIND_DATAW`。
    let handle = match unsafe {
        FindFirstFileExW(
            PCWSTR(pattern.as_ptr()),
            FindExInfoBasic,
            (&mut find_data as *mut WIN32_FIND_DATAW).cast(),
            FindExSearchNameMatch,
            None,
            FIND_FIRST_EX_LARGE_FETCH,
        )
    } {
        Ok(h) if !h.is_invalid() && h != INVALID_HANDLE_VALUE => FindHandleGuard(h),
        Ok(_) => return Ok((Vec::new(), Vec::new())),
        Err(e) => {
            debug!(dir = %dir.display(), error = %e, "FindFirstFileExW skipped unreadable dir");
            return Ok((Vec::new(), Vec::new()));
        }
    };

    let mut files = Vec::new();
    let mut subdirs = Vec::new();

    loop {
        if rt.is_cancelled() {
            return Err(CatalogError::Cancelled);
        }

        let name = decode_find_filename(&find_data.cFileName);
        if name != "." && name != ".." && !name.is_empty() {
            let attrs = find_data.dwFileAttributes;

            // 1. 严格跳过符号链接 / Junction 重解析点，避免误当文件或循环遍历
            if (attrs & FILE_ATTRIBUTE_REPARSE_POINT.0) != 0 {
                rt.skipped_reparse.fetch_add(1, Ordering::Relaxed);
            } else if is_win_reserved_name(&name) {
                // 跳过 Windows 保留设备名
            } else if (attrs & FILE_ATTRIBUTE_DIRECTORY.0) != 0 {
                let child_path = dir.join(&name);
                let skip_by_name = is_skip_dir_name(&name)
                    || (rt.skip_hidden
                        && name.starts_with('.')
                        && !name.eq_ignore_ascii_case(".gitignore"));
                let skip_by_exclude = !skip_by_name
                    && !rt.normalized_excludes.is_empty()
                    && {
                        let norm = normalize_path_for_prefix(&child_path);
                        rt.normalized_excludes
                            .iter()
                            .any(|ex| path_matches_prefix(&norm, ex))
                    };
                if skip_by_name || skip_by_exclude {
                    rt.skipped_dirs.fetch_add(1, Ordering::Relaxed);
                } else {
                    subdirs.push(child_path);
                }
            } else if is_temp_file(&name) {
                rt.skipped_temp.fetch_add(1, Ordering::Relaxed);
            } else {
                let full_path = join_clean_path(dir, &name);
                let excluded = !rt.normalized_excludes.is_empty() && {
                    let norm = normalize_str_for_prefix(&full_path);
                    rt.normalized_excludes
                        .iter()
                        .any(|ex| path_matches_prefix(&norm, ex))
                };
                if !excluded {
                    let prev = rt.total_scanned.fetch_add(1, Ordering::Relaxed);
                    if prev >= rt.max_files {
                        rt.total_scanned.fetch_sub(1, Ordering::Relaxed);
                        break;
                    }
                    let scanned_now = prev + 1;
                    let size = (u64::from(find_data.nFileSizeHigh) << 32)
                        | u64::from(find_data.nFileSizeLow);
                    let mtime = filetime_to_unix_secs(
                        find_data.ftLastWriteTime.dwLowDateTime,
                        find_data.ftLastWriteTime.dwHighDateTime,
                    );
                    let ext = extract_ext_lower(&name);
                    rt.maybe_emit_progress(scanned_now, root_label, &name);
                    files.push(ScannedFile {
                        root_id,
                        path: full_path,
                        name,
                        ext,
                        size,
                        mtime,
                    });
                }
            }
        }

        // SAFETY: `handle.0` 为有效 `FindFirstFileExW` 句柄，`find_data` 为可写结构体。
        if unsafe { FindNextFileW(handle.0, &mut find_data) }.is_err() {
            break;
        }
    }

    Ok((files, subdirs))
}

fn walk_dir_parallel<F, B>(
    dir: &Path,
    depth: usize,
    root_id: i64,
    root_label: &str,
    rt: &ScanRuntime<'_, F>,
    on_batch: &B,
) -> CatalogResult<()>
where
    F: Fn(ScanProgress) + Sync,
    B: Fn(Vec<ScannedFile>) -> CatalogResult<()> + Sync,
{
    if depth > MAX_SCAN_DEPTH {
        return Ok(());
    }
    if rt.is_cancelled() {
        return Err(CatalogError::Cancelled);
    }
    if rt.total_scanned.load(Ordering::Relaxed) >= rt.max_files {
        return Ok(());
    }

    let (files, subdirs) = scan_single_dir_win32(dir, root_id, root_label, rt)?;
    if !files.is_empty() {
        on_batch(files)?;
    }

    if subdirs.is_empty() {
        return Ok(());
    }

    if subdirs.len() == 1 {
        walk_dir_parallel(&subdirs[0], depth + 1, root_id, root_label, rt, on_batch)
    } else {
        subdirs.into_par_iter().try_for_each(|sub| {
            walk_dir_parallel(&sub, depth + 1, root_id, root_label, rt, on_batch)
        })
    }
}

/// 多根目录并行流式扫描：每个目录扫描结果实时通过 `on_batch` 交由上层入库/入索引，
/// 跨多根与切盘持续累计 `total` 与估值，按 `500 文件 / 350ms` 节流推送进度。
pub fn scan_roots_streaming<F, B>(
    config: &ScanConfig,
    cancel: Arc<AtomicBool>,
    progress_cb: Option<&F>,
    on_batch: &B,
) -> CatalogResult<ScanSummary>
where
    F: Fn(ScanProgress) + Sync,
    B: Fn(Vec<ScannedFile>) -> CatalogResult<()> + Sync,
{
    let normalized_excludes: Vec<String> = config
        .excludes
        .iter()
        .map(|s| normalize_str_for_prefix(s))
        .filter(|s| !s.is_empty())
        .collect();

    let rt = ScanRuntime {
        normalized_excludes,
        skip_hidden: config.skip_hidden,
        max_files: config.max_files,
        initial_estimate: config.estimated_total,
        throttle_files: config.throttle_files.max(1),
        throttle_interval: Duration::from_millis(config.throttle_ms.max(1)),
        cancel,
        total_scanned: AtomicUsize::new(0),
        skipped_reparse: AtomicUsize::new(0),
        skipped_temp: AtomicUsize::new(0),
        skipped_dirs: AtomicUsize::new(0),
        throttle: Mutex::new(ThrottleState {
            last_count: 0,
            last_emit: Instant::now()
                .checked_sub(Duration::from_secs(60))
                .unwrap_or_else(Instant::now),
        }),
        progress_cb,
    };

    let mut roots_scanned = 0usize;
    for root in &config.roots {
        if rt.is_cancelled() {
            return Err(CatalogError::Cancelled);
        }
        if !root.path.is_dir() {
            continue;
        }
        // 根目录本身被排除则跳过
        let norm_root = normalize_path_for_prefix(&root.path);
        if rt
            .normalized_excludes
            .iter()
            .any(|ex| path_matches_prefix(&norm_root, ex))
        {
            rt.skipped_dirs.fetch_add(1, Ordering::Relaxed);
            continue;
        }

        let label = if root.label.is_empty() {
            root.path.to_string_lossy().into_owned()
        } else {
            root.label.clone()
        };
        let detail = format!("扫描 {label}");
        rt.emit_forced(ScanStage::Scanning, &label, &detail);

        walk_dir_parallel(&root.path, 0, root.root_id, &label, &rt, on_batch)?;
        roots_scanned += 1;
    }

    rt.emit_forced(ScanStage::Done, "", "");

    Ok(ScanSummary {
        total: rt.total_scanned.load(Ordering::Relaxed),
        skipped_reparse: rt.skipped_reparse.load(Ordering::Relaxed),
        skipped_temp: rt.skipped_temp.load(Ordering::Relaxed),
        skipped_dirs: rt.skipped_dirs.load(Ordering::Relaxed),
        roots_scanned,
    })
}

/// 扫描多个根目录并收集完整文件列表（适用于中等目录整理与单元测试）。
pub fn scan_roots<F>(
    config: &ScanConfig,
    cancel: Arc<AtomicBool>,
    progress_cb: Option<&F>,
) -> CatalogResult<(Vec<ScannedFile>, ScanSummary)>
where
    F: Fn(ScanProgress) + Sync,
{
    let collected = Mutex::new(Vec::new());
    let summary = scan_roots_streaming(config, cancel, progress_cb, &|mut batch| {
        let mut guard = collected
            .lock()
            .map_err(|_| CatalogError::InvalidInput("scan collector lock poisoned".into()))?;
        guard.append(&mut batch);
        Ok(())
    })?;
    let files = collected
        .into_inner()
        .map_err(|_| CatalogError::InvalidInput("scan collector lock poisoned".into()))?;
    Ok((files, summary))
}

/// 快速扫描单个目录的便捷入口。
pub fn scan_folder(
    dir: impl AsRef<Path>,
    excludes: &[String],
    cancel: Arc<AtomicBool>,
) -> CatalogResult<Vec<ScannedFile>> {
    let path = dir.as_ref().to_path_buf();
    let label = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_string();
    let cfg = ScanConfig {
        roots: vec![ScanRoot::new(0, path, label)],
        excludes: excludes.to_vec(),
        ..ScanConfig::default()
    };
    let noop: Option<&fn(ScanProgress)> = None;
    let (files, _) = scan_roots(&cfg, cancel, noop)?;
    Ok(files)
}
