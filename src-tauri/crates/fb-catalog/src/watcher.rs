//! 基于 `notify` v8（Windows `ReadDirectoryChangesW`）的多根实时目录监控器。
//!
//! 核心能力：
//! - 父子嵌套监控根去重（`deduplicate_watch_roots`），避免 `ReadDirectoryChangesW` 重复投递；
//! - 过滤临时文件、系统/跳过目录、自定义排除路径与应用自身内部文件（SQLite WAL 等）；
//! - 窗口防抖与批合并事件输出（同路径多次写入合并为单条 `Upsert`，删除目录吸收其下挂起子事件）。

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use notify::event::{CreateKind, ModifyKind, RemoveKind, RenameMode};
use notify::{Config, Event, EventKind, RecommendedWatcher, RecursiveMode, Watcher};
use serde::{Deserialize, Serialize};
use tracing::{debug, warn};

use crate::error::CatalogResult;
use crate::rules::{
    is_app_internal_path, is_path_under_skip_or_exclude_under_roots, is_temp_file,
    normalize_path_for_prefix, normalize_str_for_prefix, path_matches_prefix,
};

/// 监控器防抖合并后输出的语义化文件事件。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum WatchEvent {
    Upsert { path: PathBuf },
    RemoveFile { path: PathBuf },
    RemoveDir { path: PathBuf },
    MoveDir { from: PathBuf, to: PathBuf },
}

/// 目录监控配置。
#[derive(Debug, Clone)]
pub struct WatcherConfig {
    /// 防抖窗口（默认 600ms；测试可设为 80~150ms）。
    pub debounce_window: Duration,
    /// 后台轮询与冲刷周期。
    pub tick_interval: Duration,
    /// 是否校验文件大小在窗口内稳定才触发 `Upsert`。
    pub require_size_stable: bool,
    /// 自定义排除目录前缀列表。
    pub excludes: Vec<String>,
    /// 应用自身数据目录（该目录下所有事件将被忽略）。
    pub app_data_dir: Option<PathBuf>,
    /// 是否跳过隐藏目录（`.` 开头）。
    pub skip_hidden: bool,
    /// 可选监控根目录集合（仅跳过根目录之下的相对 `SKIP_DIR_NAMES`/隐藏目录，不误伤根本身祖先路径）。
    pub watch_roots: Vec<PathBuf>,
}

impl Default for WatcherConfig {
    fn default() -> Self {
        Self {
            debounce_window: Duration::from_millis(600),
            tick_interval: Duration::from_millis(100),
            require_size_stable: true,
            excludes: Vec::new(),
            app_data_dir: None,
            skip_hidden: true,
            watch_roots: Vec::new(),
        }
    }
}

/// 原始待合并动作（供 `EventDebouncer` 离线单测与实时回调复用）。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RawWatchAction {
    TouchFile(PathBuf),
    RemoveFile(PathBuf),
    RemoveDir(PathBuf),
    MoveFile { from: PathBuf, to: PathBuf },
    MoveDir { from: PathBuf, to: PathBuf },
}

/// 父子嵌套监控根去重：按规范化路径长度升序保留最顶层根，剔除已被父目录递归覆盖的子目录。
///
/// 例如同时传入 `[C:\Users\Alice\Desktop, C:\, D:\foo, D:\foobar, D:\foo\bar]`，
/// 去重后保留 `[C:\, D:\foo, D:\foobar]`（严格段边界，`D:\foo` 不误杀 `D:\foobar`）。
pub fn deduplicate_watch_roots(roots: &[PathBuf]) -> Vec<PathBuf> {
    let mut entries: Vec<(String, PathBuf)> = roots
        .iter()
        .filter(|p| !p.as_os_str().is_empty())
        .map(|p| (normalize_path_for_prefix(p), p.clone()))
        .collect();

    entries.sort_by(|a, b| a.0.len().cmp(&b.0.len()).then_with(|| a.0.cmp(&b.0)));

    let mut kept_norms: Vec<String> = Vec::new();
    let mut kept_paths: Vec<PathBuf> = Vec::new();

    for (norm, original) in entries {
        if kept_norms
            .iter()
            .any(|parent| path_matches_prefix(&norm, parent))
        {
            continue;
        }
        kept_norms.push(norm);
        kept_paths.push(original);
    }

    kept_paths
}

struct PendingUpsert {
    path: PathBuf,
    size: Option<u64>,
    deadline: Instant,
}

/// 纯逻辑防抖批合并器（支持确定性时间推进单测）。
pub struct EventDebouncer {
    window: Duration,
    require_size_stable: bool,
    normalized_roots: Vec<String>,
    normalized_excludes: Vec<String>,
    app_data_dir: Option<PathBuf>,
    skip_hidden: bool,
    pending_upserts: HashMap<String, PendingUpsert>,
    pending_removes: HashMap<String, (PathBuf, Instant)>,
    pending_dir_removes: HashMap<String, (PathBuf, Instant)>,
    pending_dir_moves: Vec<(PathBuf, PathBuf, Instant)>,
}

impl EventDebouncer {
    pub fn new(config: &WatcherConfig) -> Self {
        let normalized_roots = config
            .watch_roots
            .iter()
            .map(|p| normalize_path_for_prefix(p))
            .filter(|s| !s.is_empty())
            .collect();
        let normalized_excludes = config
            .excludes
            .iter()
            .map(|s| normalize_str_for_prefix(s))
            .filter(|s| !s.is_empty())
            .collect();
        Self {
            window: config.debounce_window,
            require_size_stable: config.require_size_stable,
            normalized_roots,
            normalized_excludes,
            app_data_dir: config.app_data_dir.clone(),
            skip_hidden: config.skip_hidden,
            pending_upserts: HashMap::new(),
            pending_removes: HashMap::new(),
            pending_dir_removes: HashMap::new(),
            pending_dir_moves: Vec::new(),
        }
    }

    fn is_ignored_file(&self, path: &Path) -> bool {
        let s = path.to_string_lossy();
        is_temp_file(&s)
            || is_app_internal_path(path, self.app_data_dir.as_deref())
            || is_path_under_skip_or_exclude_under_roots(
                path,
                &self.normalized_roots,
                &self.normalized_excludes,
                self.skip_hidden,
            )
    }

    fn is_ignored_dir(&self, path: &Path) -> bool {
        if is_app_internal_path(path, self.app_data_dir.as_deref()) {
            return true;
        }
        if !self.normalized_excludes.is_empty() {
            let norm = normalize_path_for_prefix(path);
            if self
                .normalized_excludes
                .iter()
                .any(|ex| path_matches_prefix(&norm, ex))
            {
                return true;
            }
        }
        false
    }

    /// 注入一条原始事件并按当前时间戳 `now` 更新防抖状态。
    pub fn push(&mut self, action: RawWatchAction, now: Instant) {
        let deadline = now + self.window;
        match action {
            RawWatchAction::TouchFile(path) => {
                if self.is_ignored_file(&path) {
                    return;
                }
                let key = normalize_path_for_prefix(&path);
                // 同一路径重新创建/写入，撤销挂起的删除事件
                self.pending_removes.remove(&key);
                let size = if self.require_size_stable {
                    std::fs::metadata(&path).ok().map(|m| m.len())
                } else {
                    None
                };
                self.pending_upserts.insert(
                    key,
                    PendingUpsert {
                        path,
                        size,
                        deadline,
                    },
                );
            }
            RawWatchAction::RemoveFile(path) => {
                if is_app_internal_path(&path, self.app_data_dir.as_deref()) {
                    return;
                }
                let key = normalize_path_for_prefix(&path);
                self.pending_upserts.remove(&key);
                self.pending_removes.insert(key, (path, deadline));
            }
            RawWatchAction::RemoveDir(path) => {
                if self.is_ignored_dir(&path) {
                    return;
                }
                let dir_key = normalize_path_for_prefix(&path);
                // 目录删除直接吸收其下全部待处理的子文件 upsert / remove 事件
                self.pending_upserts
                    .retain(|k, _| !path_matches_prefix(k, &dir_key));
                self.pending_removes
                    .retain(|k, _| !path_matches_prefix(k, &dir_key));
                self.pending_dir_removes.insert(dir_key, (path, deadline));
            }
            RawWatchAction::MoveFile { from, to } => {
                self.push(RawWatchAction::RemoveFile(from), now);
                self.push(RawWatchAction::TouchFile(to), now);
            }
            RawWatchAction::MoveDir { from, to } => {
                if self.is_ignored_dir(&from) && self.is_ignored_dir(&to) {
                    return;
                }
                let from_key = normalize_path_for_prefix(&from);
                self.pending_upserts
                    .retain(|k, _| !path_matches_prefix(k, &from_key));
                self.pending_removes
                    .retain(|k, _| !path_matches_prefix(k, &from_key));
                self.pending_dir_removes.remove(&from_key);
                self.pending_dir_moves.push((from, to, deadline));
            }
        }
    }

    /// 冲刷所有已到期（且文件大小稳定）的批合并事件。
    pub fn flush_ready(&mut self, now: Instant) -> Vec<WatchEvent> {
        let mut out = Vec::new();

        // 1. 先输出目录级删除与移动（语义优先，确保子路径不再错乱）
        let mut ready_dir_keys = Vec::new();
        for (k, (_, dl)) in &self.pending_dir_removes {
            if now >= *dl {
                ready_dir_keys.push(k.clone());
            }
        }
        ready_dir_keys.sort();
        for k in ready_dir_keys {
            if let Some((path, _)) = self.pending_dir_removes.remove(&k) {
                out.push(WatchEvent::RemoveDir { path });
            }
        }

        let mut remaining_moves = Vec::new();
        for (from, to, dl) in self.pending_dir_moves.drain(..) {
            if now >= dl {
                out.push(WatchEvent::MoveDir { from, to });
            } else {
                remaining_moves.push((from, to, dl));
            }
        }
        self.pending_dir_moves = remaining_moves;

        // 2. 文件删除事件
        let mut ready_rm_keys = Vec::new();
        for (k, (_, dl)) in &self.pending_removes {
            if now >= *dl {
                ready_rm_keys.push(k.clone());
            }
        }
        ready_rm_keys.sort();
        for k in ready_rm_keys {
            if let Some((path, _)) = self.pending_removes.remove(&k) {
                out.push(WatchEvent::RemoveFile { path });
            }
        }

        // 3. 文件写入/创建防抖事件（含可选大小稳定检测）
        let mut ready_upsert_keys = Vec::new();
        for (k, item) in &mut self.pending_upserts {
            if now < item.deadline {
                continue;
            }
            if self.require_size_stable {
                let cur_size = std::fs::metadata(&item.path).ok().map(|m| m.len());
                if cur_size != item.size {
                    item.size = cur_size;
                    item.deadline = now + self.window;
                    continue;
                }
            }
            ready_upsert_keys.push(k.clone());
        }
        ready_upsert_keys.sort();
        for k in ready_upsert_keys {
            if let Some(item) = self.pending_upserts.remove(&k) {
                if !self.require_size_stable || item.path.is_file() {
                    out.push(WatchEvent::Upsert { path: item.path });
                }
            }
        }

        out
    }

    /// 是否还有未冲刷的挂起事件。
    pub fn has_pending(&self) -> bool {
        !self.pending_upserts.is_empty()
            || !self.pending_removes.is_empty()
            || !self.pending_dir_removes.is_empty()
            || !self.pending_dir_moves.is_empty()
    }
}

/// 将 `notify` 原始事件转换为 `RawWatchAction`（处理 Windows 下 `RenameMode::From/To/Both` 配对）。
struct NotifyTranslator {
    known_dirs: HashSet<String>,
    pending_rename_from: Option<(PathBuf, Instant)>,
}

impl NotifyTranslator {
    fn new() -> Self {
        Self {
            known_dirs: HashSet::new(),
            pending_rename_from: None,
        }
    }

    fn seed_dir(&mut self, dir: &Path) {
        self.known_dirs.insert(normalize_path_for_prefix(dir));
    }

    fn translate(&mut self, event: Event, now: Instant) -> Vec<RawWatchAction> {
        let mut actions = Vec::new();

        // 若上一次 Rename::From 超过 500ms 未配对到 To，将其落为删除
        if let Some((from_path, ts)) = self.pending_rename_from.as_ref() {
            if now.duration_since(*ts) > Duration::from_millis(500) {
                let old = from_path.clone();
                self.pending_rename_from = None;
                actions.push(self.make_remove_action(old));
            }
        }

        match event.kind {
            EventKind::Create(CreateKind::Folder) => {
                for p in event.paths {
                    self.seed_dir(&p);
                }
            }
            EventKind::Create(_) => {
                for p in event.paths {
                    if p.is_dir() {
                        self.seed_dir(&p);
                    } else {
                        actions.push(RawWatchAction::TouchFile(p));
                    }
                }
            }
            EventKind::Modify(ModifyKind::Name(RenameMode::Both)) => {
                if event.paths.len() >= 2 {
                    let from = event.paths[0].clone();
                    let to = event.paths[1].clone();
                    let from_key = normalize_path_for_prefix(&from);
                    let is_dir = to.is_dir() || self.known_dirs.remove(&from_key);
                    if is_dir {
                        self.seed_dir(&to);
                        actions.push(RawWatchAction::MoveDir { from, to });
                    } else {
                        actions.push(RawWatchAction::MoveFile { from, to });
                    }
                }
            }
            EventKind::Modify(ModifyKind::Name(RenameMode::From)) => {
                if let Some(from) = event.paths.into_iter().next() {
                    if let Some((prev, _)) = self.pending_rename_from.replace((from, now)) {
                        actions.push(self.make_remove_action(prev));
                    }
                }
            }
            EventKind::Modify(ModifyKind::Name(RenameMode::To)) => {
                if let Some(to) = event.paths.into_iter().next() {
                    if let Some((from, _)) = self.pending_rename_from.take() {
                        let from_key = normalize_path_for_prefix(&from);
                        let is_dir = to.is_dir() || self.known_dirs.remove(&from_key);
                        if is_dir {
                            self.seed_dir(&to);
                            actions.push(RawWatchAction::MoveDir { from, to });
                        } else {
                            actions.push(RawWatchAction::MoveFile { from, to });
                        }
                    } else if to.is_dir() {
                        self.seed_dir(&to);
                    } else {
                        actions.push(RawWatchAction::TouchFile(to));
                    }
                }
            }
            EventKind::Modify(_) => {
                for p in event.paths {
                    if p.is_dir() {
                        self.seed_dir(&p);
                    } else {
                        actions.push(RawWatchAction::TouchFile(p));
                    }
                }
            }
            EventKind::Remove(RemoveKind::Folder) => {
                for p in event.paths {
                    self.known_dirs.remove(&normalize_path_for_prefix(&p));
                    actions.push(RawWatchAction::RemoveDir(p));
                }
            }
            EventKind::Remove(RemoveKind::File) => {
                for p in event.paths {
                    actions.push(RawWatchAction::RemoveFile(p));
                }
            }
            EventKind::Remove(_) => {
                for p in event.paths {
                    actions.push(self.make_remove_action(p));
                }
            }
            _ => {}
        }

        actions
    }

    fn drain_stale_rename(&mut self, now: Instant) -> Option<RawWatchAction> {
        if let Some((_, ts)) = self.pending_rename_from.as_ref() {
            if now.duration_since(*ts) > Duration::from_millis(500) {
                let (old, _) = self.pending_rename_from.take()?;
                return Some(self.make_remove_action(old));
            }
        }
        None
    }

    fn make_remove_action(&mut self, path: PathBuf) -> RawWatchAction {
        let key = normalize_path_for_prefix(&path);
        if self.known_dirs.remove(&key) {
            RawWatchAction::RemoveDir(path)
        } else {
            RawWatchAction::RemoveFile(path)
        }
    }
}

/// 实时多根文件监控器：后台线程消费 `notify` 事件并按防抖窗口输出批事件。
pub struct CatalogWatcher {
    _watcher: RecommendedWatcher,
    active_roots: Vec<PathBuf>,
    stop: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
}

impl CatalogWatcher {
    /// 启动目录监控并返回 `(监控器实例, 防抖批事件接收通道)`。
    pub fn start(
        roots: &[PathBuf],
        config: WatcherConfig,
    ) -> CatalogResult<(Self, mpsc::Receiver<Vec<WatchEvent>>)> {
        let deduped = deduplicate_watch_roots(roots);
        let (raw_tx, raw_rx) = mpsc::channel::<notify::Result<Event>>();
        let (batch_tx, batch_rx) = mpsc::channel::<Vec<WatchEvent>>();

        let mut watcher = RecommendedWatcher::new(
            move |res| {
                let _ = raw_tx.send(res);
            },
            Config::default(),
        )?;

        let mut active_roots = Vec::new();
        for root in deduped {
            if !root.is_dir() {
                continue;
            }
            match watcher.watch(&root, RecursiveMode::Recursive) {
                Ok(()) => active_roots.push(root),
                Err(e) => {
                    warn!(root = %root.display(), error = %e, "failed to watch root");
                }
            }
        }

        let mut config = config;
        if config.watch_roots.is_empty() {
            config.watch_roots = active_roots.clone();
        }

        let stop = Arc::new(AtomicBool::new(false));
        let stop_flag = Arc::clone(&stop);
        let tick = config.tick_interval.max(Duration::from_millis(20));

        let worker = thread::Builder::new()
            .name("fb-catalog-watcher".to_string())
            .spawn(move || {
                let mut translator = NotifyTranslator::new();
                let mut debouncer = EventDebouncer::new(&config);

                while !stop_flag.load(Ordering::Relaxed) {
                    match raw_rx.recv_timeout(tick) {
                        Ok(Ok(ev)) => {
                            let now = Instant::now();
                            for action in translator.translate(ev, now) {
                                debouncer.push(action, now);
                            }
                            // 排空队列中已到达的事件减少唤醒次数
                            while let Ok(res) = raw_rx.try_recv() {
                                if let Ok(more_ev) = res {
                                    let t = Instant::now();
                                    for action in translator.translate(more_ev, t) {
                                        debouncer.push(action, t);
                                    }
                                }
                            }
                        }
                        Ok(Err(e)) => {
                            warn!(error = %e, "notify watcher channel error");
                        }
                        Err(mpsc::RecvTimeoutError::Timeout) => {}
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                    }

                    let now = Instant::now();
                    if let Some(stale) = translator.drain_stale_rename(now) {
                        debouncer.push(stale, now);
                    }
                    let batch = debouncer.flush_ready(now);
                    if !batch.is_empty() && batch_tx.send(batch).is_err() {
                        break;
                    }
                }
                debug!("fb-catalog-watcher worker stopped");
            })?;

        Ok((
            Self {
                _watcher: watcher,
                active_roots,
                stop,
                worker: Some(worker),
            },
            batch_rx,
        ))
    }

    /// 返回去重后实际生效的监控根目录列表。
    pub fn active_roots(&self) -> &[PathBuf] {
        &self.active_roots
    }

    /// 优雅停止监控器并等待后台线程退出。
    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(handle) = self.worker.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for CatalogWatcher {
    fn drop(&mut self) {
        self.stop();
    }
}
