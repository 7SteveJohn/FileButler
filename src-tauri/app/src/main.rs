#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod commands_catalog;
mod commands_fsops;
mod delegate;
#[allow(clippy::unnecessary_cast)] // 既有 MUST NOT TOUCH 模块，Rust 1.100 lint: dwm.rs:160,168
mod dwm;
mod ocr;
#[allow(clippy::needless_lifetimes)] // 既有 MUST NOT TOUCH 模块，Rust 1.100 lint: router.rs:362
mod router;
mod single_instance;
#[allow(clippy::manual_is_multiple_of)] // 既有 MUST NOT TOUCH 模块，Rust 1.100 lint: thumb.rs:192
mod thumb;
mod tray;
#[allow(clippy::chunks_exact_to_as_chunks)] // 既有 MUST NOT TOUCH 模块，Rust 1.100 lint: window.rs:288
mod window;

use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;

use fb_sidecar::SidecarManager;
use serde_json::{json, Value};
use tauri::{AppHandle, Emitter, Manager, State, WindowEvent};
use tracing::{info, warn};

use crate::delegate::{AppDelegate, MigrationStatusState, SwappableDelegate};
use crate::router::{BackendDelegate, Router, TauriShellActions, UnwiredDelegate};
use crate::single_instance::{AcquireOutcome, SingleInstanceGuard};
use crate::thumb::ThumbService;
use crate::tray::{TrayState, MAIN_WINDOW_LABEL};
use crate::window::HotkeyState;

/// 前端统一 RPC 入口：由 `frontend/src/lib/bridge.js` 调用 `invoke('dispatch', { method, args })`。
#[tauri::command]
async fn dispatch(
    router: State<'_, Router>,
    mig_state: State<'_, MigrationStatusState>,
    method: String,
    args: Vec<Value>,
) -> Result<Value, String> {
    match method.as_str() {
        "v2_migration_status" => return Ok(mig_state.snapshot()),
        "usn_service_status" => {
            return tokio::task::spawn_blocking(commands_catalog::probe_usn_service_status_with_exe)
                .await
                .map_err(|e| format!("usn_service_status 线程异常: {e}"));
        }
        "usn_service_install" => {
            return tokio::task::spawn_blocking(|| {
                commands_catalog::run_usn_service_action("install")
            })
            .await
            .map_err(|e| format!("usn_service_install 线程异常: {e}"));
        }
        "usn_service_uninstall" => {
            return tokio::task::spawn_blocking(|| {
                commands_catalog::run_usn_service_action("uninstall")
            })
            .await
            .map_err(|e| format!("usn_service_uninstall 线程异常: {e}"));
        }
        _ => {}
    }
    router.dispatch(&method, args).await
}

/// 解析运行时数据目录：优先 CLI `--data-dir <path>`，其次环境变量 `FB_DATA_DIR`，
/// 最后按默认 `%APPDATA%\FileButler\datadir.txt` 指针解析。
fn resolve_runtime_data_dir() -> PathBuf {
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        if arg == "--data-dir" {
            if let Some(dir) = args.next() {
                let trimmed = dir.trim();
                if !trimmed.is_empty() {
                    return PathBuf::from(trimmed);
                }
            }
        } else if let Some(val) = arg.strip_prefix("--data-dir=") {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed);
            }
        }
    }
    if let Ok(env_dir) = std::env::var("FB_DATA_DIR") {
        let trimmed = env_dir.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    let default_dir = std::env::var_os("APPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
        .join("FileButler");
    fb_storage::get_data_dir(&default_dir)
}

/// 初始化完整 `AppDelegate` 并绑定原生事件流与 `JobScheduler` 广播。
fn init_wired_delegate(
    app_handle: &AppHandle,
    data_dir: &Path,
    sidecar: Arc<SidecarManager>,
) -> Arc<dyn BackendDelegate> {
    match AppDelegate::new(data_dir, sidecar) {
        Ok(d) => {
            let d = Arc::new(d);
            let native_ev_app = app_handle.clone();
            d.set_event_callback(Some(Arc::new(move |name, payload| {
                let _ = native_ev_app.emit(
                    "fb-event",
                    json!({ "name": name, "payload": payload }),
                );
            })));

            // 将 JobScheduler 生命周期与进度广播桥接到前端 fb-event 通道
            let mut job_rx = d.scheduler().subscribe();
            let job_ev_app = app_handle.clone();
            tauri::async_runtime::spawn(async move {
                loop {
                    match job_rx.recv().await {
                        Ok(ev) => {
                            let _ = job_ev_app.emit(
                                "fb-event",
                                json!({ "name": "job_event", "payload": ev }),
                            );
                        }
                        Err(tokio::sync::broadcast::error::RecvError::Lagged(n)) => {
                            warn!("JobScheduler 事件广播滞后，跳过 {n} 条旧事件");
                        }
                        Err(tokio::sync::broadcast::error::RecvError::Closed) => break,
                    }
                }
            });

            let usn = d.usn_service_status();
            info!(
                native_methods = AppDelegate::native_method_count(),
                loaded_from_snapshot = d.loaded_from_snapshot(),
                usn_installed = usn["installed"].as_bool().unwrap_or(false),
                usn_running = usn["running"].as_bool().unwrap_or(false),
                "AppDelegate 原生引擎初始化完成"
            );
            d
        }
        Err(err) => {
            warn!("初始化 AppDelegate 失败，降级为 UnwiredDelegate: {err}");
            Arc::new(UnwiredDelegate)
        }
    }
}

/// 后台执行 `fb-ai-worker --migrate-only --data-dir <dir>`，实时推送进度并在成功后热切入 `AppDelegate`。
fn spawn_background_v1_migration(
    app_handle: AppHandle,
    data_dir: PathBuf,
    sidecar: Arc<SidecarManager>,
    swappable: Arc<SwappableDelegate>,
    mig_state: MigrationStatusState,
) {
    std::thread::Builder::new()
        .name("fb-v1-migrate".into())
        .spawn(move || {
            let worker_cmd = AppDelegate::resolve_worker_command();
            let mut cmd = Command::new(&worker_cmd.program);
            cmd.args(&worker_cmd.args)
                .arg("--migrate-only")
                .arg("--data-dir")
                .arg(&data_dir)
                .env("PYTHONUTF8", "1")
                .env("PYTHONIOENCODING", "utf-8")
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            if let Some(wd) = AppDelegate::resolve_worker_working_dir() {
                cmd.current_dir(wd);
            }
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                const CREATE_NO_WINDOW: u32 = 0x0800_0000;
                cmd.creation_flags(CREATE_NO_WINDOW);
            }

            let mut child = match cmd.spawn() {
                Ok(c) => c,
                Err(err) => {
                    let msg = format!("启动迁移进程失败: {err}");
                    warn!("{msg}");
                    mig_state.mark_error(&msg);
                    let _ = app_handle.emit(
                        "fb-event",
                        json!({ "name": "v2_migration_error", "payload": { "error": msg } }),
                    );
                    return;
                }
            };

            let mut final_error: Option<String> = None;
            if let Some(stdout) = child.stdout.take() {
                for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    if let Ok(val) = serde_json::from_str::<Value>(trimmed) {
                        if let Some(prog) = val.get("progress") {
                            mig_state.update_progress(prog);
                            let _ = app_handle.emit(
                                "fb-event",
                                json!({ "name": "v2_migration_progress", "payload": prog }),
                            );
                        } else if val.get("done").and_then(|v| v.as_bool()) == Some(true) {
                            let ok = val
                                .get("result")
                                .and_then(|r| r.get("ok"))
                                .and_then(|v| v.as_bool())
                                .unwrap_or(false);
                            if !ok {
                                final_error = val
                                    .get("result")
                                    .and_then(|r| r.get("error"))
                                    .and_then(|v| v.as_str())
                                    .map(|s| s.to_string())
                                    .or_else(|| Some("数据库无损迁移返回失败".into()));
                            }
                        }
                    }
                }
            }

            let exit_ok = child.wait().map(|s| s.success()).unwrap_or(false);
            if exit_ok && final_error.is_none() {
                let real_delegate = init_wired_delegate(&app_handle, &data_dir, sidecar);
                swappable.swap_ready(real_delegate);
                mig_state.mark_done();
                let _ = app_handle.emit(
                    "fb-event",
                    json!({ "name": "v2_migration_done", "payload": { "ok": true } }),
                );
            } else {
                let msg = final_error.unwrap_or_else(|| "数据库升级迁移异常中止，原 filebutler.db 完好无损".into());
                warn!("v1→v2 迁移失败: {msg}");
                mig_state.mark_error(&msg);
                let _ = app_handle.emit(
                    "fb-event",
                    json!({ "name": "v2_migration_error", "payload": { "error": msg } }),
                );
            }
        })
        .ok();
}

fn init_tracing() {
    let filter = tracing_subscriber::EnvFilter::try_from_default_env()
        .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info"));
    let _ = tracing_subscriber::fmt()
        .with_env_filter(filter)
        .with_target(false)
        .try_init();
}

/// 处理安装器短命 CLI 指令（在单实例锁与窗口初始化之前执行，完成后直接退出）：
/// - `--set-data-dir <dir>`：校验/创建目录并 UTF-8 写入 `%APPDATA%\FileButler\datadir.txt`
/// - `--set-install-preset <detailed|fast>`：将安装向导选择的索引模式写入目标数据目录的 `user.db`
fn maybe_run_installer_cli() -> Option<i32> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut set_data_dir: Option<String> = None;
    let mut set_preset: Option<String> = None;
    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        if a == "--set-data-dir" {
            if let Some(v) = args.get(i + 1) {
                set_data_dir = Some(v.clone());
                i += 1;
            }
        } else if let Some(v) = a.strip_prefix("--set-data-dir=") {
            set_data_dir = Some(v.to_string());
        } else if a == "--set-install-preset" {
            if let Some(v) = args.get(i + 1) {
                set_preset = Some(v.clone());
                i += 1;
            }
        } else if let Some(v) = a.strip_prefix("--set-install-preset=") {
            set_preset = Some(v.to_string());
        }
        i += 1;
    }

    if set_data_dir.is_none() && set_preset.is_none() {
        return None;
    }

    if let Some(raw_dir) = set_data_dir {
        let target = PathBuf::from(raw_dir.trim());
        if raw_dir.trim().is_empty() {
            return Some(1);
        }
        if let Err(err) = std::fs::create_dir_all(&target) {
            warn!("--set-data-dir 创建目录失败: {err}");
            return Some(1);
        }
        let probe = target.join(".fb_write_probe");
        if std::fs::write(&probe, b"ok").is_err() {
            warn!("--set-data-dir 目录不可写: {}", target.display());
            return Some(1);
        }
        let _ = std::fs::remove_file(&probe);

        let default_dir = std::env::var_os("APPDATA")
            .map(PathBuf::from)
            .unwrap_or_else(std::env::temp_dir)
            .join("FileButler");
        if let Err(err) = std::fs::create_dir_all(&default_dir) {
            warn!("创建默认配置目录失败: {err}");
            return Some(1);
        }
        let pointer = default_dir.join("datadir.txt");
        if let Err(err) = std::fs::write(&pointer, target.to_string_lossy().as_bytes()) {
            warn!("写入 datadir.txt 失败: {err}");
            return Some(1);
        }
    }

    if let Some(raw_preset) = set_preset {
        let mode = match raw_preset.trim().to_ascii_lowercase().as_str() {
            "fast" => "fast",
            "detailed" | "full" | "semantic" => "detailed",
            _ => return Some(1),
        };
        let data_dir = resolve_runtime_data_dir();
        if let Err(err) = std::fs::create_dir_all(&data_dir) {
            warn!("--set-install-preset 创建数据目录失败: {err}");
            return Some(1);
        }
        let db = match fb_storage::MultiDbManager::open(&data_dir) {
            Ok(m) => m,
            Err(err) => {
                warn!("--set-install-preset 打开数据库失败: {err}");
                return Some(1);
            }
        };
        let repo = fb_storage::UserRepo::new(std::sync::Arc::new(db));
        let _ = repo.set_ui_state("index_mode", mode);
        let _ = repo.set_setting("install_index_mode", mode);
        let _ = repo.set_setting(
            "auto_start_content_index",
            if mode == "detailed" { "1" } else { "0" },
        );
    }

    Some(0)
}

fn main() {
    init_tracing();

    if let Some(code) = maybe_run_installer_cli() {
        std::process::exit(code);
    }

    // 1. Windows Named Mutex 单实例检查：二次启动唤醒已有主窗口后立即退出
    let single_guard = match SingleInstanceGuard::try_acquire_default() {
        Ok(AcquireOutcome::Primary(guard)) => Some(guard),
        Ok(AcquireOutcome::AlreadyRunning { wake_signaled }) => {
            info!("已有 FileButler 实例正在运行 (wake_signaled={wake_signaled})，当前进程退出");
            return;
        }
        Err(err) => {
            warn!("单实例互斥量初始化异常，继续启动: {err}");
            None
        }
    };

    let start_in_tray = std::env::args().any(|a| a == "--tray");
    let tray_state = TrayState::new();
    let hotkey_state = HotkeyState::new();
    let thumb_service = ThumbService::default_app_service();

    let thumb_for_proto = thumb_service.clone();
    let tray_for_setup = tray_state.clone();
    let tray_for_close = tray_state.clone();
    let tray_for_hotkey = tray_state.clone();

    tauri::Builder::default()
        .plugin(window::build_global_shortcut_plugin(tray_for_hotkey))
        .register_uri_scheme_protocol("fbthumb", move |_ctx, request| {
            thumb::handle_fbthumb_request(&request, &thumb_for_proto)
        })
        .setup(move |app| {
            let app_handle = app.handle().clone();

            let shell = Arc::new(TauriShellActions::new(
                app_handle.clone(),
                tray_for_setup.clone(),
                hotkey_state.clone(),
            ));
            let data_dir = resolve_runtime_data_dir();
            info!(data_dir = %data_dir.display(), "FileButler 数据目录已解析");
            let sidecar = Arc::new(AppDelegate::build_default_sidecar(&data_dir));
            let ev_app = app_handle.clone();
            sidecar.set_event_callback(Some(Arc::new(move |ev| {
                let _ = ev_app.emit(
                    "fb-event",
                    json!({ "name": ev.name, "payload": ev.payload }),
                );
            })));

            let needs_v1_migrate = data_dir.join("filebutler.db").is_file()
                && !data_dir.join("v2_ready.json").is_file();
            let (mig_state, swappable) = if needs_v1_migrate {
                info!("检测到 v1 filebutler.db，窗口将立即打开并在后台执行无损只读分库迁移");
                let ms = MigrationStatusState::starting();
                let sw = Arc::new(SwappableDelegate::migrating(ms.clone()));
                spawn_background_v1_migration(
                    app_handle.clone(),
                    data_dir.clone(),
                    sidecar.clone(),
                    sw.clone(),
                    ms.clone(),
                );
                (ms, sw)
            } else {
                let ms = MigrationStatusState::idle();
                let real_delegate = init_wired_delegate(&app_handle, &data_dir, sidecar.clone());
                let sw = Arc::new(SwappableDelegate::ready(real_delegate, ms.clone()));
                (ms, sw)
            };
            let delegate: Arc<dyn BackendDelegate> = swappable;
            app.manage(mig_state);
            app.manage(sidecar);
            let rpc_router = Router::new(thumb_service.clone(), shell, delegate);
            app.manage(rpc_router);
            app.manage(thumb_service);
            app.manage(tray_for_setup.clone());
            app.manage(hotkey_state);

            // 初始化原生系统托盘（显示主窗口 / 隐藏 / 退出）
            if let Err(err) = tray::setup_tray(app, tray_for_setup.clone()) {
                warn!("初始化系统托盘失败: {err}");
            }

            // Win11 无边框圆角偏好
            if let Some(main_win) = app.get_webview_window(MAIN_WINDOW_LABEL) {
                #[cfg(windows)]
                {
                    let _ = dwm::apply_window_corner_round(&main_win);
                }
                if start_in_tray {
                    tray::hide_main_window(&app_handle, &tray_for_setup);
                }
            }

            // 将单实例唤醒回调绑定到主窗口唤起逻辑，并托管守卫生命周期至应用退出
            if let Some(guard) = single_guard {
                let wake_app = app_handle.clone();
                let wake_tray = tray_for_setup.clone();
                guard.set_wake_callback(Arc::new(move || {
                    tray::show_main_window(&wake_app, &wake_tray);
                }));
                app.manage(guard);
            }

            Ok(())
        })
        .on_window_event(move |window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                tray::handle_window_close_requested(window, api, &tray_for_close);
            }
        })
        .invoke_handler(tauri::generate_handler![dispatch])
        .run(tauri::generate_context!())
        .expect("error while running FileButler Tauri shell");
}
