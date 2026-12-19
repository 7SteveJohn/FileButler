//! FileButler v2.0.0 原生文件操作、查重、相似图、隔离区、空目录、空间分析与规则命令模块。
//!
//! 原生接管 22 个 RPC 方法（零 Python Sidecar 启动）：
//! - `file_hash`
//! - `rename_files`
//! - `transfer_files`
//! - `trash_files`
//! - `find_duplicates`
//! - `find_similar_images`
//! - `dedupe_cleanup`
//! - `quarantine_status`
//! - `quarantine_purge`
//! - `list_empty_dirs`
//! - `trash_empty_dirs`
//! - `space_analysis`
//! - `find_conflict_files`
//! - `history`
//! - `batch_operations`
//! - `undo_batch`
//! - `redo_batch`
//! - `get_rules`
//! - `add_rule`
//! - `delete_rule`
//! - `is_image_file`
//! - `export_csv`

use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use fb_catalog::{
    builtin_rule_for_ext, extract_ext_lower, is_image_ext, like_dir_prefix, list_watch_roots,
    BrowseParams, SortBy, SortOrder, CATEGORIES,
};
use fb_fsops::{
    dedupe_cleanup, file_hash, find_conflict_files_from_entries, find_duplicates,
    find_similar_images, list_empty_dirs, quarantine_purge_with_executor, quarantine_status,
    redo_batch, rename_files, space_analysis, transfer_files, trash_empty_dirs_with_executor,
    trash_files_with_executor, undo_batch, ConflictFileInput, DuplicateGroup, FileEntry,
    FsOpsResult, RenameRow, SpaceFileItem, TrashExecutor, DEFAULT_SIMILAR_THRESHOLD,
};
use fb_storage::DbKind;
use serde_json::{json, Value};

use crate::commands_catalog::{
    arg_bool, arg_opt_non_empty_str, arg_str, arg_string_vec, arg_usize, CatalogContext,
};

/// `commands_fsops` 原生接管的 RPC 方法清单（共 22 个）。
#[allow(dead_code)]
pub const FSOPS_METHODS: &[&str] = &[
    "file_hash",
    "rename_files",
    "transfer_files",
    "trash_files",
    "find_duplicates",
    "find_similar_images",
    "dedupe_cleanup",
    "quarantine_status",
    "quarantine_purge",
    "list_empty_dirs",
    "trash_empty_dirs",
    "space_analysis",
    "find_conflict_files",
    "history",
    "batch_operations",
    "undo_batch",
    "redo_batch",
    "get_rules",
    "add_rule",
    "delete_rule",
    "is_image_file",
    "export_csv",
];

/// 与 `backend/core/cleanup.py::cleanup_dir` 对齐的隔离区子目录名。
const QUARANTINE_SUBDIR: &str = "待清理";

/// `fb_catalog::builtin_rule_for_ext` 覆盖的全部内置扩展名清单（与 `fb-catalog` 保持单一分类事实源）。
const BUILTIN_EXTS: &[&str] = &[
    // 文档
    "pdf", "doc", "docx", "wps", "pages", "txt", "rtf", "md", "markdown", "ppt", "pptx", "xls",
    "xlsx", "et", "epub", "mobi", "azw3", "one", "xmind", // 图片
    "jpg", "jpeg", "png", "gif", "bmp", "webp", "heic", "heif", "tif", "tiff", "svg", "ico", "psd",
    "raw", // 视频
    "mp4", "avi", "mkv", "mov", "wmv", "flv", "webm", "m4v", "rmvb", // 音频
    "mp3", "wav", "flac", "aac", "ogg", "wma", "m4a", "ape", // 压缩包
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso", // 安装包
    "exe", "msi", "msix", "apk", "dmg", "appx", "whl", // 代码
    "py", "ipynb", "js", "jsx", "ts", "tsx", "java", "kt", "c", "h", "cpp", "hpp", "cs", "go",
    "rs", "rb", "php", "swift", "sh", "bat", "ps1", "html", "htm", "css", "scss", "vue",
    // 数据
    "json", "xml", "yaml", "yml", "sql", "db", "sqlite", "sqlite3", "parquet", "ndjson", "csv",
    "tsv", "log", "ini", "cfg", "conf", "toml", // 快捷方式
    "lnk", "url", // 字体
    "ttf", "otf", "woff", "woff2", "eot",
];

/// 将 `&dyn TrashExecutor` 适配为满足 `Sized` 约束的泛型执行器。
struct DynTrashAdapter<'a>(&'a dyn TrashExecutor);

impl TrashExecutor for DynTrashAdapter<'_> {
    fn send_to_recycle_bin(&self, path: &Path) -> FsOpsResult<()> {
        self.0.send_to_recycle_bin(path)
    }
}

/// 判断方法名是否归属 `commands_fsops`。
pub fn handles(method: &str) -> bool {
    FSOPS_METHODS.contains(&method)
}

/// 分发执行原生文件操作与整理 RPC 方法（磁盘/CPU 密集操作统一走 `spawn_blocking`）。
pub async fn dispatch(
    ctx: &CatalogContext,
    trash: &Arc<dyn TrashExecutor>,
    method: &str,
    args: Vec<Value>,
) -> Option<Result<Value, String>> {
    if !handles(method) {
        return None;
    }

    // 零 I/O 纯内存判定直接同步返回
    if method == "is_image_file" {
        let path = arg_str(&args, 0).unwrap_or_default();
        let name = Path::new(&path)
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or(&path);
        let ext = extract_ext_lower(name);
        return Some(Ok(json!(is_image_ext(&ext))));
    }

    let c = ctx.clone();
    let t = Arc::clone(trash);
    let m = method.to_string();
    let res = tokio::task::spawn_blocking(move || dispatch_blocking(&c, &t, &m, &args))
        .await
        .map_err(|e| format!("{method} 线程异常: {e}"))
        .and_then(|r| r);
    Some(res)
}

fn quarantine_dir(ctx: &CatalogContext) -> PathBuf {
    ctx.data_dir.join(QUARANTINE_SUBDIR)
}

fn dispatch_blocking(
    ctx: &CatalogContext,
    trash: &Arc<dyn TrashExecutor>,
    method: &str,
    args: &[Value],
) -> Result<Value, String> {
    match method {
        "file_hash" => {
            let path = arg_str(args, 0).unwrap_or_default();
            let algo = arg_str(args, 1).unwrap_or_else(|| "sha256".into());
            let resp = file_hash(path, &algo);
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "rename_files" => {
            let rows = parse_rename_rows(args.first());
            let resp = rename_files(&rows, Some(&ctx.user_repo));
            for item in &resp.results {
                if item.ok {
                    if let Some(ref dst) = item.dst {
                        ctx.sync_path_moved_in_catalog(&item.src, dst);
                    }
                }
            }
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "transfer_files" => {
            let paths = arg_string_vec(args, 0);
            let dest = arg_str(args, 1).unwrap_or_default();
            let mode = arg_str(args, 2).unwrap_or_else(|| "move".into());
            let is_copy = mode.trim().eq_ignore_ascii_case("copy");
            let resp = transfer_files(&paths, &dest, &mode, Some(&ctx.user_repo));
            for item in &resp.results {
                if item.ok {
                    if let Some(ref dst) = item.dst {
                        if is_copy {
                            ctx.sync_path_upserted_in_catalog(dst);
                        } else {
                            ctx.sync_path_moved_in_catalog(&item.src, dst);
                        }
                    }
                }
            }
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "trash_files" => {
            let paths = arg_string_vec(args, 0);
            let adapter = DynTrashAdapter(trash.as_ref());
            let resp = trash_files_with_executor(&paths, Some(&ctx.user_repo), &adapter);
            for item in &resp.results {
                if item.ok {
                    ctx.sync_path_removed_in_catalog(&item.path, item.is_dir);
                }
            }
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "find_duplicates" => {
            let entries = parse_file_entries(args.first());
            let resp = find_duplicates(&entries);
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "find_similar_images" => {
            let entries = parse_file_entries(args.first());
            let threshold = arg_usize(args, 1, DEFAULT_SIMILAR_THRESHOLD as usize) as u32;
            let resp = find_similar_images(&entries, threshold);
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "dedupe_cleanup" => {
            let groups = parse_duplicate_groups(args.first());
            let keep_rule = arg_str(args, 1).unwrap_or_else(|| "newest".into());
            let dry_run = arg_bool(args, 2, false);
            let keep_paths = args.get(3).and_then(Value::as_array).map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect::<Vec<_>>()
            });
            let qdir = quarantine_dir(ctx);
            let resp = dedupe_cleanup(
                &groups,
                &keep_rule,
                dry_run,
                keep_paths.as_deref(),
                &qdir,
                Some(&ctx.user_repo),
            );
            if !dry_run && resp.moved > 0 {
                for g in &groups {
                    for p in &g.paths {
                        if !Path::new(p).exists() {
                            ctx.sync_path_removed_in_catalog(p, false);
                        }
                    }
                }
            }
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "quarantine_status" => {
            let resp = quarantine_status(quarantine_dir(ctx));
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "quarantine_purge" => {
            let names = args.first().and_then(Value::as_array).map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect::<Vec<_>>()
            });
            let adapter = DynTrashAdapter(trash.as_ref());
            let resp = quarantine_purge_with_executor(
                quarantine_dir(ctx),
                names.as_deref(),
                Some(&ctx.user_repo),
                &adapter,
            );
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "list_empty_dirs" => handle_list_empty_dirs(ctx, args),

        "trash_empty_dirs" => {
            let paths = arg_string_vec(args, 0);
            let adapter = DynTrashAdapter(trash.as_ref());
            let resp = trash_empty_dirs_with_executor(&paths, Some(&ctx.user_repo), &adapter);
            for item in &resp.results {
                if item.ok {
                    ctx.sync_path_removed_in_catalog(&item.path, true);
                }
            }
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "space_analysis" => handle_space_analysis(ctx, args),

        "find_conflict_files" => handle_find_conflict_files(ctx),

        "history" => {
            let batches = ctx
                .user_repo
                .list_batches(200)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "batches": batches }))
        }

        "batch_operations" => {
            let batch_id = arg_str(args, 0).unwrap_or_default();
            let ops = ctx
                .user_repo
                .list_operations(Some(&batch_id), 10_000)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "ops": ops }))
        }

        "undo_batch" => {
            let batch_id = arg_str(args, 0).unwrap_or_default();
            let prev_ops = ctx
                .user_repo
                .list_operations(Some(&batch_id), 100_000)
                .unwrap_or_default();
            let resp = undo_batch(&batch_id, &ctx.user_repo);
            if resp.undone > 0 {
                for op in &prev_ops {
                    if is_restorable_op(&op.action, &op.dst) && Path::new(&op.src).exists() {
                        ctx.sync_path_moved_in_catalog(&op.dst, &op.src);
                    }
                }
            }
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "redo_batch" => {
            let batch_id = arg_str(args, 0).unwrap_or_default();
            let prev_ops: Vec<_> = ctx
                .user_repo
                .list_operations(None, 1_000_000)
                .unwrap_or_default()
                .into_iter()
                .filter(|op| op.batch_id == batch_id && op.undone == 1)
                .collect();
            let resp = redo_batch(&batch_id, &ctx.user_repo);
            if resp.redone > 0 {
                for op in &prev_ops {
                    if is_restorable_op(&op.action, &op.dst) && Path::new(&op.dst).exists() {
                        ctx.sync_path_moved_in_catalog(&op.src, &op.dst);
                    }
                }
            }
            serde_json::to_value(&resp).map_err(|e| e.to_string())
        }

        "get_rules" => handle_get_rules(ctx),

        "add_rule" => {
            let pattern = arg_str(args, 0).unwrap_or_default();
            let category = arg_str(args, 1).unwrap_or_default();
            let sub = arg_str(args, 2).unwrap_or_default();
            let id = ctx
                .user_repo
                .add_rule(&pattern, &category, &sub)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "ok": true, "id": id }))
        }

        "delete_rule" => {
            let pattern = arg_str(args, 0).unwrap_or_default();
            let deleted = ctx
                .user_repo
                .delete_rule_by_pattern(&pattern)
                .map_err(|e| e.to_string())?;
            Ok(json!({ "ok": true, "deleted": deleted }))
        }

        "export_csv" => handle_export_csv(ctx, args),

        _ => Err(format!("unsupported fsops method: {method}")),
    }
}

fn handle_list_empty_dirs(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    if let Some(root) = arg_opt_non_empty_str(args, 0) {
        let resp = list_empty_dirs(root);
        return serde_json::to_value(&resp).map_err(|e| e.to_string());
    }

    let roots = list_watch_roots(&ctx.storage, true).map_err(|e| e.to_string())?;
    let mut seen = HashSet::new();
    let mut dirs = Vec::new();
    for r in roots {
        let resp = list_empty_dirs(&r.path);
        for d in resp.dirs {
            let key = d.to_ascii_lowercase();
            if seen.insert(key) {
                dirs.push(d);
            }
        }
    }
    // 保持自底向上顺序（路径分隔符越多越深，先删子目录再删父目录）
    dirs.sort_by(|a, b| {
        let da = a.matches(['\\', '/']).count();
        let db = b.matches(['\\', '/']).count();
        db.cmp(&da).then_with(|| a.cmp(b))
    });
    Ok(json!({ "dirs": dirs }))
}

fn handle_space_analysis(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    let root = arg_opt_non_empty_str(args, 0);
    let items: Vec<SpaceFileItem> = ctx
        .storage
        .read(DbKind::Catalog, move |conn| {
            let mut out = Vec::new();
            if let Some(ref r) = root {
                let pattern = like_dir_prefix(r);
                let mut stmt = conn.prepare(
                    "SELECT path, COALESCE(size, 0), COALESCE(category, '') \
                     FROM file_index WHERE path LIKE ?1 ESCAPE '\\'",
                )?;
                let iter = stmt.query_map([&pattern], |row| {
                    Ok(SpaceFileItem {
                        path: row.get(0)?,
                        size: row.get::<_, i64>(1)?.max(0) as u64,
                        category: row.get(2)?,
                    })
                })?;
                for item in iter {
                    out.push(item?);
                }
            } else {
                let mut stmt = conn.prepare(
                    "SELECT path, COALESCE(size, 0), COALESCE(category, '') FROM file_index",
                )?;
                let iter = stmt.query_map([], |row| {
                    Ok(SpaceFileItem {
                        path: row.get(0)?,
                        size: row.get::<_, i64>(1)?.max(0) as u64,
                        category: row.get(2)?,
                    })
                })?;
                for item in iter {
                    out.push(item?);
                }
            }
            Ok(out)
        })
        .map_err(|e| e.to_string())?;

    let resp = space_analysis(&items);
    serde_json::to_value(&resp).map_err(|e| e.to_string())
}

fn handle_find_conflict_files(ctx: &CatalogContext) -> Result<Value, String> {
    let entries: Vec<ConflictFileInput> = ctx
        .storage
        .read(DbKind::Catalog, |conn| {
            let mut stmt = conn.prepare(
                "SELECT path, COALESCE(size, 0), COALESCE(mtime, 0.0) FROM file_index",
            )?;
            let rows = stmt
                .query_map([], |row| {
                    Ok(ConflictFileInput {
                        path: row.get(0)?,
                        size: row.get::<_, i64>(1)?.max(0) as u64,
                        mtime: row.get(2)?,
                    })
                })?
                .collect::<Result<Vec<_>, _>>()?;
            Ok(rows)
        })
        .map_err(|e| e.to_string())?;

    let resp = find_conflict_files_from_entries(&entries);
    serde_json::to_value(&resp).map_err(|e| e.to_string())
}

fn handle_get_rules(ctx: &CatalogContext) -> Result<Value, String> {
    let mut merged: BTreeMap<String, (String, String, bool)> = BTreeMap::new();
    for &ext in BUILTIN_EXTS {
        if let Some((cat, sub)) = builtin_rule_for_ext(ext) {
            merged.insert(ext.to_string(), (cat.to_string(), sub.to_string(), false));
        }
    }
    let user_rules = ctx.user_repo.list_rules().map_err(|e| e.to_string())?;
    for r in user_rules {
        let pat = r
            .pattern
            .trim()
            .trim_start_matches('.')
            .to_ascii_lowercase();
        if pat.is_empty() {
            continue;
        }
        merged.insert(pat, (r.category, r.sub, true));
    }

    let rules: Vec<Value> = merged
        .into_iter()
        .map(|(pattern, (category, sub, custom))| {
            json!({
                "pattern": pattern,
                "category": category,
                "sub": sub,
                "custom": custom,
            })
        })
        .collect();
    Ok(json!({
        "categories": CATEGORIES,
        "rules": rules,
    }))
}

fn handle_export_csv(ctx: &CatalogContext, args: &[Value]) -> Result<Value, String> {
    let query = arg_opt_non_empty_str(args, 0);
    let category = arg_opt_non_empty_str(args, 1);
    let sort_by = arg_str(args, 2)
        .map(|s| SortBy::parse(&s))
        .unwrap_or(SortBy::Mtime);
    let sort_order = arg_str(args, 3)
        .map(|s| SortOrder::parse(&s))
        .unwrap_or(SortOrder::Desc);

    let params = BrowseParams {
        query,
        category,
        sort_by,
        sort_order,
        offset: 0,
        limit: 100_000,
        ..BrowseParams::default()
    };

    let mut resp = {
        let idx = ctx.mem_index.read().unwrap_or_else(|e| e.into_inner());
        idx.browse_files(&params)
    };
    ctx.attach_tags(&mut resp.items);

    let mut out = String::with_capacity(resp.items.len() * 96 + 64);
    out.push('\u{FEFF}');
    out.push_str("路径,文件名,扩展名,类别,大小(B),修改时间,标签\r\n");

    for it in &resp.items {
        let ts = format_epoch_utc_minute(it.mtime);
        let size_s = it.size.to_string();
        let tags_s = it.tags.as_deref().unwrap_or("");
        let cols = [
            it.path.as_str(),
            it.name.as_str(),
            it.ext.as_str(),
            it.category.as_str(),
            size_s.as_str(),
            ts.as_str(),
            tags_s,
        ];
        for (i, col) in cols.iter().enumerate() {
            if i > 0 {
                out.push(',');
            }
            write_csv_field(&mut out, col);
        }
        out.push_str("\r\n");
    }

    Ok(json!({
        "csv": out,
        "count": resp.items.len(),
    }))
}

fn write_csv_field(out: &mut String, field: &str) {
    if field.contains([',', '"', '\r', '\n']) {
        out.push('"');
        for ch in field.chars() {
            if ch == '"' {
                out.push('"');
            }
            out.push(ch);
        }
        out.push('"');
    } else {
        out.push_str(field);
    }
}

/// 将 Unix epoch 秒格式化为 `YYYY-MM-DD HH:MM`（UTC，零外部依赖）。
fn format_epoch_utc_minute(epoch_secs: f64) -> String {
    if !epoch_secs.is_finite() || epoch_secs <= 0.0 {
        return String::new();
    }
    let total_secs = epoch_secs as i64;
    let days = total_secs.div_euclid(86_400);
    let secs_of_day = total_secs.rem_euclid(86_400);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let (year, month, day) = civil_from_days(days);
    format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}")
}

/// Howard Hinnant `civil_from_days` 算法：自 `1970-01-01` 起的天数转 `(year, month, day)`。
fn civil_from_days(days_since_epoch: i64) -> (i64, u32, u32) {
    let z = days_since_epoch + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = if m <= 2 { y + 1 } else { y };
    (year, m as u32, d as u32)
}

fn is_restorable_op(action: &str, dst: &str) -> bool {
    match action {
        "move" | "rename" => true,
        "trash" => dst.contains('\\') || dst.contains('/') || dst.contains(':'),
        _ => false,
    }
}

fn parse_rename_rows(val: Option<&Value>) -> Vec<RenameRow> {
    let Some(arr) = val.and_then(Value::as_array) else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|item| {
            let obj = item.as_object()?;
            let src = obj.get("src")?.as_str()?.to_string();
            let new_name = obj
                .get("new_name")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            Some(RenameRow { src, new_name })
        })
        .collect()
}

fn parse_file_entries(val: Option<&Value>) -> Vec<FileEntry> {
    let Some(arr) = val.and_then(Value::as_array) else {
        return Vec::new();
    };
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        if let Some(p) = item.as_str() {
            let size = std::fs::metadata(p).map(|m| m.len()).unwrap_or(0);
            let name = Path::new(p)
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or(p);
            out.push(FileEntry {
                path: p.to_string(),
                size,
                ext: extract_ext_lower(name),
                mtime: None,
            });
            continue;
        }
        let Some(obj) = item.as_object() else {
            continue;
        };
        let Some(path) = obj.get("path").and_then(Value::as_str) else {
            continue;
        };
        let size = match obj.get("size").and_then(Value::as_u64) {
            Some(s) => s,
            None => std::fs::metadata(path).map(|m| m.len()).unwrap_or(0),
        };
        let ext = obj
            .get("ext")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .map(|s| s.trim().trim_start_matches('.').to_ascii_lowercase())
            .unwrap_or_else(|| {
                let name = Path::new(path)
                    .file_name()
                    .and_then(|n| n.to_str())
                    .unwrap_or(path);
                extract_ext_lower(name)
            });
        let mtime = obj.get("mtime").and_then(Value::as_f64);
        out.push(FileEntry {
            path: path.to_string(),
            size,
            ext,
            mtime,
        });
    }
    out
}

fn parse_duplicate_groups(val: Option<&Value>) -> Vec<DuplicateGroup> {
    let Some(arr) = val.and_then(Value::as_array) else {
        return Vec::new();
    };
    arr.iter()
        .filter_map(|item| {
            let obj = item.as_object()?;
            let paths: Vec<String> = obj
                .get("paths")?
                .as_array()?
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect();
            let hash = obj
                .get("hash")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            let size = obj.get("size").and_then(Value::as_u64).unwrap_or(0);
            Some(DuplicateGroup { hash, size, paths })
        })
        .collect()
}
