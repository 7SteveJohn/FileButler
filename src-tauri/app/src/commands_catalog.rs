//! FileButler v2.0.0 目录索引、内存秒搜、后台扫描与 `content.db` 只读 FTS5 命令模块。
//!
//! 原生接管 10 个 RPC 方法（零 Python Sidecar 启动）：
//! - `quick_search`
//! - `browse_files`
//! - `dir_tree`
//! - `dir_tree_children`
//! - `lib_stats`
//! - `watch_roots`
//! - `add_watch_root`
//! - `remove_watch_root`
//! - `rescan_library`
//! - `content_search`（严格只读 `content.db` WAL FTS5）

use std::collections::HashMap;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use fb_catalog::{
    add_watch_root as db_add_watch_root, extract_ext_lower, full_scan_and_sync, get_data_version,
    is_temp_file, list_watch_roots, load_mem_index, normalize_str_for_prefix, parent_name,
    path_matches_prefix, remove_paths_batch, remove_under_dir,
    remove_watch_root as db_remove_watch_root, scan_folder, upsert_files_batch, BrowseParams,
    CatalogError, CatalogFileRow, CategoryClassifier, FileSearchItem, MemIndex, ScanConfig,
    ScanProgress, ScanRoot, ScanStage, SortBy, SortOrder, DEFAULT_DB_BATCH_SIZE,
    DEFAULT_DIR_TREE_MAX_DEPTH, DEFAULT_DIR_TREE_TOP_PER_LEVEL,
};
use fb_nlquery::{parse_natural_query, to_pinyin};
use fb_scheduler::{JobContext, JobScheduler, JobSpec, Priority, SchedulerError};
use fb_storage::{DbKind, MultiDbManager, UserRepo};
use fb_usn_svc::{query_service_status, UsnClient, SERVICE_NAME as USN_SERVICE_NAME};
use serde_json::{json, Value};
use tracing::{info, warn};

/// `commands_catalog` 原生接管的 RPC 方法清单（共 10 个）。
#[allow(dead_code)]
pub const CATALOG_METHODS: &[&str] = &[
    "quick_search",
    "browse_files",
    "dir_tree",
    "dir_tree_children",
    "lib_stats",
    "watch_roots",
    "add_watch_root",
    "remove_watch_root",
    "rescan_library",
    "content_search",
];

/// `MemIndex` 二进制快照文件名（位于 `<data_dir>/catalog_mem.bin`）。
pub const MEM_SNAPSHOT_FILENAME: &str = "catalog_mem.bin";

/// 后台事件回调类型（由 `main.rs` 桥接到 Tauri `fb-event`）。
pub type AppEventCallback = Arc<dyn Fn(&str, Value) + Send + Sync>;

/// 目录索引与后台任务共享上下文（供 `commands_catalog`、`commands_fsops` 与 `delegate` 复用）。
#[derive(Clone)]
pub struct CatalogContext {
    pub data_dir: PathBuf,
    pub snapshot_path: PathBuf,
    pub storage: Arc<MultiDbManager>,
    pub user_repo: UserRepo,
    pub mem_index: Arc<RwLock<MemIndex>>,
    pub scheduler: JobScheduler,
    pub event_cb: Arc<RwLock<Option<AppEventCallback>>>,
    pub rescan_pending: Arc<AtomicBool>,
}

impl CatalogContext {
    /// 推送前端事件（复制回调句柄后立刻释放读锁，避免重入死锁）。
    pub fn emit(&self, name: &str, payload: Value) {
        let cb = self
            .event_cb
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        if let Some(f) = cb {
            f(name, payload);
        }
    }

    /// 绑定或清除前端事件回调。
    pub fn set_event_callback(&self, cb: Option<AppEventCallback>) {
        let mut guard = self.event_cb.write().unwrap_or_else(|e| e.into_inner());
        *guard = cb;
    }

    /// 基于 `user.db` 当前启用的自定义规则构建分类器。
    pub fn classifier(&self) -> CategoryClassifier {
        match self.user_repo.list_rules() {
            Ok(rules) => CategoryClassifier::from_custom_rules(&rules),
            Err(err) => {
                warn!("读取自定义分类规则失败，使用内置规则: {err}");
                CategoryClassifier::new()
            }
        }
    }

    /// 读取 `user.db` 中已配置的排除目录路径列表。
    pub fn exclude_paths(&self) -> Vec<String> {
        self.user_repo
            .list_excludes()
            .map(|rows| rows.into_iter().map(|r| r.path).collect())
            .unwrap_or_default()
    }

    /// 构建 `lib_stats` 兼容 JSON，并附带 `MemIndex`、USN 只读服务状态与向量/调度器元信息。
    pub fn build_lib_stats(&self) -> Result<Value, String> {
        let (files, total_size, newest_mtime, categories) = self
            .storage
            .read(DbKind::Catalog, |conn| {
                let files: i64 =
                    conn.query_row("SELECT COUNT(*) FROM file_index", [], |r| r.get(0))?;
                let total_size: i64 = conn.query_row(
                    "SELECT COALESCE(SUM(size), 0) FROM file_index",
                    [],
                    |r| r.get(0),
                )?;
                let newest_mtime: f64 = conn.query_row(
                    "SELECT COALESCE(MAX(mtime), 0.0) FROM file_index",
                    [],
                    |r| r.get(0),
                )?;
                let mut stmt = conn.prepare(
                    "SELECT COALESCE(category, '其他'), COUNT(*) AS n, COALESCE(SUM(size), 0) AS s \
                     FROM file_index GROUP BY category ORDER BY n DESC",
                )?;
                let rows = stmt
                    .query_map([], |r| {
                        Ok(json!({
                            "category": r.get::<_, String>(0)?,
                            "n": r.get::<_, i64>(1)?.max(0),
                            "s": r.get::<_, i64>(2)?.max(0),
                        }))
                    })?
                    .collect::<Result<Vec<_>, _>>()?;
                Ok((
                    files.max(0) as u64,
                    total_size.max(0) as u64,
                    newest_mtime,
                    rows,
                ))
            })
            .map_err(|e| e.to_string())?;

        let mem_stats = self
            .mem_index
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .stats();
        let usn_status = probe_usn_service_status();

        Ok(json!({
            "files": files,
            "total_size": total_size,
            "newest_mtime": newest_mtime,
            "categories": categories,
            "mem_index": mem_stats,
            "usn_service": usn_status,
            "vector_engine": fb_vector::version_tag(),
            "scheduler": {
                "active_jobs": self.scheduler.active_count(),
                "perf_profile": self.scheduler.perf_profile().as_str(),
            },
        }))
    }

    /// 查询命中任一 `tag_id` 的去重文件路径集合（供 `MemIndex::browse_files` 过滤）。
    pub fn query_tag_paths(&self, tag_ids: &[i64]) -> Result<Vec<String>, String> {
        if tag_ids.is_empty() {
            return Ok(Vec::new());
        }
        // `tag_ids` 全为 `i64` 整数，直接拼装纯数字列表，无 SQL 注入风险。
        let csv = tag_ids
            .iter()
            .map(i64::to_string)
            .collect::<Vec<_>>()
            .join(",");
        let sql = format!("SELECT DISTINCT path FROM file_tags WHERE tag_id IN ({csv})");
        self.storage
            .read(DbKind::User, move |conn| {
                let mut stmt = conn.prepare(&sql)?;
                let rows = stmt
                    .query_map([], |r| r.get::<_, String>(0))?
                    .collect::<Result<Vec<_>, _>>()?;
                Ok(rows)
            })
            .map_err(|e| e.to_string())
    }

    /// 为检索结果页批量回填逗号分隔标签名（与既有 `backend/fileindex.py` 一致）。
    pub fn attach_tags(&self, items: &mut [FileSearchItem]) {
        if items.is_empty() {
            return;
        }
        let tag_map: HashMap<String, String> = match self.storage.read(DbKind::User, |conn| {
            let mut stmt = conn.prepare(
                "SELECT ft.path, GROUP_CONCAT(t.name, ',') \
                 FROM file_tags ft \
                 JOIN tags t ON t.id = ft.tag_id \
                 GROUP BY ft.path",
            )?;
            let mut map = HashMap::new();
            let iter = stmt.query_map([], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })?;
            for row in iter {
                let (p, tags) = row?;
                map.insert(p.to_ascii_lowercase(), tags);
            }
            Ok(map)
        }) {
            Ok(m) if !m.is_empty() => m,
            _ => return,
        };

        for item in items {
            if let Some(t) = tag_map.get(&item.path.to_ascii_lowercase()) {
                item.tags = Some(t.clone());
            }
        }
    }

    /// 文件/目录移动或重命名成功后，同步更新 `catalog.db` 与 `MemIndex`。
    pub fn sync_path_moved_in_catalog(&self, src: &str, dst: &str) {
        let dst_path = Path::new(dst);
        let is_dir = dst_path.is_dir()
            || self
                .mem_index
                .read()
                .unwrap_or_else(|e| e.into_inner())
                .has_dir(src);
        self.sync_path_removed_in_catalog(src, is_dir);
        self.sync_path_upserted_in_catalog(dst);
    }

    /// 文件/目录新增或复制成功后，同步写入 `catalog.db` 与 `MemIndex`。
    pub fn sync_path_upserted_in_catalog(&self, dst: &str) {
        let dst_path = Path::new(dst);
        let Ok(meta) = std::fs::symlink_metadata(dst_path) else {
            return;
        };
        let classifier = self.classifier();
        let roots = list_watch_roots(&self.storage, true).unwrap_or_default();
        let root_norms: Vec<(i64, String)> = roots
            .iter()
            .map(|r| (r.id, normalize_str_for_prefix(&r.path)))
            .collect();

        let rows: Vec<CatalogFileRow> = if meta.is_file() {
            stat_single_catalog_row(dst_path, &classifier, &root_norms)
                .into_iter()
                .collect()
        } else if meta.is_dir() {
            let excludes = self.exclude_paths();
            let cancel = Arc::new(AtomicBool::new(false));
            match scan_folder(dst_path, &excludes, cancel) {
                Ok(scanned) => scanned
                    .iter()
                    .map(|fi| {
                        let mut row = CatalogFileRow::from_scanned(fi, &classifier);
                        row.root_id = longest_matching_root_id(&row.path, &root_norms);
                        row
                    })
                    .collect(),
                Err(err) => {
                    warn!(path = %dst, error = %err, "同步目录到 catalog 失败");
                    Vec::new()
                }
            }
        } else {
            Vec::new()
        };

        if rows.is_empty() {
            return;
        }
        let mem_records: Vec<_> = rows.iter().map(CatalogFileRow::to_mem_record).collect();
        match upsert_files_batch(&self.storage, rows, DEFAULT_DB_BATCH_SIZE) {
            Ok((_, ver)) => {
                let mut idx = self.mem_index.write().unwrap_or_else(|e| e.into_inner());
                idx.upsert_batch(mem_records);
                idx.set_data_version(ver);
            }
            Err(err) => {
                warn!(path = %dst, error = %err, "upsert catalog.db 失败");
            }
        }
    }

    /// 文件/目录删除或移入隔离区后，同步从 `catalog.db` 与 `MemIndex` 移除。
    pub fn sync_path_removed_in_catalog(&self, path: &str, is_dir: bool) {
        if path.trim().is_empty() {
            return;
        }
        if is_dir {
            match remove_under_dir(&self.storage, path) {
                Ok((_, ver)) => {
                    let mut idx = self.mem_index.write().unwrap_or_else(|e| e.into_inner());
                    idx.remove_dir(path);
                    idx.set_data_version(ver);
                }
                Err(err) => {
                    warn!(path = %path, error = %err, "从 catalog.db 清理目录失败");
                }
            }
        } else {
            match remove_paths_batch(&self.storage, vec![path.to_string()], DEFAULT_DB_BATCH_SIZE) {
                Ok((_, ver)) => {
                    let mut idx = self.mem_index.write().unwrap_or_else(|e| e.into_inner());
                    idx.remove_path(path);
                    idx.set_data_version(ver);
                }
                Err(err) => {
                    warn!(path = %path, error = %err, "从 catalog.db 移除文件失败");
                }
            }
        }
    }

    /// 将当前 `MemIndex` 快照原子持久化到 `<data_dir>/catalog_mem.bin`。
    pub fn persist_snapshot(&self) {
        let idx = self.mem_index.read().unwrap_or_else(|e| e.into_inner());
        if let Err(err) = idx.save_snapshot(&self.snapshot_path) {
            warn!(
                path = %self.snapshot_path.display(),
                error = %err,
                "持久化 catalog_mem.bin 快照失败"
            );
        }
    }
}

/// 判断方法名是否归属 `commands_catalog`。
pub fn handles(method: &str) -> bool {
    CATALOG_METHODS.contains(&method)
}

/// 分发执行目录/索引/正文 FTS5 原生 RPC 方法。
pub async fn dispatch(
    ctx: &CatalogContext,
    method: &str,
    args: &[Value],
) -> Option<Result<Value, String>> {
    if !handles(method) {
        return None;
    }
    let res = match method {
        "quick_search" => handle_quick_search(ctx, args),
        "browse_files" => handle_browse_files(ctx, args),
        "dir_tree" => handle_dir_tree(ctx),
        "dir_tree_children" => handle_dir_tree_children(ctx, args),
        "lib_stats" => {
            let c = ctx.clone();
            tokio::task::spawn_blocking(move || c.build_lib_stats())
                .await
                .map_err(|e| format!("lib_stats 线程异常: {e}"))
                .and_then(|r| r)
        }
        "watch_roots" => {
            let storage = ctx.storage.clone();
            tokio::task::spawn_blocking(move || {
                list_watch_roots(&storage, false)
                    .map(|roots| json!({ "roots": roots }))
                    .map_err(|e| e.to_string())
            })
            .await
            .map_err(|e| format!("watch_roots 线程异常: {e}"))
            .and_then(|r| r)
        }
        "add_watch_root" => handle_add_watch_root(ctx, args).await,
        "remove_watch_root" => handle_remove_watch_root(ctx, args).await,
        "rescan_library" => trigger_rescan(ctx),
        "content_search" => {
            let query = arg_str(args, 0).unwrap_or_default();
            let limit = arg_usize(args, 1, 20).clamp(1, 100);
            let storage = ctx.storage.clone();
            tokio::task::spawn_blocking(move || execute_content_search(&storage, &query, limit))
                .await
                .map_err(|e| format!("content_search 线程异常: {e}"))
                .and_then(|r| r)
        }
        _ => return None,
    };
    Some(res)
}

/// 免提权只读查询 `FileButlerUsnSvc` Windows 服务状态（绝不触发 UAC 或修改 SCM）。
pub fn probe_usn_service_status() -> Value {
    match query_service_status() {
        Ok(report) => json!({
            "ok": true,
            "available": report.running,
            "service_name": report.service_name,
            "installed": report.installed,
            "running": report.running,
            "state": report.state,
            "process_id": report.process_id,
        }),
        Err(err) => json!({
            "ok": false,
            "available": false,
            "service_name": USN_SERVICE_NAME,
            "installed": false,
            "running": false,
            "state": "unavailable",
            "error": err.to_string(),
        }),
    }
}

/// 异步触发后台 `rescan_library` 任务（`P1Manual`, `respect_idle = false`, 同类互斥）。
///
/// 若当前已有 `rescan_library` 任务正在运行，不报错而是置位 `rescan_pending`，
/// 由当前任务收尾前自动补扫一轮，兼顾防叠跑与零漏扫。
pub fn trigger_rescan(ctx: &CatalogContext) -> Result<Value, String> {
    let spec = JobSpec::new("rescan_library", "扫描文件索引库", Priority::P1Manual)
        .with_respect_idle(false)
        .with_respect_disk_watermark(false)
        .with_exclusive(true);

    let run_ctx = ctx.clone();
    match ctx.scheduler.submit(spec, move |job_ctx| async move {
        loop {
            run_ctx.rescan_pending.store(false, Ordering::Release);
            run_single_rescan(&run_ctx, &job_ctx).await?;
            if !run_ctx.rescan_pending.swap(false, Ordering::AcqRel) {
                break;
            }
            if job_ctx.is_cancelled() {
                return Err(SchedulerError::Cancelled);
            }
            info!("检测到排队中的补扫请求，继续执行新一轮 rescan_library");
        }
        Ok(())
    }) {
        Ok(handle) => Ok(json!({
            "started": true,
            "job_id": handle.id(),
        })),
        Err(SchedulerError::DuplicateJobKind { active_job_id, .. }) => {
            ctx.rescan_pending.store(true, Ordering::Release);
            Ok(json!({
                "started": false,
                "already_running": true,
                "queued_rerun": true,
                "job_id": active_job_id,
            }))
        }
        Err(err) => Err(format!("提交扫描任务失败: {err}")),
    }
}

async fn run_single_rescan(
    ctx: &CatalogContext,
    job_ctx: &JobContext,
) -> Result<(), SchedulerError> {
    ctx.emit("lib_scan_start", json!({}));
    job_ctx.report_progress(0, 0, "正在探测 USN 只读服务状态");

    // 1. 优先尝试 fb-usn-svc 免提权只读状态探测（绝不写 SCM / 不弹 UAC）
    let mut usn_info = tokio::task::spawn_blocking(probe_usn_service_status)
        .await
        .unwrap_or_else(|e| {
            json!({
                "ok": false,
                "available": false,
                "service_name": USN_SERVICE_NAME,
                "installed": false,
                "running": false,
                "state": "unavailable",
                "error": format!("probe join error: {e}"),
            })
        });

    let mut usn_pipe_ready = false;
    if usn_info
        .get("running")
        .and_then(Value::as_bool)
        .unwrap_or(false)
    {
        let client = UsnClient::new()
            .with_timeouts(Duration::from_millis(300), Duration::from_secs(2));
        match client.ping().await {
            Ok(pong) => {
                usn_pipe_ready = true;
                if let Some(obj) = usn_info.as_object_mut() {
                    obj.insert("pipe_ready".into(), json!(true));
                    obj.insert("protocol_version".into(), json!(pong.version));
                    obj.insert("elevated".into(), json!(pong.elevated));
                }
            }
            Err(err) => {
                if let Some(obj) = usn_info.as_object_mut() {
                    obj.insert("pipe_ready".into(), json!(false));
                    obj.insert("fallback_reason".into(), json!(err.to_string()));
                }
            }
        }
    }
    let scan_mode = if usn_pipe_ready {
        "win32_parallel_with_usn_probe"
    } else {
        "win32_parallel"
    };

    if job_ctx.is_cancelled() {
        ctx.emit("lib_scan_error", json!("扫描已被取消"));
        return Err(SchedulerError::Cancelled);
    }

    // 2. 桥接 JobScheduler 层级取消令牌 -> AtomicBool 供 rayon 并行扫描抢占退出
    let cancel_flag = Arc::new(AtomicBool::new(false));
    let cancel_token = job_ctx.cancel_token().clone();
    let cancel_flag_watcher = Arc::clone(&cancel_flag);
    let cancel_guard = tokio::spawn(async move {
        cancel_token.cancelled().await;
        cancel_flag_watcher.store(true, Ordering::SeqCst);
    });

    // 3. 在 blocking 线程池执行 Win32 FindFirstFileExW 并行扫描 + catalog.db 差异同步 + MemIndex 重建与快照落盘
    let blocking_ctx = ctx.clone();
    let blocking_job = job_ctx.clone();
    let scan_res = tokio::task::spawn_blocking(move || -> Result<Value, CatalogError> {
        let roots_raw = list_watch_roots(&blocking_ctx.storage, true)?;
        let roots: Vec<ScanRoot> = roots_raw
            .into_iter()
            .map(|r| ScanRoot::new(r.id, PathBuf::from(r.path), r.label))
            .collect();
        let excludes = blocking_ctx.exclude_paths();
        let classifier = blocking_ctx.classifier();
        let prev_count = blocking_ctx
            .mem_index
            .read()
            .unwrap_or_else(|e| e.into_inner())
            .len();

        let cfg = ScanConfig {
            roots,
            excludes,
            estimated_total: prev_count,
            ..ScanConfig::default()
        };

        let progress_cb = |p: ScanProgress| {
            let stage_str = match p.stage {
                ScanStage::Scanning => "scan",
                ScanStage::Indexing => "index",
                ScanStage::Cleaning => "clean",
                ScanStage::Done => "done",
            };
            let msg = if p.detail.is_empty() {
                format!("已扫描 {} 个文件", p.scanned)
            } else {
                p.detail.clone()
            };
            blocking_job.report_progress(p.scanned as u64, p.estimated_total as u64, msg);
            blocking_ctx.emit(
                "lib_scan_progress",
                json!({
                    "stage": stage_str,
                    "i": p.scanned,
                    "n": p.estimated_total,
                    "current_root": p.current_root,
                    "detail": p.detail,
                }),
            );
        };

        let sync_stats = full_scan_and_sync(
            &blocking_ctx.storage,
            &cfg,
            &classifier,
            Arc::clone(&cancel_flag),
            Some(&progress_cb),
        )?;

        blocking_job.report_progress(
            sync_stats.total as u64,
            sync_stats.total as u64,
            "正在更新内存索引与快照",
        );

        let rebuilt = load_mem_index(&blocking_ctx.storage)?;
        if let Err(err) = rebuilt.save_snapshot(&blocking_ctx.snapshot_path) {
            warn!(
                path = %blocking_ctx.snapshot_path.display(),
                error = %err,
                "保存 catalog_mem.bin 快照失败"
            );
        }
        let tree = rebuilt.dir_tree(DEFAULT_DIR_TREE_MAX_DEPTH, DEFAULT_DIR_TREE_TOP_PER_LEVEL);
        {
            let mut guard = blocking_ctx
                .mem_index
                .write()
                .unwrap_or_else(|e| e.into_inner());
            *guard = rebuilt;
        }

        let _ = blocking_ctx
            .user_repo
            .set_setting("last_full_scan_at", &format!("{:.3}", now_epoch_secs()));

        let lib_stats = blocking_ctx
            .build_lib_stats()
            .unwrap_or_else(|_| json!({ "files": sync_stats.total, "total_size": 0, "newest_mtime": 0.0, "categories": [] }));

        Ok(json!({
            "result": sync_stats,
            "stats": lib_stats,
            "tree": tree,
        }))
    })
    .await;

    cancel_guard.abort();

    match scan_res {
        Ok(Ok(mut payload)) => {
            let tree = payload
                .as_object_mut()
                .and_then(|o| o.remove("tree"))
                .unwrap_or_else(|| json!([]));
            if let Some(obj) = payload.as_object_mut() {
                obj.insert("scan_mode".into(), json!(scan_mode));
                obj.insert("usn_service".into(), usn_info);
            }
            ctx.emit("lib_scan_done", payload);
            ctx.emit("dir_tree_ready", json!({ "tree": tree }));
            Ok(())
        }
        Ok(Err(CatalogError::Cancelled)) => {
            ctx.emit("lib_scan_error", json!("扫描已被取消"));
            Err(SchedulerError::Cancelled)
        }
        Ok(Err(err)) => {
            let msg = err.to_string();
            ctx.emit("lib_scan_error", json!(msg));
            Err(SchedulerError::TaskFailed(msg))
        }
        Err(join_err) => {
            let msg = format!("扫描线程异常: {join_err}");
            ctx.emit("lib_scan_error", json!(msg));
            Err(SchedulerError::TaskFailed(msg))
        }
    }
}

fn handle_quick_search(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    let query = arg_str(args, 0).unwrap_or_default();
    let limit = arg_usize(args, 1, 8).clamp(1, 500);
    let disabled_chips = arg_string_vec(args, 2);

    let mut resp = {
        let idx = ctx.mem_index.read().unwrap_or_else(|e| e.into_inner());
        idx.quick_search(&query, limit, &disabled_chips, None)
    };
    ctx.attach_tags(&mut resp.items);
    serde_json::to_value(&resp).map_err(|e| e.to_string())
}

fn handle_browse_files(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    let query = arg_opt_non_empty_str(args, 0);
    let category = arg_opt_non_empty_str(args, 1);
    let is_image = arg_bool(args, 2, false);
    let offset = arg_usize(args, 3, 0);
    let limit = arg_usize(args, 4, 200).clamp(1, 100_000);
    let sort_by = arg_str(args, 5)
        .map(|s| SortBy::parse(&s))
        .unwrap_or(SortBy::Mtime);
    let sort_order = arg_str(args, 6)
        .map(|s| SortOrder::parse(&s))
        .unwrap_or(SortOrder::Desc);
    let tag_ids = arg_i64_vec(args, 7);
    let mtime_from = arg_f64(args, 8);
    let mtime_to = arg_f64(args, 9);
    let disabled_chips = arg_string_vec(args, 10);

    let tag_paths = if tag_ids.is_empty() {
        None
    } else {
        let paths = ctx.query_tag_paths(&tag_ids)?;
        if paths.is_empty() {
            let parsed = parse_natural_query(query.as_deref().unwrap_or(""), None, &disabled_chips);
            return Ok(json!({
                "total": 0,
                "items": [],
                "total_capped": false,
                "parsed_chips": parsed.chips,
                "parsed_text": parsed.text,
            }));
        }
        Some(paths)
    };

    let params = BrowseParams {
        query,
        category,
        ext: None,
        min_size: None,
        is_image,
        mtime_from,
        mtime_to,
        disabled_chips,
        tag_paths,
        sort_by,
        sort_order,
        offset,
        limit,
        now: None,
    };

    let mut resp = {
        let idx = ctx.mem_index.read().unwrap_or_else(|e| e.into_inner());
        idx.browse_files(&params)
    };
    ctx.attach_tags(&mut resp.items);
    serde_json::to_value(&resp).map_err(|e| e.to_string())
}

fn handle_dir_tree(ctx: &CatalogContext) -> Result<Value, String> {
    let tree = {
        let idx = ctx.mem_index.read().unwrap_or_else(|e| e.into_inner());
        idx.dir_tree(DEFAULT_DIR_TREE_MAX_DEPTH, DEFAULT_DIR_TREE_TOP_PER_LEVEL)
    };
    Ok(json!({ "tree": tree }))
}

fn handle_dir_tree_children(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    let parent = arg_str(args, 0).unwrap_or_default();
    if parent.trim().is_empty() {
        return Ok(json!({ "children": [] }));
    }
    let children = {
        let idx = ctx.mem_index.read().unwrap_or_else(|e| e.into_inner());
        idx.dir_tree_children(&parent)
    };
    Ok(json!({ "children": children }))
}

async fn handle_add_watch_root(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    let raw_path = arg_str(args, 0).unwrap_or_default();
    let abs = match normalize_clean_abs(&raw_path) {
        Ok(p) if p.is_dir() => p,
        _ => return Ok(json!({ "ok": false, "error": "不是有效目录" })),
    };

    let storage = ctx.storage.clone();
    let root = tokio::task::spawn_blocking(move || db_add_watch_root(&storage, &abs, None))
        .await
        .map_err(|e| format!("add_watch_root 线程异常: {e}"))?
        .map_err(|e| e.to_string())?;

    let scan_info = match trigger_rescan(ctx) {
        Ok(v) => v,
        Err(err) => {
            warn!("add_watch_root 自动触发扫描失败: {err}");
            json!({ "started": false, "error": err })
        }
    };

    Ok(json!({
        "ok": true,
        "id": root.id,
        "root": root,
        "scan": scan_info,
    }))
}

async fn handle_remove_watch_root(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    let Some(root_id) = args.first().and_then(Value::as_i64) else {
        return Err("remove_watch_root 缺少有效 root_id".into());
    };

    let c = ctx.clone();
    let removed_files = tokio::task::spawn_blocking(move || -> Result<usize, String> {
        let existing_roots = list_watch_roots(&c.storage, false).map_err(|e| e.to_string())?;
        let target_path = existing_roots
            .iter()
            .find(|r| r.id == root_id)
            .map(|r| r.path.clone());

        let deleted = db_remove_watch_root(&c.storage, root_id, true).map_err(|e| e.to_string())?;
        if deleted > 0 {
            let has_nested = target_path.as_deref().is_some_and(|tp| {
                let norm_tp = normalize_str_for_prefix(tp);
                existing_roots.iter().any(|r| {
                    if r.id == root_id {
                        return false;
                    }
                    let norm_other = normalize_str_for_prefix(&r.path);
                    path_matches_prefix(&norm_other, &norm_tp)
                        || path_matches_prefix(&norm_tp, &norm_other)
                })
            });
            if !has_nested {
                if let Some(ref tp) = target_path {
                    let ver = get_data_version(&c.storage).unwrap_or(0);
                    let mut idx = c.mem_index.write().unwrap_or_else(|e| e.into_inner());
                    idx.remove_dir(tp);
                    idx.set_data_version(ver);
                }
            } else if let Ok(rebuilt) = load_mem_index(&c.storage) {
                let mut idx = c.mem_index.write().unwrap_or_else(|e| e.into_inner());
                *idx = rebuilt;
            }
            c.persist_snapshot();
        }
        Ok(deleted)
    })
    .await
    .map_err(|e| format!("remove_watch_root 线程异常: {e}"))??;

    Ok(json!({ "ok": true, "removed_files": removed_files }))
}

/// 严格只读查询 `content.db` FTS5（trigram 分词器，最少 3 个 Unicode 字符）。
pub fn execute_content_search(
    storage: &MultiDbManager,
    query: &str,
    limit: usize,
) -> Result<Value, String> {
    let trimmed = query.trim();
    let Some(match_expr) = build_fts_match_expr(trimmed) else {
        return Ok(json!({
            "results": [],
            "reason": "正文搜索至少需要 3 个字符",
        }));
    };

    let lim = limit.clamp(1, 100) as i64;
    let rows_res = storage.read(DbKind::Content, move |conn| {
        let mut stmt = conn.prepare(
            "SELECT s.path AS path, \
             COALESCE(snippet(doc_content_fts, 0, '「', '」', ' … ', 12), '') AS snip \
             FROM doc_content_fts \
             JOIN doc_content_state s ON s.fts_rowid = doc_content_fts.rowid \
             WHERE doc_content_fts MATCH ?1 \
             ORDER BY rank LIMIT ?2",
        )?;
        let rows = stmt
            .query_map((&match_expr, lim), |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(rows)
    });

    match rows_res {
        Ok(rows) => {
            let results: Vec<Value> = rows
                .into_iter()
                .map(|(path, snip)| {
                    json!({
                        "file_path": path,
                        "text": snip,
                        "match": "keyword",
                    })
                })
                .collect();
            Ok(json!({ "results": results }))
        }
        Err(err) => {
            let reason: String = err.to_string().chars().take(160).collect();
            Ok(json!({ "results": [], "reason": reason }))
        }
    }
}

/// 构造 SQLite FTS5 trigram 查询表达式（完全对齐 `backend/contentindex.py::_match_expr`）。
pub fn build_fts_match_expr(text: &str) -> Option<String> {
    let toks: Vec<&str> = text.split_whitespace().filter(|t| !t.is_empty()).collect();
    let long_toks: Vec<&str> = toks
        .into_iter()
        .filter(|t| t.chars().count() >= 3)
        .collect();
    let src: Vec<&str> = if !long_toks.is_empty() {
        long_toks
    } else if text.chars().count() >= 3 {
        vec![text]
    } else {
        return None;
    };
    let expr = src
        .into_iter()
        .map(|t| format!("\"{}\"", t.replace('"', "\"\"")))
        .collect::<Vec<_>>()
        .join(" AND ");
    Some(expr)
}

/// 词法级路径规范化为绝对路径并剥离 Windows `\\?\` 扩展前缀。
pub fn normalize_clean_abs(raw: &str) -> Result<PathBuf, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("路径不能为空".into());
    }
    let stripped = trimmed
        .strip_prefix(r"\\?\UNC\")
        .map(|rest| format!(r"\\{rest}"))
        .or_else(|| trimmed.strip_prefix(r"\\?\").map(str::to_string))
        .unwrap_or_else(|| trimmed.to_string());

    let p = Path::new(&stripped);
    let abs = if p.is_absolute() {
        p.to_path_buf()
    } else {
        std::env::current_dir()
            .map_err(|e| e.to_string())?
            .join(p)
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
    Ok(out)
}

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

fn stat_single_catalog_row(
    path: &Path,
    classifier: &CategoryClassifier,
    roots: &[(i64, String)],
) -> Option<CatalogFileRow> {
    let path_str = path.to_string_lossy().into_owned();
    if is_temp_file(&path_str) {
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

fn now_epoch_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub(crate) fn arg_str(args: &[Value], idx: usize) -> Option<String> {
    args.get(idx).and_then(Value::as_str).map(str::to_string)
}

pub(crate) fn arg_opt_non_empty_str(args: &[Value], idx: usize) -> Option<String> {
    args.get(idx)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
}

pub(crate) fn arg_bool(args: &[Value], idx: usize, default: bool) -> bool {
    match args.get(idx) {
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_i64().unwrap_or(0) != 0,
        Some(Value::String(s)) => matches!(s.trim().to_ascii_lowercase().as_str(), "1" | "true"),
        _ => default,
    }
}

pub(crate) fn arg_usize(args: &[Value], idx: usize, default: usize) -> usize {
    match args.get(idx) {
        Some(Value::Number(n)) => n
            .as_u64()
            .and_then(|u| usize::try_from(u).ok())
            .or_else(|| n.as_i64().map(|i| i.max(0) as usize))
            .unwrap_or(default),
        Some(Value::String(s)) => s.trim().parse::<usize>().unwrap_or(default),
        _ => default,
    }
}

pub(crate) fn arg_f64(args: &[Value], idx: usize) -> Option<f64> {
    match args.get(idx) {
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::String(s)) => s.trim().parse::<f64>().ok(),
        _ => None,
    }
}

pub(crate) fn arg_string_vec(args: &[Value], idx: usize) -> Vec<String> {
    args.get(idx)
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

pub(crate) fn arg_i64_vec(args: &[Value], idx: usize) -> Vec<i64> {
    args.get(idx)
        .and_then(Value::as_array)
        .map(|arr| arr.iter().filter_map(Value::as_i64).collect())
        .unwrap_or_default()
}

/// 查找与 `FileButler.exe` 同目录（或开发期 target 目录）的 `FileButlerUsnSvc.exe`。
pub fn resolve_usn_svc_exe() -> Option<PathBuf> {
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            let sibling = dir.join("FileButlerUsnSvc.exe");
            if sibling.is_file() {
                return Some(sibling);
            }
        }
    }
    let manifest_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
    if let Some(ws_root) = manifest_dir.parent() {
        for profile in ["release", "debug"] {
            let cand = ws_root.join("target").join(profile).join("FileButlerUsnSvc.exe");
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    None
}

/// 返回含 `exe_found` 标记的只读服务状态（不触发 UAC）。
pub fn probe_usn_service_status_with_exe() -> Value {
    let mut val = probe_usn_service_status();
    if let Some(obj) = val.as_object_mut() {
        obj.insert("exe_found".into(), json!(resolve_usn_svc_exe().is_some()));
    }
    val
}

/// 仅在用户主动点击「启用 / 卸载极速服务」时，通过 Win32 `ShellExecuteExW("runas")`
/// 申请一次性 UAC 提权执行 `FileButlerUsnSvc.exe --install / --uninstall`；主进程始终免提权。
#[cfg(windows)]
pub fn run_usn_service_action(action: &str) -> Value {
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use windows::core::PCWSTR;
    use windows::Win32::Foundation::{CloseHandle, GetLastError, ERROR_CANCELLED};
    use windows::Win32::System::Threading::{GetExitCodeProcess, WaitForSingleObject};
    use windows::Win32::UI::Shell::{ShellExecuteExW, SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW};
    use windows::Win32::UI::WindowsAndMessaging::SW_HIDE;

    let flag = match action {
        "install" => "--install",
        "uninstall" => "--uninstall",
        _ => return json!({ "ok": false, "error": format!("不支持的服务动作: {action}") }),
    };

    let Some(exe_path) = resolve_usn_svc_exe() else {
        return json!({
            "ok": false,
            "error": "未找到 FileButlerUsnSvc.exe（请确认程序目录完整）",
            "status": probe_usn_service_status_with_exe(),
        });
    };

    let to_wide = |s: &OsStr| -> Vec<u16> { s.encode_wide().chain(std::iter::once(0)).collect() };
    let verb_w = to_wide(OsStr::new("runas"));
    let file_w = to_wide(exe_path.as_os_str());
    let params_w = to_wide(OsStr::new(flag));

    let mut sei = SHELLEXECUTEINFOW {
        cbSize: std::mem::size_of::<SHELLEXECUTEINFOW>() as u32,
        fMask: SEE_MASK_NOCLOSEPROCESS,
        lpVerb: PCWSTR(verb_w.as_ptr()),
        lpFile: PCWSTR(file_w.as_ptr()),
        lpParameters: PCWSTR(params_w.as_ptr()),
        nShow: SW_HIDE.0,
        ..Default::default()
    };

    let launched = unsafe { ShellExecuteExW(&mut sei) };
    if let Err(err) = launched {
        let last = unsafe { GetLastError() };
        let cancelled = last == ERROR_CANCELLED;
        let msg = if cancelled {
            "已取消管理员授权".to_string()
        } else {
            format!("启动提权安装器失败: {err}")
        };
        return json!({
            "ok": false,
            "cancelled": cancelled,
            "error": msg,
            "status": probe_usn_service_status_with_exe(),
        });
    }

    let mut exit_code: u32 = 1;
    if !sei.hProcess.is_invalid() {
        unsafe {
            let _ = WaitForSingleObject(sei.hProcess, 15_000);
            let _ = GetExitCodeProcess(sei.hProcess, &mut exit_code);
            let _ = CloseHandle(sei.hProcess);
        }
    }

    // 稍等 SCM 状态稳定后再探测一次
    std::thread::sleep(Duration::from_millis(300));
    let status = probe_usn_service_status_with_exe();
    let ok = exit_code == 0;
    json!({
        "ok": ok,
        "exit_code": exit_code,
        "error": if ok { Value::Null } else { json!(format!("服务操作返回退出码 {exit_code}")) },
        "status": status,
    })
}

#[cfg(not(windows))]
pub fn run_usn_service_action(_action: &str) -> Value {
    json!({ "ok": false, "error": "仅支持 Windows NTFS 系统" })
}
