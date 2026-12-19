//! 图片缩略图生成器、磁盘哈希缓存（LRU 淘汰）与 Tauri 自定义协议 `fbthumb://`。
//!
//! - 等比缩放至长边 ≤ 320px，JPEG 编码并按 `sha256(normalized_path|mtime)` 原子写入缓存目录；
//! - 支持可配置 MB 上限（默认 512MB，范围 64~4096MB）及 LRU 自动/手动清理；
//! - 注册 `fbthumb` 自定义协议，拦截 `/thumb?p=...`（及 `/preview?p=...`）并进行严格路径安全校验。

use std::fs::{self, File};
use std::io::Cursor;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use image::codecs::jpeg::JpegEncoder;
use image::imageops::FilterType;
use percent_encoding::percent_decode_str;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tauri::http::{header, Request, Response, StatusCode};
use url::Url;

/// 缩略图长边上限（像素）。
pub const THUMB_MAX_EDGE: u32 = 320;
/// 默认缩略图缓存上限（MB）。
pub const DEFAULT_CACHE_MAX_MB: u64 = 512;
/// 允许配置的缓存最小/最大 MB 范围（与 `backend/thumbserver.py` 对齐）。
pub const MIN_CACHE_MAX_MB: u64 = 64;
pub const MAX_CACHE_MAX_MB: u64 = 4096;
/// 缩略图 JPEG 压缩质量。
const THUMB_JPEG_QUALITY: u8 = 80;
/// 命中缓存超 24 小时才刷新 mtime，降低磁盘写放大。
const LRU_TOUCH_INTERVAL_SECS: u64 = 86_400;
/// 每生成 N 张缩略图触发一次后台阈值检查。
const CLEANUP_EVERY_N: u64 = 200;

/// 支持缩略图生成的图片扩展名（由 `image` crate 支持解码）。
pub const THUMB_IMAGE_EXTS: &[&str] = &[
    "jpg", "jpeg", "png", "webp", "gif", "bmp", "ico", "tif", "tiff",
];

/// 自定义协议在 Windows WebView2 下对应的基准 URL（前端拼接 `${base}/thumb?p=...`）。
pub fn thumb_protocol_base_url() -> &'static str {
    #[cfg(windows)]
    {
        "http://fbthumb.localhost"
    }
    #[cfg(not(windows))]
    {
        "fbthumb://localhost"
    }
}

/// 缩略图缓存统计快照（对齐 `Settings.vue` 字段名：`bytes`, `count`, `limit_mb`）。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ThumbCacheStats {
    pub bytes: u64,
    pub count: usize,
    pub limit_mb: u64,
}

/// 缩略图服务（线程安全，可作为 Tauri Managed State 共享）。
#[derive(Clone)]
pub struct ThumbService {
    inner: Arc<ThumbServiceInner>,
}

struct ThumbServiceInner {
    cache_dir: RwLock<PathBuf>,
    max_mb: AtomicU64,
    generated_counter: AtomicU64,
    cleanup_lock: Mutex<()>,
    /// 允许访问的根目录白名单；为空时不限制根目录（仍严格拒绝路径遍历、UNC/设备路径与非图片文件）。
    allowed_roots: RwLock<Vec<PathBuf>>,
}

impl ThumbService {
    /// 以指定缓存目录和默认 512MB 上限创建缩略图服务。
    pub fn new(cache_dir: PathBuf) -> Self {
        Self::with_limit_mb(cache_dir, DEFAULT_CACHE_MAX_MB)
    }

    /// 以指定缓存目录和自定义 MB 上限创建缩略图服务。
    pub fn with_limit_mb(cache_dir: PathBuf, max_mb: u64) -> Self {
        let clamped = max_mb.clamp(MIN_CACHE_MAX_MB, MAX_CACHE_MAX_MB);
        Self {
            inner: Arc::new(ThumbServiceInner {
                cache_dir: RwLock::new(cache_dir),
                max_mb: AtomicU64::new(clamped),
                generated_counter: AtomicU64::new(0),
                cleanup_lock: Mutex::new(()),
                allowed_roots: RwLock::new(Vec::new()),
            }),
        }
    }

    /// 构造默认数据目录下的缩略图缓存服务（不触碰硬编码外部目录）。
    pub fn default_app_service() -> Self {
        let base = std::env::var_os("LOCALAPPDATA")
            .or_else(|| std::env::var_os("APPDATA"))
            .map(PathBuf::from)
            .unwrap_or_else(std::env::temp_dir);
        Self::new(base.join("FileButler").join("thumbs"))
    }

    /// 设置允许访问的监控根目录白名单（供 Phase 3 接入 `fb-storage` 后注入）。
    #[allow(dead_code)]
    pub fn set_allowed_roots(&self, roots: Vec<PathBuf>) {
        if let Ok(mut guard) = self.inner.allowed_roots.write() {
            *guard = roots;
        }
    }

    /// 切换缓存目录（用于数据目录切换场景）。
    #[allow(dead_code)]
    pub fn set_cache_dir(&self, dir: PathBuf) {
        if let Ok(mut guard) = self.inner.cache_dir.write() {
            *guard = dir;
        }
    }

    pub fn cache_dir(&self) -> PathBuf {
        self.inner
            .cache_dir
            .read()
            .map(|g| g.clone())
            .unwrap_or_else(|_| std::env::temp_dir().join("fb_thumbs"))
    }

    pub fn limit_mb(&self) -> u64 {
        self.inner.max_mb.load(Ordering::SeqCst)
    }

    pub fn limit_bytes(&self) -> u64 {
        self.limit_mb().saturating_mul(1024 * 1024)
    }

    /// 校验本地源文件路径安全性。
    pub fn validate_source_path(&self, raw: &str, require_image_ext: bool) -> Result<PathBuf, &'static str> {
        let roots = self
            .inner
            .allowed_roots
            .read()
            .map(|g| g.clone())
            .unwrap_or_default();
        validate_local_path(raw, &roots, require_image_ext)
    }

    /// 为指定源图片生成或命中磁盘缓存缩略图，返回 JPEG 字节内容与缓存文件路径。
    pub fn get_or_generate_thumb(&self, src_path: &Path) -> Result<(Vec<u8>, PathBuf), String> {
        let meta = fs::metadata(src_path).map_err(|e| format!("无法访问源文件: {e}"))?;
        if !meta.is_file() {
            return Err("目标不是常规文件".to_string());
        }
        let mtime_secs = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_secs())
            .unwrap_or(0);

        let cache_dir = self.cache_dir();
        let cache_file = cache_path_for(&cache_dir, src_path, mtime_secs);

        if cache_file.is_file() {
            if let Ok(bytes) = fs::read(&cache_file) {
                touch_if_stale(&cache_file);
                return Ok((bytes, cache_file));
            }
        }

        let jpeg_bytes = render_thumbnail_jpeg(src_path, THUMB_MAX_EDGE)?;

        fs::create_dir_all(&cache_dir).map_err(|e| format!("创建缩略图缓存目录失败: {e}"))?;
        let tmp_path = cache_dir.join(format!(
            "{}.{}.tmp",
            cache_file
                .file_stem()
                .and_then(|s| s.to_str())
                .unwrap_or("thumb"),
            uuid::Uuid::new_v4()
        ));
        fs::write(&tmp_path, &jpeg_bytes).map_err(|e| format!("写入缩略图临时文件失败: {e}"))?;
        if let Err(err) = fs::rename(&tmp_path, &cache_file) {
            // Windows 上并发写入同名目标时若已存在则回退清理临时文件
            let _ = fs::remove_file(&tmp_path);
            if !cache_file.is_file() {
                return Err(format!("落盘缩略图缓存失败: {err}"));
            }
        }

        let n = self.inner.generated_counter.fetch_add(1, Ordering::Relaxed) + 1;
        if n % CLEANUP_EVERY_N == 0 {
            let _ = self.evict_lru_to_limit(self.limit_bytes());
        }

        Ok((jpeg_bytes, cache_file))
    }

    /// 统计缓存目录总字节数、文件数与当前 MB 上限。
    pub fn cache_stats(&self) -> ThumbCacheStats {
        let dir = self.cache_dir();
        let mut total = 0u64;
        let mut count = 0usize;
        if let Ok(entries) = fs::read_dir(&dir) {
            for entry in entries.flatten() {
                let path = entry.path();
                if is_temp_file(&path) {
                    continue;
                }
                if let Ok(md) = entry.metadata() {
                    if md.is_file() {
                        total = total.saturating_add(md.len());
                        count += 1;
                    }
                }
            }
        }
        ThumbCacheStats {
            bytes: total,
            count,
            limit_mb: self.limit_mb(),
        }
    }

    /// 按 LRU（最久未修改优先）清理缓存，直至总大小不超过 `limit_bytes * 0.8`（当 `limit_bytes == 0` 时清空全部）。
    pub fn evict_lru_to_limit(&self, limit_bytes: u64) -> u64 {
        let _guard = match self.inner.cleanup_lock.lock() {
            Ok(g) => g,
            Err(_) => return 0,
        };
        let dir = self.cache_dir();
        let Ok(entries) = fs::read_dir(&dir) else {
            return 0;
        };

        let mut files: Vec<(SystemTime, u64, PathBuf)> = Vec::new();
        let mut total = 0u64;
        for entry in entries.flatten() {
            let path = entry.path();
            if is_temp_file(&path) {
                continue;
            }
            if let Ok(md) = entry.metadata() {
                if md.is_file() {
                    let size = md.len();
                    let mtime = md.modified().unwrap_or(UNIX_EPOCH);
                    total = total.saturating_add(size);
                    files.push((mtime, size, path));
                }
            }
        }

        if total <= limit_bytes && limit_bytes > 0 {
            return 0;
        }
        // 最老的文件排在最前
        files.sort_by_key(|(mtime, _, _)| *mtime);
        let target = if limit_bytes == 0 {
            0
        } else {
            (limit_bytes as f64 * 0.8) as u64
        };

        let mut freed = 0u64;
        for (_, size, path) in files {
            if total <= target {
                break;
            }
            if fs::remove_file(&path).is_ok() {
                total = total.saturating_sub(size);
                freed = freed.saturating_add(size);
            }
        }
        freed
    }

    /// RPC: `thumb_base()`
    pub fn rpc_thumb_base(&self) -> Value {
        json!({ "base": thumb_protocol_base_url() })
    }

    /// RPC: `get_thumb_cache_settings()`
    pub fn rpc_get_settings(&self) -> Value {
        let st = self.cache_stats();
        json!({
            "bytes": st.bytes,
            "count": st.count,
            "limit_mb": st.limit_mb,
        })
    }

    /// RPC: `set_thumb_cache_settings(max_mb)`
    pub fn rpc_set_settings(&self, max_mb_val: Option<&Value>) -> Value {
        let parsed = match max_mb_val {
            Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)),
            Some(Value::String(s)) => s.trim().parse::<i64>().ok(),
            _ => None,
        };
        let Some(raw_mb) = parsed else {
            return json!({ "ok": false, "error": "无效的缓存上限" });
        };
        let clamped = (raw_mb.max(MIN_CACHE_MAX_MB as i64) as u64).min(MAX_CACHE_MAX_MB);
        self.inner.max_mb.store(clamped, Ordering::SeqCst);
        let _ = self.evict_lru_to_limit(self.limit_bytes());
        let st = self.cache_stats();
        json!({
            "ok": true,
            "bytes": st.bytes,
            "count": st.count,
            "limit_mb": st.limit_mb,
        })
    }

    /// RPC: `clear_thumb_cache()`
    pub fn rpc_clear_cache(&self) -> Value {
        let freed = self.evict_lru_to_limit(0);
        let st = self.cache_stats();
        json!({
            "ok": true,
            "freed_bytes": freed,
            "bytes": st.bytes,
            "count": st.count,
            "limit_mb": st.limit_mb,
        })
    }
}

fn is_temp_file(path: &Path) -> bool {
    path.extension()
        .and_then(|s| s.to_str())
        .is_some_and(|e| e.eq_ignore_ascii_case("tmp"))
}

fn touch_if_stale(path: &Path) {
    let Ok(md) = fs::metadata(path) else {
        return;
    };
    let Ok(mtime) = md.modified() else {
        return;
    };
    let now = SystemTime::now();
    if let Ok(elapsed) = now.duration_since(mtime) {
        if elapsed >= Duration::from_secs(LRU_TOUCH_INTERVAL_SECS) {
            if let Ok(f) = File::options().write(true).open(path) {
                let _ = f.set_modified(now);
            }
        }
    }
}

/// 生成缓存文件名：`sha256(normalized_lowercase_path|mtime_secs).jpg`。
pub fn cache_path_for(cache_dir: &Path, src_path: &Path, mtime_secs: u64) -> PathBuf {
    let norm = src_path.to_string_lossy().to_lowercase();
    let mut hasher = Sha256::new();
    hasher.update(format!("{norm}|{mtime_secs}").as_bytes());
    let hex_key = hex::encode(hasher.finalize());
    cache_dir.join(format!("{hex_key}.jpg"))
}

/// 将图片等比缩放到长边 ≤ `max_edge` 并编码为 JPEG 字节。
pub fn render_thumbnail_jpeg(src_path: &Path, max_edge: u32) -> Result<Vec<u8>, String> {
    let img = image::open(src_path).map_err(|e| format!("图片解码失败: {e}"))?;
    let (w, h) = (img.width(), img.height());
    let resized = if w > max_edge || h > max_edge {
        img.resize(max_edge, max_edge, FilterType::Lanczos3)
    } else {
        img
    };
    let rgb = resized.to_rgb8();
    let mut out = Cursor::new(Vec::new());
    let mut encoder = JpegEncoder::new_with_quality(&mut out, THUMB_JPEG_QUALITY);
    encoder
        .encode_image(&rgb)
        .map_err(|e| format!("JPEG 编码失败: {e}"))?;
    Ok(out.into_inner())
}

/// 严格校验 `fbthumb://` 请求携带的本地文件路径安全性。
pub fn validate_local_path(
    raw: &str,
    allowed_roots: &[PathBuf],
    require_image_ext: bool,
) -> Result<PathBuf, &'static str> {
    let s = raw.trim();
    if s.is_empty() {
        return Err("empty path");
    }
    if s.bytes().any(|b| b == 0 || b < 0x20) {
        return Err("control chars in path");
    }
    // 拒绝 UNC / Windows 设备路径（防 SSRF/SMB 凭据泄漏或设备名访问）
    if s.starts_with(r"\\") || s.starts_with("//") {
        return Err("unc or device path denied");
    }

    let path = Path::new(s);
    if !path.is_absolute() {
        return Err("relative path denied");
    }
    for comp in path.components() {
        if matches!(comp, Component::ParentDir) {
            return Err("path traversal denied");
        }
    }

    if require_image_ext {
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if !THUMB_IMAGE_EXTS.contains(&ext.as_str()) {
            return Err("unsupported image extension");
        }
    }

    if !path.is_file() {
        return Err("file not found");
    }

    let canon = fs::canonicalize(path).map_err(|_| "file not found")?;

    if !allowed_roots.is_empty() {
        let norm_target = strip_win_verbatim(&canon).to_lowercase();
        let allowed = allowed_roots.iter().any(|root| {
            let root_canon = fs::canonicalize(root).unwrap_or_else(|_| root.clone());
            let mut norm_root = strip_win_verbatim(&root_canon).to_lowercase();
            while norm_root.ends_with('\\') || norm_root.ends_with('/') {
                norm_root.pop();
            }
            norm_target == norm_root
                || norm_target.starts_with(&format!("{norm_root}\\"))
                || norm_target.starts_with(&format!("{norm_root}/"))
        });
        if !allowed {
            return Err("path outside allowed roots");
        }
    }

    Ok(canon)
}

fn strip_win_verbatim(p: &Path) -> String {
    let s = p.to_string_lossy();
    s.strip_prefix(r"\\?\").unwrap_or(&s).to_string()
}

/// 解析后的 `fbthumb` 协议路由。
#[derive(Debug, PartialEq, Eq)]
pub enum FbThumbRoute {
    Thumb(String),
    Preview(String),
}

/// 解析 `fbthumb://` 或 `http://fbthumb.localhost/...` 请求 URI。
pub fn parse_fbthumb_uri(uri_str: &str) -> Result<FbThumbRoute, &'static str> {
    let normalized = if uri_str.starts_with('/') {
        format!("http://fbthumb.localhost{uri_str}")
    } else {
        uri_str.to_string()
    };
    let parsed = Url::parse(&normalized).map_err(|_| "invalid uri")?;
    let path = parsed.path().trim_end_matches('/');

    let query_p = parsed
        .query_pairs()
        .find(|(k, _)| k == "p" || k == "path")
        .map(|(_, v)| v.into_owned());

    match path {
        "/thumb" => {
            let p = query_p.ok_or("missing path query")?;
            Ok(FbThumbRoute::Thumb(p))
        }
        "/preview" => {
            let p = query_p.ok_or("missing path query")?;
            Ok(FbThumbRoute::Preview(p))
        }
        "" => {
            let p = query_p.ok_or("missing path query")?;
            Ok(FbThumbRoute::Thumb(p))
        }
        other => {
            // 兼容直接 `fbthumb://localhost/<percent-encoded-path>` 格式
            if let Some(p) = query_p {
                Ok(FbThumbRoute::Thumb(p))
            } else {
                let raw_seg = other.trim_start_matches('/');
                let decoded = percent_decode_str(raw_seg)
                    .decode_utf8()
                    .map_err(|_| "invalid utf8 path")?
                    .into_owned();
                Ok(FbThumbRoute::Thumb(decoded))
            }
        }
    }
}

fn preview_mime_for_ext(ext: &str) -> Option<&'static str> {
    match ext {
        "jpg" | "jpeg" => Some("image/jpeg"),
        "png" => Some("image/png"),
        "gif" => Some("image/gif"),
        "bmp" => Some("image/bmp"),
        "webp" => Some("image/webp"),
        "svg" => Some("image/svg+xml"),
        "ico" => Some("image/x-icon"),
        "pdf" => Some("application/pdf"),
        "mp4" | "m4v" => Some("video/mp4"),
        "webm" => Some("video/webm"),
        "mov" => Some("video/quicktime"),
        "mp3" => Some("audio/mpeg"),
        "wav" => Some("audio/wav"),
        "flac" => Some("audio/flac"),
        "ogg" => Some("audio/ogg"),
        "m4a" => Some("audio/mp4"),
        "aac" => Some("audio/aac"),
        _ => None,
    }
}

fn error_response(status: StatusCode, msg: &str) -> Response<Vec<u8>> {
    Response::builder()
        .status(status)
        .header(header::CONTENT_TYPE, "text/plain; charset=utf-8")
        .header("X-Content-Type-Options", "nosniff")
        .body(msg.as_bytes().to_vec())
        .unwrap_or_else(|_| Response::new(Vec::new()))
}

/// 处理 Tauri `fbthumb` 自定义协议请求。
pub fn handle_fbthumb_request(request: &Request<Vec<u8>>, service: &ThumbService) -> Response<Vec<u8>> {
    let uri = request.uri().to_string();
    let route = match parse_fbthumb_uri(&uri) {
        Ok(r) => r,
        Err(reason) => return error_response(StatusCode::BAD_REQUEST, reason),
    };

    match route {
        FbThumbRoute::Thumb(raw_path) => {
            let valid_path = match service.validate_source_path(&raw_path, true) {
                Ok(p) => p,
                Err("file not found") => return error_response(StatusCode::NOT_FOUND, "file not found"),
                Err(reason) => return error_response(StatusCode::FORBIDDEN, reason),
            };
            match service.get_or_generate_thumb(&valid_path) {
                Ok((jpeg, _)) => Response::builder()
                    .status(StatusCode::OK)
                    .header(header::CONTENT_TYPE, "image/jpeg")
                    .header(header::CACHE_CONTROL, "public, max-age=86400")
                    .header("X-Content-Type-Options", "nosniff")
                    .body(jpeg)
                    .unwrap_or_else(|_| error_response(StatusCode::INTERNAL_SERVER_ERROR, "build response failed")),
                Err(_) => error_response(StatusCode::NOT_FOUND, "thumbnail generation failed"),
            }
        }
        FbThumbRoute::Preview(raw_path) => {
            let valid_path = match service.validate_source_path(&raw_path, false) {
                Ok(p) => p,
                Err("file not found") => return error_response(StatusCode::NOT_FOUND, "file not found"),
                Err(reason) => return error_response(StatusCode::FORBIDDEN, reason),
            };
            let ext = valid_path
                .extension()
                .and_then(|e| e.to_str())
                .unwrap_or("")
                .to_ascii_lowercase();
            let Some(mime) = preview_mime_for_ext(&ext) else {
                return error_response(StatusCode::FORBIDDEN, "unsupported preview type");
            };
            let Ok(data) = fs::read(&valid_path) else {
                return error_response(StatusCode::NOT_FOUND, "read preview failed");
            };
            let mut builder = Response::builder()
                .status(StatusCode::OK)
                .header(header::CONTENT_TYPE, mime)
                .header(header::CACHE_CONTROL, "public, max-age=3600")
                .header("X-Content-Type-Options", "nosniff");
            if ext == "svg" {
                builder = builder.header("Content-Security-Policy", "default-src 'none'; sandbox");
            }
            builder
                .body(data)
                .unwrap_or_else(|_| error_response(StatusCode::INTERNAL_SERVER_ERROR, "build response failed"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{Rgb, RgbImage};
    use percent_encoding::{utf8_percent_encode, NON_ALPHANUMERIC};

    fn make_png(path: &Path, w: u32, h: u32) {
        let img = RgbImage::from_fn(w, h, |x, y| {
            Rgb([(x % 255) as u8, (y % 255) as u8, 128])
        });
        img.save(path).expect("save test png");
    }

    #[test]
    fn generates_scaled_jpeg_thumb_and_hits_disk_cache() {
        let td = tempfile::tempdir().unwrap();
        let src = td.path().join("photo_640x480.png");
        make_png(&src, 640, 480);

        let svc = ThumbService::new(td.path().join("thumbs"));
        let (bytes1, cache_file1) = svc.get_or_generate_thumb(&src).expect("generate thumb");
        assert!(cache_file1.is_file());

        let decoded = image::load_from_memory_with_format(&bytes1, image::ImageFormat::Jpeg)
            .expect("valid jpeg");
        assert_eq!(decoded.width(), 320);
        assert_eq!(decoded.height(), 240);

        // 二次请求命中磁盘缓存
        let (bytes2, cache_file2) = svc.get_or_generate_thumb(&src).expect("cache hit");
        assert_eq!(cache_file1, cache_file2);
        assert_eq!(bytes1, bytes2);

        // 小图不应放大
        let small = td.path().join("tiny.png");
        make_png(&small, 100, 60);
        let (small_bytes, _) = svc.get_or_generate_thumb(&small).expect("small thumb");
        let small_dec = image::load_from_memory(&small_bytes).unwrap();
        assert_eq!((small_dec.width(), small_dec.height()), (100, 60));
    }

    #[test]
    fn cache_settings_and_lru_eviction_work() {
        let td = tempfile::tempdir().unwrap();
        let cache_dir = td.path().join("thumbs");
        fs::create_dir_all(&cache_dir).unwrap();

        let svc = ThumbService::new(cache_dir.clone());
        let now = SystemTime::now();

        // 构造 3 个缓存文件，按 mtime 从旧到新排列，各 1000 字节
        let f_old = cache_dir.join("aaa_old.jpg");
        let f_mid = cache_dir.join("bbb_mid.jpg");
        let f_new = cache_dir.join("ccc_new.jpg");
        for (p, age_secs) in [(&f_old, 300u64), (&f_mid, 200u64), (&f_new, 10u64)] {
            fs::write(p, vec![0xABu8; 1000]).unwrap();
            let file = File::options().write(true).open(p).unwrap();
            let _ = file.set_modified(now - Duration::from_secs(age_secs));
        }

        let st0 = svc.cache_stats();
        assert_eq!(st0.count, 3);
        assert_eq!(st0.bytes, 3000);
        assert_eq!(st0.limit_mb, DEFAULT_CACHE_MAX_MB);

        // 限额 2000 字节 -> 目标 1600 字节 -> 应淘汰最旧的 2 个，保留最新的 f_new
        let freed = svc.evict_lru_to_limit(2000);
        assert_eq!(freed, 2000);
        assert!(!f_old.exists());
        assert!(!f_mid.exists());
        assert!(f_new.exists());

        // set_thumb_cache_settings clamp 校验 + 非法输入拒绝
        assert_eq!(svc.rpc_set_settings(Some(&json!("not-a-num")))["ok"], json!(false));
        let set_low = svc.rpc_set_settings(Some(&json!(10)));
        assert_eq!(set_low["ok"], json!(true));
        assert_eq!(set_low["limit_mb"], json!(MIN_CACHE_MAX_MB));

        let set_high = svc.rpc_set_settings(Some(&json!(99999)));
        assert_eq!(set_high["limit_mb"], json!(MAX_CACHE_MAX_MB));

        // clear_thumb_cache 清空剩余缓存
        let cleared = svc.rpc_clear_cache();
        assert_eq!(cleared["ok"], json!(true));
        assert_eq!(cleared["freed_bytes"], json!(1000));
        assert_eq!(cleared["count"], json!(0));
        assert_eq!(cleared["bytes"], json!(0));
    }

    #[test]
    fn fbthumb_protocol_validates_security_and_serves_jpeg() {
        let td = tempfile::tempdir().unwrap();
        let allowed_dir = td.path().join("allowed");
        let outside_dir = td.path().join("outside");
        fs::create_dir_all(&allowed_dir).unwrap();
        fs::create_dir_all(&outside_dir).unwrap();

        let img_ok = allowed_dir.join("测试图片 01.png");
        make_png(&img_ok, 400, 200);
        let img_out = outside_dir.join("secret.png");
        make_png(&img_out, 100, 100);
        let txt_in = allowed_dir.join("config.txt");
        fs::write(&txt_in, b"not an image").unwrap();

        let svc = ThumbService::new(td.path().join("thumbs"));
        svc.set_allowed_roots(vec![allowed_dir.clone()]);

        // 1. 合法白名单中文路径 -> 200 + image/jpeg + Cache-Control
        let enc_ok = utf8_percent_encode(img_ok.to_str().unwrap(), NON_ALPHANUMERIC).to_string();
        let req_ok = Request::builder()
            .uri(format!("http://fbthumb.localhost/thumb?p={enc_ok}"))
            .body(Vec::new())
            .unwrap();
        let resp_ok = handle_fbthumb_request(&req_ok, &svc);
        assert_eq!(resp_ok.status(), StatusCode::OK);
        assert_eq!(resp_ok.headers().get(header::CONTENT_TYPE).unwrap(), "image/jpeg");
        assert!(resp_ok
            .headers()
            .get(header::CACHE_CONTROL)
            .unwrap()
            .to_str()
            .unwrap()
            .contains("max-age="));
        assert!(!resp_ok.body().is_empty());

        // 2. 路径遍历攻击 -> 403
        let traversal = format!(
            "http://fbthumb.localhost/thumb?p={}",
            utf8_percent_encode(r"C:\allowed\..\outside\secret.png", NON_ALPHANUMERIC)
        );
        let req_trav = Request::builder().uri(traversal).body(Vec::new()).unwrap();
        assert_eq!(handle_fbthumb_request(&req_trav, &svc).status(), StatusCode::FORBIDDEN);

        // 3. 白名单外文件 -> 403
        let enc_out = utf8_percent_encode(img_out.to_str().unwrap(), NON_ALPHANUMERIC).to_string();
        let req_out = Request::builder()
            .uri(format!("fbthumb://localhost/thumb?p={enc_out}"))
            .body(Vec::new())
            .unwrap();
        assert_eq!(handle_fbthumb_request(&req_out, &svc).status(), StatusCode::FORBIDDEN);

        // 4. 非图片扩展名 -> 403
        let enc_txt = utf8_percent_encode(txt_in.to_str().unwrap(), NON_ALPHANUMERIC).to_string();
        let req_txt = Request::builder()
            .uri(format!("http://fbthumb.localhost/thumb?p={enc_txt}"))
            .body(Vec::new())
            .unwrap();
        assert_eq!(handle_fbthumb_request(&req_txt, &svc).status(), StatusCode::FORBIDDEN);

        // 5. UNC 路径 -> 403
        let enc_unc = utf8_percent_encode(r"\\evil-server\share\a.png", NON_ALPHANUMERIC).to_string();
        let req_unc = Request::builder()
            .uri(format!("http://fbthumb.localhost/thumb?p={enc_unc}"))
            .body(Vec::new())
            .unwrap();
        assert_eq!(handle_fbthumb_request(&req_unc, &svc).status(), StatusCode::FORBIDDEN);
    }
}
