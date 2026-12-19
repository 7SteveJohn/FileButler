//! Win32 DWM 窗口外观控制：深浅色标题栏模式、标题栏配色与 Win11 圆角同步。

use std::ffi::c_void;
use std::mem::size_of;

use tauri::{Runtime, WebviewWindow};
use tracing::debug;

#[cfg(windows)]
use windows::Win32::Foundation::{BOOL, HWND};
#[cfg(windows)]
use windows::Win32::Graphics::Dwm::{DwmSetWindowAttribute, DWMWINDOWATTRIBUTE};

/// Win10 1809/1903 早期深色模式属性 ID（回退用）
pub const DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1: u32 = 19;
/// Win10 20H1+ / Win11 沉浸式深色模式属性 ID
pub const DWMWA_USE_IMMERSIVE_DARK_MODE: u32 = 20;
/// Win11 窗口圆角偏好属性 ID
pub const DWMWA_WINDOW_CORNER_PREFERENCE: u32 = 33;
/// Win11 标题栏背景色属性 ID
pub const DWMWA_CAPTION_COLOR: u32 = 35;
/// Win11 标题栏文字色属性 ID
pub const DWMWA_TEXT_COLOR: u32 = 36;
/// Win11 标准圆角枚举值（DWMWCP_ROUND）
pub const DWMWCP_ROUND: u32 = 2;

/// DWM 主题设置结果（用于调试与可测试性验证）。
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct DwmThemeResult {
    pub dark_mode_applied: bool,
    pub caption_color_applied: bool,
    pub text_color_applied: bool,
}

/// 将 CSS 十六进制颜色（`#RGB` / `#RRGGBB` / `#RRGGBBAA`，有无 `#` 均可）
/// 转换为 Win32 COLORREF（`0x00BBGGRR`，即 `R | (G << 8) | (B << 16)`）。
pub fn parse_hex_colorref(input: &str) -> Option<u32> {
    let s = input.trim().trim_start_matches('#');
    let expanded = match s.len() {
        3 => {
            let mut out = String::with_capacity(6);
            for ch in s.chars() {
                out.push(ch);
                out.push(ch);
            }
            out
        }
        6 => s.to_string(),
        8 => s[..6].to_string(),
        _ => return None,
    };

    let r = u8::from_str_radix(&expanded[0..2], 16).ok()? as u32;
    let g = u8::from_str_radix(&expanded[2..4], 16).ok()? as u32;
    let b = u8::from_str_radix(&expanded[4..6], 16).ok()? as u32;
    Some(r | (g << 8) | (b << 16))
}

/// 对指定 Win32 HWND 应用沉浸式深浅色模式及标题栏背景/文字颜色。
#[cfg(windows)]
pub fn apply_titlebar_theme_hwnd(
    hwnd: HWND,
    dark: bool,
    bg: Option<&str>,
    fg: Option<&str>,
) -> DwmThemeResult {
    let mut res = DwmThemeResult::default();
    if hwnd.0.is_null() {
        return res;
    }

    let dark_val = BOOL::from(dark);
    let dark_ok = unsafe {
        DwmSetWindowAttribute(
            hwnd,
            DWMWINDOWATTRIBUTE(DWMWA_USE_IMMERSIVE_DARK_MODE as i32),
            (&dark_val as *const BOOL).cast::<c_void>(),
            size_of::<BOOL>() as u32,
        )
        .is_ok()
    };
    if dark_ok {
        res.dark_mode_applied = true;
    } else {
        // 兼容旧版 Win10（属性 ID = 19）
        let fallback_ok = unsafe {
            DwmSetWindowAttribute(
                hwnd,
                DWMWINDOWATTRIBUTE(DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 as i32),
                (&dark_val as *const BOOL).cast::<c_void>(),
                size_of::<BOOL>() as u32,
            )
            .is_ok()
        };
        res.dark_mode_applied = fallback_ok;
    }

    if let Some(cref) = bg.and_then(parse_hex_colorref) {
        let ok = unsafe {
            DwmSetWindowAttribute(
                hwnd,
                DWMWINDOWATTRIBUTE(DWMWA_CAPTION_COLOR as i32),
                (&cref as *const u32).cast::<c_void>(),
                size_of::<u32>() as u32,
            )
            .is_ok()
        };
        if !ok {
            debug!("DWMWA_CAPTION_COLOR 未生效（可能为 Win10）");
        }
        res.caption_color_applied = ok;
    }

    if let Some(cref) = fg.and_then(parse_hex_colorref) {
        let ok = unsafe {
            DwmSetWindowAttribute(
                hwnd,
                DWMWINDOWATTRIBUTE(DWMWA_TEXT_COLOR as i32),
                (&cref as *const u32).cast::<c_void>(),
                size_of::<u32>() as u32,
            )
            .is_ok()
        };
        if !ok {
            debug!("DWMWA_TEXT_COLOR 未生效（可能为 Win10）");
        }
        res.text_color_applied = ok;
    }

    res
}

/// 为 Win11 无边框窗口启用原生标准圆角偏好；低版本系统不支持时静默返回 false。
#[cfg(windows)]
pub fn apply_window_corner_round_hwnd(hwnd: HWND) -> bool {
    if hwnd.0.is_null() {
        return false;
    }
    let pref = DWMWCP_ROUND;
    unsafe {
        DwmSetWindowAttribute(
            hwnd,
            DWMWINDOWATTRIBUTE(DWMWA_WINDOW_CORNER_PREFERENCE as i32),
            (&pref as *const u32).cast::<c_void>(),
            size_of::<u32>() as u32,
        )
        .is_ok()
    }
}

/// 为 Tauri 主窗口同步深浅色与标题栏颜色。
#[cfg(windows)]
pub fn apply_titlebar_theme<R: Runtime>(
    window: &WebviewWindow<R>,
    dark: bool,
    bg: Option<&str>,
    fg: Option<&str>,
) -> Result<DwmThemeResult, String> {
    let raw = window.hwnd().map_err(|e| format!("获取窗口句柄失败: {e}"))?;
    let hwnd = HWND(raw.0 as *mut c_void);
    Ok(apply_titlebar_theme_hwnd(hwnd, dark, bg, fg))
}

/// 为 Tauri 主窗口启用 Win11 圆角偏好。
#[cfg(windows)]
pub fn apply_window_corner_round<R: Runtime>(window: &WebviewWindow<R>) -> bool {
    match window.hwnd() {
        Ok(raw) => apply_window_corner_round_hwnd(HWND(raw.0 as *mut c_void)),
        Err(_) => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_hex_colorref_supports_short_full_and_alpha() {
        // #0b0e13 -> R=0x0b, G=0x0e, B=0x13 -> COLORREF 0x00130e0b
        assert_eq!(parse_hex_colorref("#0b0e13"), Some(0x0013_0e0b));
        assert_eq!(parse_hex_colorref("f4f6f4"), Some(0x00f4_f6f4));
        assert_eq!(parse_hex_colorref("  #abc  "), Some(0x00cc_bbaa));
        assert_eq!(parse_hex_colorref("#123456ff"), Some(0x0056_3412));
    }

    #[test]
    fn parse_hex_colorref_rejects_invalid_inputs() {
        assert_eq!(parse_hex_colorref(""), None);
        assert_eq!(parse_hex_colorref("#12"), None);
        assert_eq!(parse_hex_colorref("#12345"), None);
        assert_eq!(parse_hex_colorref("#zzzzzz"), None);
        assert_eq!(parse_hex_colorref("rgb(0,0,0)"), None);
    }

    #[cfg(windows)]
    #[test]
    fn null_hwnd_is_noop_without_panic() {
        let res = apply_titlebar_theme_hwnd(
            HWND(std::ptr::null_mut()),
            true,
            Some("#0b0e13"),
            Some("#ffffff"),
        );
        assert_eq!(res, DwmThemeResult::default());
        assert!(!apply_window_corner_round_hwnd(HWND(std::ptr::null_mut())));
    }
}
