//! `catalog.db` 批量事务同步层（对接 `fb_storage::MultiDbManager` 单写者 Actor 与只读 WAL 池）。
//!
//! 职责：
//! - `watch_roots` CRUD 与每根文件计数；
//! - `file_index` 分批 `BEGIN IMMEDIATE` 事务 upsert / 删旧行 / 目录前缀清理（严格 `ESCAPE '\'`）；
//! - 全量/局部扫描差异同步（未变更跳过、新增/修改批写入、消失旧行批删除、递增 `catalog_data_version`）；
//! - 流式分批加载 `file_index` 到 [`MemIndex`]，以及带 `catalog_mem.bin` 快照校验的冷载/回退重建；
//! - 消费 [`WatchEvent`] 防抖批次同步更新 `catalog.db` 与 [`MemIndex`]。

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use fb_nlquery::to_pinyin;
use fb_storage::{DbKind, MultiDbManager};
use rusqlite::{params, OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use tracing::{info, warn};

use crate::error::{CatalogError, CatalogResult};
use crate::memindex::{FileRecord, MemIndex};
use crate::rules::{
    extract_ext_lower, is_path_under_skip_or_exclude_under_roots, is_temp_file, like_dir_prefix,
    normalize_str_for_prefix, parent_name, path_matches_prefix, CategoryClassifier,
};
use crate::scanner::{self, ScanConfig, ScanProgress, ScannedFile};
use crate::watcher::WatchEvent;

/// `schema_meta` 中记录 `catalog.db` 逻辑数据版本号的键名（用于校验 `catalog_mem.bin` 快照新鲜度）。
pub const CATALOG_DATA_VERSION_KEY: &str = "catalog_data_version";

/// 单批事务默认写入/删除行数（避免长事务阻塞只读 WAL 查询）。
pub const DEFAULT_DB_BATCH_SIZE: usize = 2000;

/// 流式加载 `file_index` 到 `MemIndex` 的默认分页大小。
pub const DEFAULT_LOAD_BATCH_SIZE: usize = 20_000;

/// `watch_roots` 表行模型（含聚合文件数 `n_files`）。
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WatchRoot {
    pub id: i64,
    pub path: String,
    pub label: String,
    pub enabled: bool,
    pub added_at: f64,
    pub n_files: u64,
}

/// 写入 `file_index` 表的完整行数据。
#[derive(Debug, Clone)]
pub struct CatalogFileRow {
    pub root_id: Option<i64>,
    pub path: String,
    pub name: String,
    pub ext: String,
    pub category: String,
    pub size: u64,
    pub mtime: f64,
    pub pinyin: String,
    pub pinyin_ini: String,
    pub photo_time: f64,
    pub parent_name: String,
}

impl CatalogFileRow {
    /// 由扫描元数据与分类器构造数据库行（纯 ASCII 文件名自动跳过拼音存储）。
    pub fn from_scanned(fi: &ScannedFile, classifier: &CategoryClassifier) -> Self {
        let cat = classifier.classify_ext(&fi.ext);
        let (pinyin, pinyin_ini) = to_pinyin(&fi.name);
        let pname = parent_name(&fi.path);
        Self {
            root_id: if fi.root_id > 0 {
                Some(fi.root_id)
            } else {
                None
            },
            path: fi.path.clone(),
            name: fi.name.clone(),
            ext: fi.ext.clone(),
            category: cat,
            size: fi.size,
            mtime: fi.mtime,
            pinyin,
            pinyin_ini,
            photo_time: 0.0,
            parent_name: pname,
        }
    }

    /// 转换为 [`FileRecord`] 供增量更新 [`MemIndex`]。
    pub fn to_mem_record(&self) -> FileRecord {
        FileRecord {
            path: self.path.clone(),
            name: self.name.clone(),
            ext: self.ext.clone(),
            category: self.category.clone(),
            size: self.size,
            mtime: self.mtime,
            photo_time: self.photo_time,
            pinyin: Some(self.pinyin.clone()),
            pinyin_ini: Some(self.pinyin_ini.clone()),
        }
    }
}

/// 扫描差异同步统计结果。
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct SyncStats {
    pub added: usize,
    pub updated: usize,
    pub removed: usize,
    pub unchanged: usize,
    pub total: usize,
    pub data_version: u64,
}

/// 监控批事件应用统计。
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct WatchApplyStats {
    pub upserted: usize,
    pub removed_files: usize,
    pub removed_dirs: usize,
    pub moved_dirs: usize,
}

fn now_epoch_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// 读取 `catalog.db` 当前的逻辑数据版本号（不存在时返回 `0`）。
pub fn get_data_version(db: &MultiDbManager) -> CatalogResult<u64> {
    let ver = db.read(DbKind::Catalog, |conn| {
        let raw: Option<String> = conn
            .query_row(
                "SELECT value FROM schema_meta WHERE key = ?1",
                params![CATALOG_DATA_VERSION_KEY],
                |r| r.get(0),
            )
            .optional()?;
        Ok(raw.and_then(|s| s.parse::<u64>().ok()).unwrap_or(0))
    })?;
    Ok(ver)
}

fn bump_data_version_in_tx(tx: &Transaction<'_>) -> rusqlite::Result<u64> {
    let cur: u64 = tx
        .query_row(
            "SELECT value FROM schema_meta WHERE key = ?1",
            params![CATALOG_DATA_VERSION_KEY],
            |r| r.get::<_, String>(0),
        )
        .optional()?
        .and_then(|s| s.parse::<u64>().ok())
        .unwrap_or(0);
    let next = cur.saturating_add(1);
    tx.execute(
        "INSERT INTO schema_meta(key, value) VALUES(?1, ?2) \
         ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        params![CATALOG_DATA_VERSION_KEY, next.to_string()],
    )?;
    Ok(next)
}

// ---------- watch_roots 管理 ----------

/// 列出监控根目录及各自的已索引文件数。
pub fn list_watch_roots(db: &MultiDbManager, only_enabled: bool) -> CatalogResult<Vec<WatchRoot>> {
    let roots = db.read(DbKind::Catalog, |conn| {
        let mut counts: HashMap<i64, u64> = HashMap::new();
        {
            let mut stmt = conn.prepare(
                "SELECT root_id, COUNT(*) FROM file_index WHERE root_id IS NOT NULL GROUP BY root_id",
            )?;
            let rows = stmt.query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?)))?;
            for item in rows {
                let (rid, cnt) = item?;
                counts.insert(rid, cnt.max(0) as u64);
            }
        }

        let sql = if only_enabled {
            "SELECT id, path, COALESCE(label, ''), COALESCE(enabled, 1), COALESCE(added_at, 0.0) \
             FROM watch_roots WHERE enabled = 1 ORDER BY id"
        } else {
            "SELECT id, path, COALESCE(label, ''), COALESCE(enabled, 1), COALESCE(added_at, 0.0) \
             FROM watch_roots ORDER BY id"
        };
        let mut stmt = conn.prepare(sql)?;
        let iter = stmt.query_map([], |r| {
            let id: i64 = r.get(0)?;
            Ok(WatchRoot {
                id,
                path: r.get(1)?,
                label: r.get(2)?,
                enabled: r.get::<_, i64>(3)? != 0,
                added_at: r.get(4)?,
                n_files: counts.get(&id).copied().unwrap_or(0),
            })
        })?;
        let mut out = Vec::new();
        for row in iter {
            out.push(row?);
        }
        Ok(out)
    })?;
    Ok(roots)
}

/// 幂等新增监控根目录（已存在则返回既有记录）。
pub fn add_watch_root(
    db: &MultiDbManager,
    path: impl AsRef<Path>,
    label: Option<&str>,
) -> CatalogResult<WatchRoot> {
    let p = path.as_ref();
    let path_str = p.to_string_lossy().into_owned();
    if path_str.trim().is_empty() {
        return Err(CatalogError::InvalidInput("监控根目录路径不能为空".into()));
    }
    let lbl = label
        .filter(|s| !s.trim().is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| {
            p.file_name()
                .and_then(|s| s.to_str())
                .filter(|s| !s.is_empty())
                .unwrap_or(&path_str)
                .to_string()
        });
    let added_at = now_epoch_secs();

    let root = db.write(DbKind::Catalog, move |tx| {
        tx.execute(
            "INSERT OR IGNORE INTO watch_roots(path, label, enabled, added_at) \
             VALUES(?1, ?2, 1, ?3)",
            params![path_str, lbl, added_at],
        )?;
        let (id, stored_path, stored_lbl, enabled, ts): (i64, String, String, i64, f64) = tx
            .query_row(
                "SELECT id, path, COALESCE(label, ''), COALESCE(enabled, 1), COALESCE(added_at, 0.0) \
                 FROM watch_roots WHERE path = ?1",
                params![path_str],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
            )?;
        let n_files: i64 = tx.query_row(
            "SELECT COUNT(*) FROM file_index WHERE root_id = ?1",
            params![id],
            |r| r.get(0),
        )?;
        Ok(WatchRoot {
            id,
            path: stored_path,
            label: stored_lbl,
            enabled: enabled != 0,
            added_at: ts,
            n_files: n_files.max(0) as u64,
        })
    })?;
    Ok(root)
}

/// 切换监控根目录启用状态。
pub fn set_watch_root_enabled(
    db: &MultiDbManager,
    root_id: i64,
    enabled: bool,
) -> CatalogResult<bool> {
    let changed = db.write(DbKind::Catalog, move |tx| {
        let n = tx.execute(
            "UPDATE watch_roots SET enabled = ?1 WHERE id = ?2",
            params![if enabled { 1_i64 } else { 0_i64 }, root_id],
        )?;
        Ok(n > 0)
    })?;
    Ok(changed)
}

/// 删除监控根目录（可选级联删除该根下 `file_index` 行），返回删除的索引行数。
pub fn remove_watch_root(
    db: &MultiDbManager,
    root_id: i64,
    delete_index: bool,
) -> CatalogResult<usize> {
    let removed = db.write(DbKind::Catalog, move |tx| {
        let deleted_files = if delete_index {
            tx.execute("DELETE FROM file_index WHERE root_id = ?1", params![root_id])?
        } else {
            0
        };
        tx.execute("DELETE FROM watch_roots WHERE id = ?1", params![root_id])?;
        if deleted_files > 0 {
            let _ = bump_data_version_in_tx(tx)?;
        }
        Ok(deleted_files)
    })?;
    Ok(removed)
}

// ---------- file_index 批量事务写/删 ----------

const UPSERT_FILE_SQL: &str = "INSERT INTO file_index(\
    root_id, path, name, ext, category, size, mtime, pinyin, pinyin_ini, photo_time, parent_name\
) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11) \
ON CONFLICT(path) DO UPDATE SET \
    root_id = excluded.root_id, \
    name = excluded.name, \
    ext = excluded.ext, \
    category = excluded.category, \
    size = excluded.size, \
    mtime = excluded.mtime, \
    pinyin = excluded.pinyin, \
    pinyin_ini = excluded.pinyin_ini, \
    photo_time = CASE WHEN excluded.photo_time > 0 THEN excluded.photo_time ELSE file_index.photo_time END, \
    parent_name = excluded.parent_name";

/// 分批事务 upsert `file_index` 行，返回写入行数与最新 `catalog_data_version`。
pub fn upsert_files_batch(
    db: &MultiDbManager,
    rows: Vec<CatalogFileRow>,
    chunk_size: usize,
) -> CatalogResult<(usize, u64)> {
    if rows.is_empty() {
        return Ok((0, get_data_version(db)?));
    }
    let step = chunk_size.max(1);
    let mut iter = rows.into_iter();
    let mut written = 0usize;
    let mut version = 0_u64;

    loop {
        let chunk: Vec<CatalogFileRow> = iter.by_ref().take(step).collect();
        if chunk.is_empty() {
            break;
        }
        let chunk_len = chunk.len();
        version = db.write(DbKind::Catalog, move |tx| {
            {
                let mut stmt = tx.prepare_cached(UPSERT_FILE_SQL)?;
                for r in chunk {
                    stmt.execute(params![
                        r.root_id,
                        r.path,
                        r.name,
                        r.ext,
                        r.category,
                        r.size as i64,
                        r.mtime,
                        r.pinyin,
                        r.pinyin_ini,
                        r.photo_time,
                        r.parent_name,
                    ])?;
                }
            }
            Ok(bump_data_version_in_tx(tx)?)
        })?;
        written += chunk_len;
    }

    Ok((written, version))
}

/// 分批事务删除指定路径列表，返回实际删除行数与最新 `catalog_data_version`。
pub fn remove_paths_batch(
    db: &MultiDbManager,
    paths: Vec<String>,
    chunk_size: usize,
) -> CatalogResult<(usize, u64)> {
    if paths.is_empty() {
        return Ok((0, get_data_version(db)?));
    }
    let step = chunk_size.max(1);
    let mut iter = paths.into_iter();
    let mut total_deleted = 0usize;
    let mut version = get_data_version(db)?;

    loop {
        let chunk: Vec<String> = iter.by_ref().take(step).collect();
        if chunk.is_empty() {
            break;
        }
        let (deleted, maybe_ver) = db.write(DbKind::Catalog, move |tx| {
            let mut del = 0usize;
            {
                let mut stmt = tx.prepare_cached("DELETE FROM file_index WHERE path = ?1")?;
                for p in chunk {
                    del += stmt.execute(params![p])?;
                }
            }
            let ver = if del > 0 {
                Some(bump_data_version_in_tx(tx)?)
            } else {
                None
            };
            Ok((del, ver))
        })?;
        total_deleted += deleted;
        if let Some(v) = maybe_ver {
            version = v;
        }
    }

    Ok((total_deleted, version))
}

/// 删除指定目录下的全部 `file_index` 行（使用转义 `LIKE ... ESCAPE '\'` 避免前缀误伤）。
pub fn remove_under_dir(db: &MultiDbManager, dir_path: &str) -> CatalogResult<(usize, u64)> {
    let pattern = like_dir_prefix(dir_path);
    let (deleted, maybe_ver) = db.write(DbKind::Catalog, move |tx| {
        let del = tx.execute(
            "DELETE FROM file_index WHERE path LIKE ?1 ESCAPE '\\'",
            params![pattern],
        )?;
        let ver = if del > 0 {
            Some(bump_data_version_in_tx(tx)?)
        } else {
            None
        };
        Ok((del, ver))
    })?;
    let ver = match maybe_ver {
        Some(v) => v,
        None => get_data_version(db)?,
    };
    Ok((deleted, ver))
}

// ---------- 全量/增量差异同步 ----------

/// 将本次扫描结果与 `catalog.db` 进行增量差异同步：
/// - `size`、`category` 相同且 `|old_mtime - new_mtime| < 1.0` 的文件跳过写入；
/// - 新增或变更的文件分批事务 upsert；
/// - 仅在旧库中存在（本次未出现）的文件分批事务删除；
/// - `scope_root_ids` 为 `None` 时对比全表，为 `Some(ids)` 时仅清理指定 `root_id` 集合下的消失旧行。
pub fn sync_scanned_files(
    db: &MultiDbManager,
    scanned: &[ScannedFile],
    classifier: &CategoryClassifier,
    scope_root_ids: Option<&[i64]>,
    chunk_size: usize,
) -> CatalogResult<SyncStats> {
    let scope_set: Option<HashSet<i64>> = scope_root_ids.map(|ids| ids.iter().copied().collect());

    let mut old_map: HashMap<String, (u64, f64, String)> = db.read(DbKind::Catalog, |conn| {
        let mut map = HashMap::new();
        let mut stmt = conn.prepare(
            "SELECT root_id, path, COALESCE(size, 0), COALESCE(mtime, 0.0), COALESCE(category, '') \
             FROM file_index",
        )?;
        let rows = stmt.query_map([], |r| {
            Ok((
                r.get::<_, Option<i64>>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, i64>(2)?.max(0) as u64,
                r.get::<_, f64>(3)?,
                r.get::<_, String>(4)?,
            ))
        })?;
        for item in rows {
            let (rid, path, sz, mt, cat) = item?;
            if let Some(ref allowed) = scope_set {
                if !rid.is_some_and(|id| allowed.contains(&id)) {
                    continue;
                }
            }
            map.insert(path, (sz, mt, cat));
        }
        Ok(map)
    })?;

    let mut to_upsert = Vec::new();
    let mut added = 0usize;
    let mut updated = 0usize;
    let mut unchanged = 0usize;
    let mut seen = HashSet::with_capacity(scanned.len());

    for fi in scanned {
        if !seen.insert(fi.path.as_str()) {
            continue;
        }
        let cat = classifier.classify_ext(&fi.ext);
        if let Some((old_sz, old_mt, old_cat)) = old_map.remove(&fi.path) {
            if old_sz == fi.size && old_cat == cat && (old_mt - fi.mtime).abs() < 1.0 {
                unchanged += 1;
                continue;
            }
            updated += 1;
        } else {
            added += 1;
        }
        let (pinyin, pinyin_ini) = to_pinyin(&fi.name);
        to_upsert.push(CatalogFileRow {
            root_id: if fi.root_id > 0 {
                Some(fi.root_id)
            } else {
                None
            },
            path: fi.path.clone(),
            name: fi.name.clone(),
            ext: fi.ext.clone(),
            category: cat,
            size: fi.size,
            mtime: fi.mtime,
            pinyin,
            pinyin_ini,
            photo_time: 0.0,
            parent_name: parent_name(&fi.path),
        });
    }

    let stale_paths: Vec<String> = old_map.into_keys().collect();
    let mut data_version = get_data_version(db)?;

    if !to_upsert.is_empty() {
        let (_, ver) = upsert_files_batch(db, to_upsert, chunk_size)?;
        data_version = ver;
    }
    let removed = if !stale_paths.is_empty() {
        let (del, ver) = remove_paths_batch(db, stale_paths, chunk_size)?;
        data_version = ver;
        del
    } else {
        0
    };

    Ok(SyncStats {
        added,
        updated,
        removed,
        unchanged,
        total: seen.len(),
        data_version,
    })
}

/// 一键执行多根并行扫描并差异同步至 `catalog.db`。
pub fn full_scan_and_sync<F>(
    db: &MultiDbManager,
    config: &ScanConfig,
    classifier: &CategoryClassifier,
    cancel: Arc<AtomicBool>,
    progress_cb: Option<&F>,
) -> CatalogResult<SyncStats>
where
    F: Fn(ScanProgress) + Sync,
{
    let (files, _) = scanner::scan_roots(config, cancel, progress_cb)?;
    sync_scanned_files(db, &files, classifier, None, DEFAULT_DB_BATCH_SIZE)
}

// ---------- 从 catalog.db 加载 / 快照冷载 MemIndex ----------

/// 按 `id > last_id` 流式分批从 `catalog.db` 加载全量 [`MemIndex`] 并绑定 `catalog_data_version`。
pub fn load_mem_index(db: &MultiDbManager) -> CatalogResult<MemIndex> {
    load_mem_index_with_batch(db, DEFAULT_LOAD_BATCH_SIZE)
}

/// 指定批次大小从 `catalog.db` 流式加载 [`MemIndex`]。
pub fn load_mem_index_with_batch(
    db: &MultiDbManager,
    batch_size: usize,
) -> CatalogResult<MemIndex> {
    let step = batch_size.max(1) as i64;
    let (total_est, data_version) = db.read(DbKind::Catalog, |conn| {
        let cnt: i64 = conn.query_row("SELECT COUNT(*) FROM file_index", [], |r| r.get(0))?;
        let ver: u64 = conn
            .query_row(
                "SELECT value FROM schema_meta WHERE key = ?1",
                params![CATALOG_DATA_VERSION_KEY],
                |r| r.get::<_, String>(0),
            )
            .optional()?
            .and_then(|s| s.parse::<u64>().ok())
            .unwrap_or(0);
        Ok((cnt.max(0) as usize, ver))
    })?;

    let mut index = MemIndex::with_capacity(total_est);
    index.set_data_version(data_version);

    let mut last_id = 0_i64;
    loop {
        let batch: Vec<(i64, FileRecord)> = db.read(DbKind::Catalog, |conn| {
            let mut stmt = conn.prepare_cached(
                "SELECT id, path, COALESCE(name, ''), COALESCE(ext, ''), COALESCE(category, ''), \
                 COALESCE(size, 0), COALESCE(mtime, 0.0), COALESCE(pinyin, ''), \
                 COALESCE(pinyin_ini, ''), COALESCE(photo_time, 0.0) \
                 FROM file_index WHERE id > ?1 ORDER BY id LIMIT ?2",
            )?;
            let iter = stmt.query_map(params![last_id, step], |r| {
                let id: i64 = r.get(0)?;
                let path: String = r.get(1)?;
                let name: String = r.get(2)?;
                let ext: String = r.get(3)?;
                let category: String = r.get(4)?;
                let size = r.get::<_, i64>(5)?.max(0) as u64;
                let mtime: f64 = r.get(6)?;
                let pinyin: String = r.get(7)?;
                let pinyin_ini: String = r.get(8)?;
                let photo_time: f64 = r.get(9)?;
                Ok((
                    id,
                    FileRecord {
                        path,
                        name,
                        ext,
                        category,
                        size,
                        mtime,
                        photo_time,
                        pinyin: Some(pinyin),
                        pinyin_ini: Some(pinyin_ini),
                    },
                ))
            })?;
            let mut out = Vec::new();
            for row in iter {
                out.push(row?);
            }
            Ok(out)
        })?;

        if batch.is_empty() {
            break;
        }
        last_id = batch.last().map_or(last_id, |(id, _)| *id);
        for (_, rec) in batch {
            if !rec.path.is_empty() {
                index.upsert(rec);
            }
        }
    }

    Ok(index)
}

/// 优先从 `catalog_mem.bin` 冷载内存索引；若快照缺失、损坏或 `data_version` 落后于 `catalog.db`，
/// 自动回退从 `catalog.db` 全量重建并重新落盘快照。
///
/// 返回 `(MemIndex, loaded_from_snapshot)`。
pub fn load_or_rebuild_mem_index(
    db: &MultiDbManager,
    snapshot_path: impl AsRef<Path>,
) -> CatalogResult<(MemIndex, bool)> {
    let snap = snapshot_path.as_ref();
    let db_version = get_data_version(db)?;

    if snap.is_file() {
        match MemIndex::load_snapshot(snap) {
            Ok(idx) if idx.data_version() == db_version => {
                info!(
                    count = idx.len(),
                    data_version = db_version,
                    "loaded MemIndex from catalog_mem.bin snapshot"
                );
                return Ok((idx, true));
            }
            Ok(idx) => {
                warn!(
                    snap_version = idx.data_version(),
                    db_version,
                    "catalog_mem.bin data_version mismatch; rebuilding from catalog.db"
                );
            }
            Err(e) => {
                warn!(error = %e, path = %snap.display(), "catalog_mem.bin corrupt; rebuilding from catalog.db");
            }
        }
    }

    let idx = load_mem_index(db)?;
    if let Err(e) = idx.save_snapshot(snap) {
        warn!(error = %e, path = %snap.display(), "failed to persist rebuilt catalog_mem.bin");
    }
    Ok((idx, false))
}

// ---------- 应用 Watcher 批事件 ----------

fn longest_matching_root_id(path: &str, roots: &[(i64, String)]) -> Option<i64> {
    let norm = normalize_str_for_prefix(path);
    let mut best: Option<(i64, usize)> = None;
    for (rid, root_norm) in roots {
        if path_matches_prefix(&norm, root_norm) {
            let len = root_norm.len();
            if best.is_none_or(|(_, bl)| len > bl) {
                best = Some((*rid, len));
            }
        }
    }
    best.map(|(id, _)| id)
}

fn stat_file_row(
    path: &Path,
    classifier: &CategoryClassifier,
    roots: &[(i64, String)],
    root_prefixes: &[String],
    normalized_excludes: &[String],
) -> Option<CatalogFileRow> {
    let path_str = path.to_string_lossy().into_owned();
    if is_temp_file(&path_str)
        || is_path_under_skip_or_exclude_under_roots(path, root_prefixes, normalized_excludes, true)
    {
        return None;
    }
    let meta = std::fs::metadata(path).ok()?;
    if !meta.is_file() {
        return None;
    }
    let name = path.file_name()?.to_string_lossy().into_owned();
    let ext = extract_ext_lower(&name);
    let mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let (pinyin, pinyin_ini) = to_pinyin(&name);
    Some(CatalogFileRow {
        root_id: longest_matching_root_id(&path_str, roots),
        path: path_str.clone(),
        name,
        ext: ext.clone(),
        category: classifier.classify_ext(&ext),
        size: meta.len(),
        mtime,
        pinyin,
        pinyin_ini,
        photo_time: 0.0,
        parent_name: parent_name(&path_str),
    })
}

/// 将监控器防抖输出的 [`WatchEvent`] 批次同步应用到 `catalog.db` 与 [`MemIndex`]。
pub fn apply_watch_events(
    db: &MultiDbManager,
    mem_index: &mut MemIndex,
    events: &[WatchEvent],
    classifier: &CategoryClassifier,
    excludes: &[String],
    cancel: Arc<AtomicBool>,
) -> CatalogResult<WatchApplyStats> {
    if events.is_empty() {
        return Ok(WatchApplyStats::default());
    }

    let roots_raw = list_watch_roots(db, true)?;
    let root_norms: Vec<(i64, String)> = roots_raw
        .into_iter()
        .map(|r| (r.id, normalize_str_for_prefix(&r.path)))
        .collect();
    let root_prefixes: Vec<String> = root_norms.iter().map(|(_, p)| p.clone()).collect();
    let norm_excludes: Vec<String> = excludes
        .iter()
        .map(|s| normalize_str_for_prefix(s))
        .filter(|s| !s.is_empty())
        .collect();

    let mut stats = WatchApplyStats::default();
    let mut to_upsert: Vec<CatalogFileRow> = Vec::new();
    let mut to_remove_files: Vec<String> = Vec::new();
    let mut latest_ver = mem_index.data_version();

    for ev in events {
        match ev {
            WatchEvent::Upsert { path } => {
                if let Some(row) =
                    stat_file_row(path, classifier, &root_norms, &root_prefixes, &norm_excludes)
                {
                    to_upsert.push(row);
                } else {
                    to_remove_files.push(path.to_string_lossy().into_owned());
                }
            }
            WatchEvent::RemoveFile { path } => {
                let p_str = path.to_string_lossy().into_owned();
                // Windows ReadDirectoryChangesW 删目录时有时发出 RemoveKind::Any，做目录兜底
                if mem_index.has_dir(&p_str) {
                    let (_, ver) = remove_under_dir(db, &p_str)?;
                    latest_ver = ver;
                    mem_index.remove_dir(&p_str);
                    stats.removed_dirs += 1;
                } else {
                    to_remove_files.push(p_str);
                }
            }
            WatchEvent::RemoveDir { path } => {
                let p_str = path.to_string_lossy().into_owned();
                let (_, ver) = remove_under_dir(db, &p_str)?;
                latest_ver = ver;
                mem_index.remove_dir(&p_str);
                stats.removed_dirs += 1;
            }
            WatchEvent::MoveDir { from, to } => {
                let from_str = from.to_string_lossy().into_owned();
                let (_, ver) = remove_under_dir(db, &from_str)?;
                latest_ver = ver;
                mem_index.remove_dir(&from_str);
                if to.is_dir() {
                    let scanned = scanner::scan_folder(to, excludes, Arc::clone(&cancel))?;
                    for fi in scanned {
                        let mut row = CatalogFileRow::from_scanned(&fi, classifier);
                        row.root_id = longest_matching_root_id(&row.path, &root_norms);
                        to_upsert.push(row);
                    }
                }
                stats.moved_dirs += 1;
            }
        }
    }

    if !to_remove_files.is_empty() {
        for p in &to_remove_files {
            if mem_index.remove_path(p) {
                stats.removed_files += 1;
            }
        }
        let (_, ver) = remove_paths_batch(db, to_remove_files, DEFAULT_DB_BATCH_SIZE)?;
        latest_ver = ver;
    }

    if !to_upsert.is_empty() {
        stats.upserted = to_upsert.len();
        let mem_recs: Vec<FileRecord> = to_upsert.iter().map(CatalogFileRow::to_mem_record).collect();
        let (_, ver) = upsert_files_batch(db, to_upsert, DEFAULT_DB_BATCH_SIZE)?;
        latest_ver = ver;
        mem_index.upsert_batch(mem_recs);
    }

    mem_index.set_data_version(latest_ver);
    Ok(stats)
}
