"""FileButler v2.0.0 四库 Schema 解析与初始化。

单一真相源（SSOT）：仓库根 `contracts/schema-v2.sql`，按 `-- @db:<name>` 分段，
供 Python Sidecar 与迁移器共用，绝不硬编码第二份表结构。
"""
import functools
import os
import re
import sqlite3
import sys
from pathlib import Path

SCHEMA_VERSION = "2.0.0"

DB_NAMES = ("user.db", "catalog.db", "content.db", "knowledge.db")
HOST_WRITABLE_DBS = frozenset({"user.db", "catalog.db"})
WORKER_WRITABLE_DBS = frozenset({"content.db", "knowledge.db"})

_SECTION_RE = re.compile(r"^--\s*@db:([A-Za-z0-9_.-]+)\s*$")
_DEFAULT_BUSY_TIMEOUT_MS = 15000


def normalize_db_name(db_name):
    """规范化数据库文件名（接受 'user.db' 或 'user'），非法名称抛出 ValueError。"""
    if not isinstance(db_name, str) or not db_name.strip():
        raise ValueError(f"无效的数据库名：{db_name!r}")
    name = db_name.strip()
    if name in DB_NAMES:
        return name
    if f"{name}.db" in DB_NAMES:
        return f"{name}.db"
    raise ValueError(f"未知数据库名：{db_name!r}，允许值为 {DB_NAMES}")


def find_schema_path(schema_path=None):
    """定位 contracts/schema-v2.sql（兼容源码仓库、PyInstaller 冻结目录与相对路径回退）。"""
    if schema_path is not None:
        p = Path(schema_path).expanduser().resolve()
        if p.is_file():
            return p
        raise FileNotFoundError(f"指定的 Schema 文件不存在：{p}")

    here = Path(__file__).resolve()
    candidates = []
    # 1. 源码仓库根：worker/storage/schema.py -> parents[2]/contracts/schema-v2.sql
    if len(here.parents) >= 3:
        candidates.append(here.parents[2] / "contracts" / "schema-v2.sql")
    # 2. PyInstaller 打包目录（_MEIPASS）
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "contracts" / "schema-v2.sql")
        candidates.append(Path(meipass) / "schema-v2.sql")
    # 3. 可执行文件所在目录（打包分发常见放置）
    exe_dir = Path(sys.executable).resolve().parent
    candidates.append(exe_dir / "contracts" / "schema-v2.sql")
    candidates.append(exe_dir / "schema-v2.sql")
    # 4. 模块同级/上级回退与当前工作目录
    candidates.append(here.parent / "schema-v2.sql")
    if len(here.parents) >= 2:
        candidates.append(here.parents[1] / "contracts" / "schema-v2.sql")
    candidates.append(Path.cwd() / "contracts" / "schema-v2.sql")

    seen = set()
    for cand in candidates:
        key = os.path.normcase(str(cand))
        if key in seen:
            continue
        seen.add(key)
        if cand.is_file():
            return cand

    tried = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(f"未找到 contracts/schema-v2.sql，已尝试路径：{tried}")


def split_schema_sections(sql_text):
    """按 `-- @db:<name>` 拆分四库 DDL 分段。"""
    sections = {}
    current = None
    buf = []
    for line in sql_text.splitlines():
        m = _SECTION_RE.match(line.strip())
        if m:
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            current = m.group(1)
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    return sections


@functools.lru_cache(maxsize=8)
def _load_sections_cached(resolved_path_str):
    sql_text = Path(resolved_path_str).read_text(encoding="utf-8")
    sections = split_schema_sections(sql_text)
    missing = [name for name in DB_NAMES if name not in sections or not sections[name]]
    if missing:
        raise ValueError(f"Schema 契约缺少数据库分段：{missing} ({resolved_path_str})")
    return sections


def load_schema_sections(schema_path=None):
    """读取并返回 {db_name: ddl} 映射副本。"""
    p = find_schema_path(schema_path)
    return dict(_load_sections_cached(str(p)))


def init_db(data_dir, db_name, *, schema_path=None, filename=None, enable_wal=True):
    """按契约初始化单个业务库并写入 schema_meta(schema_version='2.0.0')。

    参数 `filename` 允许在同目录以临时文件名（如 `user.db.migrating`）初始化，
    供迁移器原子落盘后重命名使用。
    """
    norm_name = normalize_db_name(db_name)
    sections = load_schema_sections(schema_path)
    ddl = sections[norm_name]

    base_dir = Path(data_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    target = base_dir / (filename or norm_name)

    conn = sqlite3.connect(
        os.fspath(target),
        check_same_thread=False,
        timeout=_DEFAULT_BUSY_TIMEOUT_MS / 1000.0,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout={_DEFAULT_BUSY_TIMEOUT_MS}")
        if enable_wal:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(ddl)
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (SCHEMA_VERSION,),
        )
        conn.commit()
    finally:
        conn.close()
    return target


def init_all(data_dir, *, schema_path=None, enable_wal=True):
    """按契约初始化全部四个业务库，返回 {db_name: Path}。"""
    return {
        name: init_db(data_dir, name, schema_path=schema_path, enable_wal=enable_wal)
        for name in DB_NAMES
    }


def get_schema_version(conn):
    """读取连接所在库的 schema_version（未建表或无键返回 None）。"""
    try:
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None
