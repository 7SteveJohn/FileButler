//! 四库单写者连接引擎（`SingleWriterDb` + 只读 WAL 池 + `MultiDbManager` + 安全 `VACUUM` + 在线 gzip 备份）。
//!
//! 单写者铁律（Single-Writer per DB）：
//! - Host（Rust 主进程）：
//!   - `user.db` / `catalog.db`：1 条专职写线程 Actor 串行写 + 4 条只读 WAL 连接池并行读；
//!   - `content.db` / `knowledge.db`：严格只读 WAL 连接池（`SQLITE_OPEN_READ_ONLY` + `PRAGMA query_only=ON`），
//!     任何写请求立即返回 [`StorageError::ReadOnly`]。

use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::fs::{self, File};
use std::io::{BufReader, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::sync::{mpsc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::Context;
use flate2::write::GzEncoder;
use flate2::Compression;
use rusqlite::{ffi, Connection, OpenFlags, Transaction, TransactionBehavior};
use serde::{Deserialize, Serialize};
use tracing::{debug, info, warn};

use crate::datadir;
use crate::error::{StorageError, StorageResult};
use crate::schema::{self, DbKind};

/// 默认只读 WAL 连接池大小。
pub const DEFAULT_READ_POOL_SIZE: usize = 4;

/// 默认 SQLite `busy_timeout`（毫秒）。
pub const DEFAULT_BUSY_TIMEOUT_MS: u64 = 15_000;

/// 默认 `PRAGMA mmap_size`（256 MB，与既有调优一致）。
pub const DEFAULT_MMAP_SIZE: i64 = 268_435_456;

/// 默认 `PRAGMA cache_size`（约 4 MB / 连接）。
pub const DEFAULT_CACHE_SIZE: i64 = -4_000;

/// `user.db` 备份轮转默认保留份数（绝不误删唯一最新一份）。
pub const USER_BACKUP_KEEP: usize = 20;

const HOST_ROLE: &str = "host";

// ---------------------------------------------------------------------------
// 固定大小只读 WAL 连接池（支持安全 VACUUM 时暂停/恢复 mmap）
// ---------------------------------------------------------------------------

struct PoolState {
    conns: Vec<Connection>,
    suspended: bool,
}

/// 固定大小的只读 SQLite WAL 连接池。
///
/// 每条连接均以 `SQLITE_OPEN_READ_ONLY` 打开，并施加：
/// - `PRAGMA query_only = ON`
/// - `PRAGMA busy_timeout = 15000`
/// - `PRAGMA mmap_size = 268435456`
/// - `PRAGMA cache_size = -4000`
pub struct ReadOnlyPool {
    path: PathBuf,
    capacity: usize,
    mmap_size: i64,
    state: Mutex<PoolState>,
    cvar: Condvar,
}

impl ReadOnlyPool {
    /// 打开指定数据库的固定大小只读连接池。
    pub fn open(path: impl AsRef<Path>, size: usize) -> StorageResult<Self> {
        let cap = size.max(1);
        let db_path = path.as_ref().to_path_buf();
        let mut conns = Vec::with_capacity(cap);
        for _ in 0..cap {
            conns.push(open_readonly_connection(&db_path, DEFAULT_MMAP_SIZE)?);
        }
        Ok(Self {
            path: db_path,
            capacity: cap,
            mmap_size: DEFAULT_MMAP_SIZE,
            state: Mutex::new(PoolState {
                conns,
                suspended: false,
            }),
            cvar: Condvar::new(),
        })
    }

    /// 池容量（固定连接数）。
    pub fn capacity(&self) -> usize {
        self.capacity
    }

    /// 对应数据库文件路径。
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// 从只读池借出一条连接执行只读闭包，结束后（含 panic）自动归还。
    pub fn read<F, T>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Connection) -> StorageResult<T>,
    {
        let mut guard = self
            .state
            .lock()
            .map_err(|_| StorageError::System("只读连接池锁已损坏".into()))?;
        while guard.suspended || guard.conns.is_empty() {
            guard = self
                .cvar
                .wait(guard)
                .map_err(|_| StorageError::System("只读连接池条件变量等待失败".into()))?;
        }
        let conn = guard.conns.pop().expect("pool checked non-empty");
        drop(guard);

        let lease = ReadLease {
            pool: self,
            conn: Some(conn),
        };
        f(lease.conn.as_ref().expect("lease owns connection"))
    }

    /// 暂停本池全部连接的 mmap（`PRAGMA mmap_size = 0`），用于安全 `VACUUM`。
    ///
    /// 会等待所有在途只读请求归还连接后再撤掉全部映射；返回的 Guard 在 `Drop` 时
    /// 自动恢复 `PRAGMA mmap_size = DEFAULT_MMAP_SIZE` 并归还所有连接唤醒等待者。
    pub fn suspend_mmap(&self) -> StorageResult<MmapSuspendGuard<'_>> {
        let mut guard = self
            .state
            .lock()
            .map_err(|_| StorageError::System("只读连接池锁已损坏".into()))?;

        // 等待其他 VACUUM 结束
        while guard.suspended {
            guard = self
                .cvar
                .wait(guard)
                .map_err(|_| StorageError::System("只读连接池条件变量等待失败".into()))?;
        }
        guard.suspended = true;

        // 排空所有借出的只读连接，确保无任何活连接继续 mmap 映射数据库文件
        while guard.conns.len() < self.capacity {
            guard = self
                .cvar
                .wait(guard)
                .map_err(|_| StorageError::System("等待只读连接归还失败".into()))?;
        }

        let held = std::mem::take(&mut guard.conns);
        drop(guard);

        // 先构造 RAII Guard：若中途某条 PRAGMA 失败，Drop 仍会自动恢复并归还全部连接。
        let mut suspend_guard = MmapSuspendGuard {
            pool: self,
            conns: held,
        };
        for conn in &mut suspend_guard.conns {
            conn.pragma_update(None, "mmap_size", 0_i64)?;
        }
        Ok(suspend_guard)
    }
}

struct ReadLease<'a> {
    pool: &'a ReadOnlyPool,
    conn: Option<Connection>,
}

impl Drop for ReadLease<'_> {
    fn drop(&mut self) {
        if let Some(conn) = self.conn.take() {
            if let Ok(mut guard) = self.pool.state.lock() {
                guard.conns.push(conn);
                self.pool.cvar.notify_all();
            }
        }
    }
}

/// 暂停只读池 mmap 的 RAII 守卫；释放时必定恢复 `mmap_size` 并放回所有连接。
pub struct MmapSuspendGuard<'a> {
    pool: &'a ReadOnlyPool,
    conns: Vec<Connection>,
}

impl Drop for MmapSuspendGuard<'_> {
    fn drop(&mut self) {
        let mut conns = std::mem::take(&mut self.conns);
        for conn in &mut conns {
            if let Err(e) = conn.pragma_update(None, "mmap_size", self.pool.mmap_size) {
                warn!(path = %self.pool.path.display(), error = %e, "failed to resume readonly mmap_size");
            }
        }
        if let Ok(mut guard) = self.pool.state.lock() {
            guard.conns = conns;
            guard.suspended = false;
            self.pool.cvar.notify_all();
        }
    }
}

fn open_readonly_connection(path: &Path, mmap_size: i64) -> StorageResult<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(DEFAULT_BUSY_TIMEOUT_MS))?;
    conn.pragma_update(None, "query_only", "ON")?;
    conn.pragma_update(None, "cache_size", DEFAULT_CACHE_SIZE)?;
    if mmap_size > 0 {
        conn.pragma_update(None, "mmap_size", mmap_size)?;
    } else {
        conn.pragma_update(None, "mmap_size", 0_i64)?;
    }
    Ok(conn)
}

fn open_readwrite_connection(path: &Path, mmap_size: i64) -> StorageResult<Connection> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(DEFAULT_BUSY_TIMEOUT_MS))?;
    let mode: String = conn.pragma_query_value(None, "journal_mode", |r| r.get(0))?;
    if !mode.eq_ignore_ascii_case("wal") {
        let _: String = conn.pragma_update_and_check(None, "journal_mode", "WAL", |r| r.get(0))?;
    }
    conn.pragma_update(None, "foreign_keys", "ON")?;
    conn.pragma_update(None, "synchronous", "NORMAL")?;
    conn.pragma_update(None, "cache_size", DEFAULT_CACHE_SIZE)?;
    if mmap_size > 0 {
        conn.pragma_update(None, "mmap_size", mmap_size)?;
    } else {
        conn.pragma_update(None, "mmap_size", 0_i64)?;
    }
    Ok(conn)
}

// ---------------------------------------------------------------------------
// SingleWriterDb：1 条专职写线程 Actor + 固定大小只读 WAL 连接池
// ---------------------------------------------------------------------------

enum WriteCommand {
    Exec(Box<dyn FnOnce(&mut Connection) + Send + 'static>),
    Shutdown,
}

/// 单库安全 `VACUUM` 结果。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VacuumResult {
    pub ok: bool,
    pub db: DbKind,
    pub before: u64,
    pub after: u64,
}

/// 单库单写者引擎：1 条专职写线程 Actor（`mpsc`）串行执行全部写事务 + 4 条只读 WAL 连接池。
pub struct SingleWriterDb {
    kind: DbKind,
    path: PathBuf,
    tx: Option<mpsc::Sender<WriteCommand>>,
    writer_handle: Option<JoinHandle<()>>,
    read_pool: ReadOnlyPool,
}

impl SingleWriterDb {
    /// 打开单库单写者引擎（默认 4 条只读连接）。
    pub fn open(path: impl AsRef<Path>, kind: DbKind) -> StorageResult<Self> {
        Self::open_with_pool_size(path, kind, DEFAULT_READ_POOL_SIZE)
    }

    /// 打开单库单写者引擎，可自定义只读连接池大小。
    pub fn open_with_pool_size(
        path: impl AsRef<Path>,
        kind: DbKind,
        read_pool_size: usize,
    ) -> StorageResult<Self> {
        let db_path = path.as_ref().to_path_buf();
        let (cmd_tx, cmd_rx) = mpsc::channel::<WriteCommand>();
        let (ready_tx, ready_rx) = mpsc::sync_channel::<StorageResult<()>>(1);

        let writer_path = db_path.clone();
        let thread_name = format!("fb-writer-{}", kind.short_name());
        let handle = thread::Builder::new()
            .name(thread_name)
            .spawn(move || {
                let mut conn = match open_readwrite_connection(&writer_path, DEFAULT_MMAP_SIZE) {
                    Ok(c) => {
                        let _ = ready_tx.send(Ok(()));
                        c
                    }
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };

                while let Ok(cmd) = cmd_rx.recv() {
                    match cmd {
                        WriteCommand::Exec(job) => job(&mut conn),
                        WriteCommand::Shutdown => break,
                    }
                }
                debug!(db = %kind, "single-writer actor exited cleanly");
            })?;

        match ready_rx.recv() {
            Ok(Ok(())) => {}
            Ok(Err(e)) => {
                let _ = handle.join();
                return Err(e);
            }
            Err(_) => {
                let _ = handle.join();
                return Err(StorageError::WriterChannelClosed);
            }
        }

        // 写连接已确保库文件存在且 WAL 生效，接着建立只读 WAL 池。
        let read_pool = match ReadOnlyPool::open(&db_path, read_pool_size) {
            Ok(pool) => pool,
            Err(e) => {
                let _ = cmd_tx.send(WriteCommand::Shutdown);
                let _ = handle.join();
                return Err(e);
            }
        };

        Ok(Self {
            kind,
            path: db_path,
            tx: Some(cmd_tx),
            writer_handle: Some(handle),
            read_pool,
        })
    }

    /// 对应数据库类型。
    pub fn kind(&self) -> DbKind {
        self.kind
    }

    /// 对应数据库文件路径。
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// 只读池容量。
    pub fn read_pool_size(&self) -> usize {
        self.read_pool.capacity()
    }

    /// 在只读 WAL 连接池上执行只读查询。
    pub fn read<F, T>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Connection) -> StorageResult<T>,
    {
        self.read_pool.read(f)
    }

    /// 在专职写线程上串行执行一个 `BEGIN IMMEDIATE` 事务；闭包返回 `Ok` 自动提交，返回 `Err` 自动回滚。
    pub fn write<F, T>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Transaction<'_>) -> StorageResult<T> + Send + 'static,
        T: Send + 'static,
    {
        self.write_raw(move |conn| {
            let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
            let out = f(&tx)?;
            tx.commit()?;
            Ok(out)
        })
    }

    /// 在专职写线程上直接操作 `&mut Connection`（用于 `VACUUM`、`PRAGMA` 等非事务语句）。
    pub fn write_raw<F, T>(&self, f: F) -> StorageResult<T>
    where
        F: FnOnce(&mut Connection) -> StorageResult<T> + Send + 'static,
        T: Send + 'static,
    {
        let sender = self
            .tx
            .as_ref()
            .ok_or(StorageError::WriterChannelClosed)?;
        let (reply_tx, reply_rx) = mpsc::sync_channel::<StorageResult<T>>(1);
        sender
            .send(WriteCommand::Exec(Box::new(move |conn| {
                let res = f(conn);
                let _ = reply_tx.send(res);
            })))
            .map_err(|_| StorageError::WriterChannelClosed)?;
        reply_rx
            .recv()
            .map_err(|_| StorageError::WriterChannelClosed)?
    }

    /// 安全执行 `VACUUM`：
    /// 1. 磁盘可用空间预检（>= 2 倍库体积）；
    /// 2. 暂停该库只读池全部连接 `mmap_size = 0`；
    /// 3. 写线程置 `mmap_size = 0` → `VACUUM` → `PRAGMA wal_checkpoint(TRUNCATE)` → 恢复写连接 `mmap_size`；
    /// 4. 自动恢复只读池 `mmap_size = 268435456`。
    pub fn vacuum(&self) -> StorageResult<VacuumResult> {
        let before = file_size_or_zero(&self.path);
        if let Some(parent) = self.path.parent() {
            if let Ok((free_bytes, _)) = datadir::query_disk_space_win32(parent) {
                let required = before.saturating_mul(2);
                if free_bytes < required {
                    return Err(StorageError::DiskSpaceInsufficient {
                        required_bytes: required,
                        free_bytes,
                    });
                }
            }
        }

        // 先暂停只读连接池全部 mmap，排空在途只读请求。
        let _mmap_guard = self.read_pool.suspend_mmap()?;

        self.write_raw(|conn| {
            conn.pragma_update(None, "mmap_size", 0_i64)?;
            let run_res: StorageResult<()> = (|| {
                conn.execute_batch("VACUUM; PRAGMA wal_checkpoint(TRUNCATE);")?;
                Ok(())
            })();
            // 无论 VACUUM 成败都恢复写连接的 mmap_size
            if let Err(e) = conn.pragma_update(None, "mmap_size", DEFAULT_MMAP_SIZE) {
                warn!(error = %e, "failed to restore writer mmap_size after VACUUM");
            }
            run_res
        })?;

        // 显式在释放只读池守卫前统计压缩后的主文件大小（此时无任何映射）
        drop(_mmap_guard);
        let after = file_size_or_zero(&self.path);
        info!(db = %self.kind, before, after, "vacuum completed");
        Ok(VacuumResult {
            ok: true,
            db: self.kind,
            before,
            after,
        })
    }

    /// 使用 SQLite Online Backup API 将本库在线快照到指定目标 SQLite 文件路径。
    pub fn online_backup_to(&self, dst_path: impl AsRef<Path>) -> StorageResult<()> {
        let dst_buf = dst_path.as_ref().to_path_buf();
        self.read(|src| {
            let mut dst = Connection::open_with_flags(
                &dst_buf,
                OpenFlags::SQLITE_OPEN_READ_WRITE
                    | OpenFlags::SQLITE_OPEN_CREATE
                    | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )?;
            online_backup_connection(src, &mut dst)
        })
    }
}

impl Drop for SingleWriterDb {
    fn drop(&mut self) {
        if let Some(tx) = self.tx.take() {
            let _ = tx.send(WriteCommand::Shutdown);
        }
        if let Some(handle) = self.writer_handle.take() {
            let _ = handle.join();
        }
    }
}

// ---------------------------------------------------------------------------
// MultiDbManager（Host 角色：user/catalog 读写，content/knowledge 强制只读）
// ---------------------------------------------------------------------------

/// 单库磁盘占用统计（主文件 + WAL）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct DbSizeInfo {
    pub db: u64,
    pub wal: u64,
}

/// 备份文件元信息。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BackupEntry {
    pub file: String,
    pub path: PathBuf,
    pub size: u64,
}

/// Host（Rust 主进程）四库管理器。
///
/// 强制执行 Single-Writer per DB 边界：
/// - `DbKind::User`、`DbKind::Catalog`：通过 [`SingleWriterDb`] 读写；
/// - `DbKind::Content`、`DbKind::Knowledge`：仅通过 [`ReadOnlyPool`] 读取，
///   尝试写入或 `VACUUM` 立即返回 [`StorageError::ReadOnly`]。
pub struct MultiDbManager {
    data_dir: PathBuf,
    user: SingleWriterDb,
    catalog: SingleWriterDb,
    content: ReadOnlyPool,
    knowledge: ReadOnlyPool,
}

impl MultiDbManager {
    /// 打开指定数据目录下的全部四个业务数据库（自动幂等执行 `schema::init_all`）。
    pub fn open(data_dir: impl AsRef<Path>) -> StorageResult<Self> {
        Self::open_with_pool_size(data_dir, DEFAULT_READ_POOL_SIZE)
    }

    /// 打开四库管理器并自定义每库只读连接池大小。
    pub fn open_with_pool_size(
        data_dir: impl AsRef<Path>,
        read_pool_size: usize,
    ) -> StorageResult<Self> {
        let dir = data_dir.as_ref().to_path_buf();
        schema::init_all(&dir)?;

        let user = SingleWriterDb::open_with_pool_size(
            DbKind::User.db_path(&dir),
            DbKind::User,
            read_pool_size,
        )?;
        let catalog = SingleWriterDb::open_with_pool_size(
            DbKind::Catalog.db_path(&dir),
            DbKind::Catalog,
            read_pool_size,
        )?;
        let content = ReadOnlyPool::open(DbKind::Content.db_path(&dir), read_pool_size)?;
        let knowledge = ReadOnlyPool::open(DbKind::Knowledge.db_path(&dir), read_pool_size)?;

        Ok(Self {
            data_dir: dir,
            user,
            catalog,
            content,
            knowledge,
        })
    }

    /// 返回当前管理器绑定的数据目录。
    pub fn data_dir(&self) -> &Path {
        &self.data_dir
    }

    /// Host 角色是否允许写指定数据库。
    pub const fn is_writable(&self, kind: DbKind) -> bool {
        kind.is_host_writable()
    }

    /// 获取指定数据库的完整路径。
    pub fn db_path(&self, kind: DbKind) -> PathBuf {
        kind.db_path(&self.data_dir)
    }

    /// 在指定数据库的只读 WAL 连接池上执行只读查询（四库均支持）。
    pub fn read<F, T>(&self, kind: DbKind, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Connection) -> StorageResult<T>,
    {
        match kind {
            DbKind::User => self.user.read(f),
            DbKind::Catalog => self.catalog.read(f),
            DbKind::Content => self.content.read(f),
            DbKind::Knowledge => self.knowledge.read(f),
        }
    }

    /// 在指定数据库上串行执行写事务（仅允许 `User` / `Catalog`，对 `Content` / `Knowledge` 返回 `StorageError::ReadOnly`）。
    pub fn write<F, T>(&self, kind: DbKind, f: F) -> StorageResult<T>
    where
        F: FnOnce(&Transaction<'_>) -> StorageResult<T> + Send + 'static,
        T: Send + 'static,
    {
        match kind {
            DbKind::User => self.user.write(f),
            DbKind::Catalog => self.catalog.write(f),
            DbKind::Content | DbKind::Knowledge => Err(StorageError::ReadOnly {
                db: kind,
                role: HOST_ROLE,
            }),
        }
    }

    /// 在指定数据库的专职写线程上执行非事务语句（仅允许 `User` / `Catalog`）。
    pub fn write_raw<F, T>(&self, kind: DbKind, f: F) -> StorageResult<T>
    where
        F: FnOnce(&mut Connection) -> StorageResult<T> + Send + 'static,
        T: Send + 'static,
    {
        match kind {
            DbKind::User => self.user.write_raw(f),
            DbKind::Catalog => self.catalog.write_raw(f),
            DbKind::Content | DbKind::Knowledge => Err(StorageError::ReadOnly {
                db: kind,
                role: HOST_ROLE,
            }),
        }
    }

    /// 安全压缩指定可写库：暂停只读池 mmap → `VACUUM` + `wal_checkpoint(TRUNCATE)` → 恢复 mmap。
    /// 对 `Content` / `Knowledge` 返回 [`StorageError::ReadOnly`]。
    pub fn vacuum_db(&self, kind: DbKind) -> StorageResult<VacuumResult> {
        match kind {
            DbKind::User => self.user.vacuum(),
            DbKind::Catalog => self.catalog.vacuum(),
            DbKind::Content | DbKind::Knowledge => Err(StorageError::ReadOnly {
                db: kind,
                role: HOST_ROLE,
            }),
        }
    }

    /// 对当前 `user.db` 执行在线快照 + gzip 压缩备份，并按 20 份轮转。
    pub fn backup_user_db(&self) -> StorageResult<PathBuf> {
        backup_user_db_from_source(&self.data_dir, USER_BACKUP_KEEP, |tmp_path| {
            self.user.online_backup_to(tmp_path)
        })
    }

    /// 统计四个业务库主文件与 `-wal` 字节数。
    pub fn db_sizes(&self) -> HashMap<DbKind, DbSizeInfo> {
        let mut out = HashMap::with_capacity(DbKind::ALL.len());
        for kind in DbKind::ALL {
            let db_p = self.db_path(kind);
            let mut wal_os = db_p.as_os_str().to_os_string();
            wal_os.push("-wal");
            let wal_p = PathBuf::from(wal_os);
            out.insert(
                kind,
                DbSizeInfo {
                    db: file_size_or_zero(&db_p),
                    wal: file_size_or_zero(&wal_p),
                },
            );
        }
        out
    }
}

// ---------------------------------------------------------------------------
// SQLite Online Backup API（直接调用 bundled libsqlite3_sys）+ gzip 压缩轮转
// ---------------------------------------------------------------------------

struct RawBackupGuard(*mut ffi::sqlite3_backup);

impl RawBackupGuard {
    fn finish(mut self, dst: &Connection) -> StorageResult<()> {
        let ptr = self.0;
        self.0 = std::ptr::null_mut();
        if ptr.is_null() {
            return Ok(());
        }
        // SAFETY: `ptr` 由 `sqlite3_backup_init` 返回且尚未 finish；finish 后置空避免 Drop 重复释放。
        let rc = unsafe { ffi::sqlite3_backup_finish(ptr) };
        if rc == ffi::SQLITE_OK {
            Ok(())
        } else {
            Err(StorageError::System(format!(
                "sqlite3_backup_finish 失败（code={rc}）：{}",
                sqlite_last_error_message(dst)
            )))
        }
    }
}

impl Drop for RawBackupGuard {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: 仅在提前出错退出时兜底释放 SQLite backup 句柄。
            unsafe {
                ffi::sqlite3_backup_finish(self.0);
            }
            self.0 = std::ptr::null_mut();
        }
    }
}

fn sqlite_last_error_message(conn: &Connection) -> String {
    // SAFETY: `conn.handle()` 返回当前连接有效的 `sqlite3*`，`sqlite3_errmsg` 返回以 NUL 结尾的 UTF-8 字符串。
    unsafe {
        let msg = ffi::sqlite3_errmsg(conn.handle());
        if msg.is_null() {
            "unknown sqlite error".to_string()
        } else {
            CStr::from_ptr(msg).to_string_lossy().into_owned()
        }
    }
}

/// 使用 SQLite 原生 Online Backup API（`sqlite3_backup_init` / `step` / `finish`）
/// 将 `src` 连接的 `main` 库页级一致地在线复制到 `dst` 连接。
pub(crate) fn online_backup_connection(
    src: &Connection,
    dst: &mut Connection,
) -> StorageResult<()> {
    let main_name = CString::new("main").expect("static CString");

    // SAFETY: `dst` 为 `&mut Connection`（独占无并发访问），`src` 为有效连接；
    // 返回非空句柄立即交给 `RawBackupGuard` 托管生命周期。
    let raw = unsafe {
        ffi::sqlite3_backup_init(
            dst.handle(),
            main_name.as_ptr(),
            src.handle(),
            main_name.as_ptr(),
        )
    };
    if raw.is_null() {
        return Err(StorageError::System(format!(
            "sqlite3_backup_init 失败：{}",
            sqlite_last_error_message(dst)
        )));
    }

    let guard = RawBackupGuard(raw);
    let mut busy_retries = 0_u32;
    loop {
        // 每次拷贝 100 页，在活库写入并发场景下及时让出读锁
        // SAFETY: `guard.0` 指向尚未 finish 的有效 backup 句柄。
        let rc = unsafe { ffi::sqlite3_backup_step(guard.0, 100) };
        match rc {
            ffi::SQLITE_DONE => break,
            ffi::SQLITE_OK => {
                busy_retries = 0;
            }
            ffi::SQLITE_BUSY | ffi::SQLITE_LOCKED => {
                busy_retries += 1;
                if busy_retries > 250 {
                    return Err(StorageError::System(format!(
                        "在线备份重试超限（code={rc}）：{}",
                        sqlite_last_error_message(dst)
                    )));
                }
                thread::sleep(Duration::from_millis(20));
            }
            other => {
                return Err(StorageError::System(format!(
                    "sqlite3_backup_step 失败（code={other}）：{}",
                    sqlite_last_error_message(dst)
                )));
            }
        }
    }

    guard.finish(dst)
}

/// 使用 SQLite Online Backup API + `flate2` gzip 压缩备份 `data_dir/user.db` 到
/// `data_dir/backups/user-<ts>.db.gz`，并自动轮转保留最近 20 份（绝不误删唯一最新一份）。
pub fn backup_user_db(data_dir: impl AsRef<Path>) -> StorageResult<PathBuf> {
    backup_user_db_with_keep(data_dir, USER_BACKUP_KEEP)
}

/// 与 [`backup_user_db`] 相同，支持自定义轮转保留份数（`keep` 至少为 1，绝不误删最新一份）。
pub fn backup_user_db_with_keep(
    data_dir: impl AsRef<Path>,
    keep: usize,
) -> StorageResult<PathBuf> {
    let dir = data_dir.as_ref();
    let user_db_path = DbKind::User.db_path(dir);
    if !user_db_path.is_file() {
        return Err(StorageError::InvalidInput(format!(
            "待备份的 user.db 不存在：{}",
            user_db_path.display()
        )));
    }

    backup_user_db_from_source(dir, keep, |tmp_path| {
        let src = open_readonly_connection(&user_db_path, 0)?;
        let mut dst = Connection::open_with_flags(
            tmp_path,
            OpenFlags::SQLITE_OPEN_READ_WRITE
                | OpenFlags::SQLITE_OPEN_CREATE
                | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;
        online_backup_connection(&src, &mut dst)
    })
}

fn backup_user_db_from_source<F>(
    data_dir: &Path,
    keep: usize,
    snapshot_fn: F,
) -> StorageResult<PathBuf>
where
    F: FnOnce(&Path) -> StorageResult<()>,
{
    let backups_dir = data_dir.join("backups");
    fs::create_dir_all(&backups_dir)?;

    let final_path = allocate_backup_path(&backups_dir);
    let tmp_db = append_ext(&final_path, ".tmp");
    let tmp_gz = append_ext(&final_path, ".gztmp");

    // 清理可能遗留的同名临时文件
    let _ = fs::remove_file(&tmp_db);
    let _ = fs::remove_file(&tmp_gz);

    let res: StorageResult<PathBuf> = (|| {
        // 1. SQLite 在线页级一致快照到 .tmp
        snapshot_fn(&tmp_db)?;

        // 2. 使用 flate2 gzip 流式压缩到 .gztmp
        {
            let src_file = File::open(&tmp_db)
                .with_context(|| format!("打开临时快照失败：{}", tmp_db.display()))?;
            let mut reader = BufReader::with_capacity(256 * 1024, src_file);

            let dst_file = File::create(&tmp_gz)
                .with_context(|| format!("创建压缩临时文件失败：{}", tmp_gz.display()))?;
            let mut encoder = GzEncoder::new(
                BufWriter::with_capacity(256 * 1024, dst_file),
                Compression::default(),
            );
            std::io::copy(&mut reader, &mut encoder)?;
            let mut writer = encoder.finish()?;
            writer.flush()?;
            writer.get_ref().sync_all()?;
        }

        // 3. 删除中间未压缩快照，原子重命名 .gztmp -> 正式 .db.gz
        let _ = fs::remove_file(&tmp_db);
        fs::rename(&tmp_gz, &final_path)?;

        // 4. 轮转保留最近 keep 份（至少保留最新 1 份）
        let _ = rotate_user_backups(&backups_dir, keep)?;
        Ok(final_path.clone())
    })();

    if res.is_err() {
        let _ = fs::remove_file(&tmp_db);
        let _ = fs::remove_file(&tmp_gz);
    }

    res
}

/// 轮转清理 `backups_dir` 下的 `user-*.db.gz` 备份文件，仅保留最新 `keep.max(1)` 份，
/// 绝不误删唯一最新一份。返回保留下来的文件名列表（新 → 旧）。
pub fn rotate_user_backups(backups_dir: impl AsRef<Path>, keep: usize) -> StorageResult<Vec<String>> {
    let dir = backups_dir.as_ref();
    if !dir.is_dir() {
        return Ok(Vec::new());
    }

    let effective_keep = keep.max(1);
    let mut entries: Vec<(BackupSortKey, String)> = Vec::new();
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let fname = entry.file_name().to_string_lossy().into_owned();
        if let Some(key) = parse_user_backup_key(&fname) {
            entries.push((key, fname));
        }
    }
    // 按 (日期, 时间, 同秒序号) 升序排序，彻底规避 ASCII '-' (45) < '.' (46) 导致的字典序反转。
    entries.sort_by_key(|a| a.0);

    let mut kept = Vec::new();
    for (idx_from_newest, (_, name)) in entries.into_iter().rev().enumerate() {
        if idx_from_newest == 0 || idx_from_newest < effective_keep {
            kept.push(name);
        } else {
            let p = dir.join(&name);
            if let Err(e) = fs::remove_file(&p) {
                warn!(path = %p.display(), error = %e, "failed to remove rotated backup");
                kept.push(name);
            }
        }
    }
    Ok(kept)
}

/// 列出 `data_dir/backups/` 下的所有 `user-*.db.gz` 备份（按新 → 旧排序）。
pub fn list_user_backups(data_dir: impl AsRef<Path>) -> StorageResult<Vec<BackupEntry>> {
    let dir = data_dir.as_ref().join("backups");
    if !dir.is_dir() {
        return Ok(Vec::new());
    }
    let mut entries: Vec<(BackupSortKey, String)> = Vec::new();
    for entry in fs::read_dir(&dir)? {
        let entry = entry?;
        let fname = entry.file_name().to_string_lossy().into_owned();
        if let Some(key) = parse_user_backup_key(&fname) {
            entries.push((key, fname));
        }
    }
    entries.sort_by_key(|a| a.0);
    let mut out = Vec::with_capacity(entries.len());
    for (_, fname) in entries.into_iter().rev() {
        let path = dir.join(&fname);
        let size = file_size_or_zero(&path);
        out.push(BackupEntry {
            file: fname,
            path,
            size,
        });
    }
    Ok(out)
}

type BackupSortKey = (u32, u32, u128);

fn parse_user_backup_key(name: &str) -> Option<BackupSortKey> {
    let rest = name.strip_prefix("user-")?;
    let stem = rest.strip_suffix(".db.gz")?;
    let parts: Vec<&str> = stem.split('-').collect();
    match parts.as_slice() {
        [d, t] if d.len() == 8 && t.len() == 6 => {
            let date = d.parse::<u32>().ok()?;
            let time = t.parse::<u32>().ok()?;
            Some((date, time, 0))
        }
        [d, t, seq] if d.len() == 8 && t.len() == 6 && !seq.is_empty() => {
            let date = d.parse::<u32>().ok()?;
            let time = t.parse::<u32>().ok()?;
            let s = seq.parse::<u128>().ok()?;
            Some((date, time, s))
        }
        _ => None,
    }
}

fn allocate_backup_path(backups_dir: &Path) -> PathBuf {
    let stamp = format_utc_timestamp(SystemTime::now());
    let stamp_parts: Vec<&str> = stamp.split('-').collect();
    let cur_date = stamp_parts
        .first()
        .and_then(|s| s.parse::<u32>().ok())
        .unwrap_or(0);
    let cur_time = stamp_parts
        .get(1)
        .and_then(|s| s.parse::<u32>().ok())
        .unwrap_or(0);

    // 扫描同秒已有备份的最大序号，避免被轮转删掉的旧序号在同一秒内被复用。
    let mut max_same_second_seq: Option<u128> = None;
    if let Ok(read_dir) = fs::read_dir(backups_dir) {
        for entry in read_dir.flatten() {
            let fname = entry.file_name().to_string_lossy().into_owned();
            if let Some((d, t, seq)) = parse_user_backup_key(&fname) {
                if d == cur_date && t == cur_time {
                    max_same_second_seq =
                        Some(max_same_second_seq.map_or(seq, |prev| prev.max(seq)));
                }
            }
        }
    }

    match max_same_second_seq {
        None => backups_dir.join(format!("user-{stamp}.db.gz")),
        Some(max_seq) => {
            let next = max_seq.saturating_add(1);
            backups_dir.join(format!("user-{stamp}-{next:04}.db.gz"))
        }
    }
}

/// 将 `SystemTime` 格式化为 UTC `YYYYMMDD-HHMMSS`（零外部日期 crate 依赖）。
fn format_utc_timestamp(now: SystemTime) -> String {
    let secs = now
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let days = (secs / 86_400) as i64;
    let sod = secs % 86_400;
    let hour = sod / 3_600;
    let min = (sod % 3_600) / 60;
    let sec = sod % 60;
    let (year, month, day) = civil_from_days(days);
    format!("{year:04}{month:02}{day:02}-{hour:02}{min:02}{sec:02}")
}

/// Howard Hinnant 算法：自 1970-01-01 的天数 → `(year, month, day)`。
fn civil_from_days(days_since_epoch: i64) -> (i64, u32, u32) {
    let z = days_since_epoch + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if m <= 2 { 1 } else { 0 };
    (year, m as u32, d as u32)
}

fn append_ext(path: &Path, suffix: &str) -> PathBuf {
    let mut s = path.as_os_str().to_os_string();
    s.push(suffix);
    PathBuf::from(s)
}

fn file_size_or_zero(path: &Path) -> u64 {
    fs::metadata(path).map(|m| m.len()).unwrap_or(0)
}
