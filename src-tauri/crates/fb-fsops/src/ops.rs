//! 文件批量操作、整理计划/执行/撤销/重做与空目录安全清理。
//!
//! 完全对齐既有 `backend/core/planner.py`、`backend/core/executor.py`、
//! `backend/core/rules.py` 与 `backend/api.py` 的 JSON 返回字段与安全语义：
//! - 冲突自动追加 ` (1)` / ` (2)`... 绝不静默覆盖；
//! - 跨盘移动自动降级 `copy + remove` 兜底；
//! - 全部状态变更同步写入 `operations` 与 `sync_outbox`；
//! - `undo_batch` / `redo_batch` 跳过不可逆操作（`copy` 与进系统回收站的 `trash`）。

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};

use fb_storage::{CustomRule, OutboxKind, UserRepo};
use serde::{Deserialize, Serialize};
use tracing::warn;

use crate::path_util::{
    copy_dir_recursive, is_hidden_or_system_attr, is_reparse_point, is_same_or_descendant,
    move_path, new_batch_id, normcase_path, same_win_path, to_abs_clean, unique_path,
};
use crate::trash::{TrashExecutor, TrashFilesResponse, TrashItemResult, Win32TrashExecutor};

/// 重命名请求行（对齐 `backend/api.py::rename_files`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RenameRow {
    pub src: String,
    pub new_name: String,
}

/// 单条文件操作结果（用于 `rename_files`、`transfer_files`、`execute_plan`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FileOpResult {
    pub src: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub dst: Option<String>,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// 批量文件操作返回值（用于 `rename_files`、`execute_plan`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BatchOpResponse {
    pub batch_id: String,
    pub results: Vec<FileOpResult>,
}

/// `transfer_files` 传输模式。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum TransferMode {
    Move,
    Copy,
}

impl TransferMode {
    pub fn parse(mode: &str) -> Option<Self> {
        match mode.trim().to_ascii_lowercase().as_str() {
            "move" => Some(Self::Move),
            "copy" => Some(Self::Copy),
            _ => None,
        }
    }
}

/// `transfer_files` 返回值（对齐 `backend/api.py::transfer_files`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TransferFilesResponse {
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub batch_id: Option<String>,
    pub results: Vec<FileOpResult>,
}

/// `build_plan` 输入文件项（对齐 `backend/core/planner.py`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PlanFileInput {
    pub path: String,
    pub name: String,
    #[serde(default)]
    pub ext: String,
    #[serde(default)]
    pub size: u64,
    #[serde(default)]
    pub ai_category: Option<String>,
}

/// 整理计划单行（对齐 `backend/core/planner.py`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PlanRow {
    pub src: String,
    pub dst: String,
    pub category: String,
    pub sub: String,
    /// `"move"` | `"skip"` | `"error"`
    pub action: String,
    pub size: u64,
}

/// 整理计划按类别汇总项。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PlanCategorySummary {
    pub count: usize,
    pub size: u64,
}

/// `build_plan` 返回值（对齐 `backend/api.py::build_plan`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BuildPlanResponse {
    pub plan: Vec<PlanRow>,
    pub summary: BTreeMap<String, PlanCategorySummary>,
}

/// `undo_batch` 返回值（对齐 `backend/core/executor.py::undo`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct UndoBatchResponse {
    pub batch_id: String,
    pub undone: usize,
    pub failed: usize,
    pub skipped: usize,
    pub recycle_bin: usize,
}

/// `redo_batch` 返回值（对齐 `backend/core/executor.py::redo`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RedoBatchResponse {
    pub batch_id: String,
    pub redone: usize,
    pub failed: usize,
}

/// `list_empty_dirs` 返回值（对齐 `backend/api.py::list_empty_dirs`）。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EmptyDirsResponse {
    pub dirs: Vec<String>,
}

// ---------------------------------------------------------------------------
// 1. 批量重命名：rename_files
// ---------------------------------------------------------------------------

/// 批量重命名（改文件名，目录不变）。
///
/// - 支持仅大小写改名（如 `readme.md` -> `README.md` 不触发序号冲突）；
/// - 真实命名冲突自动追加 ` (1)` / ` (2)`... 绝不覆盖；
/// - 拒绝包含路径分隔符或 `.`/`..` 的非法文件名；
/// - 成功项记录 `operations(action="rename")` 并写入 `sync_outbox(PathMoved)`。
pub fn rename_files(rows: &[RenameRow], user_repo: Option<&UserRepo>) -> BatchOpResponse {
    let batch_id = new_batch_id();
    let mut results = Vec::new();

    for row in rows {
        let new_name = row.new_name.trim();
        let abs_src = match to_abs_clean(&row.src) {
            Ok(p) => p,
            Err(e) => {
                results.push(FileOpResult {
                    src: row.src.clone(),
                    dst: None,
                    ok: false,
                    error: Some(e.to_string()),
                });
                continue;
            }
        };
        let src_str = abs_src.to_string_lossy().into_owned();
        let old_name = abs_src
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();

        if new_name.is_empty() || old_name == new_name {
            continue;
        }
        if !is_safe_file_name(new_name) {
            results.push(FileOpResult {
                src: src_str,
                dst: None,
                ok: false,
                error: Some("目标文件名非法（不得包含路径分隔符或特殊保留字符）".into()),
            });
            continue;
        }
        if fs::symlink_metadata(&abs_src).is_err() {
            results.push(FileOpResult {
                src: src_str,
                dst: None,
                ok: false,
                error: Some("源文件不存在".into()),
            });
            continue;
        }

        let Some(parent) = abs_src.parent() else {
            results.push(FileOpResult {
                src: src_str,
                dst: None,
                ok: false,
                error: Some("无法解析源路径父目录".into()),
            });
            continue;
        };

        let raw_dst = parent.join(new_name);
        let dst_path = if old_name.eq_ignore_ascii_case(new_name) {
            raw_dst
        } else {
            match unique_path(&raw_dst, None) {
                Some(p) => p,
                None => {
                    results.push(FileOpResult {
                        src: src_str,
                        dst: None,
                        ok: false,
                        error: Some("目标路径冲突序号已耗尽".into()),
                    });
                    continue;
                }
            }
        };

        match fs::rename(&abs_src, &dst_path) {
            Ok(()) => {
                let dst_str = dst_path.to_string_lossy().into_owned();
                if let Some(repo) = user_repo {
                    if let Err(e) = repo.log_operation(&batch_id, "rename", &src_str, &dst_str) {
                        warn!(src = %src_str, dst = %dst_str, error = %e, "rename_files log_operation 失败");
                    }
                    if let Err(e) = repo.enqueue_outbox(OutboxKind::PathMoved, &src_str, &dst_str) {
                        warn!(src = %src_str, dst = %dst_str, error = %e, "rename_files enqueue_outbox 失败");
                    }
                }
                results.push(FileOpResult {
                    src: src_str,
                    dst: Some(dst_str),
                    ok: true,
                    error: None,
                });
            }
            Err(e) => {
                results.push(FileOpResult {
                    src: src_str,
                    dst: Some(dst_path.to_string_lossy().into_owned()),
                    ok: false,
                    error: Some(e.to_string()),
                });
            }
        }
    }

    BatchOpResponse { batch_id, results }
}

fn is_safe_file_name(name: &str) -> bool {
    if name.is_empty() || name == "." || name == ".." {
        return false;
    }
    !name.chars().any(|c| matches!(c, '/' | '\\' | '\0' | ':'))
}

// ---------------------------------------------------------------------------
// 2. 批量移动 / 复制：transfer_files
// ---------------------------------------------------------------------------

/// 批量移动或复制文件/目录到目标目录 `dest`。
///
/// - `mode`: `"move"` 或 `"copy"`；
/// - 冲突自动追加 ` (1)` / ` (2)`... 绝不覆盖；
/// - 跨盘移动自动 `copy + remove` 兜底；
/// - `move` 写入 `operations("move")` + `sync_outbox(PathMoved)`；
/// - `copy` 写入 `operations("copy")`（供审计、不触发 `PathMoved`、不可撤销）。
pub fn transfer_files<P: AsRef<Path>>(
    paths: &[P],
    dest: impl AsRef<Path>,
    mode: &str,
    user_repo: Option<&UserRepo>,
) -> TransferFilesResponse {
    if paths.is_empty() {
        return TransferFilesResponse {
            ok: false,
            error: Some("未选择文件".into()),
            batch_id: None,
            results: Vec::new(),
        };
    }
    let Some(transfer_mode) = TransferMode::parse(mode) else {
        return TransferFilesResponse {
            ok: false,
            error: Some("无效操作类型".into()),
            batch_id: None,
            results: Vec::new(),
        };
    };
    let dest_abs = match to_abs_clean(dest.as_ref()) {
        Ok(p) if p.is_dir() => p,
        _ => {
            return TransferFilesResponse {
                ok: false,
                error: Some("目标目录无效".into()),
                batch_id: None,
                results: Vec::new(),
            };
        }
    };

    let batch_id = new_batch_id();
    let mut results = Vec::with_capacity(paths.len());

    for raw in paths {
        let abs_src = match to_abs_clean(raw.as_ref()) {
            Ok(p) => p,
            Err(e) => {
                results.push(FileOpResult {
                    src: raw.as_ref().to_string_lossy().into_owned(),
                    dst: None,
                    ok: false,
                    error: Some(e.to_string()),
                });
                continue;
            }
        };
        let src_str = abs_src.to_string_lossy().into_owned();

        let meta = match fs::symlink_metadata(&abs_src) {
            Ok(m) => m,
            Err(_) => {
                results.push(FileOpResult {
                    src: src_str,
                    dst: None,
                    ok: false,
                    error: Some("源文件不存在".into()),
                });
                continue;
            }
        };
        let was_dir = meta.is_dir();

        if was_dir && is_same_or_descendant(&dest_abs, &abs_src) {
            results.push(FileOpResult {
                src: src_str,
                dst: None,
                ok: false,
                error: Some("不能把目录移动或复制进它自己的子目录".into()),
            });
            continue;
        }

        let Some(base_name) = abs_src.file_name() else {
            results.push(FileOpResult {
                src: src_str,
                dst: None,
                ok: false,
                error: Some("无法提取源文件名称".into()),
            });
            continue;
        };

        let raw_dst = dest_abs.join(base_name);
        if same_win_path(&abs_src, &raw_dst) {
            results.push(FileOpResult {
                src: src_str,
                dst: Some(raw_dst.to_string_lossy().into_owned()),
                ok: false,
                error: Some("源与目标在同一位置".into()),
            });
            continue;
        }

        let Some(final_dst) = unique_path(&raw_dst, None) else {
            results.push(FileOpResult {
                src: src_str,
                dst: None,
                ok: false,
                error: Some("目标路径冲突序号已耗尽".into()),
            });
            continue;
        };
        let dst_str = final_dst.to_string_lossy().into_owned();

        let io_res = match transfer_mode {
            TransferMode::Copy => {
                if was_dir {
                    copy_dir_recursive(&abs_src, &final_dst)
                } else {
                    fs::copy(&abs_src, &final_dst).map(|_| ())
                }
            }
            TransferMode::Move => move_path(&abs_src, &final_dst),
        };

        match io_res {
            Ok(()) => {
                if let Some(repo) = user_repo {
                    match transfer_mode {
                        TransferMode::Copy => {
                            if let Err(e) =
                                repo.log_operation(&batch_id, "copy", &src_str, &dst_str)
                            {
                                warn!(src = %src_str, dst = %dst_str, error = %e, "transfer_files(copy) log_operation 失败");
                            }
                        }
                        TransferMode::Move => {
                            if let Err(e) =
                                repo.log_operation(&batch_id, "move", &src_str, &dst_str)
                            {
                                warn!(src = %src_str, dst = %dst_str, error = %e, "transfer_files(move) log_operation 失败");
                            }
                            if let Err(e) =
                                repo.enqueue_outbox(OutboxKind::PathMoved, &src_str, &dst_str)
                            {
                                warn!(src = %src_str, dst = %dst_str, error = %e, "transfer_files(move) enqueue_outbox 失败");
                            }
                        }
                    }
                }
                results.push(FileOpResult {
                    src: src_str,
                    dst: Some(dst_str),
                    ok: true,
                    error: None,
                });
            }
            Err(e) => {
                results.push(FileOpResult {
                    src: src_str,
                    dst: Some(dst_str),
                    ok: false,
                    error: Some(e.to_string()),
                });
            }
        }
    }

    TransferFilesResponse {
        ok: true,
        error: None,
        batch_id: Some(batch_id),
        results,
    }
}

// ---------------------------------------------------------------------------
// 3. 整理计划、执行、撤销与重做：build_plan / execute_plan / undo_batch / redo_batch
// ---------------------------------------------------------------------------

/// 内置扩展名分类规则（与 `backend/core/rules.py::BUILTIN_RULES` 完全对齐）。
pub fn classify_by_builtin_ext(ext: &str) -> Option<(&'static str, &'static str)> {
    let e = ext.trim().trim_start_matches('.').to_ascii_lowercase();
    let hit = match e.as_str() {
        // 文档
        "pdf" => ("文档", "PDF"),
        "doc" | "docx" | "wps" | "pages" => ("文档", "Word"),
        "txt" | "rtf" => ("文档", "文本"),
        "md" | "markdown" => ("文档", "Markdown"),
        "ppt" | "pptx" => ("文档", "PPT"),
        "xls" | "xlsx" | "et" => ("文档", "Excel"),
        "epub" | "mobi" | "azw3" => ("文档", "电子书"),
        "one" => ("文档", "笔记"),
        "xmind" => ("文档", "思维导图"),
        // 图片
        "jpg" | "jpeg" | "png" | "gif" | "bmp" | "webp" | "heic" | "heif" | "tif" | "tiff"
        | "svg" | "ico" | "psd" | "raw" => ("图片", ""),
        // 视频
        "mp4" | "avi" | "mkv" | "mov" | "wmv" | "flv" | "webm" | "m4v" | "rmvb" => ("视频", ""),
        // 音频
        "mp3" | "wav" | "flac" | "aac" | "ogg" | "wma" | "m4a" | "ape" => ("音频", ""),
        // 压缩包
        "zip" | "rar" | "7z" | "tar" | "gz" | "bz2" | "xz" | "iso" => ("压缩包", ""),
        // 安装包
        "exe" | "msi" | "apk" | "dmg" | "appx" | "whl" => ("安装包", ""),
        // 代码（注：`ts` 在 Python 字典中后定义覆盖为 TypeScript）
        "py" | "ipynb" => ("代码", "Python"),
        "js" | "jsx" => ("代码", "JavaScript"),
        "ts" | "tsx" => ("代码", "TypeScript"),
        "java" | "kt" => ("代码", "Java"),
        "c" | "h" | "cpp" | "hpp" => ("代码", "C-C++"),
        "cs" => ("代码", "C#"),
        "go" => ("代码", "Go"),
        "rs" => ("代码", "Rust"),
        "rb" => ("代码", "Ruby"),
        "php" => ("代码", "PHP"),
        "swift" => ("代码", "Swift"),
        "sh" | "bat" | "ps1" => ("代码", "Shell"),
        "html" | "htm" | "css" | "scss" | "vue" => ("代码", "Web"),
        // 数据
        "json" | "xml" | "yaml" | "yml" | "sql" | "db" | "sqlite" | "sqlite3" | "parquet"
        | "ndjson" => ("数据", ""),
        "log" => ("数据", "日志"),
        "ini" | "cfg" | "conf" | "toml" => ("数据", "配置"),
        // 快捷方式
        "lnk" | "url" => ("其他", "快捷方式"),
        // 字体
        "ttf" | "otf" | "woff" | "woff2" | "eot" => ("字体", ""),
        _ => return None,
    };
    Some(hit)
}

/// 生成整理计划（预览数据）及按类别汇总统计（对齐 `backend/core/planner.py`）。
///
/// 分类优先级：`category_map` 显式覆盖 > `ai_category` > `custom_rules` > 内置规则 > `"其他"`。
pub fn build_plan(
    files: &[PlanFileInput],
    target_root: impl AsRef<Path>,
    category_map: Option<&HashMap<String, (String, String)>>,
    images_by_year: bool,
    custom_rules: &[CustomRule],
) -> BuildPlanResponse {
    let root = target_root.as_ref();
    let mut custom_map: HashMap<String, (String, String)> = HashMap::new();
    for r in custom_rules {
        if r.enabled == 0 {
            continue;
        }
        let pat = r.pattern.trim().trim_start_matches('.').to_ascii_lowercase();
        if !pat.is_empty() {
            custom_map.insert(pat, (r.category.clone(), r.sub.clone()));
        }
    }

    let mut reserved: HashSet<String> = HashSet::new();
    let mut plan = Vec::with_capacity(files.len());

    for fi in files {
        let src = &fi.path;
        let ext = if fi.ext.is_empty() {
            Path::new(&fi.name)
                .extension()
                .map(|e| e.to_string_lossy().to_ascii_lowercase())
                .unwrap_or_default()
        } else {
            fi.ext.trim().trim_start_matches('.').to_ascii_lowercase()
        };

        let (cat, mut sub) = if let Some((c, s)) = category_map.and_then(|m| m.get(src)) {
            (c.clone(), s.clone())
        } else if let Some(ai_cat) = fi.ai_category.as_deref().filter(|s| !s.trim().is_empty()) {
            (ai_cat.trim().to_string(), String::new())
        } else if let Some((c, s)) = custom_map.get(&ext) {
            (c.clone(), s.clone())
        } else if let Some((c, s)) = classify_by_builtin_ext(&ext) {
            (c.to_string(), s.to_string())
        } else {
            ("其他".to_string(), String::new())
        };

        if cat == "图片" && images_by_year && sub.is_empty() {
            sub = image_year_subdir(Path::new(src));
        }

        let mut dst_buf = PathBuf::from(root);
        dst_buf.push(&cat);
        if !sub.is_empty() {
            dst_buf.push(&sub);
        }
        dst_buf.push(&fi.name);

        if same_win_path(Path::new(src), &dst_buf) {
            plan.push(PlanRow {
                src: src.clone(),
                dst: dst_buf.to_string_lossy().into_owned(),
                category: cat,
                sub,
                action: "skip".into(),
                size: fi.size,
            });
            continue;
        }

        if let Ok(meta) = fs::metadata(&dst_buf) {
            if meta.is_file() && meta.len() == fi.size {
                plan.push(PlanRow {
                    src: src.clone(),
                    dst: dst_buf.to_string_lossy().into_owned(),
                    category: cat,
                    sub,
                    action: "skip".into(),
                    size: fi.size,
                });
                continue;
            }
        }

        match unique_path(&dst_buf, Some(&reserved)) {
            Some(unique_dst) => {
                reserved.insert(normcase_path(&unique_dst));
                plan.push(PlanRow {
                    src: src.clone(),
                    dst: unique_dst.to_string_lossy().into_owned(),
                    category: cat,
                    sub,
                    action: "move".into(),
                    size: fi.size,
                });
            }
            None => {
                plan.push(PlanRow {
                    src: src.clone(),
                    dst: String::new(),
                    category: cat,
                    sub,
                    action: "error".into(),
                    size: fi.size,
                });
            }
        }
    }

    let summary = summarize_plan(&plan);
    BuildPlanResponse { plan, summary }
}

/// 按类别汇总整理计划中待移动（`action == "move"`）的文件数与总体积。
pub fn summarize_plan(plan: &[PlanRow]) -> BTreeMap<String, PlanCategorySummary> {
    let mut out: BTreeMap<String, PlanCategorySummary> = BTreeMap::new();
    for row in plan {
        if row.action != "move" {
            continue;
        }
        let entry = out
            .entry(row.category.clone())
            .or_insert(PlanCategorySummary { count: 0, size: 0 });
        entry.count += 1;
        entry.size = entry.size.saturating_add(row.size);
    }
    out
}

/// 尝试从 JPEG EXIF 提取拍摄年份；读不到则返回 `"未知年份"`（对齐 `backend/core/planner.py`）。
fn image_year_subdir(path: &Path) -> String {
    extract_jpeg_exif_year(path).unwrap_or_else(|| "未知年份".to_string())
}

fn extract_jpeg_exif_year(path: &Path) -> Option<String> {
    let mut f = File::open(path).ok()?;
    let mut buf = vec![0_u8; 65_536];
    let n = f.read(&mut buf).ok()?;
    buf.truncate(n);
    // 仅扫描 JPEG SOI 头，寻找标准 EXIF `YYYY:MM:DD HH:MM:SS` 日期戳
    if buf.len() < 4 || buf[0] != 0xFF || buf[1] != 0xD8 {
        return None;
    }
    // 查找 ASCII 形态 `YYYY:MM:DD HH:MM:SS`（19 字节）
    for win in buf.windows(19) {
        if win[4] == b':'
            && win[7] == b':'
            && win[10] == b' '
            && win[13] == b':'
            && win[16] == b':'
            && win[0..4].iter().all(|b| b.is_ascii_digit())
            && win[5..7].iter().all(|b| b.is_ascii_digit())
            && win[8..10].iter().all(|b| b.is_ascii_digit())
        {
            if let Ok(year) = std::str::from_utf8(&win[0..4]) {
                if let Ok(y_num) = year.parse::<u16>() {
                    if (1970..=2100).contains(&y_num) {
                        return Some(year.to_string());
                    }
                }
            }
        }
    }
    None
}

/// 执行勾选的整理计划行（仅执行 `action == "move"`，单行失败记错但不中断整批）。
pub fn execute_plan(plan_rows: &[PlanRow], user_repo: Option<&UserRepo>) -> BatchOpResponse {
    execute_plan_with_batch_id(plan_rows, user_repo, None)
}

/// 执行勾选的整理计划行，支持指定 `batch_id`。
pub fn execute_plan_with_batch_id(
    plan_rows: &[PlanRow],
    user_repo: Option<&UserRepo>,
    batch_id: Option<&str>,
) -> BatchOpResponse {
    let bid = batch_id
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .unwrap_or_else(new_batch_id);
    let mut results = Vec::new();

    for row in plan_rows {
        if row.action != "move" {
            continue;
        }
        let abs_src = match to_abs_clean(&row.src) {
            Ok(p) => p,
            Err(e) => {
                results.push(FileOpResult {
                    src: row.src.clone(),
                    dst: Some(row.dst.clone()),
                    ok: false,
                    error: Some(e.to_string()),
                });
                continue;
            }
        };
        let abs_dst_raw = match to_abs_clean(&row.dst) {
            Ok(p) => p,
            Err(e) => {
                results.push(FileOpResult {
                    src: abs_src.to_string_lossy().into_owned(),
                    dst: Some(row.dst.clone()),
                    ok: false,
                    error: Some(e.to_string()),
                });
                continue;
            }
        };
        let src_str = abs_src.to_string_lossy().into_owned();

        if fs::symlink_metadata(&abs_src).is_err() {
            results.push(FileOpResult {
                src: src_str,
                dst: Some(abs_dst_raw.to_string_lossy().into_owned()),
                ok: false,
                error: Some("源文件不存在".into()),
            });
            continue;
        }

        let same_case = same_win_path(&abs_src, &abs_dst_raw);
        let final_dst = if abs_dst_raw.exists() && !same_case {
            match unique_path(&abs_dst_raw, None) {
                Some(p) => p,
                None => {
                    results.push(FileOpResult {
                        src: src_str,
                        dst: Some(abs_dst_raw.to_string_lossy().into_owned()),
                        ok: false,
                        error: Some("目标路径冲突序号已耗尽".into()),
                    });
                    continue;
                }
            }
        } else {
            abs_dst_raw
        };

        let io_res = if same_case {
            fs::rename(&abs_src, &final_dst)
        } else {
            move_path(&abs_src, &final_dst)
        };

        let dst_str = final_dst.to_string_lossy().into_owned();
        match io_res {
            Ok(()) => {
                if let Some(repo) = user_repo {
                    if let Err(e) = repo.log_operation(&bid, "move", &src_str, &dst_str) {
                        warn!(src = %src_str, dst = %dst_str, error = %e, "execute_plan log_operation 失败");
                    }
                    if let Err(e) = repo.enqueue_outbox(OutboxKind::PathMoved, &src_str, &dst_str) {
                        warn!(src = %src_str, dst = %dst_str, error = %e, "execute_plan enqueue_outbox 失败");
                    }
                }
                results.push(FileOpResult {
                    src: src_str,
                    dst: Some(dst_str),
                    ok: true,
                    error: None,
                });
            }
            Err(e) => {
                results.push(FileOpResult {
                    src: src_str,
                    dst: Some(dst_str),
                    ok: false,
                    error: Some(e.to_string()),
                });
            }
        }
    }

    BatchOpResponse {
        batch_id: bid,
        results,
    }
}

/// 判断日志中的 `dst` 是否是真实文件系统路径（区别于系统回收站字面量 `"回收站"`）。
fn looks_like_path(dst: &str) -> bool {
    dst.contains('\\') || dst.contains('/') || dst.contains(':')
}

/// 判断该操作是否可由应用安全撤销/重做（完全对齐 `backend/core/executor.py::_restorable`）：
/// - `move` / `rename` 两端均为真实路径，可安全回滚；
/// - `trash` 仅当 `dst` 是真实隔离区路径（如 `dedupe_cleanup`）时可回滚，系统回收站不可回滚；
/// - `copy` 永不回滚（撤销副本等于删文件，属破坏性操作）。
fn is_restorable(action: &str, dst: &str) -> bool {
    match action {
        "move" | "rename" => true,
        "trash" => looks_like_path(dst),
        _ => false,
    }
}

/// 按日志逆序（`id DESC`）撤销一个批次的可逆操作，并写入 `sync_outbox(PathMoved)`。
///
/// 不可逆项如实计数：`copy` 计入 `skipped`，进系统回收站的 `trash` 计入 `recycle_bin`。
pub fn undo_batch(batch_id: &str, user_repo: &UserRepo) -> UndoBatchResponse {
    let mut ops = match user_repo.list_operations(Some(batch_id), 100_000) {
        Ok(rows) => rows,
        Err(e) => {
            warn!(batch_id, error = %e, "undo_batch 读取 operations 失败");
            return UndoBatchResponse {
                batch_id: batch_id.to_string(),
                undone: 0,
                failed: 0,
                skipped: 0,
                recycle_bin: 0,
            };
        }
    };
    // 严格按 id 降序（先撤最后执行的操作，确保链式移动不冲突）
    ops.sort_by_key(|a| std::cmp::Reverse(a.id));

    let mut undone = 0_usize;
    let mut failed = 0_usize;
    let mut skipped = 0_usize;
    let mut recycle_bin = 0_usize;

    for op in ops {
        if !is_restorable(&op.action, &op.dst) {
            if op.action == "trash" {
                recycle_bin += 1;
            } else {
                skipped += 1;
            }
            continue;
        }

        let src_path = Path::new(&op.src);
        let dst_path = Path::new(&op.dst);
        if fs::symlink_metadata(dst_path).is_err() {
            failed += 1;
            continue;
        }

        let same_case = same_win_path(dst_path, src_path);
        let final_src = if src_path.exists() && !same_case {
            match unique_path(src_path, None) {
                Some(p) => p,
                None => {
                    failed += 1;
                    continue;
                }
            }
        } else {
            src_path.to_path_buf()
        };

        let io_res = if same_case {
            fs::rename(dst_path, &final_src)
        } else {
            move_path(dst_path, &final_src)
        };

        match io_res {
            Ok(()) => {
                let final_src_str = final_src.to_string_lossy().into_owned();
                if let Err(e) =
                    user_repo.enqueue_outbox(OutboxKind::PathMoved, &op.dst, &final_src_str)
                {
                    warn!(src = %op.dst, dst = %final_src_str, error = %e, "undo_batch enqueue_outbox 失败");
                }
                undone += 1;
            }
            Err(_) => {
                failed += 1;
            }
        }
    }

    if failed == 0 && undone > 0 {
        if let Err(e) = user_repo.mark_batch_undone(batch_id) {
            warn!(batch_id, error = %e, "undo_batch mark_batch_undone 失败");
        }
    }

    UndoBatchResponse {
        batch_id: batch_id.to_string(),
        undone,
        failed,
        skipped,
        recycle_bin,
    }
}

/// 重做一个已撤销的批次（按 `id ASC` 顺序重新从 `src` 移回 `dst`），并写入 `sync_outbox(PathMoved)`。
pub fn redo_batch(batch_id: &str, user_repo: &UserRepo) -> RedoBatchResponse {
    let all_ops = match user_repo.list_operations(None, 1_000_000) {
        Ok(rows) => rows,
        Err(e) => {
            warn!(batch_id, error = %e, "redo_batch 读取 operations 失败");
            return RedoBatchResponse {
                batch_id: batch_id.to_string(),
                redone: 0,
                failed: 0,
            };
        }
    };

    let mut ops: Vec<_> = all_ops
        .into_iter()
        .filter(|op| op.batch_id == batch_id && op.undone == 1)
        .collect();
    // 严格按 id 升序重放原始执行顺序
    ops.sort_by_key(|op| op.id);

    let mut redone = 0_usize;
    let mut failed = 0_usize;

    for op in ops {
        if !is_restorable(&op.action, &op.dst) {
            continue;
        }
        let src_path = Path::new(&op.src);
        let dst_path = Path::new(&op.dst);
        if fs::symlink_metadata(src_path).is_err() {
            failed += 1;
            continue;
        }

        let same_case = same_win_path(src_path, dst_path);
        let final_dst = if dst_path.exists() && !same_case {
            match unique_path(dst_path, None) {
                Some(p) => p,
                None => {
                    failed += 1;
                    continue;
                }
            }
        } else {
            dst_path.to_path_buf()
        };

        let io_res = if same_case {
            fs::rename(src_path, &final_dst)
        } else {
            move_path(src_path, &final_dst)
        };

        match io_res {
            Ok(()) => {
                let final_dst_str = final_dst.to_string_lossy().into_owned();
                if let Err(e) =
                    user_repo.enqueue_outbox(OutboxKind::PathMoved, &op.src, &final_dst_str)
                {
                    warn!(src = %op.src, dst = %final_dst_str, error = %e, "redo_batch enqueue_outbox 失败");
                }
                redone += 1;
            }
            Err(_) => {
                failed += 1;
            }
        }
    }

    if failed == 0 && redone > 0 {
        if let Err(e) = user_repo.mark_batch_redone(batch_id) {
            warn!(batch_id, error = %e, "redo_batch mark_batch_redone 失败");
        }
    }

    RedoBatchResponse {
        batch_id: batch_id.to_string(),
        redone,
        failed,
    }
}

// ---------------------------------------------------------------------------
// 4. 空目录识别与回收：list_empty_dirs / trash_empty_dirs
// ---------------------------------------------------------------------------

/// 系统/隐藏/工具缓存保护目录名（小写匹配，对齐 `backend/core/scanner.py::SKIP_DIRS` 并加强系统盘防护）。
const PROTECTED_DIR_NAMES: &[&str] = &[
    "$recycle.bin",
    "system volume information",
    "appdata",
    "$windows.~bt",
    "windows.old",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "recovery",
    "perflogs",
    "node_modules",
    ".git",
    ".svn",
    ".hg",
    "__pycache__",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
    ".cache",
    "dist",
    "build",
    "filebutler",
    "xwechat_files",
    "wechat files",
    "tencent files",
    "qq files",
    "wexin files",
    "my games",
    "overwatch",
    "battle.net",
    "ubisoft game launcher",
    "rockstar games",
    "electronic arts",
    "stardewvalley",
    "mods",
    "nvidia",
    "intelgraphicsprofiles",
    "amd",
];

/// 判断目录名或元数据是否属于受保护的系统/隐藏目录。
pub fn is_protected_dir(path: &Path, meta: Option<&fs::Metadata>) -> bool {
    if let Some(m) = meta {
        if is_reparse_point(m) || is_hidden_or_system_attr(m) {
            return true;
        }
    }
    let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
        // 根目录（如 C:\）一律保护
        return true;
    };
    if name.starts_with('.') {
        return true;
    }
    let lower = name.to_ascii_lowercase();
    PROTECTED_DIR_NAMES.contains(&lower.as_str())
}

/// 自底向上扫描 `root` 下的全部空目录（含仅包含空子目录的纯空目录树），
/// 严格排除系统/隐藏/符号链接保护目录，且永不将 `root` 本身纳入结果。
///
/// 返回结果按**自底向上顺序**（最深层子目录排在父目录之前）排列，
/// 可直接传给 [`trash_empty_dirs`] 顺序安全清理整个空目录树。
pub fn list_empty_dirs(root: impl AsRef<Path>) -> EmptyDirsResponse {
    let Ok(abs_root) = to_abs_clean(root.as_ref()) else {
        return EmptyDirsResponse { dirs: Vec::new() };
    };
    if !abs_root.is_dir() {
        return EmptyDirsResponse { dirs: Vec::new() };
    }

    let mut found: Vec<(usize, String)> = Vec::new();
    let _ = scan_empty_bottom_up(&abs_root, 0, true, &mut found);

    // 深度降序（子目录在前、父目录在后），同深度按字典序稳定排序
    found.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
    EmptyDirsResponse {
        dirs: found.into_iter().map(|(_, p)| p).collect(),
    }
}

/// 后序递归探测空目录；返回 `true` 表示该目录自身及其全部子项均为空且安全可删。
fn scan_empty_bottom_up(
    dir: &Path,
    depth: usize,
    is_root: bool,
    out: &mut Vec<(usize, String)>,
) -> bool {
    let entries = match fs::read_dir(dir) {
        Ok(rd) => rd,
        Err(_) => return false, // 不可读目录按非空保守处理
    };

    let mut all_empty = true;
    for entry_res in entries {
        let Ok(entry) = entry_res else {
            all_empty = false;
            continue;
        };
        let path = entry.path();
        let Ok(meta) = fs::symlink_metadata(&path) else {
            all_empty = false;
            continue;
        };

        // 任何文件、符号链接、隐藏/系统保护目录均使当前父目录视为非空
        if is_reparse_point(&meta) || !meta.is_dir() {
            all_empty = false;
            continue;
        }
        if is_protected_dir(&path, Some(&meta)) {
            all_empty = false;
            continue;
        }

        let child_empty = scan_empty_bottom_up(&path, depth + 1, false, out);
        if !child_empty {
            all_empty = false;
        }
    }

    if all_empty && !is_root {
        out.push((depth, dir.to_string_lossy().into_owned()));
    }
    all_empty
}

/// 将指定空目录送入系统回收站（使用默认 [`Win32TrashExecutor`]），
/// 仅接受真实存在、非受保护且当前确实为空的目录。
pub fn trash_empty_dirs<P: AsRef<Path>>(
    paths: &[P],
    user_repo: Option<&UserRepo>,
) -> TrashFilesResponse {
    trash_empty_dirs_with_executor(paths, user_repo, &Win32TrashExecutor)
}

/// 使用可注入 [`TrashExecutor`] 安全回收空目录，并写入 `operations` 与 `sync_outbox(DirRemoved)`。
pub fn trash_empty_dirs_with_executor<P: AsRef<Path>, E: TrashExecutor>(
    paths: &[P],
    user_repo: Option<&UserRepo>,
    executor: &E,
) -> TrashFilesResponse {
    let batch_id = new_batch_id();
    let mut results = Vec::with_capacity(paths.len());

    for raw in paths {
        let abs = match to_abs_clean(raw.as_ref()) {
            Ok(p) => p,
            Err(e) => {
                results.push(TrashItemResult {
                    path: raw.as_ref().to_string_lossy().into_owned(),
                    ok: false,
                    is_dir: false,
                    error: Some(e.to_string()),
                });
                continue;
            }
        };
        let path_str = abs.to_string_lossy().into_owned();

        let meta = match fs::symlink_metadata(&abs) {
            Ok(m) if m.is_dir() && !is_reparse_point(&m) => m,
            _ => {
                results.push(TrashItemResult {
                    path: path_str,
                    ok: false,
                    is_dir: false,
                    error: Some("目录不存在或非空".into()),
                });
                continue;
            }
        };

        if is_protected_dir(&abs, Some(&meta)) {
            results.push(TrashItemResult {
                path: path_str,
                ok: false,
                is_dir: true,
                error: Some("拒绝删除受保护的系统或隐藏目录".into()),
            });
            continue;
        }

        let is_currently_empty = match fs::read_dir(&abs) {
            Ok(mut rd) => rd.next().is_none(),
            Err(_) => false,
        };
        if !is_currently_empty {
            results.push(TrashItemResult {
                path: path_str,
                ok: false,
                is_dir: true,
                error: Some("目录不存在或非空".into()),
            });
            continue;
        }

        match executor.send_to_recycle_bin(&abs) {
            Ok(()) => {
                if let Some(repo) = user_repo {
                    if let Err(e) =
                        repo.log_operation(&batch_id, "trash", &path_str, "回收站(空目录)")
                    {
                        warn!(path = %path_str, error = %e, "trash_empty_dirs log_operation 失败");
                    }
                    if let Err(e) = repo.enqueue_outbox(OutboxKind::DirRemoved, &path_str, "") {
                        warn!(path = %path_str, error = %e, "trash_empty_dirs enqueue_outbox 失败");
                    }
                }
                results.push(TrashItemResult {
                    path: path_str,
                    ok: true,
                    is_dir: true,
                    error: None,
                });
            }
            Err(e) => {
                results.push(TrashItemResult {
                    path: path_str,
                    ok: false,
                    is_dir: true,
                    error: Some(e.to_string()),
                });
            }
        }
    }

    TrashFilesResponse { batch_id, results }
}
