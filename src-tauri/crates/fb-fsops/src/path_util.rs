//! 路径规范化、冲突避让、跨盘移动兜底与时间戳辅助工具。

use std::collections::HashSet;
use std::fs;
use std::io;
use std::path::{Component, Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use uuid::Uuid;

use crate::error::{FsOpsError, FsOpsResult};

/// 生成 12 位十六进制批次 ID（与既有 Python `uuid.uuid4().hex[:12]` 完全一致）。
pub fn new_batch_id() -> String {
    let hex = Uuid::new_v4().simple().to_string();
    hex[..12].to_string()
}

/// 读取路径的修改时间（Unix 秒，读取失败返回 0.0）。
pub fn file_mtime_f64(path: &Path) -> f64 {
    fs::metadata(path)
        .and_then(|m| m.modified())
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// 剥离 Windows 扩展长度路径前缀 `\\?\` / `\\?\UNC\`，
/// 避免传给不支持 verbatim 前缀的 Win32 API（如 `SHFileOperationW`）时报错。
pub fn strip_verbatim_prefix(path: &Path) -> PathBuf {
    let raw = path.to_string_lossy();
    if let Some(unc) = raw.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{unc}"))
    } else if let Some(rest) = raw.strip_prefix(r"\\?\") {
        PathBuf::from(rest)
    } else {
        path.to_path_buf()
    }
}

/// 词法级绝对路径规范化（行为等价于 Python `os.path.abspath`，不要求目标已存在）。
pub fn to_abs_clean(path: impl AsRef<Path>) -> FsOpsResult<PathBuf> {
    let raw = path.as_ref();
    let raw_str = raw.to_string_lossy();
    let trimmed = raw_str.trim();
    if trimmed.is_empty() {
        return Err(FsOpsError::InvalidInput("路径不能为空".into()));
    }
    let clean_input = strip_verbatim_prefix(Path::new(trimmed));
    let abs = if clean_input.is_absolute() {
        clean_input
    } else {
        std::env::current_dir()?.join(clean_input)
    };

    let mut out = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    Ok(strip_verbatim_prefix(&out))
}

/// Windows 大小写不敏感、统一分隔符的路径规范化键（用于冲突与同路径判等）。
pub fn normcase_path(path: &Path) -> String {
    let abs = to_abs_clean(path).unwrap_or_else(|_| strip_verbatim_prefix(path));
    let s = abs.to_string_lossy();
    #[cfg(windows)]
    {
        s.replace('/', "\\").to_lowercase()
    }
    #[cfg(not(windows))]
    {
        s.into_owned()
    }
}

/// 判断两个路径在当前操作系统上是否指向同一位置（Windows 上忽略大小写）。
pub fn same_win_path(a: &Path, b: &Path) -> bool {
    normcase_path(a) == normcase_path(b)
}

/// 判断 `child` 是否等于 `parent` 或位于 `parent` 目录之下。
pub fn is_same_or_descendant(child: &Path, parent: &Path) -> bool {
    let c = normcase_path(child);
    let p = normcase_path(parent);
    let sep = if cfg!(windows) { '\\' } else { '/' };
    let p_trimmed = p.trim_end_matches(sep);
    let c_trimmed = c.trim_end_matches(sep);
    if c_trimmed == p_trimmed {
        return true;
    }
    let mut prefix = String::with_capacity(p_trimmed.len() + 1);
    prefix.push_str(p_trimmed);
    prefix.push(sep);
    c_trimmed.starts_with(&prefix)
}

/// 与 Python `os.path.splitext` 语义完全一致的扩展名拆分。
///
/// 示例：
/// - `"report.pdf"` -> `("report", ".pdf")`
/// - `"archive.tar.gz"` -> `("archive.tar", ".gz")`
/// - `".gitignore"` -> `(".gitignore", "")`
/// - `".config.json"` -> `(".config", ".json")`
/// - `"README"` -> `("README", "")`
pub fn split_ext(file_name: &str) -> (&str, &str) {
    let Some(first_non_dot) = file_name.bytes().position(|b| b != b'.') else {
        return (file_name, "");
    };
    match file_name[first_non_dot..].rfind('.') {
        Some(rel_dot) => {
            let dot_idx = first_non_dot + rel_dot;
            (&file_name[..dot_idx], &file_name[dot_idx..])
        }
        None => (file_name, ""),
    }
}

/// 若目标路径已存在（或在同批次 `reserved` 集合中已被占用），自动追加 ` (1)` / ` (2)`... 绝不覆盖。
pub fn unique_path(dst: &Path, reserved: Option<&HashSet<String>>) -> Option<PathBuf> {
    let is_taken = |p: &Path| -> bool {
        if p.exists() {
            return true;
        }
        reserved
            .map(|set| set.contains(&normcase_path(p)))
            .unwrap_or(false)
    };

    if !is_taken(dst) {
        return Some(dst.to_path_buf());
    }

    let parent = dst.parent().unwrap_or_else(|| Path::new(""));
    let fname = dst.file_name()?.to_string_lossy();
    let (stem, ext) = split_ext(&fname);

    for i in 1..10_000_u32 {
        let candidate = parent.join(format!("{stem} ({i}){ext}"));
        if !is_taken(&candidate) {
            return Some(candidate);
        }
    }
    None
}

/// 判断 I/O 错误是否为跨盘/跨设备重命名错误（Windows `ERROR_NOT_SAME_DEVICE = 17`，Unix `EXDEV = 18`）。
pub fn is_cross_device_error(err: &io::Error) -> bool {
    #[cfg(windows)]
    const CROSS_DEV_CODE: i32 = 17; // ERROR_NOT_SAME_DEVICE
    #[cfg(not(windows))]
    const CROSS_DEV_CODE: i32 = 18; // EXDEV

    err.raw_os_error() == Some(CROSS_DEV_CODE)
        || format!("{:?}", err.kind()) == "CrossesDevices"
}

/// 递归复制目录树（不跟随符号链接/目录联接，防止循环引用）。
pub fn copy_dir_recursive(src: &Path, dst: &Path) -> io::Result<()> {
    fs::create_dir_all(dst)?;
    for entry_res in fs::read_dir(src)? {
        let entry = entry_res?;
        let src_child = entry.path();
        let dst_child = dst.join(entry.file_name());
        let meta = fs::symlink_metadata(&src_child)?;
        if meta.file_type().is_symlink() || is_reparse_point(&meta) {
            continue;
        }
        if meta.is_dir() {
            copy_dir_recursive(&src_child, &dst_child)?;
        } else {
            fs::copy(&src_child, &dst_child)?;
        }
    }
    Ok(())
}

/// 跨盘移动兜底实现：先完整复制（文件或目录树），确认复制成功后再删除源。
/// 若复制中途失败，尽量回滚清理未完成的目标且绝不删除源文件。
pub(crate) fn copy_then_remove(src: &Path, dst: &Path) -> io::Result<()> {
    if let Some(parent) = dst.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)?;
        }
    }
    let meta = fs::symlink_metadata(src)?;
    if meta.is_dir() {
        if let Err(e) = copy_dir_recursive(src, dst) {
            let _ = fs::remove_dir_all(dst);
            return Err(e);
        }
        fs::remove_dir_all(src)?;
    } else {
        if let Err(e) = fs::copy(src, dst) {
            let _ = fs::remove_file(dst);
            return Err(e);
        }
        fs::remove_file(src)?;
    }
    Ok(())
}

/// 移动文件或目录：优先原子 `fs::rename`，跨盘/跨设备时自动降级为 `copy + remove`。
pub fn move_path(src: &Path, dst: &Path) -> io::Result<()> {
    if let Some(parent) = dst.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)?;
        }
    }
    match fs::rename(src, dst) {
        Ok(()) => Ok(()),
        Err(e) if is_cross_device_error(&e) => copy_then_remove(src, dst),
        Err(e) => Err(e),
    }
}

/// 判断是否为 Windows Reparse Point（符号链接 / 目录联接 junction）。
pub fn is_reparse_point(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400;
        (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
    }
    #[cfg(not(windows))]
    {
        meta.file_type().is_symlink()
    }
}

/// 判断目录或文件是否带有 Windows `HIDDEN` 或 `SYSTEM` 属性。
pub fn is_hidden_or_system_attr(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_HIDDEN: u32 = 0x0000_0002;
        const FILE_ATTRIBUTE_SYSTEM: u32 = 0x0000_0004;
        (meta.file_attributes() & (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM)) != 0
    }
    #[cfg(not(windows))]
    {
        let _ = meta;
        false
    }
}

/// 将 `SystemTime` 格式化为紧凑时间戳 `YYYYMMDD-HHMMSS`（UTC，无需额外日期 crate）。
pub fn format_compact_timestamp(time: SystemTime) -> String {
    let secs = time
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    format_unix_secs_compact(secs)
}

/// Howard Hinnant `civil_from_days` 纯整数算法，将 Unix 秒数格式化为 `YYYYMMDD-HHMMSS`。
pub(crate) fn format_unix_secs_compact(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let hour = rem / 3600;
    let minute = (rem % 3600) / 60;
    let second = rem % 60;

    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64; // [0, 146096]
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365; // [0, 399]
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100); // [0, 365]
    let mp = (5 * doy + 2) / 153; // [0, 11]
    let d = doy - (153 * mp + 2) / 5 + 1; // [1, 31]
    let m = if mp < 10 { mp + 3 } else { mp - 9 }; // [1, 12]
    let year = y + if m <= 2 { 1 } else { 0 };

    format!("{year:04}{m:02}{d:02}-{hour:02}{minute:02}{second:02}")
}
