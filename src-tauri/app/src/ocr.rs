//! Windows 系统内置 WinRT OCR（`Windows::Media::Ocr::OcrEngine`）。
//!
//! 行为对齐 `backend/knowledge/winocr.py`：
//! - 优先简体中文 `zh-Hans-CN`，依次尝试 `zh-Hant-CN` / `zh` / `en-US`，最后回退用户配置文件语言；
//! - 识别结果去除 CJK 字符之间的多余空格，行首尾空白归一化；
//! - 超大图片自动等比缩放到 `OcrEngine::MaxImageDimension` 以内。

use std::io::Cursor;
use std::path::Path;
use std::sync::OnceLock;

use image::imageops::FilterType;
use image::{DynamicImage, ImageFormat};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[cfg(windows)]
use windows::core::HSTRING;
#[cfg(windows)]
use windows::Globalization::Language;
#[cfg(windows)]
use windows::Graphics::Imaging::BitmapDecoder;
#[cfg(windows)]
use windows::Media::Ocr::OcrEngine;
#[cfg(windows)]
use windows::Storage::Streams::{DataWriter, InMemoryRandomAccessStream};
#[cfg(windows)]
use windows::Win32::Foundation::{RPC_E_CHANGED_MODE, S_FALSE, S_OK};
#[cfg(windows)]
use windows::Win32::System::Com::{CoInitializeEx, COINIT_MULTITHREADED};

/// 语言优先级（与 `backend/knowledge/winocr.py` 保持一致）。
const PREFERRED_LANGS: &[&str] = &["zh-Hans-CN", "zh-Hant-CN", "zh", "en-US"];
/// 额外探测展示的语言标签列表。
const EXTRA_PROBE_LANGS: &[&str] = &["ja", "ko", "en-GB", "fr-FR", "de-DE"];
/// 支持的图片扩展名（与 `backend/api.py::_OCR_EXTS` 对齐）。
pub const OCR_SUPPORTED_EXTS: &[&str] = &[
    "jpg", "jpeg", "png", "bmp", "webp", "tif", "tiff", "gif", "heic", "heif",
];

const DEFAULT_MAX_IMAGE_DIM: u32 = 10_000;
const INSTALL_HINT: &str = "请在 系统设置→时间和语言→语言→选项 中添加「光学字符识别」";

/// 缓存的 WinRT OCR 引擎可用性探测快照。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OcrStatus {
    pub available: bool,
    pub reason: String,
    pub hint: String,
    pub languages: Vec<String>,
    #[serde(skip)]
    preferred_lang: Option<String>,
    #[serde(skip)]
    max_dim: u32,
}

static OCR_STATUS_CACHE: OnceLock<OcrStatus> = OnceLock::new();

/// 确保当前线程已初始化 COM/MTA（每个线程至多初始化一次，不在函数返回时提前 CoUninitialize，
/// 避免销毁正在被 WinRT 后台线程池异步回调使用的进程 MTA 导致 0xc0000005）。
#[cfg(windows)]
fn ensure_com_mta() {
    thread_local! {
        static COM_INIT: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
    }
    COM_INIT.with(|cell| {
        if !cell.get() {
            let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
            let _ = (hr == S_OK, hr == S_FALSE, RPC_E_CHANGED_MODE);
            cell.set(true);
        }
    });
}

/// 判断字符是否属于 CJK 统一表意文字基本区或扩展 A 区（对齐 `[\u4e00-\u9fff\u3400-\u4dbf]`）。
#[inline]
fn is_cjk_ideograph(c: char) -> bool {
    matches!(c, '\u{4E00}'..='\u{9FFF}' | '\u{3400}'..='\u{4DBF}')
}

/// 归一化单行 OCR 文本：清理行首尾空白，并去除相邻 CJK 字符之间的多余空格。
///
/// 例如 `"发 票 号 码 2026"` -> `"发票号码 2026"`，
/// 同时保留英文词间空格：`"FileButler OCR Test"` -> `"FileButler OCR Test"`。
pub fn normalize_ocr_line(line: &str) -> String {
    let chars: Vec<char> = line.trim().chars().collect();
    if chars.is_empty() {
        return String::new();
    }

    let mut out = String::with_capacity(line.len());
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if c.is_whitespace() {
            // 扫描连续空白段 [i, j)
            let mut j = i + 1;
            while j < chars.len() && chars[j].is_whitespace() {
                j += 1;
            }
            let prev_is_cjk = out.chars().next_back().is_some_and(is_cjk_ideograph);
            let next_is_cjk = j < chars.len() && is_cjk_ideograph(chars[j]);
            if prev_is_cjk && next_is_cjk {
                // CJK 字符间的空格全部移除
            } else {
                for &ws in &chars[i..j] {
                    out.push(ws);
                }
            }
            i = j;
        } else {
            out.push(c);
            i += 1;
        }
    }
    out
}

/// 归一化多行 OCR 输出文本。
#[allow(dead_code)]
pub fn normalize_ocr_text(text: &str) -> String {
    text.lines()
        .map(normalize_ocr_line)
        .collect::<Vec<_>>()
        .join("\n")
        .trim()
        .to_string()
}

/// 探测系统 WinRT OCR 引擎与可用语言包（首次调用后全局缓存）。
pub fn probe_ocr_status() -> &'static OcrStatus {
    OCR_STATUS_CACHE.get_or_init(probe_ocr_status_uncached)
}

#[cfg(windows)]
fn probe_ocr_status_uncached() -> OcrStatus {
    ensure_com_mta();

    let mut languages = Vec::new();
    for &tag in PREFERRED_LANGS.iter().chain(EXTRA_PROBE_LANGS.iter()) {
        if let Ok(lang) = Language::CreateLanguage(&HSTRING::from(tag)) {
            if OcrEngine::IsLanguageSupported(&lang).unwrap_or(false) {
                languages.push(tag.to_string());
            }
        }
    }

    let mut preferred_lang = None;
    let mut engine: Option<OcrEngine> = None;

    for &tag in PREFERRED_LANGS {
        if let Ok(lang) = Language::CreateLanguage(&HSTRING::from(tag)) {
            if OcrEngine::IsLanguageSupported(&lang).unwrap_or(false) {
                if let Ok(eng) = OcrEngine::TryCreateFromLanguage(&lang) {
                    preferred_lang = Some(tag.to_string());
                    engine = Some(eng);
                    break;
                }
            }
        }
    }

    if engine.is_none() {
        if let Ok(eng) = OcrEngine::TryCreateFromUserProfileLanguages() {
            if let Ok(rl) = eng.RecognizerLanguage() {
                if let Ok(tag) = rl.LanguageTag() {
                    let s = tag.to_string_lossy();
                    if !s.is_empty() && !languages.iter().any(|x| x.eq_ignore_ascii_case(&s)) {
                        languages.push(s.clone());
                    }
                    preferred_lang = Some(s);
                }
            }
            engine = Some(eng);
        }
    }

    if engine.is_none() {
        return OcrStatus {
            available: false,
            reason: "系统缺少 OCR 语言包".to_string(),
            hint: INSTALL_HINT.to_string(),
            languages,
            preferred_lang: None,
            max_dim: DEFAULT_MAX_IMAGE_DIM,
        };
    }

    let max_dim = OcrEngine::MaxImageDimension()
        .ok()
        .filter(|&d| d > 0)
        .unwrap_or(DEFAULT_MAX_IMAGE_DIM);

    OcrStatus {
        available: true,
        reason: String::new(),
        hint: String::new(),
        languages,
        preferred_lang,
        max_dim,
    }
}

#[cfg(not(windows))]
fn probe_ocr_status_uncached() -> OcrStatus {
    OcrStatus {
        available: false,
        reason: "非 Windows 环境不支持 WinRT OCR".to_string(),
        hint: String::new(),
        languages: Vec::new(),
        preferred_lang: None,
        max_dim: DEFAULT_MAX_IMAGE_DIM,
    }
}

/// 创建 WinRT OcrEngine 实例（遵循 zh-Hans-CN 优先，回退用户配置文件语言）。
#[cfg(windows)]
fn create_engine(preferred_lang: Option<&str>) -> Result<OcrEngine, String> {
    if let Some(tag) = preferred_lang {
        if let Ok(lang) = Language::CreateLanguage(&HSTRING::from(tag)) {
            if OcrEngine::IsLanguageSupported(&lang).unwrap_or(false) {
                if let Ok(eng) = OcrEngine::TryCreateFromLanguage(&lang) {
                    return Ok(eng);
                }
            }
        }
    }
    for &tag in PREFERRED_LANGS {
        if let Ok(lang) = Language::CreateLanguage(&HSTRING::from(tag)) {
            if OcrEngine::IsLanguageSupported(&lang).unwrap_or(false) {
                if let Ok(eng) = OcrEngine::TryCreateFromLanguage(&lang) {
                    return Ok(eng);
                }
            }
        }
    }
    OcrEngine::TryCreateFromUserProfileLanguages()
        .map_err(|e| format!("无法创建 Windows OCR 引擎: {e}"))
}

/// 使用 WinRT `BitmapDecoder` + `OcrEngine` 识别 PNG 字节流。
#[cfg(windows)]
pub fn recognize_png_bytes(png_bytes: &[u8]) -> Result<String, String> {
    let st = probe_ocr_status();
    if !st.available {
        return Err(format!("{}：{}", st.reason, st.hint));
    }

    ensure_com_mta();
    let engine = create_engine(st.preferred_lang.as_deref())?;

    let stream =
        InMemoryRandomAccessStream::new().map_err(|e| format!("创建 WinRT 内存流失败: {e}"))?;
    {
        let out_stream = stream
            .GetOutputStreamAt(0)
            .map_err(|e| format!("获取输出流失败: {e}"))?;
        let writer = DataWriter::CreateDataWriter(&out_stream)
            .map_err(|e| format!("创建 DataWriter 失败: {e}"))?;
        writer
            .WriteBytes(png_bytes)
            .map_err(|e| format!("写入图片字节失败: {e}"))?;
        writer
            .StoreAsync()
            .map_err(|e| format!("StoreAsync 启动失败: {e}"))?
            .get()
            .map_err(|e| format!("StoreAsync 执行失败: {e}"))?;
        writer
            .FlushAsync()
            .map_err(|e| format!("FlushAsync 启动失败: {e}"))?
            .get()
            .map_err(|e| format!("FlushAsync 执行失败: {e}"))?;
        // DetachStream 防止 DataWriter Drop 时关闭底层 InMemoryRandomAccessStream
        let _ = writer.DetachStream();
    }

    stream
        .Seek(0)
        .map_err(|e| format!("重置内存流指针失败: {e}"))?;

    let decoder = BitmapDecoder::CreateAsync(&stream)
        .map_err(|e| format!("BitmapDecoder 启动失败: {e}"))?
        .get()
        .map_err(|e| format!("BitmapDecoder 解码失败: {e}"))?;
    let bmp = decoder
        .GetSoftwareBitmapAsync()
        .map_err(|e| format!("GetSoftwareBitmapAsync 启动失败: {e}"))?
        .get()
        .map_err(|e| format!("GetSoftwareBitmapAsync 失败: {e}"))?;
    let result = engine
        .RecognizeAsync(&bmp)
        .map_err(|e| format!("RecognizeAsync 启动失败: {e}"))?
        .get()
        .map_err(|e| format!("RecognizeAsync 执行失败: {e}"))?;

    let lines = result
        .Lines()
        .map_err(|e| format!("读取 OCR 文本行失败: {e}"))?;

    let mut out_lines = Vec::new();
    for line in lines {
        if let Ok(txt) = line.Text() {
            let norm = normalize_ocr_line(&txt.to_string_lossy());
            if !norm.is_empty() {
                out_lines.push(norm);
            }
        }
    }
    Ok(out_lines.join("\n").trim().to_string())
}

#[cfg(not(windows))]
pub fn recognize_png_bytes(_png_bytes: &[u8]) -> Result<String, String> {
    Err("非 Windows 环境不支持 WinRT OCR".to_string())
}

/// 将 `DynamicImage` 缩放到引擎允许的最大边长内并编码为 PNG 字节流，再执行识别。
pub fn recognize_image(img: DynamicImage) -> Result<String, String> {
    let st = probe_ocr_status();
    if !st.available {
        return Err(format!("{}：{}", st.reason, st.hint));
    }

    let limit = st.max_dim.max(1);
    let resized = if img.width() > limit || img.height() > limit {
        img.resize(limit, limit, FilterType::Triangle)
    } else {
        img
    };

    let mut png_buf = Cursor::new(Vec::new());
    resized
        .to_rgb8()
        .write_to(&mut png_buf, ImageFormat::Png)
        .map_err(|e| format!("编码 OCR PNG 缓冲失败: {e}"))?;

    recognize_png_bytes(png_buf.get_ref())
}

/// 从本地图片文件提取 OCR 原始文本（不包含空结果占位符）。
pub fn ocr_file_raw(path: &Path) -> Result<String, String> {
    if !path.is_file() {
        return Err("文件不存在".to_string());
    }
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    if !OCR_SUPPORTED_EXTS.contains(&ext.as_str()) {
        return Err(format!(".{ext} 不是支持的图片格式"));
    }

    let st = probe_ocr_status();
    if !st.available {
        return Err(format!("{}：{}", st.reason, st.hint));
    }

    match image::open(path) {
        Ok(img) => recognize_image(img),
        Err(open_err) => {
            // 若 image crate 不支持该封装格式（如系统已装解码器的 HEIC），回退直接喂原字节给 WinRT BitmapDecoder
            let raw = std::fs::read(path)
                .map_err(|io_err| format!("读取图片失败 ({open_err}; {io_err})"))?;
            recognize_png_bytes(&raw).map_err(|e| format!("解码图片失败: {open_err} ({e})"))
        }
    }
}

/// RPC: `ocr_status()` —— 返回与 `backend/knowledge/winocr.py::status()` 完全兼容的 JSON。
pub fn ocr_status() -> Value {
    let st = probe_ocr_status();
    json!({
        "available": st.available,
        "reason": st.reason,
        "hint": st.hint,
        "languages": st.languages,
    })
}

/// RPC: `ocr_extract(path)` —— 返回与 `backend/api.py::ocr_extract()` 完全兼容的 JSON。
pub fn ocr_extract(path: &str) -> Value {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return json!({ "ok": false, "error": "文件不存在" });
    }
    match ocr_file_raw(Path::new(trimmed)) {
        Ok(text) => {
            let display = if text.is_empty() {
                "（未识别到文字）".to_string()
            } else {
                text
            };
            json!({ "ok": true, "text": display })
        }
        Err(err) => {
            let short: String = err.chars().take(200).collect();
            json!({ "ok": false, "error": short })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{Rgb, RgbImage};

    #[test]
    fn normalize_removes_spaces_between_cjk_only() {
        assert_eq!(
            normalize_ocr_line("  发 票 号 码  20260823-7749  "),
            "发票号码  20260823-7749"
        );
        assert_eq!(normalize_ocr_line("中 文\t测   试"), "中文测试");
        assert_eq!(
            normalize_ocr_line("FileButler OCR Test 001"),
            "FileButler OCR Test 001"
        );
        assert_eq!(
            normalize_ocr_text("  合 同 编 号 \n  FB 2026  \n"),
            "合同编号\nFB 2026"
        );
    }

    #[test]
    fn ocr_extract_rejects_missing_and_non_image_files() {
        let missing = ocr_extract(r"C:\__nonexistent_fb_ocr_test__\ghost.png");
        assert_eq!(missing["ok"], json!(false));

        let td = tempfile::tempdir().expect("tempdir");
        let txt_path = td.path().join("note.txt");
        std::fs::write(&txt_path, b"hello").unwrap();
        let res = ocr_extract(txt_path.to_str().unwrap());
        assert_eq!(res["ok"], json!(false));
        assert!(res["error"].as_str().unwrap_or("").contains("不是支持的图片格式"));
    }

    /// 用干净无锯齿的无衬线矩形笔画绘制高对比度英文/数字测试图（零外部字体依赖）。
    fn fill_rect(img: &mut RgbImage, x0: u32, y0: u32, w: u32, h: u32) {
        for y in y0..y0.saturating_add(h).min(img.height()) {
            for x in x0..x0.saturating_add(w).min(img.width()) {
                img.put_pixel(x, y, Rgb([0, 0, 0]));
            }
        }
    }

    fn draw_clean_glyph(img: &mut RgbImage, ch: char, ox: u32, oy: u32, w: u32, h: u32, t: u32) {
        let mid_y = oy + (h - t) / 2;
        let bot_y = oy + h - t;
        let right_x = ox + w - t;
        let mid_x = ox + (w - t) / 2;
        match ch {
            'F' => {
                fill_rect(img, ox, oy, t, h);
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, ox, mid_y, w * 4 / 5, t);
            }
            'I' => {
                fill_rect(img, mid_x, oy, t, h);
                fill_rect(img, ox + w / 5, oy, w * 3 / 5, t);
                fill_rect(img, ox + w / 5, bot_y, w * 3 / 5, t);
            }
            'L' => {
                fill_rect(img, ox, oy, t, h);
                fill_rect(img, ox, bot_y, w, t);
            }
            'E' => {
                fill_rect(img, ox, oy, t, h);
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, ox, mid_y, w * 4 / 5, t);
                fill_rect(img, ox, bot_y, w, t);
            }
            'T' => {
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, mid_x, oy, t, h);
            }
            'H' => {
                fill_rect(img, ox, oy, t, h);
                fill_rect(img, right_x, oy, t, h);
                fill_rect(img, ox, mid_y, w, t);
            }
            '1' => {
                fill_rect(img, mid_x, oy, t, h);
                fill_rect(img, ox + w / 5, bot_y, w * 3 / 5, t);
                fill_rect(img, ox + w / 4, oy + t, mid_x - (ox + w / 4) + t, t);
            }
            '2' => {
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, right_x, oy, t, h / 2);
                fill_rect(img, ox, mid_y, w, t);
                fill_rect(img, ox, mid_y, t, h - (h - t) / 2);
                fill_rect(img, ox, bot_y, w, t);
            }
            '3' => {
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, right_x, oy, t, h);
                fill_rect(img, ox + t, mid_y, w - t, t);
                fill_rect(img, ox, bot_y, w, t);
            }
            '4' => {
                fill_rect(img, ox, oy, t, h / 2 + t);
                fill_rect(img, ox, mid_y, w, t);
                fill_rect(img, right_x, oy, t, h);
            }
            '5' => {
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, ox, oy, t, h / 2 + t / 2);
                fill_rect(img, ox, mid_y, w, t);
                fill_rect(img, right_x, mid_y, t, h - (h - t) / 2);
                fill_rect(img, ox, bot_y, w, t);
            }
            '7' => {
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, right_x, oy, t, h);
            }
            '8' => {
                fill_rect(img, ox, oy, w, t);
                fill_rect(img, ox, mid_y, w, t);
                fill_rect(img, ox, bot_y, w, t);
                fill_rect(img, ox, oy, t, h);
                fill_rect(img, right_x, oy, t, h);
            }
            _ => {}
        }
    }

    fn render_banner_png(text: &str, out_path: &Path) {
        let pad_x = 64u32;
        let pad_y = 64u32;
        let glyph_w = 28u32;
        let glyph_h = 48u32;
        let stroke = 5u32;
        let gap = 10u32;
        let chars: Vec<char> = text.chars().collect();
        let width = pad_x * 2 + (chars.len() as u32) * (glyph_w + gap);
        let height = pad_y * 2 + glyph_h;

        let mut img = RgbImage::from_pixel(width, height, Rgb([255, 255, 255]));
        for (idx, ch) in chars.iter().enumerate() {
            let ox = pad_x + (idx as u32) * (glyph_w + gap);
            draw_clean_glyph(&mut img, *ch, ox, pad_y, glyph_w, glyph_h, stroke);
        }
        img.save(out_path).expect("save synthetic OCR test PNG");
    }

    #[test]
    fn winrt_ocr_real_smoke_or_graceful_no_pack() {
        let st = ocr_status();
        let avail = st["available"].as_bool().unwrap_or(false);
        if !avail {
            // 无 OCR 语言包环境下必须优雅返回可读原因与安装提示
            assert!(!st["reason"].as_str().unwrap_or("").is_empty());
            assert!(!st["hint"].as_str().unwrap_or("").is_empty());
            return;
        }

        let td = tempfile::tempdir().expect("tempdir");
        let img_path = td.path().join("ocr_smoke_file.png");
        render_banner_png("FILE 2345", &img_path);

        let res = ocr_extract(img_path.to_str().unwrap());
        assert_eq!(res["ok"], json!(true), "ocr_extract failed: {res}");
        let extracted = res["text"].as_str().unwrap_or("");
        let compact: String = extracted
            .chars()
            .filter(|c| !c.is_whitespace())
            .collect::<String>()
            .to_ascii_uppercase();
        assert!(
            compact.contains("FILE") || compact.contains("2345"),
            "unexpected WinRT OCR output: {extracted:?} (compact={compact:?})"
        );
    }
}
