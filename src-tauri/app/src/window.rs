//! 桌面窗口控制、系统壳操作（文件对话框/打开路径/定位/浏览器）、开机自启与全局热键。

use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tauri::plugin::TauriPlugin;
use tauri::{AppHandle, Manager, Runtime};
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};
use url::Url;

use crate::dwm;
use crate::tray::{self, TrayState, MAIN_WINDOW_LABEL};

#[cfg(windows)]
use windows::core::{w, HSTRING, PCWSTR};
#[cfg(windows)]
use windows::Win32::Foundation::ERROR_FILE_NOT_FOUND;
#[cfg(windows)]
use windows::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW,
    HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_OPTION_NON_VOLATILE, REG_SZ,
    REG_VALUE_TYPE,
};
#[cfg(windows)]
use windows::Win32::UI::Shell::ShellExecuteW;
#[cfg(windows)]
use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

/// Windows 当前用户开机自启注册表路径。
pub const AUTOSTART_RUN_SUBKEY: &str = r"Software\Microsoft\Windows\CurrentVersion\Run";
/// 开机自启注册表值名称。
pub const AUTOSTART_VALUE_NAME: &str = "FileButler";
/// 默认全局呼出热键。
pub const DEFAULT_HOTKEY_COMBO: &str = "Alt+Space";

// ---------- 窗口控制 ----------

pub fn win_minimize<R: Runtime>(app: &AppHandle<R>) -> Value {
    let Some(win) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
        return json!({ "ok": false, "error": "主窗口未就绪" });
    };
    match win.minimize() {
        Ok(()) => json!({ "ok": true }),
        Err(e) => json!({ "ok": false, "error": e.to_string() }),
    }
}

pub fn win_toggle_maximize<R: Runtime>(app: &AppHandle<R>) -> Value {
    let Some(win) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
        return json!({ "ok": false, "error": "主窗口未就绪" });
    };
    let is_max = win.is_maximized().unwrap_or(false);
    let res = if is_max {
        win.unmaximize()
    } else {
        win.maximize()
    };
    match res {
        Ok(()) => json!({ "ok": true, "maximized": !is_max }),
        Err(e) => json!({ "ok": false, "error": e.to_string() }),
    }
}

pub fn win_state<R: Runtime>(app: &AppHandle<R>) -> Value {
    let maximized = app
        .get_webview_window(MAIN_WINDOW_LABEL)
        .and_then(|w| w.is_maximized().ok())
        .unwrap_or(false);
    json!({ "ok": true, "maximized": maximized })
}

pub fn win_close<R: Runtime>(app: &AppHandle<R>, tray_state: &TrayState) -> Value {
    let hidden = tray::hide_main_window(app, tray_state);
    if hidden {
        json!({ "ok": true, "hidden": true })
    } else {
        json!({ "ok": false, "error": "托盘处理器未就绪" })
    }
}

pub fn set_titlebar_theme<R: Runtime>(
    app: &AppHandle<R>,
    dark: bool,
    bg: Option<&str>,
    fg: Option<&str>,
) -> Value {
    if let Some(win) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        #[cfg(windows)]
        {
            let _ = dwm::apply_titlebar_theme(&win, dark, bg, fg);
        }
        #[cfg(not(windows))]
        {
            let _ = (win, dark, bg, fg);
        }
    }
    json!({ "ok": true })
}

// ---------- 文件夹选择与外部打开 ----------

/// 弹出原生系统文件夹选择框（同步阻塞，调用方请在 blocking 线程池中调用）。
/// 选中返回目录字符串，取消返回 `Value::Null`（对齐 `backend/api.py::pick_folder`）。
pub fn pick_folder() -> Value {
    match rfd::FileDialog::new().pick_folder() {
        Some(path) => Value::String(path.to_string_lossy().into_owned()),
        None => Value::Null,
    }
}

/// 校验外部 URL，仅放行合法的 `http://` 与 `https://` 链接（防 `file://` / `javascript:` / 命令注入）。
pub fn validate_open_url(raw: &str) -> Result<String, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("仅允许打开 http/https 链接".to_string());
    }
    let parsed = Url::parse(trimmed).map_err(|_| "无效的 URL 格式".to_string())?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return Err("仅允许打开 http/https 链接".to_string());
    }
    if parsed.host_str().is_none() {
        return Err("URL 缺少有效主机名".to_string());
    }
    Ok(trimmed.to_string())
}

#[cfg(windows)]
fn shell_open_target(target: &str) -> Result<(), String> {
    let wide = HSTRING::from(target);
    let h = unsafe { ShellExecuteW(None, w!("open"), &wide, PCWSTR::null(), PCWSTR::null(), SW_SHOWNORMAL) };
    if (h.0 as isize) > 32 {
        Ok(())
    } else {
        Err(format!("ShellExecuteW 失败 (code={})", h.0 as isize))
    }
}

#[cfg(not(windows))]
fn shell_open_target(_target: &str) -> Result<(), String> {
    Err("仅支持 Windows 壳打开".to_string())
}

/// 规范化 Windows 本地路径分隔符。
pub fn normalize_windows_path(raw: &str) -> String {
    raw.trim().replace('/', "\\")
}

/// 用系统默认程序打开本地文件或目录。
pub fn open_path(path: &str) -> Value {
    let norm = normalize_windows_path(path);
    if norm.is_empty() {
        return json!({ "ok": false, "error": "路径为空" });
    }
    let p = Path::new(&norm);
    if !p.exists() {
        return json!({ "ok": false, "error": "路径不存在" });
    }
    match shell_open_target(&norm) {
        Ok(()) => json!({ "ok": true }),
        Err(e) => json!({ "ok": false, "error": e }),
    }
}

/// 在资源管理器中打开并选中文件（`explorer /select,<path>`），若是目录则直接打开该目录。
pub fn open_location(path: &str) -> Value {
    let norm = normalize_windows_path(path);
    if norm.is_empty() {
        return json!({ "ok": false, "error": "路径为空" });
    }
    let p = Path::new(&norm);
    if p.is_file() {
        let arg = format!("/select,{norm}");
        match Command::new("explorer.exe").arg(arg).spawn() {
            Ok(_) => json!({ "ok": true }),
            Err(e) => json!({ "ok": false, "error": format!("启动资源管理器失败: {e}") }),
        }
    } else if p.is_dir() {
        match shell_open_target(&norm) {
            Ok(()) => json!({ "ok": true }),
            Err(e) => json!({ "ok": false, "error": e }),
        }
    } else {
        json!({ "ok": false, "error": "路径不存在" })
    }
}

/// 使用系统默认浏览器打开经过 `http://` / `https://` 校验的外部链接。
pub fn open_url(url: &str) -> Value {
    let valid = match validate_open_url(url) {
        Ok(u) => u,
        Err(e) => return json!({ "ok": false, "error": e }),
    };
    match shell_open_target(&valid) {
        Ok(()) => json!({ "ok": true }),
        Err(e) => json!({ "ok": false, "error": e }),
    }
}

// ---------- 开机自启（HKCU Run） ----------

/// 构造写入 HKCU Run 的静默托盘自启命令行。
pub fn format_autostart_command(exe_path: &Path) -> String {
    format!("\"{}\" --tray", exe_path.display())
}

/// 从 Run 注册表命令行中解析出可执行文件路径（纯函数，便于测试与诊断）。
#[allow(dead_code)]
pub fn parse_autostart_exe(cmd: &str) -> Option<String> {
    let s = cmd.trim();
    if s.is_empty() {
        return None;
    }
    if let Some(rest) = s.strip_prefix('"') {
        let end = rest.find('"')?;
        let exe = rest[..end].trim();
        if exe.is_empty() {
            None
        } else {
            Some(exe.to_string())
        }
    } else {
        let first = s.split_whitespace().next()?;
        Some(first.to_string())
    }
}

#[cfg(windows)]
pub(crate) fn query_autostart_in(subkey: &str, value_name: &str) -> Result<Option<String>, String> {
    let mut hkey = HKEY::default();
    let sub = HSTRING::from(subkey);
    let open_err =
        unsafe { RegOpenKeyExW(HKEY_CURRENT_USER, &sub, 0, KEY_QUERY_VALUE, &mut hkey) };
    if open_err == ERROR_FILE_NOT_FOUND {
        return Ok(None);
    }
    if open_err.is_err() {
        return Err(format!("打开注册表键失败: {open_err:?}"));
    }

    let val_name = HSTRING::from(value_name);
    let mut reg_type = REG_VALUE_TYPE::default();
    let mut byte_len: u32 = 0;
    let probe = unsafe {
        RegQueryValueExW(
            hkey,
            &val_name,
            None,
            Some(&mut reg_type),
            None,
            Some(&mut byte_len),
        )
    };
    if probe == ERROR_FILE_NOT_FOUND {
        unsafe {
            let _ = RegCloseKey(hkey);
        }
        return Ok(None);
    }
    if probe.is_err() {
        unsafe {
            let _ = RegCloseKey(hkey);
        }
        return Err(format!("查询注册表值长度失败: {probe:?}"));
    }

    let mut buf = vec![0u8; byte_len as usize];
    let read_res = unsafe {
        RegQueryValueExW(
            hkey,
            &val_name,
            None,
            Some(&mut reg_type),
            Some(buf.as_mut_ptr()),
            Some(&mut byte_len),
        )
    };
    unsafe {
        let _ = RegCloseKey(hkey);
    }
    if read_res.is_err() {
        return Err(format!("读取注册表值失败: {read_res:?}"));
    }

    let u16s: Vec<u16> = buf
        .chunks_exact(2)
        .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
        .collect();
    let trimmed = match u16s.iter().position(|&c| c == 0) {
        Some(pos) => &u16s[..pos],
        None => &u16s[..],
    };
    Ok(Some(String::from_utf16_lossy(trimmed)))
}

#[cfg(windows)]
pub(crate) fn set_autostart_in(
    subkey: &str,
    value_name: &str,
    enabled: bool,
    exe_path: &Path,
) -> Result<(), String> {
    let sub = HSTRING::from(subkey);
    let val_name = HSTRING::from(value_name);

    if enabled {
        let mut hkey = HKEY::default();
        let create_err = unsafe {
            RegCreateKeyExW(
                HKEY_CURRENT_USER,
                &sub,
                0,
                PCWSTR::null(),
                REG_OPTION_NON_VOLATILE,
                KEY_SET_VALUE,
                None,
                &mut hkey,
                None,
            )
        };
        if create_err.is_err() {
            return Err(format!("打开/创建自启注册表键失败: {create_err:?}"));
        }

        let cmd = format_autostart_command(exe_path);
        let mut wide: Vec<u16> = cmd.encode_utf16().collect();
        wide.push(0);
        let bytes: Vec<u8> = wide.iter().flat_map(|u| u.to_le_bytes()).collect();

        let set_err = unsafe { RegSetValueExW(hkey, &val_name, 0, REG_SZ, Some(&bytes)) };
        unsafe {
            let _ = RegCloseKey(hkey);
        }
        if set_err.is_err() {
            return Err(format!("写入自启注册表值失败: {set_err:?}"));
        }
        Ok(())
    } else {
        let mut hkey = HKEY::default();
        let open_err =
            unsafe { RegOpenKeyExW(HKEY_CURRENT_USER, &sub, 0, KEY_SET_VALUE, &mut hkey) };
        if open_err == ERROR_FILE_NOT_FOUND {
            return Ok(());
        }
        if open_err.is_err() {
            return Err(format!("打开自启注册表键失败: {open_err:?}"));
        }
        let del_err = unsafe { RegDeleteValueW(hkey, &val_name) };
        unsafe {
            let _ = RegCloseKey(hkey);
        }
        if del_err.is_err() && del_err != ERROR_FILE_NOT_FOUND {
            return Err(format!("删除自启注册表值失败: {del_err:?}"));
        }
        Ok(())
    }
}

/// RPC: `autostart_status()` —— 只读查询 HKCU Run 中是否存在 `FileButler`。
pub fn autostart_status() -> Value {
    #[cfg(windows)]
    {
        match query_autostart_in(AUTOSTART_RUN_SUBKEY, AUTOSTART_VALUE_NAME) {
            Ok(Some(val)) => json!({ "enabled": true, "target": val }),
            Ok(None) | Err(_) => json!({ "enabled": false, "target": Value::Null }),
        }
    }
    #[cfg(not(windows))]
    {
        json!({ "enabled": false, "target": Value::Null })
    }
}

/// RPC: `set_autostart(enabled)` —— 写入或移除当前用户的 `FileButler` 开机自启项。
pub fn set_autostart(enabled: bool) -> Value {
    #[cfg(windows)]
    {
        let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("FileButler.exe"));
        match set_autostart_in(AUTOSTART_RUN_SUBKEY, AUTOSTART_VALUE_NAME, enabled, &exe) {
            Ok(()) => json!({ "ok": true, "enabled": enabled }),
            Err(e) => json!({ "ok": false, "error": e }),
        }
    }
    #[cfg(not(windows))]
    {
        let _ = enabled;
        json!({ "ok": false, "error": "仅支持 Windows 开机自启" })
    }
}

// ---------- 全局热键（集成 tauri-plugin-global-shortcut） ----------

/// 热键运行时状态（由应用全局共享）。
#[derive(Clone, Debug)]
pub struct HotkeyState {
    inner: Arc<Mutex<HotkeyInner>>,
}

#[derive(Debug)]
struct HotkeyInner {
    enabled: bool,
    combo: String,
    registered: Option<Shortcut>,
}

impl Default for HotkeyState {
    fn default() -> Self {
        Self::new()
    }
}

impl HotkeyState {
    pub fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(HotkeyInner {
                enabled: false,
                combo: DEFAULT_HOTKEY_COMBO.to_string(),
                registered: None,
            })),
        }
    }

    pub fn snapshot(&self) -> (bool, String) {
        self.inner
            .lock()
            .map(|g| (g.enabled, g.combo.clone()))
            .unwrap_or_else(|_| (false, DEFAULT_HOTKEY_COMBO.to_string()))
    }
}

/// 解析热键组合串（支持 `Alt+Space`、`Ctrl+Shift+F`、`<alt>+<space>` 等格式），
/// 校验修饰键规则并返回 `(规范化组合串, Shortcut)`。
pub fn parse_hotkey_combo(raw: &str) -> Result<(String, Shortcut), String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err("无效的快捷键格式：不能为空".to_string());
    }

    let parts: Vec<String> = trimmed
        .split('+')
        .map(|s| s.trim().trim_matches(|c| c == '<' || c == '>').to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    if parts.is_empty() {
        return Err(format!("无效的快捷键格式：{trimmed}"));
    }

    let mut mods = Modifiers::empty();
    let mut mod_labels: Vec<&'static str> = Vec::new();
    let mut key_code: Option<(Code, String, bool)> = None;

    for token in &parts {
        match token.as_str() {
            "ctrl" | "control" => {
                if !mods.contains(Modifiers::CONTROL) {
                    mods |= Modifiers::CONTROL;
                    mod_labels.push("Ctrl");
                }
            }
            "alt" | "menu" => {
                if !mods.contains(Modifiers::ALT) {
                    mods |= Modifiers::ALT;
                    mod_labels.push("Alt");
                }
            }
            "shift" => {
                if !mods.contains(Modifiers::SHIFT) {
                    mods |= Modifiers::SHIFT;
                    mod_labels.push("Shift");
                }
            }
            "win" | "cmd" | "super" | "meta" => {
                if !mods.contains(Modifiers::SUPER) {
                    mods |= Modifiers::SUPER;
                    mod_labels.push("Win");
                }
            }
            other => {
                if key_code.is_some() {
                    return Err(format!("无效的快捷键格式（包含多个主键）：{trimmed}"));
                }
                let parsed = parse_key_token(other)
                    .ok_or_else(|| format!("无效的快捷键格式：{trimmed}"))?;
                key_code = Some(parsed);
            }
        }
    }

    let Some((code, key_label, is_fkey)) = key_code else {
        return Err(format!("无效的快捷键格式（缺少主键）：{trimmed}"));
    };

    if mods.is_empty() && !is_fkey {
        return Err(format!(
            "普通按键必须配合修饰键（Ctrl/Alt/Shift/Win）使用：{trimmed}"
        ));
    }

    let mods_opt = if mods.is_empty() { None } else { Some(mods) };
    let shortcut = Shortcut::new(mods_opt, code);

    let mut canonical_parts: Vec<String> = mod_labels.into_iter().map(String::from).collect();
    canonical_parts.push(key_label);
    Ok((canonical_parts.join("+"), shortcut))
}

fn parse_key_token(tok: &str) -> Option<(Code, String, bool)> {
    if tok.len() == 1 {
        let b = tok.as_bytes()[0];
        if b.is_ascii_lowercase() {
            let upper = (b as char).to_ascii_uppercase();
            let code = match upper {
                'A' => Code::KeyA,
                'B' => Code::KeyB,
                'C' => Code::KeyC,
                'D' => Code::KeyD,
                'E' => Code::KeyE,
                'F' => Code::KeyF,
                'G' => Code::KeyG,
                'H' => Code::KeyH,
                'I' => Code::KeyI,
                'J' => Code::KeyJ,
                'K' => Code::KeyK,
                'L' => Code::KeyL,
                'M' => Code::KeyM,
                'N' => Code::KeyN,
                'O' => Code::KeyO,
                'P' => Code::KeyP,
                'Q' => Code::KeyQ,
                'R' => Code::KeyR,
                'S' => Code::KeyS,
                'T' => Code::KeyT,
                'U' => Code::KeyU,
                'V' => Code::KeyV,
                'W' => Code::KeyW,
                'X' => Code::KeyX,
                'Y' => Code::KeyY,
                'Z' => Code::KeyZ,
                _ => return None,
            };
            return Some((code, upper.to_string(), false));
        }
        if b.is_ascii_digit() {
            let code = match b as char {
                '0' => Code::Digit0,
                '1' => Code::Digit1,
                '2' => Code::Digit2,
                '3' => Code::Digit3,
                '4' => Code::Digit4,
                '5' => Code::Digit5,
                '6' => Code::Digit6,
                '7' => Code::Digit7,
                '8' => Code::Digit8,
                '9' => Code::Digit9,
                _ => return None,
            };
            return Some((code, (b as char).to_string(), false));
        }
    }

    let mapped = match tok {
        "space" => (Code::Space, "Space", false),
        "tab" => (Code::Tab, "Tab", false),
        "enter" | "return" => (Code::Enter, "Enter", false),
        "esc" | "escape" => (Code::Escape, "Esc", false),
        "backspace" => (Code::Backspace, "Backspace", false),
        "delete" | "del" => (Code::Delete, "Delete", false),
        "insert" | "ins" => (Code::Insert, "Insert", false),
        "home" => (Code::Home, "Home", false),
        "end" => (Code::End, "End", false),
        "pageup" | "pgup" => (Code::PageUp, "PageUp", false),
        "pagedown" | "pgdn" => (Code::PageDown, "PageDown", false),
        "up" => (Code::ArrowUp, "Up", false),
        "down" => (Code::ArrowDown, "Down", false),
        "left" => (Code::ArrowLeft, "Left", false),
        "right" => (Code::ArrowRight, "Right", false),
        "`" | "~" | "tilde" => (Code::Backquote, "`", false),
        "-" => (Code::Minus, "-", false),
        "=" => (Code::Equal, "=", false),
        "[" => (Code::BracketLeft, "[", false),
        "]" => (Code::BracketRight, "]", false),
        "\\" => (Code::Backslash, "\\", false),
        ";" => (Code::Semicolon, ";", false),
        "'" => (Code::Quote, "'", false),
        "," => (Code::Comma, ",", false),
        "." => (Code::Period, ".", false),
        "/" => (Code::Slash, "/", false),
        "f1" => (Code::F1, "F1", true),
        "f2" => (Code::F2, "F2", true),
        "f3" => (Code::F3, "F3", true),
        "f4" => (Code::F4, "F4", true),
        "f5" => (Code::F5, "F5", true),
        "f6" => (Code::F6, "F6", true),
        "f7" => (Code::F7, "F7", true),
        "f8" => (Code::F8, "F8", true),
        "f9" => (Code::F9, "F9", true),
        "f10" => (Code::F10, "F10", true),
        "f11" => (Code::F11, "F11", true),
        "f12" => (Code::F12, "F12", true),
        "f13" => (Code::F13, "F13", true),
        "f14" => (Code::F14, "F14", true),
        "f15" => (Code::F15, "F15", true),
        "f16" => (Code::F16, "F16", true),
        "f17" => (Code::F17, "F17", true),
        "f18" => (Code::F18, "F18", true),
        "f19" => (Code::F19, "F19", true),
        "f20" => (Code::F20, "F20", true),
        "f21" => (Code::F21, "F21", true),
        "f22" => (Code::F22, "F22", true),
        "f23" => (Code::F23, "F23", true),
        "f24" => (Code::F24, "F24", true),
        _ => return None,
    };
    Some((mapped.0, mapped.1.to_string(), mapped.2))
}

/// RPC: `hotkey_status()`
pub fn hotkey_status(state: &HotkeyState) -> Value {
    let (enabled, combo) = state.snapshot();
    json!({
        "enabled": enabled,
        "hotkey": combo,
    })
}

/// RPC: `set_hotkey(enabled, combo)` —— 通过 `tauri-plugin-global-shortcut` 动态注册/注销全局热键。
pub fn set_hotkey<R: Runtime>(
    app: &AppHandle<R>,
    state: &HotkeyState,
    enabled: bool,
    combo: Option<&str>,
) -> Value {
    let raw_combo = combo
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(DEFAULT_HOTKEY_COMBO);

    let parsed = if enabled {
        match parse_hotkey_combo(raw_combo) {
            Ok(p) => Some(p),
            Err(e) => return json!({ "ok": false, "error": e }),
        }
    } else {
        None
    };

    let mut guard = match state.inner.lock() {
        Ok(g) => g,
        Err(_) => return json!({ "ok": false, "error": "热键状态锁异常" }),
    };

    let gs = app.global_shortcut();
    let prev_registered = guard.registered.take();
    if let Some(old_sc) = prev_registered {
        let _ = gs.unregister(old_sc);
    }

    if let Some((canonical, shortcut)) = parsed {
        if let Err(err) = gs.register(shortcut) {
            // 尽量恢复原先已注册的热键，避免用户设置失败后失去原热键
            if let Some(old_sc) = prev_registered {
                if gs.register(old_sc).is_ok() {
                    guard.registered = Some(old_sc);
                }
            }
            return json!({
                "ok": false,
                "error": format!("热键 {canonical} 注册失败（可能已被其他程序占用）：{err}"),
            });
        }
        guard.enabled = true;
        guard.combo = canonical.clone();
        guard.registered = Some(shortcut);
        drop(guard);

        tray::emit_frontend_event(
            app,
            "hotkey_changed",
            json!({ "enabled": true, "combo": canonical }),
        );
        json!({ "ok": true, "enabled": true, "hotkey": canonical })
    } else {
        let saved_combo = raw_combo.to_string();
        guard.enabled = false;
        guard.combo = saved_combo.clone();
        guard.registered = None;
        drop(guard);

        tray::emit_frontend_event(
            app,
            "hotkey_changed",
            json!({ "enabled": false, "combo": saved_combo }),
        );
        json!({ "ok": true, "enabled": false, "hotkey": saved_combo })
    }
}

/// 构建全局热键插件：触发时唤起主窗口并派发快速搜索层事件（对齐 `main.py::_on_hotkey_trigger`）。
pub fn build_global_shortcut_plugin<R: Runtime>(tray_state: TrayState) -> TauriPlugin<R> {
    tauri_plugin_global_shortcut::Builder::new()
        .with_handler(move |app, _shortcut, event| {
            if event.state == ShortcutState::Pressed {
                tray::show_main_window(app, &tray_state);
                tray::emit_frontend_event(app, "fb-open-launcher", json!({}));
                if let Some(win) = app.get_webview_window(MAIN_WINDOW_LABEL) {
                    let _ = win.eval(r#"window.dispatchEvent(new CustomEvent("fb-open-launcher"))"#);
                }
            }
        })
        .build()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validate_open_url_allows_only_http_and_https() {
        assert!(validate_open_url("https://github.com/7SteveJohn/FileButler").is_ok());
        assert!(validate_open_url("http://127.0.0.1:5173/test").is_ok());
        assert!(validate_open_url("  https://example.com/a?b=1  ").is_ok());

        assert!(validate_open_url("").is_err());
        assert!(validate_open_url("file:///C:/Windows/System32/calc.exe").is_err());
        assert!(validate_open_url("javascript:alert(1)").is_err());
        assert!(validate_open_url("cmd:///c calc").is_err());
        assert!(validate_open_url("ftp://example.com").is_err());
        assert!(validate_open_url("not a url").is_err());
    }

    #[test]
    fn autostart_command_formatting_and_parsing_work_without_touching_real_run_key() {
        let exe = Path::new(r"C:\Program Files\FileButler\FileButler.exe");
        let cmd = format_autostart_command(exe);
        assert_eq!(cmd, r#""C:\Program Files\FileButler\FileButler.exe" --tray"#);
        assert_eq!(
            parse_autostart_exe(&cmd).as_deref(),
            Some(r"C:\Program Files\FileButler\FileButler.exe")
        );
        assert_eq!(
            parse_autostart_exe(r"C:\Apps\FileButler.exe --tray").as_deref(),
            Some(r"C:\Apps\FileButler.exe")
        );
        assert_eq!(parse_autostart_exe("   "), None);
    }

    #[cfg(windows)]
    #[test]
    fn autostart_registry_roundtrip_uses_isolated_temp_subkey_only() {
        use windows::Win32::System::Registry::RegDeleteKeyW;

        let temp_subkey = format!(
            r"Software\FileButler_UnitTest_Temp_{}",
            uuid::Uuid::new_v4()
        );
        // RAII 兜底：无论断言是否通过，必删临时测试子键（绝对不触碰真实 CurrentVersion\Run）
        struct CleanupKey(String);
        impl Drop for CleanupKey {
            fn drop(&mut self) {
                let wide = HSTRING::from(&self.0);
                unsafe {
                    let _ = RegDeleteKeyW(HKEY_CURRENT_USER, &wide);
                }
            }
        }
        let _cleanup = CleanupKey(temp_subkey.clone());

        assert_eq!(
            query_autostart_in(&temp_subkey, AUTOSTART_VALUE_NAME).unwrap(),
            None
        );

        let fake_exe = Path::new(r"C:\TestSandbox\FileButler.exe");
        set_autostart_in(&temp_subkey, AUTOSTART_VALUE_NAME, true, fake_exe).unwrap();
        let val = query_autostart_in(&temp_subkey, AUTOSTART_VALUE_NAME)
            .unwrap()
            .expect("value should exist");
        assert_eq!(val, r#""C:\TestSandbox\FileButler.exe" --tray"#);

        set_autostart_in(&temp_subkey, AUTOSTART_VALUE_NAME, false, fake_exe).unwrap();
        assert_eq!(
            query_autostart_in(&temp_subkey, AUTOSTART_VALUE_NAME).unwrap(),
            None
        );
    }

    #[test]
    fn parse_hotkey_combo_handles_valid_and_invalid_combos() {
        let (canon1, sc1) = parse_hotkey_combo("Alt+Space").expect("Alt+Space");
        assert_eq!(canon1, "Alt+Space");
        assert_eq!(sc1, Shortcut::new(Some(Modifiers::ALT), Code::Space));

        let (canon2, sc2) = parse_hotkey_combo("<ctrl>+<shift>+f").expect("<ctrl>+<shift>+f");
        assert_eq!(canon2, "Ctrl+Shift+F");
        assert_eq!(
            sc2,
            Shortcut::new(Some(Modifiers::CONTROL | Modifiers::SHIFT), Code::KeyF)
        );

        // 功能键允许单键
        let (canon3, sc3) = parse_hotkey_combo("F9").expect("F9");
        assert_eq!(canon3, "F9");
        assert_eq!(sc3, Shortcut::new(None, Code::F9));

        // 单个普通键、缺少主键、双主键、未知键均应拒绝
        assert!(parse_hotkey_combo("Space").is_err());
        assert!(parse_hotkey_combo("A").is_err());
        assert!(parse_hotkey_combo("Ctrl+Alt").is_err());
        assert!(parse_hotkey_combo("Ctrl+A+B").is_err());
        assert!(parse_hotkey_combo("Alt+UnknownKey").is_err());
        assert!(parse_hotkey_combo("").is_err());
    }

    #[test]
    fn open_path_and_location_reject_missing_targets() {
        assert_eq!(open_path("")["ok"], json!(false));
        assert_eq!(
            open_path(r"C:\__fb_nonexistent_path__\missing.txt")["ok"],
            json!(false)
        );
        assert_eq!(open_location("")["ok"], json!(false));
        assert_eq!(
            open_location(r"C:\__fb_nonexistent_path__\missing.txt")["ok"],
            json!(false)
        );
        assert_eq!(open_url("javascript:alert(1)")["ok"], json!(false));
    }
}
