//! 扩展名分类规则、跳过目录/临时文件判定与路径规范化辅助。
//!
//! 规则体系严格对齐 `backend/core/rules.py` 与 `backend/core/scanner.py`。

use std::collections::HashMap;
use std::path::Path;

use fb_storage::CustomRule;
use pinyin::ToPinyin;

/// 默认一级文件类别体系。
pub const CATEGORIES: &[&str] = &[
    "文档", "图片", "视频", "音频", "压缩包", "安装包", "代码", "数据", "字体", "其他",
];

/// 图片扩展名集合（用于 `is_image` 过滤与照片时间标记）。
pub const IMAGE_EXTS: &[&str] = &[
    "jpg", "jpeg", "png", "gif", "bmp", "webp", "heic", "heif", "tif", "tiff", "ico", "svg",
];

/// AI 语义层默认文档扩展名集合（供 `scope_counts` 复用）。
pub const DEFAULT_DOC_EXTS: &[&str] = &[
    "pdf", "docx", "pptx", "xlsx", "md", "markdown", "txt", "csv", "eml", "log", "ini", "cfg",
    "conf", "tsv", "json", "xml", "yaml", "yml", "toml", "py", "js", "ts", "jsx", "tsx", "html",
    "htm", "css", "scss", "java", "c", "h", "cpp", "hpp", "cs", "go", "rs", "rb", "php", "swift",
    "sh", "bat", "ps1", "sql", "vue",
];

/// 跳过的目录名（小写，Windows 系统目录、隐藏/缓存目录、高频噪音目录）。
pub const SKIP_DIR_NAMES: &[&str] = &[
    "$recycle.bin",
    "system volume information",
    "appdata",
    "$windows.~bt",
    "windows.old",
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

const TEMP_EXTS: &[&str] = &[
    "crdownload",
    "part",
    "tmp",
    "partial",
    "download",
    "opdownload",
];

const TEMP_PREFIXES: &[&str] = &["~$", ".~", "tmp_", "._"];
const TEMP_SUFFIXES: &[&str] = &[".tmp", ".bak~"];

const WIN_RESERVED_NAMES: &[&str] = &[
    "con", "prn", "aux", "nul", "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8",
    "com9", "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
];

/// 内置扩展名 → `(类别, 子目录)` 映射。
pub fn builtin_rule_for_ext(ext: &str) -> Option<(&'static str, &'static str)> {
    let e = ext.trim_start_matches('.');
    match e.to_ascii_lowercase().as_str() {
        // 文档
        "pdf" => Some(("文档", "PDF")),
        "doc" | "docx" | "wps" | "pages" => Some(("文档", "Word")),
        "txt" | "rtf" => Some(("文档", "文本")),
        "md" | "markdown" => Some(("文档", "Markdown")),
        "ppt" | "pptx" => Some(("文档", "PPT")),
        "xls" | "xlsx" | "et" => Some(("文档", "Excel")),
        "epub" | "mobi" | "azw3" => Some(("文档", "电子书")),
        "one" => Some(("文档", "笔记")),
        "xmind" => Some(("文档", "思维导图")),
        // 图片
        "jpg" | "jpeg" | "png" | "gif" | "bmp" | "webp" | "heic" | "heif" | "tif" | "tiff"
        | "svg" | "ico" | "psd" | "raw" => Some(("图片", "")),
        // 视频（注意 `.ts` 与 Python rules.py 最终 dict 一致，归入代码 TypeScript）
        "mp4" | "avi" | "mkv" | "mov" | "wmv" | "flv" | "webm" | "m4v" | "rmvb" => {
            Some(("视频", ""))
        }
        // 音频
        "mp3" | "wav" | "flac" | "aac" | "ogg" | "wma" | "m4a" | "ape" => Some(("音频", "")),
        // 压缩包
        "zip" | "rar" | "7z" | "tar" | "gz" | "bz2" | "xz" | "iso" => Some(("压缩包", "")),
        // 安装包
        "exe" | "msi" | "msix" | "apk" | "dmg" | "appx" | "whl" => Some(("安装包", "")),
        // 代码
        "py" | "ipynb" => Some(("代码", "Python")),
        "js" | "jsx" => Some(("代码", "JavaScript")),
        "ts" | "tsx" => Some(("代码", "TypeScript")),
        "java" | "kt" => Some(("代码", "Java")),
        "c" | "h" | "cpp" | "hpp" => Some(("代码", "C-C++")),
        "cs" => Some(("代码", "C#")),
        "go" => Some(("代码", "Go")),
        "rs" => Some(("代码", "Rust")),
        "rb" => Some(("代码", "Ruby")),
        "php" => Some(("代码", "PHP")),
        "swift" => Some(("代码", "Swift")),
        "sh" | "bat" | "ps1" => Some(("代码", "Shell")),
        "html" | "htm" | "css" | "scss" | "vue" => Some(("代码", "Web")),
        // 数据
        "json" | "xml" | "yaml" | "yml" | "sql" | "db" | "sqlite" | "sqlite3" | "parquet"
        | "ndjson" | "csv" | "tsv" => Some(("数据", "")),
        "log" => Some(("数据", "日志")),
        "ini" | "cfg" | "conf" | "toml" => Some(("数据", "配置")),
        // 快捷方式
        "lnk" | "url" => Some(("其他", "快捷方式")),
        // 字体
        "ttf" | "otf" | "woff" | "woff2" | "eot" => Some(("字体", "")),
        _ => None,
    }
}

/// 合并内置与用户自定义规则的轻量分类器。
#[derive(Debug, Clone, Default)]
pub struct CategoryClassifier {
    custom: HashMap<String, String>,
}

impl CategoryClassifier {
    pub fn new() -> Self {
        Self::default()
    }

    /// 基于 `user.db` 的自定义规则构建（启用规则优先覆盖内置规则）。
    pub fn from_custom_rules(rules: &[CustomRule]) -> Self {
        let mut custom = HashMap::with_capacity(rules.len());
        for r in rules {
            if r.enabled == 0 {
                continue;
            }
            let key = r.pattern.trim().trim_start_matches('.').to_ascii_lowercase();
            if !key.is_empty() && !r.category.is_empty() {
                custom.insert(key, r.category.clone());
            }
        }
        Self { custom }
    }

    /// 扩展名 → 一级分类名（未命中归入 `"其他"`）。
    pub fn classify_ext(&self, ext: &str) -> String {
        let key = ext.trim_start_matches('.').to_ascii_lowercase();
        if key.is_empty() {
            return "其他".to_string();
        }
        if let Some(cat) = self.custom.get(&key) {
            return cat.clone();
        }
        builtin_rule_for_ext(&key)
            .map(|(cat, _)| cat.to_string())
            .unwrap_or_else(|| "其他".to_string())
    }
}

/// 判断扩展名是否为图片类型。
pub fn is_image_ext(ext: &str) -> bool {
    let e = ext.trim_start_matches('.');
    IMAGE_EXTS.iter().any(|x| x.eq_ignore_ascii_case(e))
}

/// 判断文件名/路径是否为下载临时文件或 Office 锁文件。
pub fn is_temp_file(path_or_name: &str) -> bool {
    let name = Path::new(path_or_name)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or(path_or_name);
    if name.is_empty() {
        return false;
    }
    let ext = extract_ext_lower(name);
    if TEMP_EXTS.iter().any(|&e| e == ext) {
        return true;
    }
    if TEMP_PREFIXES.iter().any(|p| name.starts_with(p)) {
        return true;
    }
    let lower = name.to_ascii_lowercase();
    TEMP_SUFFIXES.iter().any(|s| lower.ends_with(s))
}

/// 判断目录名是否在跳过黑名单内（不区分大小写）。
pub fn is_skip_dir_name(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    SKIP_DIR_NAMES.iter().any(|&d| d == lower)
}

/// 判断文件名是否为 Windows 保留设备名（`CON`、`NUL`、`COM1` 等）。
pub fn is_win_reserved_name(name: &str) -> bool {
    let stem = name.split('.').next().unwrap_or("");
    WIN_RESERVED_NAMES
        .iter()
        .any(|r| r.eq_ignore_ascii_case(stem))
}

/// 判断路径是否为应用自身内部数据文件（SQLite WAL/SHM/Thumbs.db/desktop.ini 或 app_data_dir）。
pub fn is_app_internal_path(path: &Path, app_data_dir: Option<&Path>) -> bool {
    if let Some(name) = path.file_name().and_then(|s| s.to_str()) {
        let lower = name.to_ascii_lowercase();
        if lower.starts_with("filebutler.db")
            || lower.ends_with(".db-shm")
            || lower.ends_with(".db-wal")
            || lower.ends_with(".db-journal")
            || lower == "thumbs.db"
            || lower == "desktop.ini"
        {
            return true;
        }
    }
    if let Some(data_dir) = app_data_dir {
        let norm_data = normalize_path_for_prefix(data_dir);
        let norm_p = normalize_path_for_prefix(path);
        if path_matches_prefix(&norm_p, &norm_data) {
            return true;
        }
    }
    false
}

/// 从文件名提取小写扩展名（不含前导 `.`）。
pub fn extract_ext_lower(name: &str) -> String {
    match name.rfind('.') {
        Some(pos) if pos > 0 && pos + 1 < name.len() => name[pos + 1..].to_ascii_lowercase(),
        _ => String::new(),
    }
}

/// 提取路径的末级父目录名（盘根如 `C:\` 返回空字符串，对齐 `backend/fileindex.py::_parent_name`）。
pub fn parent_name(path: &str) -> String {
    if path.is_empty() {
        return String::new();
    }
    let trimmed = path.trim_end_matches(['\\', '/']);
    let Some(sep) = trimmed.rfind(['\\', '/']) else {
        return String::new();
    };
    let dir = trimmed[..sep].trim_end_matches(['\\', '/']);
    if dir.is_empty() || dir.ends_with(':') {
        return String::new();
    }
    match dir.rfind(['\\', '/']) {
        Some(pos) => dir[pos + 1..].to_string(),
        None => dir.to_string(),
    }
}

/// 提取目录路径自身的末级目录名（小写，盘根如 `C:` / `C:\` 返回空）。
pub fn dir_leaf_name_lower(dir_path: &str) -> String {
    let trimmed = dir_path.trim_end_matches(['\\', '/']);
    if trimmed.is_empty() || trimmed.ends_with(':') {
        return String::new();
    }
    let leaf = match trimmed.rfind(['\\', '/']) {
        Some(pos) => &trimmed[pos + 1..],
        None => trimmed,
    };
    leaf.to_lowercase()
}

/// 规范化路径用于 Windows 大小写不敏感前缀比对（统一反斜杠、去除非盘根尾斜杠、转小写）。
pub fn normalize_path_for_prefix(path: &Path) -> String {
    let raw = path.to_string_lossy();
    normalize_str_for_prefix(&raw)
}

/// 规范化字符串路径用于前缀比对。
pub fn normalize_str_for_prefix(raw: &str) -> String {
    let stripped = raw
        .strip_prefix(r"\\?\UNC\")
        .map(|rest| format!(r"\\{rest}"))
        .or_else(|| raw.strip_prefix(r"\\?\").map(str::to_string))
        .unwrap_or_else(|| raw.to_string());
    let unified = stripped.replace('/', "\\");
    let trimmed = unified.trim_end_matches('\\');
    if trimmed.len() == 2 && trimmed.as_bytes()[1] == b':' {
        trimmed.to_lowercase()
    } else if trimmed.is_empty() && !unified.is_empty() {
        "\\".to_string()
    } else {
        trimmed.to_lowercase()
    }
}

/// 判断规范化后的路径 `norm_path` 是否等于或位于 `norm_prefix` 目录之下（严格段边界）。
pub fn path_matches_prefix(norm_path: &str, norm_prefix: &str) -> bool {
    if norm_prefix.is_empty() {
        return false;
    }
    if norm_path == norm_prefix {
        return true;
    }
    if norm_prefix == "\\" {
        return norm_path.starts_with('\\');
    }
    norm_path.len() > norm_prefix.len()
        && norm_path.starts_with(norm_prefix)
        && norm_path.as_bytes()[norm_prefix.len()] == b'\\'
}

/// 判断文件路径的任意祖先目录名是否命中 `SKIP_DIR_NAMES` 或自定义排除前缀。
pub fn is_path_under_skip_or_exclude(
    path: &Path,
    normalized_excludes: &[String],
    skip_hidden: bool,
) -> bool {
    is_path_under_skip_or_exclude_under_roots(path, &[], normalized_excludes, skip_hidden)
}

/// 相对于监控根目录集合判定路径是否应跳过：
/// - 若 `path` 位于某个 `normalized_roots` 之下，仅检查**该最长匹配根目录以下**的相对父目录段
///   是否命中 `SKIP_DIR_NAMES` 或隐藏目录（`.` 开头），避免误杀位于 `AppData` 或临时 `.tmp*`
///   祖先路径下的显式监控根；
/// - `normalized_excludes` 始终按完整绝对路径前缀匹配。
pub fn is_path_under_skip_or_exclude_under_roots(
    path: &Path,
    normalized_roots: &[String],
    normalized_excludes: &[String],
    skip_hidden: bool,
) -> bool {
    let norm_full = normalize_path_for_prefix(path);

    if !normalized_excludes.is_empty()
        && normalized_excludes
            .iter()
            .any(|ex| path_matches_prefix(&norm_full, ex))
    {
        return true;
    }

    // 找出最长匹配的监控根目录前缀
    let best_root_len = normalized_roots
        .iter()
        .filter(|rn| path_matches_prefix(&norm_full, rn))
        .map(String::len)
        .max();

    let dir_slice = match norm_full.rfind('\\') {
        Some(sep) => &norm_full[..sep],
        None => "",
    };

    let rel_dirs = match best_root_len {
        Some(rlen) if dir_slice.len() > rlen => dir_slice[rlen..].trim_start_matches('\\'),
        Some(_) => "", // 文件直接位于监控根目录下，无相对子目录
        None => dir_slice,
    };

    for seg in rel_dirs.split('\\') {
        if seg.is_empty() || seg.ends_with(':') {
            continue;
        }
        if is_skip_dir_name(seg) {
            return true;
        }
        if skip_hidden && seg.starts_with('.') {
            return true;
        }
    }
    false
}

/// 判断文本是否包含可转拼音的汉字（用于快速预判或拼音索引优化）。
pub fn contains_han_pinyin(text: &str) -> bool {
    !text.is_ascii() && text.chars().any(|c| c.to_pinyin().is_some())
}

/// 将目录路径转为 SQLite `LIKE ... ESCAPE '\'` 前缀模式（严格带尾斜杠，防 `D:\foo` 误伤 `D:\foobar`）。
pub fn like_dir_prefix(dir_path: &str) -> String {
    let trimmed = dir_path.replace('/', "\\");
    let base = format!("{}\\", trimmed.trim_end_matches('\\'));
    let mut escaped = String::with_capacity(base.len() + 8);
    for ch in base.chars() {
        match ch {
            '\\' => escaped.push_str(r"\\"),
            '%' => escaped.push_str(r"\%"),
            '_' => escaped.push_str(r"\_"),
            other => escaped.push(other),
        }
    }
    escaped.push('%');
    escaped
}
