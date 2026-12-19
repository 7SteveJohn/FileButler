//! Tauri v2 原生系统托盘管理与关闭拦截（默认最小化到托盘，退出受 allow_exit 控制）。

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};
use tauri::image::Image;
use tauri::menu::{MenuBuilder, MenuItemBuilder};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{App, AppHandle, CloseRequestApi, Emitter, Manager, Runtime, Window};
use tracing::warn;

pub const MAIN_WINDOW_LABEL: &str = "main";
pub const TRAY_ID: &str = "filebutler-tray";
pub const MENU_SHOW_ID: &str = "tray-show";
pub const MENU_HIDE_ID: &str = "tray-hide";
pub const MENU_QUIT_ID: &str = "tray-quit";
pub const FRONTEND_EVENT_NAME: &str = "fb-event";

const EMBEDDED_TRAY_ICON_PNG: &[u8] = include_bytes!("../../../icon/file-butler-tray.png");

/// 托盘与退出生命周期共享状态。
#[derive(Clone, Debug)]
pub struct TrayState {
    allow_exit: Arc<AtomicBool>,
    visible: Arc<AtomicBool>,
}

impl Default for TrayState {
    fn default() -> Self {
        Self::new()
    }
}

impl TrayState {
    pub fn new() -> Self {
        Self {
            allow_exit: Arc::new(AtomicBool::new(false)),
            visible: Arc::new(AtomicBool::new(true)),
        }
    }

    /// 是否已显式请求退出应用（为 false 时，点击关闭主窗口默认隐藏到托盘）。
    pub fn allow_exit(&self) -> bool {
        self.allow_exit.load(Ordering::SeqCst)
    }

    /// 标记允许退出应用。
    pub fn request_exit(&self) {
        self.allow_exit.store(true, Ordering::SeqCst);
    }

    /// 重置退出标记（测试或取消退出时使用）。
    #[allow(dead_code)]
    pub fn reset_exit(&self) {
        self.allow_exit.store(false, Ordering::SeqCst);
    }

    /// 关闭主窗口时是否应当拦截关闭并改为隐藏到托盘。
    pub fn should_prevent_close(&self) -> bool {
        !self.allow_exit()
    }

    /// 当前主窗口是否处于可见状态。
    #[allow(dead_code)]
    pub fn is_visible(&self) -> bool {
        self.visible.load(Ordering::SeqCst)
    }

    /// 更新窗口可见状态；若本次由「隐藏」切换为「可见」，返回 true（调用方可派发 `lib_resync`）。
    pub fn set_visible(&self, visible: bool) -> bool {
        let prev = self.visible.swap(visible, Ordering::SeqCst);
        visible && !prev
    }
}

/// 统一向前端派发 FileButler 后端事件（对齐 `bridge.js` 的 `on(name, fn)` 协议）。
pub fn emit_frontend_event<R: Runtime>(app: &AppHandle<R>, name: &str, payload: Value) {
    let _ = app.emit(
        FRONTEND_EVENT_NAME,
        json!({
            "name": name,
            "payload": payload,
        }),
    );
}

/// 显示并聚焦主窗口；若此前隐藏在托盘，自动通知前端做状态同步。
pub fn show_main_window<R: Runtime>(app: &AppHandle<R>, state: &TrayState) -> bool {
    let Some(win) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
        return false;
    };
    let _ = win.unminimize();
    let shown = win.show().is_ok();
    let _ = win.set_focus();
    if state.set_visible(true) {
        emit_frontend_event(app, "lib_resync", json!({}));
    }
    shown
}

/// 隐藏主窗口到系统托盘。
pub fn hide_main_window<R: Runtime>(app: &AppHandle<R>, state: &TrayState) -> bool {
    let Some(win) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
        return false;
    };
    state.set_visible(false);
    win.hide().is_ok()
}

/// 处理主窗口关闭请求：默认拦截并隐藏到托盘，仅在 `allow_exit == true` 时放行退出。
pub fn handle_window_close_requested<R: Runtime>(
    window: &Window<R>,
    api: &CloseRequestApi,
    state: &TrayState,
) {
    if window.label() == MAIN_WINDOW_LABEL && state.should_prevent_close() {
        api.prevent_close();
        state.set_visible(false);
        let _ = window.hide();
    }
}

/// 加载内置托盘图标；解码失败时退回程序绘制的 32x32 绿色徽标。
pub fn load_tray_icon() -> Image<'static> {
    if let Ok(img) = Image::from_bytes(EMBEDDED_TRAY_ICON_PNG) {
        return img.to_owned();
    }
    let size = 32u32;
    let mut rgba = vec![0u8; (size * size * 4) as usize];
    for y in 0..size {
        for x in 0..size {
            let idx = ((y * size + x) * 4) as usize;
            let in_box = (2..size - 2).contains(&x) && (2..size - 2).contains(&y);
            if in_box {
                rgba[idx] = 24;
                rgba[idx + 1] = 160;
                rgba[idx + 2] = 88;
                rgba[idx + 3] = 255;
            }
        }
    }
    Image::new_owned(rgba, size, size)
}

/// 初始化原生系统托盘菜单（显示主窗口 / 隐藏 / 退出）与点击行为。
pub fn setup_tray<R: Runtime>(app: &App<R>, state: TrayState) -> tauri::Result<()> {
    let show_item = MenuItemBuilder::with_id(MENU_SHOW_ID, "显示主窗口").build(app)?;
    let hide_item = MenuItemBuilder::with_id(MENU_HIDE_ID, "隐藏到托盘").build(app)?;
    let quit_item = MenuItemBuilder::with_id(MENU_QUIT_ID, "退出").build(app)?;

    let menu = MenuBuilder::new(app)
        .item(&show_item)
        .item(&hide_item)
        .separator()
        .item(&quit_item)
        .build()?;

    let menu_state = state.clone();
    let click_state = state;

    TrayIconBuilder::with_id(TRAY_ID)
        .icon(load_tray_icon())
        .tooltip("FileButler · 本地智能文件管家")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(move |app_handle, event| match event.id().as_ref() {
            MENU_SHOW_ID => {
                show_main_window(app_handle, &menu_state);
            }
            MENU_HIDE_ID => {
                hide_main_window(app_handle, &menu_state);
            }
            MENU_QUIT_ID => {
                menu_state.request_exit();
                app_handle.exit(0);
            }
            other => {
                warn!("未知托盘菜单事件: {other}");
            }
        })
        .on_tray_icon_event(move |tray, event| match event {
            TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            }
            | TrayIconEvent::DoubleClick {
                button: MouseButton::Left,
                ..
            } => {
                show_main_window(tray.app_handle(), &click_state);
            }
            _ => {}
        })
        .build(app)?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tray_state_prevents_close_until_exit_requested() {
        let st = TrayState::new();
        assert!(!st.allow_exit());
        assert!(st.should_prevent_close());
        assert!(st.is_visible());

        // 隐藏后再显示应触发 resync
        assert!(!st.set_visible(false));
        assert!(!st.is_visible());
        assert!(st.set_visible(true));
        assert!(st.is_visible());
        // 已可见状态重复置 true 不再触发 resync
        assert!(!st.set_visible(true));

        st.request_exit();
        assert!(st.allow_exit());
        assert!(!st.should_prevent_close());
    }

    #[test]
    fn embedded_tray_icon_decodes_cleanly() {
        let icon = load_tray_icon();
        assert!(icon.width() > 0);
        assert!(icon.height() > 0);
        assert_eq!(icon.rgba().len(), (icon.width() * icon.height() * 4) as usize);
    }
}
