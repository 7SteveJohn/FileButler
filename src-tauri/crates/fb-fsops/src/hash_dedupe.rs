//! 文件哈希、三级并行查重引擎与安全隔离区清理（`hash_dedupe`）。
//!
//! - `file_hash`：1 MiB 流式分块计算 `sha256`（默认）/ `sha1` / `md5`；
//! - `find_duplicates`：按大小分组 → 首尾 4KB 快速指纹 → `rayon` 并行全量 SHA-256 精确分组；
//! - `dedupe_cleanup`：支持 `newest` / `oldest` / `shortest_path`（兼容 `shortest`）、`dry_run`、
//!   `keep_paths` 显式保留、移入隔离区 `quarantine_dir`（可被 `undo_batch` 撤销）+ `sync_outbox(PathRemoved)`；
//! - `quarantine_status` / `quarantine_purge`：隔离区占用盘点与越界防护回收站清理。

use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{self, Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use fb_storage::{OutboxKind, UserRepo};
use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tracing::warn;

use crate::path_util::{
    file_mtime_f64, format_compact_timestamp, is_reparse_point, move_path, new_batch_id,
    normcase_path, to_abs_clean, unique_path,
};
use crate::trash::{TrashExecutor, Win32TrashExecutor};

/// 流式哈希读取缓冲区大小（1 MiB）。
const STREAM_BUF_SIZE: usize = 1 << 20;
/// 快速指纹首尾各采样字节数（4 KiB）。
const QUICK_SAMPLE_BYTES: u64 = 4096;

/// `file_hash` 返回值（对齐 `backend/api.py::file_hash`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileHashResponse {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub algo: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub hash: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// 查重与相似图共用的文件输入条目。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FileEntry {
    pub path: String,
    #[serde(default)]
    pub size: u64,
    #[serde(default)]
    pub ext: String,
    #[serde(default)]
    pub mtime: Option<f64>,
}

/// 重复/相似文件组（对齐 `backend/core/dedupe.py` 与 `backend/core/simimg.py`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DuplicateGroup {
    pub hash: String,
    pub size: u64,
    pub paths: Vec<String>,
}

/// `find_duplicates` 返回值（对齐 `backend/api.py::find_duplicates`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FindDuplicatesResponse {
    pub groups: Vec<DuplicateGroup>,
    pub total_waste: u64,
}

/// 重复文件清理保留策略。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum KeepRule {
    Newest,
    Oldest,
    ShortestPath,
}

impl KeepRule {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "oldest" => Self::Oldest,
            "shortest_path" | "shortest" => Self::ShortestPath,
            _ => Self::Newest,
        }
    }
}

/// `dedupe_cleanup` 返回值（对齐 `backend/core/cleanup.py::dedupe_cleanup`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DedupeCleanupResponse {
    pub moved: usize,
    pub kept: usize,
    pub failed: usize,
    pub batch_id: String,
    pub dir: String,
    pub dry_run: bool,
}

/// `quarantine_status` 单批次统计项（对齐 `backend/core/cleanup.py::list_quarantine`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QuarantineItem {
    pub name: String,
    pub path: String,
    pub files: usize,
    pub size: u64,
    pub mtime: f64,
}

/// `quarantine_status` 返回值。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct QuarantineStatusResponse {
    pub dir: String,
    pub items: Vec<QuarantineItem>,
    pub total_files: usize,
    pub total_size: u64,
}

/// `quarantine_purge` 单项清理结果。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct QuarantinePurgeItem {
    pub name: String,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub size: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// `quarantine_purge` 返回值（对齐 `backend/core/cleanup.py::purge_quarantine`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct QuarantinePurgeResponse {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub batch_id: Option<String>,
    pub purged: usize,
    pub freed_bytes: u64,
    pub failed: usize,
    pub results: Vec<QuarantinePurgeItem>,
}

// ---------------------------------------------------------------------------
// 1. 流式文件哈希：file_hash
// ---------------------------------------------------------------------------

/// 计算文件哈希（1 MiB 分块流式读取；支持 `sha256`（默认）/ `sha1` / `md5`）。
pub fn file_hash(path: impl AsRef<Path>, algo: &str) -> FileHashResponse {
    let algo_norm = {
        let s = algo.trim().to_ascii_lowercase();
        if s.is_empty() {
            "sha256".to_string()
        } else {
            s
        }
    };
    if !matches!(algo_norm.as_str(), "sha256" | "sha1" | "md5") {
        return FileHashResponse {
            ok: false,
            algo: None,
            hash: None,
            error: Some("不支持的算法".into()),
        };
    }

    let p = path.as_ref();
    if p.as_os_str().is_empty() || !p.is_file() {
        return FileHashResponse {
            ok: false,
            algo: None,
            hash: None,
            error: Some("文件不存在".into()),
        };
    }

    let digest_res = match algo_norm.as_str() {
        "sha256" => sha256_file_hex(p),
        "sha1" => sha1_file_hex(p),
        "md5" => md5_file_hex(p),
        _ => unreachable!(),
    };

    match digest_res {
        Ok(hash) => FileHashResponse {
            ok: true,
            algo: Some(algo_norm),
            hash: Some(hash),
            error: None,
        },
        Err(e) => FileHashResponse {
            ok: false,
            algo: None,
            hash: None,
            error: Some(e.to_string()),
        },
    }
}

fn sha256_file_hex(path: &Path) -> io::Result<String> {
    let mut file = File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buf = vec![0_u8; STREAM_BUF_SIZE];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

// ---------------------------------------------------------------------------
// 2. 三级并行重复检测：find_duplicates
// ---------------------------------------------------------------------------

struct QuickFingerprint {
    path: String,
    size: u64,
    digest: [u8; 32],
    /// 当文件尺寸 `<= 2 * 4096` 时，首尾采样已覆盖全量字节，无需阶段 3 重读。
    is_full: bool,
}

fn compute_quick_fingerprint(path: &str) -> io::Result<QuickFingerprint> {
    let mut file = File::open(path)?;
    let actual_size = file.metadata()?.len();
    if actual_size == 0 {
        return Err(io::Error::new(io::ErrorKind::InvalidData, "empty file"));
    }

    if actual_size <= QUICK_SAMPLE_BYTES * 2 {
        let mut data = Vec::with_capacity(actual_size as usize);
        file.read_to_end(&mut data)?;
        let mut hasher = Sha256::new();
        hasher.update(&data);
        let digest: [u8; 32] = hasher.finalize().into();
        return Ok(QuickFingerprint {
            path: path.to_string(),
            size: data.len() as u64,
            digest,
            is_full: true,
        });
    }

    let mut head = [0_u8; QUICK_SAMPLE_BYTES as usize];
    file.read_exact(&mut head)?;

    file.seek(SeekFrom::End(-(QUICK_SAMPLE_BYTES as i64)))?;
    let mut tail = [0_u8; QUICK_SAMPLE_BYTES as usize];
    file.read_exact(&mut tail)?;

    let mut hasher = Sha256::new();
    hasher.update(actual_size.to_le_bytes());
    hasher.update(head);
    hasher.update(tail);
    let digest: [u8; 32] = hasher.finalize().into();

    Ok(QuickFingerprint {
        path: path.to_string(),
        size: actual_size,
        digest,
        is_full: false,
    })
}

/// 三级并行重复文件检测：
/// 1. 按文件大小分组（跳过 0 字节文件并按规范化路径去重）；
/// 2. 首尾 4KB 快速指纹并行筛选（`<= 8KB` 文件直出全量 SHA-256 免重读）；
/// 3. `rayon` 并行全量 SHA-256 精确分组，按可释放空间降序输出。
pub fn find_duplicates(files: &[FileEntry]) -> FindDuplicatesResponse {
    // 阶段 1：按大小分组并去除重复传入的同一路径
    let mut seen_paths: HashSet<String> = HashSet::with_capacity(files.len());
    let mut by_size: HashMap<u64, Vec<String>> = HashMap::new();
    for fi in files {
        if fi.size == 0 || fi.path.trim().is_empty() {
            continue;
        }
        let key = normcase_path(Path::new(&fi.path));
        if seen_paths.insert(key) {
            by_size.entry(fi.size).or_default().push(fi.path.clone());
        }
    }

    let size_candidates: Vec<String> = by_size
        .into_values()
        .filter(|paths| paths.len() >= 2)
        .flatten()
        .collect();
    if size_candidates.is_empty() {
        return FindDuplicatesResponse {
            groups: Vec::new(),
            total_waste: 0,
        };
    }

    // 阶段 2：并行首尾 4KB 快速指纹
    let fingerprints: Vec<QuickFingerprint> = size_candidates
        .par_iter()
        .filter_map(|p| compute_quick_fingerprint(p).ok())
        .collect();

    let mut by_quick: HashMap<(u64, [u8; 32]), Vec<QuickFingerprint>> = HashMap::new();
    for fp in fingerprints {
        by_quick.entry((fp.size, fp.digest)).or_default().push(fp);
    }

    let mut final_groups: HashMap<(u64, String), Vec<String>> = HashMap::new();
    let mut need_full: Vec<(u64, String)> = Vec::new();

    for ((size, digest), bucket) in by_quick {
        if bucket.len() < 2 {
            continue;
        }
        if bucket[0].is_full {
            let full_hex = hex::encode(digest);
            let entry = final_groups.entry((size, full_hex)).or_default();
            for item in bucket {
                entry.push(item.path);
            }
        } else {
            for item in bucket {
                need_full.push((item.size, item.path));
            }
        }
    }

    // 阶段 3：rayon 并行全量 SHA-256 精确分组
    let full_hashed: Vec<(u64, String, String)> = need_full
        .par_iter()
        .filter_map(|(size, path)| {
            let full_hex = sha256_file_hex(Path::new(path)).ok()?;
            Some((*size, full_hex, path.clone()))
        })
        .collect();

    for (size, full_hex, path) in full_hashed {
        final_groups.entry((size, full_hex)).or_default().push(path);
    }

    let mut groups: Vec<DuplicateGroup> = Vec::new();
    for ((size, full_hex), mut paths) in final_groups {
        paths.sort();
        paths.dedup();
        if paths.len() < 2 {
            continue;
        }
        let short_hash = full_hex.chars().take(16).collect::<String>();
        groups.push(DuplicateGroup {
            hash: short_hash,
            size,
            paths,
        });
    }

    groups.sort_by(|a, b| {
        let waste_a = a.size.saturating_mul((a.paths.len().saturating_sub(1)) as u64);
        let waste_b = b.size.saturating_mul((b.paths.len().saturating_sub(1)) as u64);
        waste_b
            .cmp(&waste_a)
            .then_with(|| a.hash.cmp(&b.hash))
    });

    let total_waste = groups.iter().fold(0_u64, |acc, g| {
        acc.saturating_add(g.size.saturating_mul((g.paths.len().saturating_sub(1)) as u64))
    });

    FindDuplicatesResponse {
        groups,
        total_waste,
    }
}

// ---------------------------------------------------------------------------
// 3. 重复文件隔离区清理与管理：dedupe_cleanup / quarantine_status / quarantine_purge
// ---------------------------------------------------------------------------

/// 重复文件安全清理：每组保留 1 份（或全部显式 `keep_paths` 命中项），
/// 其余移入 `quarantine_dir/<YYYYMMDD-HHMMSS>/`（不硬删、可撤销）。
///
/// - `keep_rule`: `"newest"` | `"oldest"` | `"shortest_path"`（兼容 `"shortest"`）；
/// - `dry_run`: 为 `true` 时仅预演统计，不创建目录、不移动文件、不写库；
/// - `keep_paths`: 显式保留项，若命中本组存在文件则优先于 `keep_rule`；
/// - 每次成功移入隔离区均写 `operations("trash", src, dst)` 与 `sync_outbox(PathRemoved)`。
pub fn dedupe_cleanup(
    groups: &[DuplicateGroup],
    keep_rule: &str,
    dry_run: bool,
    keep_paths: Option<&[String]>,
    quarantine_dir: impl AsRef<Path>,
    user_repo: Option<&UserRepo>,
) -> DedupeCleanupResponse {
    let batch_id = new_batch_id();
    let stamp = format_compact_timestamp(SystemTime::now());
    let base_dir = to_abs_clean(quarantine_dir.as_ref())
        .unwrap_or_else(|_| quarantine_dir.as_ref().to_path_buf());
    let target_dir = base_dir.join(&stamp);
    let rule = KeepRule::parse(keep_rule);

    let pinned: HashSet<String> = keep_paths
        .unwrap_or(&[])
        .iter()
        .filter(|s| !s.trim().is_empty())
        .map(|s| normcase_path(Path::new(s)))
        .collect();

    let mut moved = 0_usize;
    let mut kept = 0_usize;
    let mut failed = 0_usize;

    for group in groups {
        let mut existing: Vec<String> = group
            .paths
            .iter()
            .filter(|p| Path::new(p).exists())
            .cloned()
            .collect();
        if existing.len() < 2 {
            continue;
        }

        let pinned_in_group: Vec<String> = existing
            .iter()
            .filter(|p| pinned.contains(&normcase_path(Path::new(p))))
            .cloned()
            .collect();

        let (group_kept, rest): (usize, Vec<String>) = if !pinned_in_group.is_empty() {
            let keep_set: HashSet<String> = pinned_in_group
                .iter()
                .map(|p| normcase_path(Path::new(p)))
                .collect();
            let to_move = existing
                .into_iter()
                .filter(|p| !keep_set.contains(&normcase_path(Path::new(p))))
                .collect();
            (pinned_in_group.len(), to_move)
        } else {
            existing.sort_by(|a, b| compare_by_keep_rule(a, b, rule));
            let to_move = existing.split_off(1);
            (1, to_move)
        };

        kept += group_kept;

        for src in rest {
            if dry_run {
                moved += 1;
                continue;
            }
            let abs_src = to_abs_clean(&src).unwrap_or_else(|_| PathBuf::from(&src));
            let src_str = abs_src.to_string_lossy().into_owned();
            let rel = quarantine_relative_path(&src_str);
            let raw_dst = target_dir.join(rel);

            let Some(final_dst) = unique_path(&raw_dst, None) else {
                failed += 1;
                continue;
            };

            match move_path(&abs_src, &final_dst) {
                Ok(()) => {
                    let dst_str = final_dst.to_string_lossy().into_owned();
                    if let Some(repo) = user_repo {
                        if let Err(e) = repo.log_operation(&batch_id, "trash", &src_str, &dst_str) {
                            warn!(src = %src_str, dst = %dst_str, error = %e, "dedupe_cleanup log_operation 失败");
                        }
                        if let Err(e) = repo.enqueue_outbox(OutboxKind::PathRemoved, &src_str, "") {
                            warn!(src = %src_str, error = %e, "dedupe_cleanup enqueue_outbox 失败");
                        }
                    }
                    moved += 1;
                }
                Err(e) => {
                    warn!(src = %src_str, error = %e, "dedupe_cleanup 移入隔离区失败");
                    failed += 1;
                }
            }
        }
    }

    DedupeCleanupResponse {
        moved,
        kept,
        failed,
        batch_id,
        dir: target_dir.to_string_lossy().into_owned(),
        dry_run,
    }
}

fn compare_by_keep_rule(a: &str, b: &str, rule: KeepRule) -> Ordering {
    let ma = file_mtime_f64(Path::new(a));
    let mb = file_mtime_f64(Path::new(b));
    let la = a.chars().count();
    let lb = b.chars().count();

    match rule {
        KeepRule::Oldest => ma
            .total_cmp(&mb)
            .then_with(|| la.cmp(&lb))
            .then_with(|| a.cmp(b)),
        KeepRule::ShortestPath => la
            .cmp(&lb)
            .then_with(|| mb.total_cmp(&ma))
            .then_with(|| a.cmp(b)),
        KeepRule::Newest => mb
            .total_cmp(&ma)
            .then_with(|| la.cmp(&lb))
            .then_with(|| a.cmp(b)),
    }
}

/// 将源路径映射为隔离区内的安全相对路径（`C:\a\b.txt` -> `C_\a\b.txt`）。
fn quarantine_relative_path(src: &str) -> PathBuf {
    let bytes = src.as_bytes();
    let normalized = if bytes.len() >= 2 && bytes[1] == b':' {
        format!("{}_{}", src.chars().next().unwrap_or('_'), &src[2..])
    } else {
        src.to_string()
    };
    let trimmed = normalized.trim_start_matches(['\\', '/']);
    if trimmed.is_empty() {
        PathBuf::from("_file")
    } else {
        PathBuf::from(trimmed)
    }
}

fn tree_stats(path: &Path) -> (usize, u64) {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return (0, 0);
    };
    if is_reparse_point(&meta) {
        return (0, 0);
    }
    if meta.is_file() {
        return (1, meta.len());
    }
    if !meta.is_dir() {
        return (0, 0);
    }

    let mut files = 0_usize;
    let mut size = 0_u64;
    let mut stack = vec![path.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(rd) = fs::read_dir(&dir) else {
            continue;
        };
        for entry_res in rd.flatten() {
            let p = entry_res.path();
            let Ok(m) = fs::symlink_metadata(&p) else {
                continue;
            };
            if is_reparse_point(&m) {
                continue;
            }
            if m.is_dir() {
                stack.push(p);
            } else if m.is_file() {
                files += 1;
                size = size.saturating_add(m.len());
            }
        }
    }
    (files, size)
}

/// 列出隔离区内的全部批次目录与空间占用（对齐 `backend/core/cleanup.py::list_quarantine`）。
pub fn quarantine_status(quarantine_dir: impl AsRef<Path>) -> QuarantineStatusResponse {
    let base = to_abs_clean(quarantine_dir.as_ref())
        .unwrap_or_else(|_| quarantine_dir.as_ref().to_path_buf());
    let dir_str = base.to_string_lossy().into_owned();
    if !base.is_dir() {
        return QuarantineStatusResponse {
            dir: dir_str,
            items: Vec::new(),
            total_files: 0,
            total_size: 0,
        };
    }

    let Ok(rd) = fs::read_dir(&base) else {
        return QuarantineStatusResponse {
            dir: dir_str,
            items: Vec::new(),
            total_files: 0,
            total_size: 0,
        };
    };

    let mut items = Vec::new();
    let mut total_files = 0_usize;
    let mut total_size = 0_u64;

    for entry in rd.flatten() {
        let p = entry.path();
        let name = entry.file_name().to_string_lossy().into_owned();
        let (fcnt, bcnt) = tree_stats(&p);
        let mtime = file_mtime_f64(&p);
        items.push(QuarantineItem {
            name,
            path: p.to_string_lossy().into_owned(),
            files: fcnt,
            size: bcnt,
            mtime,
        });
        total_files += fcnt;
        total_size = total_size.saturating_add(bcnt);
    }

    items.sort_by(|a, b| b.mtime.total_cmp(&a.mtime).then_with(|| a.name.cmp(&b.name)));
    QuarantineStatusResponse {
        dir: dir_str,
        items,
        total_files,
        total_size,
    }
}

/// 将隔离区指定批次（`names = None` 时全部）送入系统回收站（默认 [`Win32TrashExecutor`]）。
pub fn quarantine_purge(
    quarantine_dir: impl AsRef<Path>,
    names: Option<&[String]>,
    user_repo: Option<&UserRepo>,
) -> QuarantinePurgeResponse {
    quarantine_purge_with_executor(quarantine_dir, names, user_repo, &Win32TrashExecutor)
}

/// 使用可注入 [`TrashExecutor`] 清理隔离区批次（严格限制仅允许单层直接子项，防止路径穿越）。
pub fn quarantine_purge_with_executor<E: TrashExecutor>(
    quarantine_dir: impl AsRef<Path>,
    names: Option<&[String]>,
    user_repo: Option<&UserRepo>,
    executor: &E,
) -> QuarantinePurgeResponse {
    let base = to_abs_clean(quarantine_dir.as_ref())
        .unwrap_or_else(|_| quarantine_dir.as_ref().to_path_buf());
    if !base.is_dir() {
        return QuarantinePurgeResponse {
            ok: true,
            error: None,
            batch_id: None,
            purged: 0,
            freed_bytes: 0,
            failed: 0,
            results: Vec::new(),
        };
    }

    let targets: Vec<String> = match names {
        None => match fs::read_dir(&base) {
            Ok(rd) => rd
                .flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .collect(),
            Err(e) => {
                return QuarantinePurgeResponse {
                    ok: false,
                    error: Some(e.to_string()),
                    batch_id: None,
                    purged: 0,
                    freed_bytes: 0,
                    failed: 0,
                    results: Vec::new(),
                };
            }
        },
        Some(list) => list.iter().filter(|s| !s.is_empty()).cloned().collect(),
    };

    let batch_id = new_batch_id();
    let base_norm = normcase_path(&base);
    let mut purged = 0_usize;
    let mut freed_bytes = 0_u64;
    let mut failed = 0_usize;
    let mut results = Vec::with_capacity(targets.len());

    for name in targets {
        // 严格校验仅允许单层直接子项，杜绝 `..` / `/` / `\` / 盘符穿越
        if name == "."
            || name == ".."
            || name.chars().any(|c| matches!(c, '/' | '\\' | ':' | '\0'))
        {
            failed += 1;
            results.push(QuarantinePurgeItem {
                name,
                ok: false,
                size: None,
                error: Some("非法的批次名称".into()),
            });
            continue;
        }

        let full = match to_abs_clean(base.join(&name)) {
            Ok(p) => p,
            Err(_) => {
                failed += 1;
                results.push(QuarantinePurgeItem {
                    name,
                    ok: false,
                    size: None,
                    error: Some("非法的批次名称".into()),
                });
                continue;
            }
        };

        let parent_ok = full
            .parent()
            .map(|p| normcase_path(p) == base_norm)
            .unwrap_or(false);
        if !parent_ok || !full.exists() {
            failed += 1;
            results.push(QuarantinePurgeItem {
                name,
                ok: false,
                size: None,
                error: Some("批次不存在".into()),
            });
            continue;
        }

        let (_, bcnt) = tree_stats(&full);
        match executor.send_to_recycle_bin(&full) {
            Ok(()) => {
                let full_str = full.to_string_lossy().into_owned();
                if let Some(repo) = user_repo {
                    if let Err(e) =
                        repo.log_operation(&batch_id, "trash", &full_str, "回收站(待清理)")
                    {
                        warn!(path = %full_str, error = %e, "quarantine_purge log_operation 失败");
                    }
                }
                purged += 1;
                freed_bytes = freed_bytes.saturating_add(bcnt);
                results.push(QuarantinePurgeItem {
                    name,
                    ok: true,
                    size: Some(bcnt),
                    error: None,
                });
            }
            Err(e) => {
                failed += 1;
                results.push(QuarantinePurgeItem {
                    name,
                    ok: false,
                    size: None,
                    error: Some(e.to_string()),
                });
            }
        }
    }

    QuarantinePurgeResponse {
        ok: failed == 0,
        error: None,
        batch_id: Some(batch_id),
        purged,
        freed_bytes,
        failed,
        results,
    }
}

// ---------------------------------------------------------------------------
// 4. 标准纯 Rust SHA-1 (FIPS 180-4) 与 MD5 (RFC 1321) 流式实现（兼容 `file_hash`）
// ---------------------------------------------------------------------------

struct Sha1State {
    h: [u32; 5],
    buf: [u8; 64],
    buf_len: usize,
    total_len: u64,
}

impl Sha1State {
    fn new() -> Self {
        Self {
            h: [
                0x6745_2301,
                0xEFCD_AB89,
                0x98BA_DCFE,
                0x1032_5476,
                0xC3D2_E1F0,
            ],
            buf: [0; 64],
            buf_len: 0,
            total_len: 0,
        }
    }

    fn update(&mut self, mut data: &[u8]) {
        self.total_len = self.total_len.wrapping_add(data.len() as u64);
        if self.buf_len > 0 {
            let take = (64 - self.buf_len).min(data.len());
            self.buf[self.buf_len..self.buf_len + take].copy_from_slice(&data[..take]);
            self.buf_len += take;
            data = &data[take..];
            if self.buf_len == 64 {
                let block = self.buf;
                self.compress(&block);
                self.buf_len = 0;
            }
        }
        while data.len() >= 64 {
            let mut block = [0_u8; 64];
            block.copy_from_slice(&data[..64]);
            self.compress(&block);
            data = &data[64..];
        }
        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    fn compress(&mut self, block: &[u8; 64]) {
        let mut w = [0_u32; 80];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                block[i * 4],
                block[i * 4 + 1],
                block[i * 4 + 2],
                block[i * 4 + 3],
            ]);
        }
        for i in 16..80 {
            w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
        }

        let [mut a, mut b, mut c, mut d, mut e] = self.h;
        for (i, &wi) in w.iter().enumerate() {
            let (f, k) = match i {
                0..=19 => ((b & c) | ((!b) & d), 0x5A82_7999_u32),
                20..=39 => (b ^ c ^ d, 0x6ED9_EBA1_u32),
                40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1B_BCDC_u32),
                _ => (b ^ c ^ d, 0xCA62_C1D6_u32),
            };
            let temp = a
                .rotate_left(5)
                .wrapping_add(f)
                .wrapping_add(e)
                .wrapping_add(k)
                .wrapping_add(wi);
            e = d;
            d = c;
            c = b.rotate_left(30);
            b = a;
            a = temp;
        }

        self.h[0] = self.h[0].wrapping_add(a);
        self.h[1] = self.h[1].wrapping_add(b);
        self.h[2] = self.h[2].wrapping_add(c);
        self.h[3] = self.h[3].wrapping_add(d);
        self.h[4] = self.h[4].wrapping_add(e);
    }

    fn finalize(mut self) -> [u8; 20] {
        let bit_len = self.total_len.wrapping_mul(8);
        self.update(&[0x80]);
        let pad_zeros = if self.buf_len <= 56 {
            56 - self.buf_len
        } else {
            120 - self.buf_len
        };
        let zeros = [0_u8; 64];
        let mut rem = pad_zeros;
        while rem > 0 {
            let step = rem.min(64);
            self.update(&zeros[..step]);
            rem -= step;
        }
        self.update(&bit_len.to_be_bytes());

        let mut out = [0_u8; 20];
        for (i, word) in self.h.iter().enumerate() {
            out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
        }
        out
    }
}

fn sha1_file_hex(path: &Path) -> io::Result<String> {
    let mut file = File::open(path)?;
    let mut hasher = Sha1State::new();
    let mut buf = vec![0_u8; STREAM_BUF_SIZE];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}

struct Md5State {
    s: [u32; 4],
    buf: [u8; 64],
    buf_len: usize,
    total_len: u64,
}

impl Md5State {
    const SHIFTS: [u32; 64] = [
        7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 5, 9, 14, 20, 5, 9, 14, 20, 5,
        9, 14, 20, 5, 9, 14, 20, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 6, 10,
        15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
    ];

    const K: [u32; 64] = [
        0xD76A_A478, 0xE8C7_B756, 0x2420_70DB, 0xC1BD_CEEE, 0xF57C_0FAF, 0x4787_C62A,
        0xA830_4613, 0xFD46_9501, 0x6980_98D8, 0x8B44_F7AF, 0xFFFF_5BB1, 0x895C_D7BE,
        0x6B90_1122, 0xFD98_7193, 0xA679_438E, 0x49B4_0821, 0xF61E_2562, 0xC040_B340,
        0x265E_5A51, 0xE9B6_C7AA, 0xD62F_105D, 0x0244_1453, 0xD8A1_E681, 0xE7D3_FBC8,
        0x21E1_CDE6, 0xC337_07D6, 0xF4D5_0D87, 0x455A_14ED, 0xA9E3_E905, 0xFCEF_A3F8,
        0x676F_02D9, 0x8D2A_4C8A, 0xFFFA_3942, 0x8771_F681, 0x6D9D_6122, 0xFDE5_380C,
        0xA4BE_EA44, 0x4BDE_CFA9, 0xF6BB_4B60, 0xBEBF_BC70, 0x289B_7EC6, 0xEAA1_27FA,
        0xD4EF_3085, 0x0488_1D05, 0xD9D4_D039, 0xE6DB_99E5, 0x1FA2_7CF8, 0xC4AC_5665,
        0xF429_2244, 0x432A_FF97, 0xAB94_23A7, 0xFC93_A039, 0x655B_59C3, 0x8F0C_CC92,
        0xFFEF_F47D, 0x8584_5DD1, 0x6FA8_7E4F, 0xFE2C_E6E0, 0xA301_4314, 0x4E08_11A1,
        0xF753_7E82, 0xBD3A_F235, 0x2AD7_D2BB, 0xEB86_D391,
    ];

    fn new() -> Self {
        Self {
            s: [0x6745_2301, 0xEFCD_AB89, 0x98BA_DCFE, 0x1032_5476],
            buf: [0; 64],
            buf_len: 0,
            total_len: 0,
        }
    }

    fn update(&mut self, mut data: &[u8]) {
        self.total_len = self.total_len.wrapping_add(data.len() as u64);
        if self.buf_len > 0 {
            let take = (64 - self.buf_len).min(data.len());
            self.buf[self.buf_len..self.buf_len + take].copy_from_slice(&data[..take]);
            self.buf_len += take;
            data = &data[take..];
            if self.buf_len == 64 {
                let block = self.buf;
                self.compress(&block);
                self.buf_len = 0;
            }
        }
        while data.len() >= 64 {
            let mut block = [0_u8; 64];
            block.copy_from_slice(&data[..64]);
            self.compress(&block);
            data = &data[64..];
        }
        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    fn compress(&mut self, block: &[u8; 64]) {
        let mut m = [0_u32; 16];
        for i in 0..16 {
            m[i] = u32::from_le_bytes([
                block[i * 4],
                block[i * 4 + 1],
                block[i * 4 + 2],
                block[i * 4 + 3],
            ]);
        }

        let [mut a, mut b, mut c, mut d] = self.s;
        for i in 0..64 {
            let (f, g) = match i {
                0..=15 => ((b & c) | ((!b) & d), i),
                16..=31 => ((d & b) | ((!d) & c), (5 * i + 1) % 16),
                32..=47 => (b ^ c ^ d, (3 * i + 5) % 16),
                _ => (c ^ (b | (!d)), (7 * i) % 16),
            };
            let temp = d;
            d = c;
            c = b;
            let sum = a
                .wrapping_add(f)
                .wrapping_add(Self::K[i])
                .wrapping_add(m[g]);
            b = b.wrapping_add(sum.rotate_left(Self::SHIFTS[i]));
            a = temp;
        }

        self.s[0] = self.s[0].wrapping_add(a);
        self.s[1] = self.s[1].wrapping_add(b);
        self.s[2] = self.s[2].wrapping_add(c);
        self.s[3] = self.s[3].wrapping_add(d);
    }

    fn finalize(mut self) -> [u8; 16] {
        let bit_len = self.total_len.wrapping_mul(8);
        self.update(&[0x80]);
        let pad_zeros = if self.buf_len <= 56 {
            56 - self.buf_len
        } else {
            120 - self.buf_len
        };
        let zeros = [0_u8; 64];
        let mut rem = pad_zeros;
        while rem > 0 {
            let step = rem.min(64);
            self.update(&zeros[..step]);
            rem -= step;
        }
        self.update(&bit_len.to_le_bytes());

        let mut out = [0_u8; 16];
        for (i, word) in self.s.iter().enumerate() {
            out[i * 4..i * 4 + 4].copy_from_slice(&word.to_le_bytes());
        }
        out
    }
}

fn md5_file_hex(path: &Path) -> io::Result<String> {
    let mut file = File::open(path)?;
    let mut hasher = Md5State::new();
    let mut buf = vec![0_u8; STREAM_BUF_SIZE];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex::encode(hasher.finalize()))
}
