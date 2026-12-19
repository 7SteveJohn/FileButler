//! FileButler v2.0.0 原生文件操作与本地整理引擎（`fb-fsops`）。
//!
//! 模块划分：
//! - [`error`]：统一错误定义 [`FsOpsError`] / [`FsOpsResult`]
//! - [`trash`]：Win32 `SHFileOperationW` 安全回收站封装（双 NUL UTF-16 `pFrom`、可注入 [`TrashExecutor`]、删除前记录 `is_dir`）
//! - [`ops`]：批量重命名、跨盘兜底移动/复制、整理计划/执行/撤销/重做、自底向上空目录识别与安全回收
//! - [`hash_dedupe`]：流式哈希（SHA-256 / SHA-1 / MD5）、三级并行查重与隔离区清理/盘点/清除
//! - [`simimg`]：64-bit dHash 相似图检测（纯色过滤 + 11 段 LSH 分桶加速 + 并查集聚类）
//! - [`space`]：空间聚合分析（类别体积/数量 + Top 100 父目录）与常见网盘同步冲突副本检测

pub mod error;
pub mod hash_dedupe;
pub mod ops;
mod path_util;
pub mod simimg;
pub mod space;
pub mod trash;

pub const FSOPS_VERSION: &str = "2.0.0";

pub use error::{FsOpsError, FsOpsResult};
pub use hash_dedupe::{
    dedupe_cleanup, file_hash, find_duplicates, quarantine_purge, quarantine_purge_with_executor,
    quarantine_status, DedupeCleanupResponse, DuplicateGroup, FileEntry, FileHashResponse,
    FindDuplicatesResponse, KeepRule, QuarantineItem, QuarantinePurgeItem, QuarantinePurgeResponse,
    QuarantineStatusResponse,
};
pub use ops::{
    build_plan, classify_by_builtin_ext, execute_plan, execute_plan_with_batch_id,
    is_protected_dir, list_empty_dirs, redo_batch, rename_files, summarize_plan, transfer_files,
    trash_empty_dirs, trash_empty_dirs_with_executor, undo_batch, BatchOpResponse,
    BuildPlanResponse, EmptyDirsResponse, FileOpResult, PlanCategorySummary, PlanFileInput,
    PlanRow, RedoBatchResponse, RenameRow, TransferFilesResponse, TransferMode, UndoBatchResponse,
};
pub use path_util::{new_batch_id, split_ext, unique_path};
pub use simimg::{
    cluster_similar_hashes, dhash, dhash_from_image, find_similar_images, hamming,
    is_low_information_hash, is_sim_image_ext, DEFAULT_SIMILAR_THRESHOLD, SIM_IMAGE_EXTS,
};
pub use space::{
    find_conflict_files, find_conflict_files_from_entries, space_analysis, CategorySpaceEntry,
    ConflictFileInput, ConflictFileItem, ConflictFilesResponse, DirSpaceEntry,
    SpaceAnalysisResponse, SpaceFileItem, TOP_DIR_LIMIT,
};
pub use trash::{
    build_shfileop_params, encode_shfileop_pfrom, send_to_recycle_bin, trash_files,
    trash_files_with_executor, ShFileOpParams, TrashExecutor, TrashFilesResponse, TrashItemResult,
    Win32TrashExecutor, DEFAULT_TRASH_FLAGS, SH_FOF_ALLOWUNDO, SH_FOF_NOCONFIRMATION,
    SH_FOF_NOERRORUI, SH_FOF_SILENT, SH_FO_DELETE,
};

#[cfg(test)]
mod tests;
