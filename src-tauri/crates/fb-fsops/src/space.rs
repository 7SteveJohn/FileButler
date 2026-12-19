//! 磁盘空间聚合分析与网盘同步冲突副本检测（`space`）。
//!
//! 对齐 `backend/api.py::_space_analysis_compute` 与 `backend/api.py::find_conflict_files`：
//! - `space_analysis(items)`：按类别聚合体积与文件数 + Top 100 父目录体积排行；
//! - `find_conflict_files(paths)`：识别 OneDrive / iCloud / Dropbox / 坚果云 / Syncthing 及编号副本。

use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::path_util::{file_mtime_f64, normcase_path, split_ext};

/// 父目录体积排行默认上限（Top 100）。
pub const TOP_DIR_LIMIT: usize = 100;

/// `space_analysis` 输入文件项。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SpaceFileItem {
    pub path: String,
    #[serde(default)]
    pub size: u64,
    #[serde(default)]
    pub category: String,
}

/// 按父目录聚合结果项（兼容既有 `dir`/`size` 字段，并补充 `count`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DirSpaceEntry {
    pub dir: String,
    pub size: u64,
    pub count: usize,
}

/// 按类别聚合结果项（兼容既有 `category`/`size` 字段，并补充 `count`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CategorySpaceEntry {
    pub category: String,
    pub size: u64,
    pub count: usize,
}

/// `space_analysis` 返回值（对齐 `backend/api.py::_space_analysis_compute`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SpaceAnalysisResponse {
    /// Top 100 父目录体积排行（按体积降序）。
    pub by_dir: Vec<DirSpaceEntry>,
    /// 按类别聚合体积与数量（按体积降序）。
    pub by_category: Vec<CategorySpaceEntry>,
    /// 总字节数。
    pub total: u64,
    /// 总文件数。
    pub total_files: usize,
}

/// 冲突副本检测输入项（适合从 `catalog.db` 直接流式喂入，免逐个 `stat`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ConflictFileInput {
    pub path: String,
    #[serde(default)]
    pub size: u64,
    #[serde(default)]
    pub mtime: f64,
}

/// 单个冲突/副本文件条目（对齐 `backend/api.py::find_conflict_files`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ConflictFileItem {
    pub path: String,
    /// `"同步冲突"` 或 `"编号副本"`（兼容既有前端筛选值）。
    pub reason: String,
    /// 识别到的网盘/同步来源（如 `"OneDrive"` / `"iCloud"` / `"Dropbox"` / `"坚果云"` / `"Syncthing"`）。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    pub size: u64,
    pub mtime: f64,
    /// 关联原始文件路径（若未定位到则为空串 `""`）。
    pub related: String,
}

/// `find_conflict_files` 返回值（对齐 `backend/api.py::find_conflict_files`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ConflictFilesResponse {
    pub items: Vec<ConflictFileItem>,
}

// ---------------------------------------------------------------------------
// 1. 空间聚合分析：space_analysis
// ---------------------------------------------------------------------------

/// 按类别聚合文件体积/数量，并统计 Top 100 父目录体积排行。
pub fn space_analysis(items: &[SpaceFileItem]) -> SpaceAnalysisResponse {
    let mut dirs: HashMap<String, (u64, usize)> = HashMap::new();
    let mut cats: HashMap<String, (u64, usize)> = HashMap::new();
    let mut total = 0_u64;

    for item in items {
        total = total.saturating_add(item.size);

        let dir_key = parent_dir_string(&item.path);
        let d_entry = dirs.entry(dir_key).or_insert((0, 0));
        d_entry.0 = d_entry.0.saturating_add(item.size);
        d_entry.1 += 1;

        let cat_raw = item.category.trim();
        let cat_key = if cat_raw.is_empty() {
            "其他".to_string()
        } else {
            cat_raw.to_string()
        };
        let c_entry = cats.entry(cat_key).or_insert((0, 0));
        c_entry.0 = c_entry.0.saturating_add(item.size);
        c_entry.1 += 1;
    }

    let mut by_dir: Vec<DirSpaceEntry> = dirs
        .into_iter()
        .map(|(dir, (size, count))| DirSpaceEntry { dir, size, count })
        .collect();
    by_dir.sort_by(|a, b| b.size.cmp(&a.size).then_with(|| a.dir.cmp(&b.dir)));
    by_dir.truncate(TOP_DIR_LIMIT);

    let mut by_category: Vec<CategorySpaceEntry> = cats
        .into_iter()
        .map(|(category, (size, count))| CategorySpaceEntry {
            category,
            size,
            count,
        })
        .collect();
    by_category.sort_by(|a, b| b.size.cmp(&a.size).then_with(|| a.category.cmp(&b.category)));

    SpaceAnalysisResponse {
        by_dir,
        by_category,
        total,
        total_files: items.len(),
    }
}

fn parent_dir_string(path: &str) -> String {
    let p = Path::new(path);
    match p.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => parent.to_string_lossy().into_owned(),
        _ => path.to_string(),
    }
}

// ---------------------------------------------------------------------------
// 2. 同步冲突副本检测：find_conflict_files
// ---------------------------------------------------------------------------

/// 从路径列表识别常见网盘同步冲突副本（OneDrive / iCloud / Dropbox / 坚果云 / Syncthing）
/// 与同目录编号副本。若文件真实存在于磁盘则自动采集 `size` 与 `mtime`。
pub fn find_conflict_files<P: AsRef<Path>>(paths: &[P]) -> ConflictFilesResponse {
    let entries: Vec<ConflictFileInput> = paths
        .iter()
        .map(|p| {
            let path_ref = p.as_ref();
            let size = fs::metadata(path_ref).map(|m| m.len()).unwrap_or(0);
            let mtime = file_mtime_f64(path_ref);
            ConflictFileInput {
                path: path_ref.to_string_lossy().into_owned(),
                size,
                mtime,
            }
        })
        .collect();
    find_conflict_files_from_entries(&entries)
}

/// 基于已采集的索引条目执行冲突副本检测（避免对海量索引重复 `stat`）。
pub fn find_conflict_files_from_entries(entries: &[ConflictFileInput]) -> ConflictFilesResponse {
    let mut known_files: HashMap<String, String> = HashMap::with_capacity(entries.len());
    for e in entries {
        if !e.path.trim().is_empty() {
            known_files.insert(normcase_path(Path::new(&e.path)), e.path.clone());
        }
    }

    let mut items = Vec::new();
    for e in entries {
        let p = Path::new(&e.path);
        let Some(fname) = p.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        let parent = p.parent().unwrap_or_else(|| Path::new(""));
        if let Some(hit) = classify_conflict_name(fname, parent, &known_files) {
            items.push(ConflictFileItem {
                path: e.path.clone(),
                reason: hit.reason.to_string(),
                provider: Some(hit.provider.to_string()),
                size: e.size,
                mtime: e.mtime,
                related: hit.related,
            });
        }
    }

    items.sort_by(|a, b| b.mtime.total_cmp(&a.mtime).then_with(|| a.path.cmp(&b.path)));
    ConflictFilesResponse { items }
}

struct ConflictHit {
    reason: &'static str,
    provider: &'static str,
    related: String,
}

fn find_original(
    parent: &Path,
    orig_stem: &str,
    ext: &str,
    known_files: &HashMap<String, String>,
) -> Option<String> {
    let clean_stem = orig_stem.trim_end();
    if clean_stem.is_empty() {
        return None;
    }
    let cand_name = format!("{clean_stem}{ext}");
    let cand_path: PathBuf = if parent.as_os_str().is_empty() {
        PathBuf::from(&cand_name)
    } else {
        parent.join(&cand_name)
    };
    let key = normcase_path(&cand_path);
    if let Some(existing) = known_files.get(&key) {
        return Some(existing.clone());
    }
    if cand_path.is_file() {
        return Some(cand_path.to_string_lossy().into_owned());
    }
    None
}

fn classify_conflict_name(
    file_name: &str,
    parent: &Path,
    known_files: &HashMap<String, String>,
) -> Option<ConflictHit> {
    let (stem, ext) = split_ext(file_name);
    let lower_stem = stem.to_ascii_lowercase();
    let lower_name = file_name.to_ascii_lowercase();

    // 1. Dropbox: `report (Alice's conflicted copy 2025-01-01).xlsx`
    if lower_stem.contains("conflicted copy") {
        let related = extract_before_conflict_paren(stem, "conflicted copy")
            .and_then(|s| find_original(parent, s, ext, known_files))
            .unwrap_or_default();
        return Some(ConflictHit {
            reason: "同步冲突",
            provider: "Dropbox",
            related,
        });
    }

    // 2. Syncthing: `notes.sync-conflict-20250101-120000-ABCDEFG.md`
    if let Some(pos) = lower_stem.find(".sync-conflict-") {
        let related = find_original(parent, &stem[..pos], ext, known_files).unwrap_or_default();
        return Some(ConflictHit {
            reason: "同步冲突",
            provider: "Syncthing",
            related,
        });
    }

    // 3. 坚果云（Nutstore）及中文网盘：`方案 (冲突副本 2025-03-01).docx`、`笔记_冲突_20250301.md`
    if file_name.contains("冲突") {
        let related = extract_before_cn_conflict(stem)
            .and_then(|s| find_original(parent, s, ext, known_files))
            .unwrap_or_default();
        return Some(ConflictHit {
            reason: "同步冲突",
            provider: "坚果云",
            related,
        });
    }

    // 4. 通用英文 conflict 关键字（含 OneDrive / iCloud / Nextcloud）
    if lower_name.contains("conflict") {
        let provider = if lower_name.contains("icloud") {
            "iCloud"
        } else if lower_name.contains("onedrive") {
            "OneDrive"
        } else {
            "通用"
        };
        let related = extract_before_conflict_paren(stem, "conflict")
            .and_then(|s| find_original(parent, s, ext, known_files))
            .unwrap_or_default();
        return Some(ConflictHit {
            reason: "同步冲突",
            provider,
            related,
        });
    }

    // 5. OneDrive 主机名后缀：`report-DESKTOP-A1B2C3D.docx` / `report-LAPTOP-9X8Y7Z.pptx` / `report-WIN-12345.txt`
    if let Some(orig_stem) = match_onedrive_host_suffix(stem) {
        let related = find_original(parent, orig_stem, ext, known_files).unwrap_or_default();
        return Some(ConflictHit {
            reason: "同步冲突",
            provider: "OneDrive",
            related,
        });
    }

    // 6. OneDrive 宽松后缀（需同目录存在原文件防误报）：`report-PC.docx` / `report-Copy.docx` / `report - Copy.docx` / `report - Copy (2).docx`
    if let Some(orig_stem) = match_copy_suffix_en(stem) {
        if let Some(related) = find_original(parent, orig_stem, ext, known_files) {
            return Some(ConflictHit {
                reason: "同步冲突",
                provider: "OneDrive",
                related,
            });
        }
    }

    // 7. Windows 中文副本（需同目录存在原文件）：`报告 - 副本.docx` / `报告 - 副本 (2).docx`
    if let Some(orig_stem) = match_copy_suffix_cn(stem) {
        if let Some(related) = find_original(parent, orig_stem, ext, known_files) {
            return Some(ConflictHit {
                reason: "编号副本",
                provider: "Windows",
                related,
            });
        }
    }

    // 8. 通用编号副本（对齐 `backend/api.py`：`xxx (1).ext`，需同目录存在原文件）
    if let Some(orig_stem) = match_numbered_paren_suffix(stem) {
        if let Some(related) = find_original(parent, orig_stem, ext, known_files) {
            return Some(ConflictHit {
                reason: "编号副本",
                provider: "通用",
                related,
            });
        }
    }

    // 9. iCloud Drive 冲突副本：`report 2.pdf` / `report 3.pdf`（n >= 2 且无前导零，需同目录存在原文件）
    if let Some(orig_stem) = match_icloud_space_number_suffix(stem) {
        if let Some(related) = find_original(parent, orig_stem, ext, known_files) {
            return Some(ConflictHit {
                reason: "同步冲突",
                provider: "iCloud",
                related,
            });
        }
    }

    None
}

fn extract_before_conflict_paren<'a>(stem: &'a str, needle_lower: &str) -> Option<&'a str> {
    let lower = stem.to_ascii_lowercase();
    let hit_pos = lower.find(needle_lower)?;
    let prefix = &stem[..hit_pos];
    let open = prefix.rfind('(').or_else(|| prefix.rfind('['))?;
    let base = stem[..open].trim_end_matches([' ', '_', '-']);
    (!base.is_empty()).then_some(base)
}

fn extract_before_cn_conflict(stem: &str) -> Option<&str> {
    let hit_pos = stem.find("冲突")?;
    let prefix = &stem[..hit_pos];
    if let Some(open) = prefix
        .rfind('(')
        .or_else(|| prefix.rfind('（'))
        .or_else(|| prefix.rfind('['))
    {
        let base = stem[..open].trim_end_matches([' ', '_', '-']);
        if !base.is_empty() {
            return Some(base);
        }
    }
    let base = prefix.trim_end_matches([' ', '_', '-', '(', '（', '[']);
    (!base.is_empty()).then_some(base)
}

/// 匹配 OneDrive 自动追加的 Windows 默认主机名后缀，如 `-DESKTOP-A1B2C3D` / `-LAPTOP-9X8Y7Z` / `-WIN-1234ABCD`。
fn match_onedrive_host_suffix(stem: &str) -> Option<&str> {
    const MARKERS: &[&str] = &["-desktop-", "-laptop-", "-win-", "-surface-"];
    let lower = stem.to_ascii_lowercase();
    for marker in MARKERS {
        if let Some(pos) = lower.rfind(marker) {
            let base = &stem[..pos];
            let host_id = &stem[pos + marker.len()..];
            // 可选尾随 ` (n)` 或 `-2`
            let id_core = host_id
                .split([' ', '-'])
                .next()
                .unwrap_or("");
            if !base.is_empty()
                && (4..=16).contains(&id_core.len())
                && id_core.bytes().all(|b| b.is_ascii_alphanumeric())
            {
                return Some(base);
            }
        }
    }
    None
}

/// 匹配 ` - Copy`、` - Copy (2)`、`-Copy`、`-PC` 等后缀（调用方会校验原文件存在）。
fn match_copy_suffix_en(stem: &str) -> Option<&str> {
    let stripped_num = match_numbered_paren_suffix(stem).unwrap_or(stem);
    let lower = stripped_num.to_ascii_lowercase();
    for suffix in [" - copy", "-copy", " copy", "-pc"] {
        if lower.ends_with(suffix) {
            let cut = stripped_num.len() - suffix.len();
            let base = stripped_num[..cut].trim_end();
            if !base.is_empty() {
                return Some(base);
            }
        }
    }
    None
}

/// 匹配 ` - 副本`、` - 副本 (2)` 后缀（调用方会校验原文件存在）。
fn match_copy_suffix_cn(stem: &str) -> Option<&str> {
    let stripped_num = match_numbered_paren_suffix(stem).unwrap_or(stem);
    for suffix in [" - 副本", "-副本", " 副本"] {
        if let Some(base) = stripped_num.strip_suffix(suffix) {
            let clean = base.trim_end();
            if !clean.is_empty() {
                return Some(clean);
            }
        }
    }
    None
}

/// 匹配 `xxx (n)`（`n >= 1`）。
fn match_numbered_paren_suffix(stem: &str) -> Option<&str> {
    let inner_end = stem.strip_suffix(')')?;
    let open = inner_end.rfind(" (")?;
    let digits = &inner_end[open + 2..];
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let num: u64 = digits.parse().ok()?;
    if num < 1 {
        return None;
    }
    let base = &stem[..open];
    (!base.is_empty()).then_some(base)
}

/// 匹配 iCloud Drive 冲突副本命名 `xxx 2` / `xxx 3`（`n >= 2`，禁止前导 `0` 避免误伤编号序列）。
fn match_icloud_space_number_suffix(stem: &str) -> Option<&str> {
    let space = stem.rfind(' ')?;
    let digits = &stem[space + 1..];
    if digits.is_empty()
        || digits.starts_with('0')
        || !digits.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let num: u64 = digits.parse().ok()?;
    if num < 2 {
        return None;
    }
    let base = stem[..space].trim_end();
    (!base.is_empty()).then_some(base)
}
