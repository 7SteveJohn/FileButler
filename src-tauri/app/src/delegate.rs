//! FileButler v2.0.0 统一后端委托层：
//! 将 `Router` 的 `BackendDelegate` 真实接入：
//! - `fb-storage`（`user.db` 用户资产 CRUD 与磁盘/备份维护，35 个方法）
//! - `commands_catalog`（`fb-catalog` + `fb-nlquery` + `fb-scheduler` + `fb-usn-svc` + `content.db` 只读 FTS5，10 个方法）
//! - `commands_fsops`（`fb-fsops` 文件操作/查重/相似图/隔离区/空目录/空间分析/规则/CSV 导出，22 个方法）
//! - `fb-sidecar`（按需懒启 Python Sidecar JSON-RPC 透明转发 AI / 知识库 / 识海 / 多模态方法）

use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, RwLock};

use fb_catalog::{load_or_rebuild_mem_index, MemIndex};
use fb_fsops::{TrashExecutor, Win32TrashExecutor};
use fb_scheduler::{JobScheduler, SchedulerConfig};
use fb_sidecar::{SidecarCommand, SidecarConfig, SidecarManager};
use fb_storage::{disk_status, list_user_backups, DbKind, MultiDbManager, UserRepo};
use serde_json::{json, Value};
use tracing::{info, warn};

use crate::commands_catalog::{
    self, probe_usn_service_status, AppEventCallback, CatalogContext, CATALOG_METHODS,
    MEM_SNAPSHOT_FILENAME,
};
use crate::commands_fsops::{self, FSOPS_METHODS};
use crate::router::{BackendDelegate, DelegateFuture, MethodOwner};

/// `AppDelegate::try_handle_storage` 原生接管的 RPC 方法清单（共 35 个）。
#[allow(dead_code)]
pub const STORAGE_METHODS: &[&str] = &[
    "get_ui_state",
    "set_ui_state",
    "list_favorites",
    "add_favorite",
    "remove_favorite",
    "set_favorite_note",
    "is_favorite",
    "list_tags",
    "add_tag",
    "rename_tag",
    "delete_tag",
    "list_file_tags",
    "set_file_tags",
    "search_history",
    "save_search_history",
    "delete_search_history",
    "clear_search_history",
    "list_saved_searches",
    "save_search",
    "delete_saved_search",
    "list_excludes",
    "add_exclude",
    "remove_exclude",
    "list_templates",
    "save_template",
    "delete_template",
    "qa_new_session",
    "qa_list_sessions",
    "qa_messages",
    "qa_save_message",
    "qa_delete_session",
    "disk_status",
    "backup_now",
    "list_backups",
    "vacuum_db",
];

/// 生产与集成测试共用的双引擎委托：
/// - `user.db` / `catalog.db` / `content.db`（只读 FTS5）/ 本地文件操作 / 调度器：由 Rust 原生零延迟直达；
/// - AI / 知识库 / 识海 / 文档解析 / 多模态方法：透明转发 `fb-sidecar`。
pub struct AppDelegate {
    data_dir: PathBuf,
    storage: Arc<MultiDbManager>,
    user_repo: UserRepo,
    catalog: CatalogContext,
    trash_executor: Arc<dyn TrashExecutor>,
    sidecar: Arc<SidecarManager>,
    loaded_from_snapshot: bool,
}

impl AppDelegate {
    /// 使用真实 Windows 系统回收站执行器创建 `AppDelegate`。
    pub fn new(data_dir: impl Into<PathBuf>, sidecar: Arc<SidecarManager>) -> Result<Self, String> {
        Self::with_trash_executor(data_dir, sidecar, Arc::new(Win32TrashExecutor))
    }

    /// 使用可注入 [`TrashExecutor`] 创建 `AppDelegate`（供离线集成测试隔离真实系统回收站）。
    pub fn with_trash_executor(
        data_dir: impl Into<PathBuf>,
        sidecar: Arc<SidecarManager>,
        trash_executor: Arc<dyn TrashExecutor>,
    ) -> Result<Self, String> {
        let data_dir = data_dir.into();
        let storage = Arc::new(
            MultiDbManager::open(&data_dir).map_err(|e| format!("初始化多库存储失败: {e}"))?,
        );
        let user_repo = UserRepo::new(storage.clone());

        let snapshot_path = data_dir.join(MEM_SNAPSHOT_FILENAME);
        let (mem_index, loaded_from_snapshot) =
            match load_or_rebuild_mem_index(&storage, &snapshot_path) {
                Ok(pair) => pair,
                Err(err) => {
                    warn!("初始化 MemIndex 失败，回退空内存索引: {err}");
                    (MemIndex::new(), false)
                }
            };
        info!(
            count = mem_index.len(),
            loaded_from_snapshot,
            snapshot = %snapshot_path.display(),
            "MemIndex 初始化完成"
        );

        let scheduler_cfg = SchedulerConfig {
            data_dir: Some(data_dir.clone()),
            ..SchedulerConfig::default()
        };
        let scheduler = JobScheduler::new(scheduler_cfg);

        let catalog = CatalogContext {
            data_dir: data_dir.clone(),
            snapshot_path,
            storage: storage.clone(),
            user_repo: user_repo.clone(),
            mem_index: Arc::new(RwLock::new(mem_index)),
            scheduler,
            event_cb: Arc::new(RwLock::new(None)),
            rescan_pending: Arc::new(AtomicBool::new(false)),
        };

        Ok(Self {
            data_dir,
            storage,
            user_repo,
            catalog,
            trash_executor,
            sidecar,
            loaded_from_snapshot,
        })
    }

    /// 返回 `AppDelegate` 原生零 Sidecar 接管的 RPC 方法总数（不含 `router.rs` 桌面壳 20 项）。
    pub fn native_method_count() -> usize {
        STORAGE_METHODS.len() + CATALOG_METHODS.len() + FSOPS_METHODS.len()
    }

    #[allow(dead_code)]
    pub fn sidecar(&self) -> &Arc<SidecarManager> {
        &self.sidecar
    }

    #[allow(dead_code)]
    pub fn storage(&self) -> &Arc<MultiDbManager> {
        &self.storage
    }

    #[allow(dead_code)]
    pub fn user_repo(&self) -> &UserRepo {
        &self.user_repo
    }

    pub fn scheduler(&self) -> &JobScheduler {
        &self.catalog.scheduler
    }

    #[allow(dead_code)]
    pub fn mem_index(&self) -> &Arc<RwLock<MemIndex>> {
        &self.catalog.mem_index
    }

    pub fn loaded_from_snapshot(&self) -> bool {
        self.loaded_from_snapshot
    }

    /// 绑定 Rust 原生事件回调（如 `lib_scan_start` / `lib_scan_progress` / `lib_scan_done` / `dir_tree_ready`）。
    pub fn set_event_callback(&self, cb: Option<AppEventCallback>) {
        self.catalog.set_event_callback(cb);
    }

    /// 免提权只读探测可选 `FileButlerUsnSvc` Windows 服务状态（不写 SCM、不触发 UAC）。
    pub fn usn_service_status(&self) -> Value {
        probe_usn_service_status()
    }

    /// 自动发现同目录 `fb-ai-worker.exe` 或开发期 `.venv\Scripts\python.exe -m worker`。
    pub fn resolve_worker_command() -> SidecarCommand {
        if let Ok(exe) = std::env::current_exe() {
            if let Some(dir) = exe.parent() {
                let bundled = dir.join("fb-ai-worker.exe");
                if bundled.is_file() {
                    info!("Sidecar 使用独立分发可执行文件: {}", bundled.display());
                    return SidecarCommand::executable(bundled);
                }
            }
        }
        let manifest_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
        if let Some((py_exe, _repo_root)) =
            fb_sidecar::resolve_workspace_python_and_root(manifest_dir)
        {
            info!("Sidecar 使用开发期 Python 解释器: {}", py_exe.display());
            return SidecarCommand::python_worker(py_exe);
        }
        warn!("未发现本地打包 Sidecar 或开发期 .venv，将使用 PATH 中的 python");
        SidecarCommand::python_worker("python")
    }

    /// 返回开发期仓库根目录（仅当未命中独立打包 `fb-ai-worker.exe` 时返回）。
    pub fn resolve_worker_working_dir() -> Option<PathBuf> {
        if let Ok(exe) = std::env::current_exe() {
            if let Some(dir) = exe.parent() {
                if dir.join("fb-ai-worker.exe").is_file() {
                    return Some(dir.to_path_buf());
                }
            }
        }
        let manifest_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
        fb_sidecar::resolve_workspace_python_and_root(manifest_dir).map(|(_, root)| root)
    }

    /// 自动发现同目录 `fb-ai-worker.exe` 或开发期 `.venv\Scripts\python.exe -m worker`。
    pub fn build_default_sidecar(data_dir: &Path) -> SidecarManager {
        let cmd = Self::resolve_worker_command();
        let mut cfg = SidecarConfig::new(cmd, data_dir.to_path_buf());
        cfg.working_dir = Self::resolve_worker_working_dir();
        SidecarManager::new(cfg)
    }

    fn try_handle_storage(&self, method: &str, args: &[Value]) -> Option<Result<Value, String>> {
        let str_arg = |i: usize| -> String {
            args.get(i)
                .and_then(|v| v.as_str())
                .unwrap_or_default()
                .to_string()
        };
        let i64_arg = |i: usize| -> Option<i64> { args.get(i).and_then(|v| v.as_i64()) };
        let bool_arg = |i: usize, def: bool| -> bool {
            args.get(i).and_then(|v| v.as_bool()).unwrap_or(def)
        };

        let res: Result<Value, String> = match method {
            // ---------- UI 状态 ----------
            "get_ui_state" => self
                .user_repo
                .get_ui_state()
                .map(|m| json!({ "state": m }))
                .map_err(|e| e.to_string()),
            "set_ui_state" => {
                let k = str_arg(0);
                let v = match args.get(1) {
                    Some(Value::String(s)) => s.clone(),
                    Some(Value::Bool(b)) => {
                        if *b {
                            "1".into()
                        } else {
                            "0".into()
                        }
                    }
                    Some(Value::Number(n)) => n.to_string(),
                    Some(Value::Null) | None => String::new(),
                    Some(other) => other.to_string(),
                };
                self.user_repo
                    .set_ui_state(&k, &v)
                    .map(|_| json!({ "ok": true }))
                    .map_err(|e| e.to_string())
            }

            // ---------- 收藏夹 ----------
            "list_favorites" => self
                .user_repo
                .list_favorites()
                .map(|v| json!({ "items": v }))
                .map_err(|e| e.to_string()),
            "add_favorite" => self
                .user_repo
                .add_favorite(&str_arg(0), &str_arg(1))
                .map(|_| json!({ "ok": true }))
                .map_err(|e| e.to_string()),
            "remove_favorite" => self
                .user_repo
                .remove_favorite(&str_arg(0))
                .map(|removed| json!({ "ok": true, "removed": removed }))
                .map_err(|e| e.to_string()),
            "set_favorite_note" => self
                .user_repo
                .set_favorite_note(&str_arg(0), &str_arg(1))
                .map(|updated| json!({ "ok": updated }))
                .map_err(|e| e.to_string()),
            "is_favorite" => self
                .user_repo
                .is_favorite(&str_arg(0))
                .map(|b| json!({ "favorited": b }))
                .map_err(|e| e.to_string()),

            // ---------- 标签 ----------
            "list_tags" => self
                .user_repo
                .list_tags()
                .map(|v| json!({ "tags": v }))
                .map_err(|e| e.to_string()),
            "add_tag" => self
                .user_repo
                .add_tag(&str_arg(0))
                .map(|id| json!({ "ok": true, "id": id }))
                .map_err(|e| e.to_string()),
            "rename_tag" => match i64_arg(0) {
                Some(id) => self
                    .user_repo
                    .rename_tag(id, &str_arg(1))
                    .map(|_| json!({ "ok": true }))
                    .map_err(|e| e.to_string()),
                None => Err("rename_tag 缺少有效 tag_id".into()),
            },
            "delete_tag" => match i64_arg(0) {
                Some(id) => self
                    .user_repo
                    .delete_tag(id)
                    .map(|_| json!({ "ok": true }))
                    .map_err(|e| e.to_string()),
                None => Err("delete_tag 缺少有效 tag_id".into()),
            },
            "list_file_tags" => self
                .user_repo
                .list_file_tags(&str_arg(0))
                .map(|v| json!({ "tags": v }))
                .map_err(|e| e.to_string()),
            "set_file_tags" => {
                let ids: Vec<i64> = args
                    .get(1)
                    .and_then(|v| v.as_array())
                    .map(|arr| arr.iter().filter_map(|x| x.as_i64()).collect())
                    .unwrap_or_default();
                self.user_repo
                    .set_file_tags(&str_arg(0), &ids)
                    .map(|_| json!({ "ok": true }))
                    .map_err(|e| e.to_string())
            }

            // ---------- 搜索历史与保存筛选 ----------
            "search_history" => self
                .user_repo
                .get_search_history()
                .map(|v| json!({ "history": v }))
                .map_err(|e| e.to_string()),
            "save_search_history" => self
                .user_repo
                .save_search_history(&str_arg(0))
                .map(|v| json!({ "ok": true, "history": v }))
                .map_err(|e| e.to_string()),
            "delete_search_history" => self
                .user_repo
                .delete_search_history(&str_arg(0))
                .map(|v| json!({ "ok": true, "history": v }))
                .map_err(|e| e.to_string()),
            "clear_search_history" => self
                .user_repo
                .clear_search_history()
                .map(|_| json!({ "ok": true, "history": [] }))
                .map_err(|e| e.to_string()),
            "list_saved_searches" => self
                .user_repo
                .list_saved_searches()
                .map(|v| json!({ "items": v }))
                .map_err(|e| e.to_string()),
            "save_search" => self
                .user_repo
                .save_search(&str_arg(0), &str_arg(1))
                .map(|_| json!({ "ok": true }))
                .map_err(|e| e.to_string()),
            "delete_saved_search" => self
                .user_repo
                .delete_saved_search(&str_arg(0))
                .map(|_| json!({ "ok": true }))
                .map_err(|e| e.to_string()),

            // ---------- 排除规则与整理模板 ----------
            "list_excludes" => self
                .user_repo
                .list_excludes()
                .map(|v| json!({ "rules": v }))
                .map_err(|e| e.to_string()),
            "add_exclude" => self
                .user_repo
                .add_exclude(&str_arg(0))
                .map(|id| json!({ "ok": true, "id": id }))
                .map_err(|e| e.to_string()),
            "remove_exclude" => match i64_arg(0) {
                Some(id) => self
                    .user_repo
                    .remove_exclude(id)
                    .map(|ok| json!({ "ok": ok }))
                    .map_err(|e| e.to_string()),
                None => Err("remove_exclude 缺少有效 rule_id".into()),
            },
            "list_templates" => self
                .user_repo
                .list_templates()
                .map(|v| json!({ "templates": v }))
                .map_err(|e| e.to_string()),
            "save_template" => self
                .user_repo
                .save_template(&str_arg(0), &str_arg(1), bool_arg(2, true))
                .map(|id| json!({ "ok": true, "id": id }))
                .map_err(|e| e.to_string()),
            "delete_template" => match i64_arg(0) {
                Some(id) => self
                    .user_repo
                    .delete_template(id)
                    .map(|ok| json!({ "ok": ok }))
                    .map_err(|e| e.to_string()),
                None => Err("delete_template 缺少有效 template_id".into()),
            },

            // ---------- QA 问答会话历史 ----------
            "qa_new_session" => {
                let title = str_arg(0);
                let title = if title.is_empty() { "新对话" } else { &title };
                self.user_repo
                    .qa_new_session(title)
                    .map(|id| json!({ "id": id, "title": title }))
                    .map_err(|e| e.to_string())
            }
            "qa_list_sessions" => self
                .user_repo
                .qa_list_sessions()
                .map(|v| json!({ "sessions": v }))
                .map_err(|e| e.to_string()),
            "qa_messages" => match i64_arg(0) {
                Some(id) => self
                    .user_repo
                    .qa_messages(id)
                    .map(|v| json!({ "messages": v }))
                    .map_err(|e| e.to_string()),
                None => Err("qa_messages 缺少有效 session_id".into()),
            },
            "qa_save_message" => match i64_arg(0) {
                Some(id) => {
                    let role = str_arg(1);
                    let content = str_arg(2);
                    let sources = args.get(3).filter(|v| !v.is_null()).cloned();
                    self.user_repo
                        .qa_save_message(id, &role, &content, sources.as_ref())
                        .map(|msg_id| json!({ "ok": true, "id": msg_id }))
                        .map_err(|e| e.to_string())
                }
                None => Err("qa_save_message 缺少有效 session_id".into()),
            },
            "qa_delete_session" => match i64_arg(0) {
                Some(id) => self
                    .user_repo
                    .qa_delete_session(id)
                    .map(|_| json!({ "ok": true }))
                    .map_err(|e| e.to_string()),
                None => Err("qa_delete_session 缺少有效 session_id".into()),
            },

            // ---------- 磁盘水位 / 备份 / 维护 ----------
            "disk_status" => disk_status(&self.data_dir)
                .map(|s| json!(s))
                .map_err(|e| e.to_string()),
            "backup_now" => self
                .storage
                .backup_user_db()
                .map(|p| json!({ "ok": true, "path": p.to_string_lossy() }))
                .map_err(|e| e.to_string()),
            "list_backups" => list_user_backups(&self.data_dir)
                .map(|v| json!({ "backups": v }))
                .map_err(|e| e.to_string()),
            "vacuum_db" => self
                .storage
                .vacuum_db(DbKind::User)
                .map(|r| json!(r))
                .map_err(|e| e.to_string()),

            _ => return None,
        };
        Some(res)
    }
}

impl BackendDelegate for AppDelegate {
    fn call<'a>(
        &'a self,
        method: &'a str,
        _owner: MethodOwner,
        args: Vec<Value>,
    ) -> DelegateFuture<'a> {
        // 1. user.db 资产与磁盘维护（同步零延迟）
        if let Some(local_res) = self.try_handle_storage(method, &args) {
            return Box::pin(async move { local_res });
        }

        // 2. 目录索引、内存秒搜、后台扫描与 content.db 只读 FTS5
        if commands_catalog::handles(method) {
            let catalog = self.catalog.clone();
            let m = method.to_string();
            return Box::pin(async move {
                commands_catalog::dispatch(&catalog, &m, &args)
                    .await
                    .unwrap_or_else(|| Err(format!("unhandled catalog method: {m}")))
            });
        }

        // 3. 原生文件操作、查重、相似图、隔离区、空目录、空间分析与规则
        if commands_fsops::handles(method) {
            let catalog = self.catalog.clone();
            let trash = Arc::clone(&self.trash_executor);
            let m = method.to_string();
            return Box::pin(async move {
                commands_fsops::dispatch(&catalog, &trash, &m, args)
                    .await
                    .unwrap_or_else(|| Err(format!("unhandled fsops method: {m}")))
            });
        }

        // 4. 其余 AI / 知识库 / 识海 / 多模态方法：透明按需转发 Python Sidecar
        let sidecar = self.sidecar.clone();
        let catalog = self.catalog.clone();
        let m = method.to_string();
        Box::pin(async move {
            let mut val = sidecar
                .call(&m, Value::Array(args))
                .await
                .map_err(|e| e.to_string())?;
            if m == "get_status" {
                let usn = tokio::task::spawn_blocking(probe_usn_service_status)
                    .await
                    .unwrap_or_else(|_| json!({ "ok": false, "available": false }));
                let lib = catalog.build_lib_stats().ok();
                let scheduler = &catalog.scheduler;
                if let Some(obj) = val.as_object_mut() {
                    obj.insert(
                        "thumb_base".into(),
                        json!(crate::thumb::thumb_protocol_base_url()),
                    );
                    if let Some(lib_val) = lib {
                        obj.insert("library".into(), lib_val);
                    }
                    obj.insert("usn_service".into(), usn);
                    obj.insert("vector_engine".into(), json!(fb_vector::version_tag()));
                    obj.insert(
                        "scheduler".into(),
                        json!({
                            "active_jobs": scheduler.active_count(),
                            "perf_profile": scheduler.perf_profile().as_str(),
                            "jobs": scheduler.snapshots(),
                        }),
                    );
                }
            }
            Ok(val)
        })
    }
}

/// 启动期 v1→v2 无损分库迁移实时状态快照（线程安全，供 `v2_migration_status` RPC 读取）。
#[derive(Clone, Default)]
pub struct MigrationStatusState {
    inner: Arc<RwLock<Value>>,
}

impl MigrationStatusState {
    pub fn idle() -> Self {
        Self {
            inner: Arc::new(RwLock::new(json!({
                "active": false,
                "done": true,
                "error": null,
                "step": 0,
                "total_steps": 5,
                "stage": "",
                "message": "",
                "pct": 100.0
            }))),
        }
    }

    pub fn starting() -> Self {
        Self {
            inner: Arc::new(RwLock::new(json!({
                "active": true,
                "done": false,
                "error": null,
                "step": 0,
                "total_steps": 5,
                "stage": "prepare",
                "message": "正在准备无损升级至 v2.0 四库架构…",
                "pct": 0.0
            }))),
        }
    }

    pub fn update_progress(&self, ev: &Value) {
        let mut g = self.inner.write().unwrap_or_else(|e| e.into_inner());
        *g = json!({
            "active": true,
            "done": false,
            "error": null,
            "step": ev.get("step").cloned().unwrap_or(json!(0)),
            "total_steps": ev.get("total_steps").cloned().unwrap_or(json!(5)),
            "stage": ev.get("stage").cloned().unwrap_or(json!("")),
            "message": ev.get("message").cloned().unwrap_or(json!("")),
            "done_count": ev.get("done").cloned().unwrap_or(json!(0)),
            "total_count": ev.get("total").cloned().unwrap_or(json!(0)),
            "pct": ev.get("pct").cloned().unwrap_or(json!(0.0)),
        });
    }

    pub fn mark_done(&self) {
        let mut g = self.inner.write().unwrap_or_else(|e| e.into_inner());
        *g = json!({
            "active": false,
            "done": true,
            "error": null,
            "step": 5,
            "total_steps": 5,
            "stage": "done",
            "message": "升级完成",
            "pct": 100.0
        });
    }

    pub fn mark_error(&self, err: &str) {
        let mut g = self.inner.write().unwrap_or_else(|e| e.into_inner());
        *g = json!({
            "active": false,
            "done": false,
            "error": err,
            "step": 0,
            "total_steps": 5,
            "stage": "error",
            "message": err,
            "pct": 0.0
        });
    }

    pub fn snapshot(&self) -> Value {
        self.inner.read().unwrap_or_else(|e| e.into_inner()).clone()
    }
}

/// 可热切换的后端委托包装器：
/// - 常规启动直接封装正式 `AppDelegate`；
/// - 检测到 v1→v2 迁移时先以空槽启动（不占用任何 `.db` 句柄），迁移完成后原子切入 `AppDelegate`。
pub struct SwappableDelegate {
    inner: RwLock<Option<Arc<dyn BackendDelegate>>>,
    mig_state: MigrationStatusState,
}

impl SwappableDelegate {
    pub fn ready(delegate: Arc<dyn BackendDelegate>, mig_state: MigrationStatusState) -> Self {
        Self {
            inner: RwLock::new(Some(delegate)),
            mig_state,
        }
    }

    pub fn migrating(mig_state: MigrationStatusState) -> Self {
        Self {
            inner: RwLock::new(None),
            mig_state,
        }
    }

    pub fn swap_ready(&self, delegate: Arc<dyn BackendDelegate>) {
        let mut g = self.inner.write().unwrap_or_else(|e| e.into_inner());
        *g = Some(delegate);
    }
}

impl BackendDelegate for SwappableDelegate {
    fn call(&self, method: &str, owner: MethodOwner, args: Vec<Value>) -> DelegateFuture<'_> {
        let current = self.inner.read().unwrap_or_else(|e| e.into_inner()).clone();
        let m = method.to_string();
        if let Some(delegate) = current {
            return Box::pin(async move { delegate.call(&m, owner, args).await });
        }
        let snap = self.mig_state.snapshot();
        Box::pin(async move {
            match m.as_str() {
                "get_ui_state" => Ok(json!({ "state": {}, "migrating": true })),
                "app_version" => Ok(json!({ "version": env!("CARGO_PKG_VERSION") })),
                _ => Err(format!(
                    "数据库正在升级迁移中（{}），请稍候…",
                    snap.get("message")
                        .and_then(|v| v.as_str())
                        .unwrap_or("正在迁移")
                )),
            }
        })
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;
    use std::fs;
    use std::sync::Mutex;
    use std::time::Duration;

    use fb_fsops::{FsOpsError, FsOpsResult};
    use fb_scheduler::{JobEvent, JobStatus, Priority};
    use tempfile::TempDir;

    use super::*;
    use crate::router::{Router, RpcRegistry, ShellActions, LOCAL_SHELL_METHODS};
    use crate::thumb::ThumbService;

    struct DummyShell;
    impl ShellActions for DummyShell {
        fn win_minimize(&self) -> Value {
            json!({"ok": true})
        }
        fn win_toggle_maximize(&self) -> Value {
            json!({"ok": true})
        }
        fn win_state(&self) -> Value {
            json!({"maximized": false})
        }
        fn win_close(&self) -> Value {
            json!({"ok": true})
        }
        fn set_titlebar_theme(&self, _: bool, _: Option<&str>, _: Option<&str>) -> Value {
            json!({"ok": true})
        }
        fn pick_folder(&self) -> Value {
            json!({"path": ""})
        }
        fn open_path(&self, _: &str) -> Value {
            json!({"ok": true})
        }
        fn open_location(&self, _: &str) -> Value {
            json!({"ok": true})
        }
        fn open_url(&self, _: &str) -> Value {
            json!({"ok": true})
        }
        fn autostart_status(&self) -> Value {
            json!({"enabled": false})
        }
        fn set_autostart(&self, _: bool) -> Value {
            json!({"ok": true})
        }
        fn hotkey_status(&self) -> Value {
            json!({"enabled": false})
        }
        fn set_hotkey(&self, _: bool, _: Option<&str>) -> Value {
            json!({"ok": true})
        }
    }

    /// 隔离式 Mock 回收站执行器：将目标移入临时目录，绝不触碰真实 Windows 回收站。
    struct MockTrashExecutor {
        bin_dir: PathBuf,
        trashed: Mutex<Vec<PathBuf>>,
    }

    impl MockTrashExecutor {
        fn new(bin_dir: PathBuf) -> Self {
            let _ = fs::create_dir_all(&bin_dir);
            Self {
                bin_dir,
                trashed: Mutex::new(Vec::new()),
            }
        }

        fn recorded(&self) -> Vec<PathBuf> {
            self.trashed.lock().unwrap().clone()
        }
    }

    impl TrashExecutor for MockTrashExecutor {
        fn send_to_recycle_bin(&self, path: &Path) -> FsOpsResult<()> {
            if fs::symlink_metadata(path).is_err() {
                return Err(FsOpsError::NotFound(path.to_string_lossy().into_owned()));
            }
            let name = path
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .unwrap_or_else(|| "item".into());
            let mut count = self.trashed.lock().unwrap();
            let dst = self.bin_dir.join(format!("{}_{}", count.len(), name));
            fs::rename(path, &dst)?;
            count.push(path.to_path_buf());
            Ok(())
        }
    }

    async fn wait_for_scheduler_idle(scheduler: &JobScheduler, timeout_ms: u64) {
        let deadline = tokio::time::Instant::now() + Duration::from_millis(timeout_ms);
        while scheduler.active_count() > 0 {
            assert!(
                tokio::time::Instant::now() < deadline,
                "等待 JobScheduler 任务完成超时，仍有 {} 个活跃任务",
                scheduler.active_count()
            );
            tokio::time::sleep(Duration::from_millis(15)).await;
        }
    }

    #[test]
    fn native_method_lists_match_rpc_contract_without_duplicates() {
        let reg = RpcRegistry::embedded();
        let mut seen = HashSet::new();

        for &m in LOCAL_SHELL_METHODS {
            assert!(seen.insert(m), "duplicate local shell method: {m}");
        }
        assert_eq!(STORAGE_METHODS.len(), 35);
        assert_eq!(CATALOG_METHODS.len(), 10);
        assert_eq!(FSOPS_METHODS.len(), 22);
        assert_eq!(AppDelegate::native_method_count(), 67);

        for &m in STORAGE_METHODS
            .iter()
            .chain(CATALOG_METHODS.iter())
            .chain(FSOPS_METHODS.iter())
        {
            assert!(seen.insert(m), "duplicate native method: {m}");
            let spec = reg
                .lookup(m)
                .unwrap_or_else(|| panic!("method missing from rpc-protocol-v2.json: {m}"));
            assert_eq!(
                spec.owner,
                MethodOwner::Rust,
                "native method {m} must have owner=rust in contract"
            );
            assert!(
                !spec.starts_sidecar,
                "native method {m} must have starts_sidecar=false"
            );
        }
    }

    #[tokio::test]
    async fn app_delegate_catalog_and_fsops_native_without_sidecar() {
        let tmp = TempDir::new().expect("tempdir");
        let data_dir = tmp.path().join("data");
        let root_dir = tmp.path().join("library_root");
        let docs_dir = root_dir.join("项目文档");
        let sub_dir = docs_dir.join("子目录");
        let dup_dir = root_dir.join("副本");
        let empty_outer = root_dir.join("空目录");
        let empty_inner = empty_outer.join("内层空目录");
        let move_dest = root_dir.join("归档目标");

        fs::create_dir_all(&sub_dir).unwrap();
        fs::create_dir_all(&dup_dir).unwrap();
        fs::create_dir_all(&empty_inner).unwrap();
        fs::create_dir_all(&move_dest).unwrap();

        let pdf_path = docs_dir.join("季度预算报告.pdf");
        let note_path = sub_dir.join("deep_note.txt");
        let dup_a = dup_dir.join("dup_a.bin");
        let dup_b = dup_dir.join("dup_b.bin");
        let img_path = root_dir.join("demo_cover.png");
        let trash_target = root_dir.join("to_trash.txt");
        let conflict_orig = docs_dir.join("spec.txt");
        let conflict_copy = docs_dir.join("spec-DESKTOP01.txt");

        fs::write(&pdf_path, b"%PDF-1.7 mock budget report content").unwrap();
        fs::write(&note_path, b"hello deep note").unwrap();
        let dup_payload = vec![0x5A_u8; 4096];
        fs::write(&dup_a, &dup_payload).unwrap();
        fs::write(&dup_b, &dup_payload).unwrap();
        fs::write(&img_path, b"fake png bytes for index").unwrap();
        fs::write(&trash_target, b"delete me via mock trash").unwrap();
        fs::write(&conflict_orig, b"origin").unwrap();
        fs::write(&conflict_copy, b"conflict").unwrap();

        let mock_trash = Arc::new(MockTrashExecutor::new(tmp.path().join("mock_recycle_bin")));
        let sidecar = Arc::new(AppDelegate::build_default_sidecar(&data_dir));
        let delegate = Arc::new(
            AppDelegate::with_trash_executor(&data_dir, sidecar.clone(), mock_trash.clone())
                .expect("delegate"),
        );

        let emitted_events: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let ev_sink = Arc::clone(&emitted_events);
        delegate.set_event_callback(Some(Arc::new(move |name, _payload| {
            ev_sink.lock().unwrap().push(name.to_string());
        })));
        let mut job_rx = delegate.scheduler().subscribe();

        let thumb = ThumbService::new(tmp.path().join("thumbs"));
        let router = Router::new(thumb, Arc::new(DummyShell), delegate.clone());

        // 1. add_watch_root -> rescan_library（经 JobScheduler P1Manual, respect_idle=false）
        let add_res = router
            .dispatch("add_watch_root", vec![json!(root_dir.to_string_lossy())])
            .await
            .expect("add_watch_root");
        assert_eq!(add_res["ok"], json!(true));

        let rescan_res = router
            .dispatch("rescan_library", vec![])
            .await
            .expect("rescan_library");
        assert!(
            rescan_res["started"] == json!(true) || rescan_res["already_running"] == json!(true),
            "unexpected rescan_library response: {rescan_res}"
        );

        wait_for_scheduler_idle(delegate.scheduler(), 15_000).await;

        let mut saw_completed_p1 = false;
        while let Ok(ev) = job_rx.try_recv() {
            if let JobEvent::Completed { snapshot } = ev {
                if snapshot.kind == "rescan_library" {
                    assert_eq!(snapshot.priority, Priority::P1Manual);
                    assert!(!snapshot.respect_idle, "P1Manual 必须强制 respect_idle=false");
                    assert_eq!(snapshot.status, JobStatus::Done);
                    saw_completed_p1 = true;
                }
            }
        }
        assert!(saw_completed_p1, "应广播 rescan_library Completed 事件");
        {
            let evs = emitted_events.lock().unwrap();
            assert!(evs.iter().any(|n| n == "lib_scan_start"));
            assert!(evs.iter().any(|n| n == "lib_scan_done"));
            assert!(evs.iter().any(|n| n == "dir_tree_ready"));
        }
        assert!(
            data_dir.join(MEM_SNAPSHOT_FILENAME).is_file(),
            "扫描完成后应持久化 catalog_mem.bin 快照"
        );
        assert!(!sidecar.is_running());

        // 2. watch_roots
        let roots = router
            .dispatch("watch_roots", vec![])
            .await
            .expect("watch_roots");
        let root_arr = roots["roots"].as_array().unwrap();
        assert_eq!(root_arr.len(), 1);
        let root_id = root_arr[0]["id"].as_i64().unwrap();
        assert_eq!(root_arr[0]["n_files"].as_u64().unwrap(), 8);

        // 3. quick_search（含自然语言 PDF + 中文名 + 拼音）
        let qs_pdf = router
            .dispatch("quick_search", vec![json!("PDF"), json!(10)])
            .await
            .expect("quick_search PDF");
        let pdf_items = qs_pdf["items"].as_array().unwrap();
        assert_eq!(pdf_items.len(), 1, "quick_search('PDF') 应精确命中 1 个 PDF: {qs_pdf}");
        assert_eq!(pdf_items[0]["name"], json!("季度预算报告.pdf"));
        assert!(
            !qs_pdf["parsed_chips"].as_array().unwrap().is_empty(),
            "PDF 应触发 fb-nlquery 自然语言胶囊解析: {qs_pdf}"
        );

        let qs_pinyin = router
            .dispatch("quick_search", vec![json!("jdysbg"), json!(10)])
            .await
            .expect("quick_search pinyin");
        assert_eq!(qs_pinyin["items"].as_array().unwrap().len(), 1);

        // 4. browse_files（分类 + 排序 + 标签）
        let tag_res = router
            .dispatch("add_tag", vec![json!("财务")])
            .await
            .expect("add_tag");
        let tag_id = tag_res["id"].as_i64().unwrap();
        router
            .dispatch(
                "set_file_tags",
                vec![json!(pdf_path.to_string_lossy()), json!([tag_id])],
            )
            .await
            .expect("set_file_tags");

        let browse_doc = router
            .dispatch(
                "browse_files",
                vec![
                    json!(null),
                    json!("文档"),
                    json!(false),
                    json!(0),
                    json!(50),
                    json!("name"),
                    json!("asc"),
                    json!([tag_id]),
                ],
            )
            .await
            .expect("browse_files");
        assert_eq!(browse_doc["total"], json!(1));
        assert_eq!(browse_doc["items"][0]["name"], json!("季度预算报告.pdf"));
        assert_eq!(browse_doc["items"][0]["tags"], json!("财务"));

        // 5. dir_tree & dir_tree_children
        let dt = router.dispatch("dir_tree", vec![]).await.expect("dir_tree");
        assert!(!dt["tree"].as_array().unwrap().is_empty());

        let dt_children = router
            .dispatch("dir_tree_children", vec![json!(docs_dir.to_string_lossy())])
            .await
            .expect("dir_tree_children");
        let children = dt_children["children"].as_array().unwrap();
        assert!(
            children.iter().any(|c| c["name"] == json!("子目录")),
            "dir_tree_children 应包含 子目录: {dt_children}"
        );

        // 6. lib_stats（含 usn_service 与 vector_engine 透出）
        let stats = router
            .dispatch("lib_stats", vec![])
            .await
            .expect("lib_stats");
        assert_eq!(stats["files"], json!(8));
        assert!(stats["total_size"].as_u64().unwrap() > 8192);
        assert!(!stats["categories"].as_array().unwrap().is_empty());
        assert_eq!(stats["vector_engine"], json!("fb-vector-v2"));
        assert_eq!(
            stats["usn_service"]["service_name"],
            json!(fb_usn_svc::SERVICE_NAME)
        );

        // 7. content_search（只读 content.db FTS5）
        let cs_short = router
            .dispatch("content_search", vec![json!("预算"), json!(10)])
            .await
            .expect("content_search short");
        assert_eq!(cs_short["results"].as_array().unwrap().len(), 0);
        assert!(cs_short["reason"].as_str().unwrap().contains("3"));

        let cs_empty = router
            .dispatch("content_search", vec![json!("季度预算报告"), json!(10)])
            .await
            .expect("content_search empty db");
        assert_eq!(cs_empty["results"].as_array().unwrap().len(), 0);

        // 8. file_hash
        let hash_a = router
            .dispatch("file_hash", vec![json!(dup_a.to_string_lossy()), json!("sha256")])
            .await
            .expect("file_hash a");
        let hash_b = router
            .dispatch("file_hash", vec![json!(dup_b.to_string_lossy())])
            .await
            .expect("file_hash b");
        assert_eq!(hash_a["ok"], json!(true));
        assert_eq!(hash_a["hash"], hash_b["hash"]);
        assert_eq!(hash_a["hash"].as_str().unwrap().len(), 64);

        // 9. find_duplicates & dedupe_cleanup(dry_run=true) & quarantine_status
        let dups = router
            .dispatch(
                "find_duplicates",
                vec![json!([
                    { "path": dup_a.to_string_lossy(), "size": 4096 },
                    { "path": dup_b.to_string_lossy(), "size": 4096 },
                    { "path": pdf_path.to_string_lossy(), "size": 33 }
                ])],
            )
            .await
            .expect("find_duplicates");
        assert_eq!(dups["groups"].as_array().unwrap().len(), 1);
        assert_eq!(dups["total_waste"], json!(4096));

        let dry = router
            .dispatch(
                "dedupe_cleanup",
                vec![dups["groups"].clone(), json!("newest"), json!(true)],
            )
            .await
            .expect("dedupe_cleanup dry_run");
        assert_eq!(dry["moved"], json!(1));
        assert_eq!(dry["dry_run"], json!(true));
        assert!(dup_a.exists() && dup_b.exists());

        let q_stat = router
            .dispatch("quarantine_status", vec![])
            .await
            .expect("quarantine_status");
        assert_eq!(q_stat["total_files"], json!(0));

        // 10. list_empty_dirs（自底向上）
        let empty_res = router
            .dispatch("list_empty_dirs", vec![json!(root_dir.to_string_lossy())])
            .await
            .expect("list_empty_dirs");
        let empty_dirs = empty_res["dirs"].as_array().unwrap();
        assert!(empty_dirs
            .iter()
            .any(|d| d.as_str().unwrap().ends_with("内层空目录")));
        assert!(empty_dirs
            .iter()
            .any(|d| d.as_str().unwrap().ends_with("空目录")));

        // 11. space_analysis & find_conflict_files
        let space = router
            .dispatch("space_analysis", vec![json!(root_dir.to_string_lossy())])
            .await
            .expect("space_analysis");
        assert_eq!(space["total_files"], json!(8));
        assert!(space["total"].as_u64().unwrap() > 8192);
        assert!(!space["by_dir"].as_array().unwrap().is_empty());
        assert!(!space["by_category"].as_array().unwrap().is_empty());

        let conflicts = router
            .dispatch("find_conflict_files", vec![])
            .await
            .expect("find_conflict_files");
        assert!(conflicts["items"].is_array());

        // 12. rename_files -> 验证磁盘、MemIndex 实时同步、operations 日志与 user.db sync_outbox！
        let rename_res = router
            .dispatch(
                "rename_files",
                vec![json!([{
                    "src": note_path.to_string_lossy(),
                    "new_name": "deep_note_renamed.txt"
                }])],
            )
            .await
            .expect("rename_files");
        let rename_batch_id = rename_res["batch_id"].as_str().unwrap().to_string();
        assert_eq!(rename_res["results"][0]["ok"], json!(true));
        let renamed_path = sub_dir.join("deep_note_renamed.txt");
        assert!(renamed_path.is_file() && !note_path.exists());

        // 验证 sync_outbox 写入 path_moved
        let outbox = delegate
            .user_repo()
            .list_pending_outbox(0, 50)
            .expect("list_pending_outbox");
        assert!(
            outbox.iter().any(|ev| {
                ev.kind == "path_moved"
                    && ev.src_path.ends_with("deep_note.txt")
                    && ev.dst_path.ends_with("deep_note_renamed.txt")
            }),
            "rename_files 必须同步写入 user.db sync_outbox(path_moved): {outbox:?}"
        );

        // 验证 MemIndex 实时同步
        let qs_renamed = router
            .dispatch("quick_search", vec![json!("deep_note_renamed"), json!(5)])
            .await
            .expect("quick_search renamed");
        assert_eq!(qs_renamed["items"].as_array().unwrap().len(), 1);

        // history / batch_operations / undo_batch / redo_batch
        let hist = router.dispatch("history", vec![]).await.expect("history");
        assert!(!hist["batches"].as_array().unwrap().is_empty());
        let bops = router
            .dispatch("batch_operations", vec![json!(rename_batch_id)])
            .await
            .expect("batch_operations");
        assert_eq!(bops["ops"].as_array().unwrap().len(), 1);

        let undo = router
            .dispatch("undo_batch", vec![json!(rename_batch_id)])
            .await
            .expect("undo_batch");
        assert_eq!(undo["undone"], json!(1));
        assert!(note_path.is_file() && !renamed_path.exists());

        let redo = router
            .dispatch("redo_batch", vec![json!(rename_batch_id)])
            .await
            .expect("redo_batch");
        assert_eq!(redo["redone"], json!(1));
        assert!(renamed_path.is_file() && !note_path.exists());

        // 13. transfer_files(copy)
        let copy_res = router
            .dispatch(
                "transfer_files",
                vec![
                    json!([renamed_path.to_string_lossy()]),
                    json!(move_dest.to_string_lossy()),
                    json!("copy"),
                ],
            )
            .await
            .expect("transfer_files copy");
        assert_eq!(copy_res["ok"], json!(true));
        assert!(move_dest.join("deep_note_renamed.txt").is_file());

        // 14. trash_files & trash_empty_dirs（严格走 MockTrashExecutor，不碰真实系统回收站！）
        let trash_res = router
            .dispatch("trash_files", vec![json!([trash_target.to_string_lossy()])])
            .await
            .expect("trash_files");
        assert_eq!(trash_res["results"][0]["ok"], json!(true));
        assert!(!trash_target.exists());

        let trash_empty = router
            .dispatch(
                "trash_empty_dirs",
                vec![json!([
                    empty_inner.to_string_lossy(),
                    empty_outer.to_string_lossy()
                ])],
            )
            .await
            .expect("trash_empty_dirs");
        assert_eq!(trash_empty["results"][0]["ok"], json!(true));
        assert_eq!(trash_empty["results"][1]["ok"], json!(true));
        assert_eq!(mock_trash.recorded().len(), 3);

        // 14b. dedupe_cleanup(dry_run=false) -> quarantine_status -> quarantine_purge（走 MockTrashExecutor）
        let real_dedupe = router
            .dispatch(
                "dedupe_cleanup",
                vec![
                    dups["groups"].clone(),
                    json!("shortest_path"),
                    json!(false),
                    json!([dup_a.to_string_lossy()]),
                ],
            )
            .await
            .expect("dedupe_cleanup real");
        assert_eq!(real_dedupe["moved"], json!(1));
        assert_eq!(real_dedupe["kept"], json!(1));
        assert!(dup_a.exists() && !dup_b.exists());

        let q_after = router
            .dispatch("quarantine_status", vec![])
            .await
            .expect("quarantine_status after dedupe");
        assert_eq!(q_after["total_files"], json!(1));
        assert_eq!(q_after["total_size"], json!(4096));

        let q_purge = router
            .dispatch("quarantine_purge", vec![json!(null)])
            .await
            .expect("quarantine_purge");
        assert_eq!(q_purge["ok"], json!(true));
        assert_eq!(q_purge["purged"], json!(1));
        assert_eq!(mock_trash.recorded().len(), 4);

        // 15. rules / is_image_file / export_csv / find_similar_images
        let add_rule = router
            .dispatch("add_rule", vec![json!(".xyz"), json!("数据"), json!("自定义")])
            .await
            .expect("add_rule");
        assert_eq!(add_rule["ok"], json!(true));
        let rules = router
            .dispatch("get_rules", vec![])
            .await
            .expect("get_rules");
        assert!(rules["rules"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["pattern"] == json!("xyz") && r["custom"] == json!(true)));
        let del_rule = router
            .dispatch("delete_rule", vec![json!("xyz")])
            .await
            .expect("delete_rule");
        assert_eq!(del_rule["ok"], json!(true));

        assert_eq!(
            router
                .dispatch("is_image_file", vec![json!("C:\\demo\\pic.WEBP")])
                .await
                .unwrap(),
            json!(true)
        );
        assert_eq!(
            router
                .dispatch("is_image_file", vec![json!("C:\\demo\\doc.pdf")])
                .await
                .unwrap(),
            json!(false)
        );

        let csv_res = router
            .dispatch("export_csv", vec![json!("PDF")])
            .await
            .expect("export_csv");
        assert_eq!(csv_res["count"], json!(1));
        let csv_text = csv_res["csv"].as_str().unwrap();
        assert!(csv_text.starts_with('\u{FEFF}'));
        assert!(csv_text.contains("季度预算报告.pdf"));

        let sim = router
            .dispatch("find_similar_images", vec![json!([]), json!(10)])
            .await
            .expect("find_similar_images");
        assert_eq!(sim["groups"].as_array().unwrap().len(), 0);

        // 16. remove_watch_root
        let rm = router
            .dispatch("remove_watch_root", vec![json!(root_id)])
            .await
            .expect("remove_watch_root");
        assert_eq!(rm["ok"], json!(true));

        // 终极断言：以上全部原生调用从未启动 Python Sidecar！
        assert!(
            !sidecar.is_running(),
            "全部 catalog 与 fsops 原生调用严禁拉起 Python Sidecar"
        );
    }

    #[tokio::test]
    async fn mem_index_snapshot_fast_load_and_corrupt_fallback() {
        let tmp = TempDir::new().expect("tempdir");
        let data_dir = tmp.path().join("data");
        let root_dir = tmp.path().join("docs");
        fs::create_dir_all(&root_dir).unwrap();
        fs::write(root_dir.join("合同归档.pdf"), b"%PDF-1.4 sample").unwrap();

        // 首次启动：无快照，扫描后落盘 catalog_mem.bin
        let sidecar1 = Arc::new(AppDelegate::build_default_sidecar(&data_dir));
        let d1 = Arc::new(AppDelegate::new(&data_dir, sidecar1.clone()).expect("d1"));
        assert!(!d1.loaded_from_snapshot());
        let r1 = Router::new(
            ThumbService::new(tmp.path().join("thumbs")),
            Arc::new(DummyShell),
            d1.clone(),
        );
        r1.dispatch("add_watch_root", vec![json!(root_dir.to_string_lossy())])
            .await
            .unwrap();
        wait_for_scheduler_idle(d1.scheduler(), 15_000).await;
        assert_eq!(d1.mem_index().read().unwrap().len(), 1);
        assert!(!sidecar1.is_running());
        drop(r1);
        drop(d1);

        // 二次启动：直接从 catalog_mem.bin 快照冷载
        let sidecar2 = Arc::new(AppDelegate::build_default_sidecar(&data_dir));
        let d2 = AppDelegate::new(&data_dir, sidecar2.clone()).expect("d2");
        assert!(d2.loaded_from_snapshot(), "应从有效 catalog_mem.bin 快速加载");
        assert_eq!(d2.mem_index().read().unwrap().len(), 1);
        assert!(!sidecar2.is_running());
        drop(d2);

        // 破坏快照后三次启动：自动回退从 catalog.db 重建并恢复
        fs::write(data_dir.join(MEM_SNAPSHOT_FILENAME), b"CORRUPT_SNAPSHOT_DATA").unwrap();
        let sidecar3 = Arc::new(AppDelegate::build_default_sidecar(&data_dir));
        let d3 = AppDelegate::new(&data_dir, sidecar3.clone()).expect("d3");
        assert!(
            !d3.loaded_from_snapshot(),
            "损坏快照应回退从 catalog.db 重建"
        );
        assert_eq!(d3.mem_index().read().unwrap().len(), 1);
        assert!(!sidecar3.is_running());
    }

    #[test]
    fn fts_match_expr_uses_unicode_char_count_and_escapes_quotes() {
        use crate::commands_catalog::build_fts_match_expr;
        assert_eq!(build_fts_match_expr("预算"), None);
        assert_eq!(build_fts_match_expr("ab"), None);
        assert_eq!(
            build_fts_match_expr("预算表"),
            Some("\"预算表\"".to_string())
        );
        assert_eq!(
            build_fts_match_expr("第 3 遍"),
            Some("\"第 3 遍\"".to_string())
        );
        assert_eq!(
            build_fts_match_expr("年度 \"核心\" 预算报告"),
            Some("\"\"\"核心\"\"\" AND \"预算报告\"".to_string())
        );
    }

    #[test]
    fn usn_service_readonly_status_probe_succeeds_without_elevation() {
        let tmp = TempDir::new().expect("tempdir");
        let sidecar = Arc::new(AppDelegate::build_default_sidecar(tmp.path()));
        let delegate = AppDelegate::new(tmp.path(), sidecar.clone()).expect("delegate");

        let report = delegate.usn_service_status();
        assert_eq!(report["service_name"], json!(fb_usn_svc::SERVICE_NAME));
        assert!(report["installed"].is_boolean());
        assert!(report["running"].is_boolean());
        assert!(report["state"].is_string());
        assert!(!sidecar.is_running());
    }

    #[tokio::test]
    async fn app_delegate_routes_storage_natively_and_sidecar_lazily() {
        let tmp = TempDir::new().expect("tempdir");
        let sidecar = Arc::new(AppDelegate::build_default_sidecar(tmp.path()));
        let delegate = Arc::new(AppDelegate::new(tmp.path(), sidecar.clone()).expect("delegate"));
        let thumb = ThumbService::new(tmp.path().join("thumbs"));
        let router = Router::new(thumb, Arc::new(DummyShell), delegate);

        // 1. 纯 Rust 存储操作：绝不触发 Sidecar 启动
        let add_fav = router
            .dispatch("add_favorite", vec![json!("C:\\demo\\a.pdf"), json!("重要")])
            .await
            .expect("add_favorite");
        assert_eq!(add_fav["ok"], json!(true));
        assert!(!sidecar.is_running(), "Rust 存储调用不应拉起 Sidecar");

        let favs = router
            .dispatch("list_favorites", vec![])
            .await
            .expect("list_favorites");
        assert_eq!(favs["items"].as_array().unwrap().len(), 1);

        let is_fav = router
            .dispatch("is_favorite", vec![json!("C:\\demo\\a.pdf")])
            .await
            .expect("is_favorite");
        assert_eq!(is_fav["favorited"], json!(true));

        let ui_st = router
            .dispatch("get_ui_state", vec![])
            .await
            .expect("get_ui_state");
        assert!(ui_st["state"].is_object());

        let excl = router
            .dispatch("list_excludes", vec![])
            .await
            .expect("list_excludes");
        assert!(excl["rules"].is_array());

        let baks = router
            .dispatch("list_backups", vec![])
            .await
            .expect("list_backups");
        assert!(baks["backups"].is_array());

        let disk = router
            .dispatch("disk_status", vec![])
            .await
            .expect("disk_status");
        assert!(disk["free_gb"].as_f64().unwrap_or(0.0) > 0.0);
        assert!(!sidecar.is_running());

        // 2. Sidecar 方法：按需透明冷启真实 Python worker 并优雅关闭
        let rec = router
            .dispatch("recommend_model", vec![])
            .await
            .expect("recommend_model via sidecar");
        assert!(rec.get("local").is_some(), "unexpected recommend_model: {rec}");
        assert!(sidecar.is_running());

        let _ = sidecar.shutdown("test_done").await;
        assert!(!sidecar.is_running());
    }
}
