//! FileButler v2.0.0 并行全盘扫描、目录监控、紧凑列式内存索引与 `catalog_mem.bin` 快照。
//!
//! 模块划分：
//! - [`error`]：统一错误类型 [`CatalogError`]（含取消与快照损坏/校验失败细分错误）
//! - [`rules`]：内置/自定义扩展名分类、跳过目录/临时文件判定与路径规范化辅助
//! - [`scanner`]：基于 `rayon` + Win32 `FindFirstFileExW`（`FindExInfoBasic` + `FIND_FIRST_EX_LARGE_FETCH`）的并行扫描器
//! - [`watcher`]：基于 `notify` v8（`ReadDirectoryChangesW`）的多根监控、嵌套根去重与防抖批合并
//! - [`memindex`]：紧凑列式 SoA 内存索引、`<1ms` 递归目录树/懒加载、`quick_search`/`browse_files`/`scope_counts` 与 `catalog_mem.bin` 快照
//! - [`sync`]：对接 `fb_storage::MultiDbManager` 的 `catalog.db` 批量事务同步与快照冷载回退

pub mod error;
pub mod memindex;
pub mod rules;
pub mod scanner;
pub mod sync;
pub mod watcher;

#[cfg(test)]
mod tests;

pub const MEM_SNAPSHOT_MAGIC: &[u8; 8] = b"FBMEM002";

pub use error::{CatalogError, CatalogResult};
pub use memindex::{
    natural_cmp, normalize_dir_key, BrowseParams, DirTreeNode, FileRecord, FileSearchItem,
    MemIndex, MemIndexStats, SearchResponse, SortBy, SortOrder, TextSpan,
    DEFAULT_DIR_TREE_MAX_DEPTH, DEFAULT_DIR_TREE_TOP_PER_LEVEL, FLAG_ALIVE, FLAG_ALL_LOWER,
    FLAG_ASCII_ONLY, FLAG_IS_IMAGE, FLAG_NON_ASCII_UPPER, MEM_SNAPSHOT_VERSION,
};
pub use rules::{
    builtin_rule_for_ext, contains_han_pinyin, dir_leaf_name_lower, extract_ext_lower,
    is_app_internal_path, is_image_ext, is_path_under_skip_or_exclude,
    is_path_under_skip_or_exclude_under_roots, is_skip_dir_name,
    is_temp_file, is_win_reserved_name, like_dir_prefix, normalize_path_for_prefix,
    normalize_str_for_prefix, parent_name, path_matches_prefix, CategoryClassifier, CATEGORIES,
    DEFAULT_DOC_EXTS, IMAGE_EXTS, SKIP_DIR_NAMES,
};
pub use scanner::{
    enumerate_fixed_drives, scan_folder, scan_roots, scan_roots_streaming, ScanConfig,
    ScanProgress, ScanRoot, ScanStage, ScanSummary, ScannedFile, DEFAULT_MAX_FILES,
    DEFAULT_THROTTLE_FILES, DEFAULT_THROTTLE_MS,
};
pub use sync::{
    add_watch_root, apply_watch_events, full_scan_and_sync, get_data_version, list_watch_roots,
    load_mem_index, load_mem_index_with_batch, load_or_rebuild_mem_index, remove_paths_batch,
    remove_under_dir, remove_watch_root, set_watch_root_enabled, sync_scanned_files,
    upsert_files_batch, CatalogFileRow, SyncStats, WatchApplyStats, WatchRoot,
    CATALOG_DATA_VERSION_KEY, DEFAULT_DB_BATCH_SIZE, DEFAULT_LOAD_BATCH_SIZE,
};
pub use watcher::{
    deduplicate_watch_roots, CatalogWatcher, EventDebouncer, RawWatchAction, WatchEvent,
    WatcherConfig,
};
