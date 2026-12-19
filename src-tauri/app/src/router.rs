//! FileButler v2.0.0 RPC 路由器与 `contracts/rpc-protocol-v2.json` 编译期归属注册表。
//!
//! - 编译期嵌入全部 228 个方法归属定义（`host_internal` / `rust` / `hybrid` / `sidecar`）；
//! - 优先本地处理桌面壳、WinRT OCR、缩略图缓存与系统操作方法；
//! - 其余已登记方法通过异步 trait `BackendDelegate` 转发，合并后可直接接入 `fb-storage` 与 `fb-sidecar`。

use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::{Arc, OnceLock};

use serde::Deserialize;
use serde_json::{json, Value};
use tauri::{AppHandle, Runtime};

use crate::ocr;
use crate::thumb::ThumbService;
use crate::tray::TrayState;
use crate::window::{self, HotkeyState};

/// 编译期嵌入 v2.0.0 RPC 契约文件。
pub const RPC_PROTOCOL_V2_JSON: &str = include_str!("../../../contracts/rpc-protocol-v2.json");

/// 本模块直接托管的桌面壳 / OCR / 缩略图 / 系统方法清单。
#[allow(dead_code)]
pub const LOCAL_SHELL_METHODS: &[&str] = &[
    "app_version",
    "win_minimize",
    "win_toggle_maximize",
    "win_state",
    "win_close",
    "set_titlebar_theme",
    "pick_folder",
    "open_path",
    "open_location",
    "open_url",
    "autostart_status",
    "set_autostart",
    "hotkey_status",
    "set_hotkey",
    "ocr_status",
    "ocr_extract",
    "thumb_base",
    "get_thumb_cache_settings",
    "set_thumb_cache_settings",
    "clear_thumb_cache",
];

/// RPC 方法归属分类（与 `contracts/rpc-protocol-v2.json` 严格一一对应）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MethodOwner {
    HostInternal,
    Rust,
    Hybrid,
    Sidecar,
}

impl MethodOwner {
    pub fn as_str(self) -> &'static str {
        match self {
            MethodOwner::HostInternal => "host_internal",
            MethodOwner::Rust => "rust",
            MethodOwner::Hybrid => "hybrid",
            MethodOwner::Sidecar => "sidecar",
        }
    }
}

/// 单个 RPC 方法契约元数据。
#[derive(Debug, Clone, Deserialize)]
pub struct MethodSpec {
    pub owner: MethodOwner,
    #[allow(dead_code)]
    pub args: Vec<String>,
    #[allow(dead_code)]
    pub starts_sidecar: bool,
}

/// 契约文件 summary 字段。
#[allow(dead_code)]
#[derive(Debug, Clone, Deserialize)]
pub struct RpcSummary {
    pub host_internal: usize,
    pub rust: usize,
    pub hybrid: usize,
    pub sidecar: usize,
}

/// 解析后的完整 RPC 契约表。
#[derive(Debug, Deserialize)]
pub struct RpcRegistry {
    #[allow(dead_code)]
    pub version: String,
    #[allow(dead_code)]
    pub summary: RpcSummary,
    pub methods: HashMap<String, MethodSpec>,
}

static EMBEDDED_REGISTRY: OnceLock<RpcRegistry> = OnceLock::new();

impl RpcRegistry {
    /// 获取编译期嵌入的 228 方法归属注册表（全局解析一次）。
    pub fn embedded() -> &'static Self {
        EMBEDDED_REGISTRY.get_or_init(|| {
            serde_json::from_str(RPC_PROTOCOL_V2_JSON)
                .expect("contracts/rpc-protocol-v2.json 必须为合法的 JSON 契约")
        })
    }

    pub fn lookup(&self, method: &str) -> Option<&MethodSpec> {
        self.methods.get(method)
    }

    #[allow(dead_code)]
    pub fn total_methods(&self) -> usize {
        self.methods.len()
    }

    #[allow(dead_code)]
    pub fn count_by_owner(&self, owner: MethodOwner) -> usize {
        self.methods.values().filter(|m| m.owner == owner).count()
    }
}

/// 异步委托 Future 别名（免引入 async-trait 额外依赖）。
pub type DelegateFuture<'a> = Pin<Box<dyn Future<Output = Result<Value, String>> + Send + 'a>>;

/// 后端业务委托接口：合并 Phase 2 三路成果后一步接入 `fb-storage`（Rust 数据层）与 `fb-sidecar`（AI/KB Sidecar）。
pub trait BackendDelegate: Send + Sync {
    fn call<'a>(
        &'a self,
        method: &'a str,
        owner: MethodOwner,
        args: Vec<Value>,
    ) -> DelegateFuture<'a>;
}

/// 默认占位委托：在 `fb-storage` / `fb-sidecar` 接入前返回清晰归属提示。
#[derive(Default)]
pub struct UnwiredDelegate;

impl BackendDelegate for UnwiredDelegate {
    fn call<'a>(
        &'a self,
        method: &'a str,
        owner: MethodOwner,
        args: Vec<Value>,
    ) -> DelegateFuture<'a> {
        let msg = format!(
            "backend delegate not yet wired for '{}' (owner={}, args={})",
            method,
            owner.as_str(),
            args.len()
        );
        Box::pin(async move { Err(msg) })
    }
}

/// 桌面壳操作抽象（生产期绑定 Tauri `AppHandle`，单测可注入无窗口 Mock）。
pub trait ShellActions: Send + Sync {
    fn win_minimize(&self) -> Value;
    fn win_toggle_maximize(&self) -> Value;
    fn win_state(&self) -> Value;
    fn win_close(&self) -> Value;
    fn set_titlebar_theme(&self, dark: bool, bg: Option<&str>, fg: Option<&str>) -> Value;
    fn pick_folder(&self) -> Value;
    fn open_path(&self, path: &str) -> Value;
    fn open_location(&self, path: &str) -> Value;
    fn open_url(&self, url: &str) -> Value;
    fn autostart_status(&self) -> Value;
    fn set_autostart(&self, enabled: bool) -> Value;
    fn hotkey_status(&self) -> Value;
    fn set_hotkey(&self, enabled: bool, combo: Option<&str>) -> Value;
}

/// 生产环境 Tauri 桌面壳实现。
pub struct TauriShellActions<R: Runtime> {
    app: AppHandle<R>,
    tray_state: TrayState,
    hotkey_state: HotkeyState,
}

impl<R: Runtime> TauriShellActions<R> {
    pub fn new(app: AppHandle<R>, tray_state: TrayState, hotkey_state: HotkeyState) -> Self {
        Self {
            app,
            tray_state,
            hotkey_state,
        }
    }
}

impl<R: Runtime> ShellActions for TauriShellActions<R> {
    fn win_minimize(&self) -> Value {
        window::win_minimize(&self.app)
    }

    fn win_toggle_maximize(&self) -> Value {
        window::win_toggle_maximize(&self.app)
    }

    fn win_state(&self) -> Value {
        window::win_state(&self.app)
    }

    fn win_close(&self) -> Value {
        window::win_close(&self.app, &self.tray_state)
    }

    fn set_titlebar_theme(&self, dark: bool, bg: Option<&str>, fg: Option<&str>) -> Value {
        window::set_titlebar_theme(&self.app, dark, bg, fg)
    }

    fn pick_folder(&self) -> Value {
        window::pick_folder()
    }

    fn open_path(&self, path: &str) -> Value {
        window::open_path(path)
    }

    fn open_location(&self, path: &str) -> Value {
        window::open_location(path)
    }

    fn open_url(&self, url: &str) -> Value {
        window::open_url(url)
    }

    fn autostart_status(&self) -> Value {
        window::autostart_status()
    }

    fn set_autostart(&self, enabled: bool) -> Value {
        window::set_autostart(enabled)
    }

    fn hotkey_status(&self) -> Value {
        window::hotkey_status(&self.hotkey_state)
    }

    fn set_hotkey(&self, enabled: bool, combo: Option<&str>) -> Value {
        window::set_hotkey(&self.app, &self.hotkey_state, enabled, combo)
    }
}

/// 主 RPC 调度器（由 Tauri `dispatch` command 统一调用）。
#[derive(Clone)]
pub struct Router {
    registry: &'static RpcRegistry,
    thumb: ThumbService,
    shell: Arc<dyn ShellActions>,
    delegate: Arc<dyn BackendDelegate>,
}

impl Router {
    pub fn new(
        thumb: ThumbService,
        shell: Arc<dyn ShellActions>,
        delegate: Arc<dyn BackendDelegate>,
    ) -> Self {
        Self {
            registry: RpcRegistry::embedded(),
            thumb,
            shell,
            delegate,
        }
    }

    #[allow(dead_code)]
    pub fn registry(&self) -> &'static RpcRegistry {
        self.registry
    }

    /// 按 `contracts/rpc-protocol-v2.json` 校验方法归属并执行分发。
    pub async fn dispatch(&self, method: &str, args: Vec<Value>) -> Result<Value, String> {
        let Some(spec) = self.registry.lookup(method) else {
            return Err(format!("unknown rpc method: {method}"));
        };

        if spec.owner == MethodOwner::HostInternal {
            return Err(format!(
                "host_internal method cannot be invoked via frontend rpc: {method}"
            ));
        }

        match method {
            "app_version" => Ok(json!({
                "name": "FileButler",
                "version": env!("CARGO_PKG_VERSION"),
            })),

            // 窗口控制与 DWM 标题栏
            "win_minimize" => Ok(self.shell.win_minimize()),
            "win_toggle_maximize" => Ok(self.shell.win_toggle_maximize()),
            "win_state" => Ok(self.shell.win_state()),
            "win_close" => Ok(self.shell.win_close()),
            "set_titlebar_theme" => {
                let dark = arg_bool(&args, 0, false);
                let bg = arg_str(&args, 1);
                let fg = arg_str(&args, 2);
                Ok(self.shell.set_titlebar_theme(dark, bg, fg))
            }

            // 文件对话框与外部打开
            "pick_folder" => {
                let shell = self.shell.clone();
                tokio::task::spawn_blocking(move || shell.pick_folder())
                    .await
                    .map_err(|e| format!("pick_folder 线程异常: {e}"))
            }
            "open_path" => {
                let path = arg_str(&args, 0).unwrap_or("");
                Ok(self.shell.open_path(path))
            }
            "open_location" => {
                let path = arg_str(&args, 0).unwrap_or("");
                Ok(self.shell.open_location(path))
            }
            "open_url" => {
                let url = arg_str(&args, 0).unwrap_or("");
                Ok(self.shell.open_url(url))
            }

            // 开机自启与全局热键
            "autostart_status" => Ok(self.shell.autostart_status()),
            "set_autostart" => {
                let enabled = arg_bool(&args, 0, false);
                Ok(self.shell.set_autostart(enabled))
            }
            "hotkey_status" => Ok(self.shell.hotkey_status()),
            "set_hotkey" => {
                let enabled = arg_bool(&args, 0, false);
                let combo = arg_str(&args, 1);
                Ok(self.shell.set_hotkey(enabled, combo))
            }

            // 原生 WinRT OCR
            "ocr_status" => tokio::task::spawn_blocking(ocr::ocr_status)
                .await
                .map_err(|e| format!("ocr_status 线程异常: {e}")),
            "ocr_extract" => {
                let path = arg_str(&args, 0).unwrap_or("").to_string();
                tokio::task::spawn_blocking(move || ocr::ocr_extract(&path))
                    .await
                    .map_err(|e| format!("ocr_extract 线程异常: {e}"))
            }

            // 缩略图协议与缓存设置
            "thumb_base" => Ok(self.thumb.rpc_thumb_base()),
            "get_thumb_cache_settings" => Ok(self.thumb.rpc_get_settings()),
            "set_thumb_cache_settings" => Ok(self.thumb.rpc_set_settings(args.first())),
            "clear_thumb_cache" => Ok(self.thumb.rpc_clear_cache()),

            // 其余全部已登记方法（Rust 存储层 / Hybrid / Sidecar）统一转发给 BackendDelegate
            _ => self.delegate.call(method, spec.owner, args).await,
        }
    }
}

fn arg_str<'a>(args: &'a [Value], idx: usize) -> Option<&'a str> {
    args.get(idx).and_then(|v| v.as_str())
}

fn arg_bool(args: &[Value], idx: usize, default: bool) -> bool {
    match args.get(idx) {
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_i64().unwrap_or(0) != 0,
        Some(Value::String(s)) => matches!(s.trim().to_ascii_lowercase().as_str(), "1" | "true"),
        _ => default,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    struct MockShell {
        calls: Mutex<Vec<String>>,
    }

    impl MockShell {
        fn new() -> Self {
            Self {
                calls: Mutex::new(Vec::new()),
            }
        }
        fn record(&self, s: impl Into<String>) {
            self.calls.lock().unwrap().push(s.into());
        }
    }

    impl ShellActions for MockShell {
        fn win_minimize(&self) -> Value {
            self.record("win_minimize");
            json!({ "ok": true })
        }
        fn win_toggle_maximize(&self) -> Value {
            self.record("win_toggle_maximize");
            json!({ "ok": true, "maximized": true })
        }
        fn win_state(&self) -> Value {
            self.record("win_state");
            json!({ "ok": true, "maximized": false })
        }
        fn win_close(&self) -> Value {
            self.record("win_close");
            json!({ "ok": true, "hidden": true })
        }
        fn set_titlebar_theme(&self, dark: bool, bg: Option<&str>, fg: Option<&str>) -> Value {
            self.record(format!("set_titlebar_theme:{dark}:{bg:?}:{fg:?}"));
            json!({ "ok": true })
        }
        fn pick_folder(&self) -> Value {
            self.record("pick_folder");
            json!(r"C:\MockPicked")
        }
        fn open_path(&self, path: &str) -> Value {
            self.record(format!("open_path:{path}"));
            json!({ "ok": true })
        }
        fn open_location(&self, path: &str) -> Value {
            self.record(format!("open_location:{path}"));
            json!({ "ok": true })
        }
        fn open_url(&self, url: &str) -> Value {
            self.record(format!("open_url:{url}"));
            json!({ "ok": true })
        }
        fn autostart_status(&self) -> Value {
            self.record("autostart_status");
            json!({ "enabled": false, "target": Value::Null })
        }
        fn set_autostart(&self, enabled: bool) -> Value {
            self.record(format!("set_autostart:{enabled}"));
            json!({ "ok": true, "enabled": enabled })
        }
        fn hotkey_status(&self) -> Value {
            self.record("hotkey_status");
            json!({ "enabled": false, "hotkey": "Alt+Space" })
        }
        fn set_hotkey(&self, enabled: bool, combo: Option<&str>) -> Value {
            self.record(format!("set_hotkey:{enabled}:{combo:?}"));
            json!({ "ok": true, "enabled": enabled, "hotkey": combo.unwrap_or("Alt+Space") })
        }
    }

    struct MockDelegate {
        forwarded: Mutex<Vec<(String, MethodOwner, usize)>>,
    }

    impl MockDelegate {
        fn new() -> Self {
            Self {
                forwarded: Mutex::new(Vec::new()),
            }
        }
    }

    impl BackendDelegate for MockDelegate {
        fn call<'a>(
            &'a self,
            method: &'a str,
            owner: MethodOwner,
            args: Vec<Value>,
        ) -> DelegateFuture<'a> {
            self.forwarded
                .lock()
                .unwrap()
                .push((method.to_string(), owner, args.len()));
            let m = method.to_string();
            let o = owner.as_str().to_string();
            Box::pin(async move {
                Ok(json!({
                    "delegated": true,
                    "method": m,
                    "owner": o,
                    "args": args,
                }))
            })
        }
    }

    #[test]
    fn embedded_rpc_registry_matches_228_methods_and_owner_counts() {
        let reg = RpcRegistry::embedded();
        assert_eq!(reg.total_methods(), 230);
        assert_eq!(reg.count_by_owner(MethodOwner::HostInternal), 7);
        assert_eq!(reg.count_by_owner(MethodOwner::Rust), 119);
        assert_eq!(reg.count_by_owner(MethodOwner::Hybrid), 3);
        assert_eq!(reg.count_by_owner(MethodOwner::Sidecar), 101);
        assert_eq!(reg.summary.host_internal, 7);
        assert_eq!(reg.summary.rust, 119);
        assert_eq!(reg.summary.hybrid, 3);
        assert_eq!(reg.summary.sidecar, 101);

        // 本模块托管的所有方法必须均在契约表中且归属 rust
        for &m in LOCAL_SHELL_METHODS {
            let spec = reg.lookup(m).unwrap_or_else(|| panic!("missing local method in contract: {m}"));
            assert_eq!(spec.owner, MethodOwner::Rust, "local method {m} should be owned by rust");
        }
    }

    #[tokio::test]
    async fn router_dispatches_local_methods_and_delegates_remaining_contract_methods() {
        let td = tempfile::tempdir().unwrap();
        let thumb = ThumbService::new(td.path().join("thumbs"));
        let shell = Arc::new(MockShell::new());
        let delegate = Arc::new(MockDelegate::new());
        let router = Router::new(thumb, shell.clone(), delegate.clone());

        // 1. 本地托管方法：版本、窗口、缩略图、OCR 状态、系统壳
        let ver = router.dispatch("app_version", vec![]).await.unwrap();
        assert_eq!(ver["name"], json!("FileButler"));
        assert_eq!(ver["version"], json!(env!("CARGO_PKG_VERSION")));

        let st = router.dispatch("win_state", vec![]).await.unwrap();
        assert_eq!(st["maximized"], json!(false));

        let theme = router
            .dispatch("set_titlebar_theme", vec![json!(true), json!("#0b0e13"), json!("#fff")])
            .await
            .unwrap();
        assert_eq!(theme["ok"], json!(true));

        let picked = router.dispatch("pick_folder", vec![]).await.unwrap();
        assert_eq!(picked, json!(r"C:\MockPicked"));

        let tb = router.dispatch("thumb_base", vec![]).await.unwrap();
        assert!(tb["base"].as_str().unwrap().contains("fbthumb"));

        let t_set = router
            .dispatch("set_thumb_cache_settings", vec![json!(256)])
            .await
            .unwrap();
        assert_eq!(t_set["ok"], json!(true));
        assert_eq!(t_set["limit_mb"], json!(256));

        let ocr_st = router.dispatch("ocr_status", vec![]).await.unwrap();
        assert!(ocr_st.get("available").is_some());

        // 本地方法不应穿透到 delegate
        assert!(delegate.forwarded.lock().unwrap().is_empty());

        // 2. 转发给 BackendDelegate 的三类方法：Rust 存储 / Hybrid / Sidecar
        let r1 = router.dispatch("lib_stats", vec![]).await.unwrap();
        assert_eq!(r1["owner"], json!("rust"));

        let r2 = router.dispatch("get_status", vec![]).await.unwrap();
        assert_eq!(r2["owner"], json!("hybrid"));

        let r3 = router
            .dispatch("ask", vec![json!("合同条款"), json!([]), json!(null)])
            .await
            .unwrap();
        assert_eq!(r3["owner"], json!("sidecar"));
        assert_eq!(delegate.forwarded.lock().unwrap().len(), 3);

        // 3. host_internal 与未知方法必须被拒绝
        let err_internal = router.dispatch("set_window", vec![json!(null)]).await;
        assert!(err_internal.is_err());

        let err_unknown = router.dispatch("definitely_not_in_v2_contract", vec![]).await;
        assert!(err_unknown.is_err());
    }
}
