"""FileButler v2.0.0 四库连接管理器（Single-Writer per DB）。

职责：
1. 严格执行每库单一写者铁律：
   - role='worker'：仅允许写 content.db / knowledge.db；user.db / catalog.db 强制 mode=ro + query_only=ON；
   - role='host'  ：默认仅允许写 user.db / catalog.db；content.db / knowledge.db 强制 mode=ro；
                    仅允许 host 在迁移初始化场景通过显式 allow_write 声明扩展可写库。
2. 跨库路径同步：host 写 user.db.sync_outbox，worker 只读 user.db.sync_outbox 并在
   content.db / knowledge.db 更新 sync_cursor（零写 user.db）。
3. 安全 VACUUM：磁盘空间预检 + 暂停活连接 mmap + VACUUM + WAL TRUNCATE checkpoint + 恢复 mmap + 必调 on_done。
"""
import os
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from worker.storage.schema import (
    DB_NAMES,
    HOST_WRITABLE_DBS,
    WORKER_WRITABLE_DBS,
    init_db,
    normalize_db_name,
)

MMAP_SIZE = 268435456  # 256 MB，与 backend/db.py 保持一致
DEFAULT_BUSY_TIMEOUT_MS = 15000
VALID_ROLES = ("worker", "host")
VALID_OUTBOX_KINDS = frozenset({"path_moved", "path_removed", "dir_removed"})
OUTBOX_TARGET_DBS = ("content.db", "knowledge.db")


class ReadOnlyViolationError(PermissionError):
    """违反 Single-Writer 权限边界时抛出（例如 worker 尝试写 user.db / catalog.db）。"""


def sqlite_ro_uri(db_path):
    """构造带 `?mode=ro` 的 SQLite 只读 file URI（正确转义 Windows 盘符、中文、空格与特殊字符）。"""
    abs_path = Path(os.path.abspath(os.fspath(db_path)))
    return abs_path.as_uri() + "?mode=ro"


def open_readonly(db_path, *, busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS, mmap_size=MMAP_SIZE):
    """以 `file:...?mode=ro` 只读 URI + `PRAGMA query_only=ON` 打开 SQLite 连接。"""
    uri = sqlite_ro_uri(db_path)
    conn = sqlite3.connect(
        uri,
        uri=True,
        check_same_thread=False,
        timeout=busy_timeout_ms / 1000.0,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA cache_size=-4000")
        if mmap_size and int(mmap_size) > 0:
            conn.execute(f"PRAGMA mmap_size={int(mmap_size)}")
    except Exception:
        conn.close()
        raise
    return conn


def open_readwrite(
    db_path,
    *,
    busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS,
    mmap_size=MMAP_SIZE,
    enable_wal=True,
    foreign_keys=True,
    isolation_level="",
):
    """以 WAL + 单写者参数打开可写 SQLite 连接。"""
    abs_path = os.path.abspath(os.fspath(db_path))
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    conn = sqlite3.connect(
        abs_path,
        check_same_thread=False,
        timeout=busy_timeout_ms / 1000.0,
        isolation_level=isolation_level,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        if enable_wal:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA cache_size=-4000")
        if mmap_size and int(mmap_size) > 0:
            conn.execute(f"PRAGMA mmap_size={int(mmap_size)}")
        else:
            conn.execute("PRAGMA mmap_size=0")
    except Exception:
        conn.close()
        raise
    return conn


class MultiDbStore:
    """四库单写者连接管理器。"""

    def __init__(
        self,
        data_dir,
        role="worker",
        *,
        allow_write=None,
        init_writable=False,
        mmap_size=MMAP_SIZE,
        busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS,
        schema_path=None,
    ):
        if role not in VALID_ROLES:
            raise ValueError(f"无效角色：{role!r}，必须为 {VALID_ROLES}")
        self.data_dir = Path(os.path.abspath(os.fspath(data_dir)))
        self.role = role
        self.mmap_size = int(mmap_size)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self.schema_path = schema_path

        default_writable = WORKER_WRITABLE_DBS if role == "worker" else HOST_WRITABLE_DBS
        if allow_write is None:
            self._writable = default_writable
        else:
            requested = frozenset(normalize_db_name(n) for n in allow_write)
            if role == "worker":
                forbidden = requested - WORKER_WRITABLE_DBS
                if forbidden:
                    raise ReadOnlyViolationError(
                        f"role='worker' 严禁授予 {sorted(forbidden)} 写权限"
                    )
            self._writable = requested

        self._write_locks = {name: threading.RLock() for name in DB_NAMES}
        self._live_lock = threading.Lock()
        self._live_conns = {name: set() for name in DB_NAMES}

        if init_writable:
            for name in DB_NAMES:
                if name in self._writable:
                    init_db(self.data_dir, name, schema_path=self.schema_path)

    @property
    def writable_dbs(self):
        return self._writable

    @property
    def readonly_dbs(self):
        return frozenset(DB_NAMES) - self._writable

    def is_writable(self, db_name):
        return normalize_db_name(db_name) in self._writable

    def db_path(self, db_name):
        return self.data_dir / normalize_db_name(db_name)

    def ensure_writable(self, db_name):
        norm = normalize_db_name(db_name)
        if norm not in self._writable:
            raise ReadOnlyViolationError(
                f"单写者拦截：role={self.role!r} 无权写入 {norm}（仅允许写 {sorted(self._writable)}）"
            )
        return norm

    def _register_conn(self, norm_name, conn):
        with self._live_lock:
            self._live_conns[norm_name].add(conn)

    def _unregister_conn(self, norm_name, conn):
        with self._live_lock:
            self._live_conns[norm_name].discard(conn)

    def connect_ro(self, db_name):
        """打开强制只读连接（file:...?mode=ro + query_only=ON）。调用方负责 close_conn/close。"""
        norm = normalize_db_name(db_name)
        conn = open_readonly(
            self.db_path(norm),
            busy_timeout_ms=self.busy_timeout_ms,
            mmap_size=self.mmap_size,
        )
        self._register_conn(norm, conn)
        return conn

    def connect_rw(self, db_name, *, foreign_keys=True, isolation_level=""):
        """打开可写连接（先严格校验单写者写权限）。调用方负责 close_conn/close。"""
        norm = self.ensure_writable(db_name)
        conn = open_readwrite(
            self.db_path(norm),
            busy_timeout_ms=self.busy_timeout_ms,
            mmap_size=self.mmap_size,
            enable_wal=True,
            foreign_keys=foreign_keys,
            isolation_level=isolation_level,
        )
        self._register_conn(norm, conn)
        return conn

    def connect(self, db_name, *, write=False, foreign_keys=True):
        """按需返回只读或可写连接；write=True 时严格执行单写者校验。"""
        if write:
            return self.connect_rw(db_name, foreign_keys=foreign_keys)
        return self.connect_ro(db_name)

    def close_conn(self, conn, db_name=None):
        """安全关闭并注销由本管理器打开的连接。"""
        with self._live_lock:
            if db_name is not None:
                self._live_conns[normalize_db_name(db_name)].discard(conn)
            else:
                for bucket in self._live_conns.values():
                    bucket.discard(conn)
        try:
            conn.close()
        except Exception:
            pass

    def close(self):
        """关闭所有尚未释放的活跃连接（Windows 退出与临时目录清理必备）。"""
        conns = []
        with self._live_lock:
            for bucket in self._live_conns.values():
                conns.extend(bucket)
                bucket.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @contextmanager
    def read(self, db_name):
        """只读上下文管理器：强制 mode=ro + query_only=ON，退出自动释放句柄。"""
        norm = normalize_db_name(db_name)
        conn = self.connect_ro(norm)
        try:
            yield conn
        finally:
            self.close_conn(conn, norm)

    @contextmanager
    def write(self, db_name, *, foreign_keys=True):
        """单写者串行写事务上下文：越权抛 ReadOnlyViolationError，成功 commit、异常 rollback。"""
        norm = self.ensure_writable(db_name)
        with self._write_locks[norm]:
            conn = self.connect_rw(norm, foreign_keys=foreign_keys)
            try:
                yield conn
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                self.close_conn(conn, norm)

    # ---------- 跨库路径同步：sync_outbox / sync_cursor ----------

    def enqueue_outbox(self, kind, src_path, dst_path="", ts=None):
        """写入一条路径变更事件到 user.db.sync_outbox（仅 host 可调用）。"""
        if kind not in VALID_OUTBOX_KINDS:
            raise ValueError(f"无效 outbox 事件类型：{kind!r}，允许值为 {sorted(VALID_OUTBOX_KINDS)}")
        if not src_path:
            raise ValueError("src_path 不能为空")
        now = float(time.time() if ts is None else ts)
        with self.write("user.db") as conn:
            cur = conn.execute(
                "INSERT INTO sync_outbox(kind, src_path, dst_path, ts, acked_by_worker) "
                "VALUES(?, ?, ?, ?, 0)",
                (kind, str(src_path), str(dst_path or ""), now),
            )
            return int(cur.lastrowid)

    def ack_outbox(self, max_id):
        """由 host 标记已确认消费的 outbox 记录（可选清理/统计用，worker 不可调用）。"""
        with self.write("user.db") as conn:
            cur = conn.execute(
                "UPDATE sync_outbox SET acked_by_worker=1 "
                "WHERE id <= ? AND acked_by_worker=0",
                (int(max_id),),
            )
            return int(cur.rowcount)

    def get_sync_cursor(self, target_db, cursor_key="default"):
        """读取 content.db 或 knowledge.db 中已消费的 sync_outbox 游标。"""
        norm = normalize_db_name(target_db)
        if norm not in OUTBOX_TARGET_DBS:
            raise ValueError(f"{norm} 不支持 sync_cursor（仅 {OUTBOX_TARGET_DBS}）")
        with self.read(norm) as conn:
            row = conn.execute(
                "SELECT last_outbox_id FROM sync_cursor WHERE key=?",
                (str(cursor_key),),
            ).fetchone()
            return int(row["last_outbox_id"]) if row else 0

    def set_sync_cursor(self, target_db, last_outbox_id, cursor_key="default", updated_at=None):
        """更新 content.db 或 knowledge.db 的 sync_cursor（受单写者写权限保护）。"""
        norm = normalize_db_name(target_db)
        if norm not in OUTBOX_TARGET_DBS:
            raise ValueError(f"{norm} 不支持 sync_cursor（仅 {OUTBOX_TARGET_DBS}）")
        now = float(time.time() if updated_at is None else updated_at)
        with self.write(norm) as conn:
            conn.execute(
                "INSERT INTO sync_cursor(key, last_outbox_id, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "last_outbox_id=MAX(sync_cursor.last_outbox_id, excluded.last_outbox_id), "
                "updated_at=excluded.updated_at",
                (str(cursor_key), int(last_outbox_id), now),
            )

    def consume_outbox(
        self,
        handler,
        *,
        target_dbs=OUTBOX_TARGET_DBS,
        cursor_key="default",
        max_id=None,
        limit=500,
    ):
        """消费 user.db.sync_outbox 并在 target_dbs 推进 sync_cursor（全程零写 user.db）。"""
        return consume_outbox(
            self,
            handler,
            target_dbs=target_dbs,
            cursor_key=cursor_key,
            max_id=max_id,
            limit=limit,
        )

    # ---------- 安全 VACUUM（暂停 mmap + 空间检查 + 必调 on_done） ----------

    def _suspend_mmap(self, norm_name):
        suspended = []
        with self._live_lock:
            conns = list(self._live_conns[norm_name])
        for c in conns:
            try:
                cur_mmap = c.execute("PRAGMA mmap_size").fetchone()[0]
                if cur_mmap:
                    c.execute("PRAGMA mmap_size=0")
                    suspended.append(c)
            except Exception:
                self._unregister_conn(norm_name, c)
        return suspended

    def _resume_mmap(self, norm_name, conns):
        if self.mmap_size <= 0:
            return
        for c in conns:
            try:
                c.execute(f"PRAGMA mmap_size={self.mmap_size}")
            except Exception:
                self._unregister_conn(norm_name, c)

    def vacuum(self, db_name, *, min_free_multiplier=2.0, on_done=None, disk_usage_fn=None):
        """安全压缩指定可写库：磁盘空间预检 → 暂停活连接 mmap → VACUUM → WAL TRUNCATE → 恢复 mmap。"""
        norm = self.ensure_writable(db_name)
        path = self.db_path(norm)

        def _file_size():
            try:
                return os.path.getsize(path)
            except OSError:
                return 0

        before = _file_size()
        result = None
        try:
            if not path.is_file():
                result = {
                    "ok": False,
                    "db": norm,
                    "before": 0,
                    "after": 0,
                    "error": f"数据库文件不存在：{path}",
                }
            else:
                usage_fn = disk_usage_fn or shutil.disk_usage
                free_bytes = int(usage_fn(os.fspath(self.data_dir)).free)
                required = int(before * float(min_free_multiplier))
                if free_bytes < required:
                    result = {
                        "ok": False,
                        "db": norm,
                        "before": before,
                        "after": before,
                        "error": (
                            f"磁盘剩余空间不足（VACUUM 需要约 {required // (1024 * 1024)} MB，"
                            f"当前仅剩 {free_bytes // (1024 * 1024)} MB）"
                        ),
                    }
                else:
                    with self._write_locks[norm]:
                        suspended = self._suspend_mmap(norm)
                        conn = None
                        try:
                            # isolation_level=None（autocommit）确保 VACUUM 不处于隐式事务中
                            conn = open_readwrite(
                                path,
                                busy_timeout_ms=self.busy_timeout_ms,
                                mmap_size=0,
                                enable_wal=True,
                                isolation_level=None,
                            )
                            conn.execute("VACUUM")
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        finally:
                            if conn is not None:
                                try:
                                    conn.close()
                                except Exception:
                                    pass
                            self._resume_mmap(norm, suspended)
                    after = _file_size()
                    result = {"ok": True, "db": norm, "before": before, "after": after}
        except Exception as e:
            result = {"ok": False, "db": norm, "before": before, "after": _file_size(), "error": str(e)}
        if on_done is not None:
            try:
                on_done(result)
            except Exception:
                pass
        return result

    def db_sizes(self):
        """返回四库主文件与 WAL 大小（字节）。"""
        out = {}
        for name in DB_NAMES:
            p = os.fspath(self.db_path(name))
            item = {}
            for key, suffix in (("db", ""), ("wal", "-wal")):
                try:
                    item[key] = os.path.getsize(p + suffix)
                except OSError:
                    item[key] = 0
            out[name] = item
        return out


def enqueue_outbox(store, kind, src_path, dst_path="", ts=None):
    """模块级封装：通过 host MultiDbStore 往 user.db.sync_outbox 写入事件。"""
    return store.enqueue_outbox(kind, src_path, dst_path=dst_path, ts=ts)


def consume_outbox(
    store,
    handler,
    *,
    target_dbs=OUTBOX_TARGET_DBS,
    cursor_key="default",
    max_id=None,
    limit=500,
):
    """Worker 侧消费 user.db.sync_outbox 并更新 target_dbs 的 sync_cursor（绝对零写 user.db）。

    handler(event) 接收 dict: {"id", "kind", "src_path", "dst_path", "ts"}。
    若某条事件处理时 handler 抛异常，已成功处理的前序事件游标仍会被持久化保存，
    异常继续向上抛出，失败事件下次消费时重试。
    """
    if not callable(handler):
        raise TypeError("handler 必须可调用")
    targets = tuple(normalize_db_name(n) for n in target_dbs)
    if not targets:
        raise ValueError("target_dbs 不能为空")
    for db_name in targets:
        if db_name not in OUTBOX_TARGET_DBS:
            raise ValueError(f"target_dbs 仅允许 {OUTBOX_TARGET_DBS}，收到 {db_name!r}")
        store.ensure_writable(db_name)

    cursors = {db_name: store.get_sync_cursor(db_name, cursor_key) for db_name in targets}
    min_cursor = min(cursors.values())

    # 强制只读 user.db（mode=ro + query_only=ON），绝不写入 user.db
    with store.read("user.db") as uconn:
        if max_id is None:
            rows = uconn.execute(
                "SELECT id, kind, src_path, dst_path, ts FROM sync_outbox "
                "WHERE id > ? ORDER BY id ASC LIMIT ?",
                (min_cursor, int(limit)),
            ).fetchall()
        else:
            rows = uconn.execute(
                "SELECT id, kind, src_path, dst_path, ts FROM sync_outbox "
                "WHERE id > ? AND id <= ? ORDER BY id ASC LIMIT ?",
                (min_cursor, int(max_id), int(limit)),
            ).fetchall()

    consumed = 0
    advanced = dict(cursors)
    try:
        for row in rows:
            ev_id = int(row["id"])
            pending_for = [db_name for db_name in targets if advanced[db_name] < ev_id]
            if not pending_for:
                continue
            event = {
                "id": ev_id,
                "kind": row["kind"],
                "src_path": row["src_path"],
                "dst_path": row["dst_path"] or "",
                "ts": row["ts"],
            }
            handler(event)
            consumed += 1
            for db_name in pending_for:
                advanced[db_name] = ev_id
    finally:
        now = time.time()
        for db_name in targets:
            if advanced[db_name] > cursors[db_name]:
                store.set_sync_cursor(db_name, advanced[db_name], cursor_key=cursor_key, updated_at=now)

    last_id = max(advanced.values()) if advanced else 0
    return {"consumed": consumed, "last_id": last_id, "cursors": advanced}
