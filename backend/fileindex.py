"""文件总索引：全盘编目（只读，绝不移动文件）+ 文件名搜索。

watch_roots 表管理监控根目录（默认系统用户目录，可增删），
file_index 表存每个文件的元数据，由 full_scan / watcher 增量维护。
"""
import ctypes
import os
import threading
import time
from ctypes import wintypes

from backend import db
from backend.core import rules as rules_mod
from backend.core import scanner
from backend.core.scanner import is_temp_file
from backend.memindex import mem_index

SCHEMA_EXTRA = """
CREATE TABLE IF NOT EXISTS watch_roots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    label TEXT,
    enabled INTEGER DEFAULT 1,
    added_at REAL
);
CREATE TABLE IF NOT EXISTS file_index (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_id INTEGER,
    path TEXT UNIQUE NOT NULL,
    name TEXT,
    ext TEXT,
    category TEXT,
    size INTEGER,
    mtime REAL,
    pinyin TEXT,
    pinyin_ini TEXT,
    photo_time REAL,
    parent_name TEXT
);
CREATE INDEX IF NOT EXISTS idx_fi_root ON file_index(root_id);
CREATE INDEX IF NOT EXISTS idx_fi_category ON file_index(category);
"""


def _parent_name(path):
    """提取路径末级目录名（不含盘根），用于瘦身 FTS 与内存索引匹配。"""
    if not path:
        return ""
    d = os.path.dirname(path).rstrip("\\/")
    if not d or d.endswith(":"):
        return ""
    return os.path.basename(d)

IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "bmp", "webp", "heic", "heif", "tif", "tiff", "ico", "svg"}


# 加速索引：(名字, 表与列, 用途)。
# - idx_fi_stats：Dashboard 的 COUNT/SUM/MAX/GROUP BY 只读索引，14.5s → 90ms
# - idx_fi_mtime/size/name：文件页三种排序。没有它们 ORDER BY ... LIMIT 200
#   要全表扫 33 万行（859MB 库冷缓存实测 60s+，就是「文件页一直转圈」）
_EXTRA_INDEXES = (
    ("idx_fi_stats", "file_index(category, size, mtime)"),
    ("idx_fi_mtime", "file_index(mtime)"),
    ("idx_fi_size", "file_index(size)"),
    ("idx_fi_name", "file_index(name)"),
)


def _ensure_indexes_async():
    """后台补建加速索引。

    老库首次升级要建索引（33 万行每个 2-3s），放后台以免拖慢启动；
    新库在空表上瞬间完成。已存在则跳过，可反复调用。"""
    def run():
        try:
            conn = db.get_conn()
            try:
                existing = {r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'")}
                for name, target in _EXTRA_INDEXES:
                    if name in existing:
                        continue
                    t0 = time.time()
                    conn.execute(f"CREATE INDEX {name} ON {target}")
                    conn.commit()
                    print(f"[index] {name} created in {time.time()-t0:.1f}s")
            finally:
                conn.close()
        except Exception as e:
            print("[index] ensure failed:", e)

    threading.Thread(target=run, daemon=True, name="fb-extra-index").start()


# ---------- 文件名拼音与照片拍摄时间（检索增强元数据） ----------

def _pinyin_pair(name):
    """文件名 → (全拼小写, 首字母缩写)，非 CJK 字符原样保留（如
    「项目报告2024v2」→ xiangmubaogao2024v2 / xmbg2024v2）。
    pypinyin 缺失或异常时返回 ("", "")，拼音通道自动失效不报错。"""
    try:
        from pypinyin import Style, lazy_pinyin
    except ImportError:
        return "", ""
    try:
        keep = lambda x: [x.lower()]
        full = "".join(lazy_pinyin(name, errors=keep))
        ini = "".join(lazy_pinyin(name, style=Style.FIRST_LETTER, errors=keep))
        return full, ini
    except Exception:
        return "", ""


def _photo_time_of(path):
    """图片 EXIF 拍摄时间 → epoch 秒；无 EXIF/打不开/解析失败返回 None。
    只读文件头（Pillow 惰性加载不解码像素），单张几毫秒到几十毫秒——
    watcher 单文件路径可直接调用；全量扫描不读 EXIF（十几万张会把
    扫描拖长十几分钟），存量由 backfill 后台线程补齐。"""
    try:
        from backend import imgdecode
        raw = imgdecode.exif_datetime_str(path)
        if not raw:
            return None
        return time.mktime(time.strptime(raw[:19], "%Y:%m:%d %H:%M:%S"))
    except Exception:
        return None


_backfill_lock = threading.Lock()
_backfilling = False


def backfill_async():
    """后台补齐存量行的拼音列与图片拍摄时间（新写入由 upsert/scan 直接带值）。

    photo_time 用 0 / pinyin 用 '' 标记「已处理但无值」，避免每次启动重扫。
    分批短事务同 _fts_resync 形态；UPDATE 会经 fi_au 触发器把拼音同步进
    file_fts，无需再单独重建。"""
    global _backfilling
    if _backfilling or not _backfill_lock.acquire(blocking=False):
        return

    def _run():
        global _backfilling
        _backfilling = True
        try:
            while True:
                conn = db.get_conn()
                try:
                    rows = conn.execute(
                        "SELECT id, name, path, ext, pinyin, pinyin_ini, photo_time FROM file_index "
                        "WHERE pinyin IS NULL OR photo_time IS NULL LIMIT 500").fetchall()
                    if not rows:
                        return
                    for r in rows:
                        new_full = r["pinyin"]
                        new_ini = r["pinyin_ini"]
                        if new_full is None:
                            new_full, new_ini = _pinyin_pair(r["name"] or "")
                        new_pt = r["photo_time"]
                        if new_pt is None:
                            if r["ext"] in IMAGE_EXTS:
                                new_pt = _photo_time_of(r["path"]) or 0
                            else:
                                new_pt = 0  # 非图片：标记已处理
                        conn.execute(
                            "UPDATE file_index SET pinyin=?, pinyin_ini=?, photo_time=? WHERE id=?",
                            (new_full, new_ini, new_pt, r["id"]))
                    conn.commit()
                finally:
                    conn.close()
        except Exception as e:
            print("[backfill] pinyin/exif failed:", e)
        finally:
            _backfilling = False
            try:
                _backfill_lock.release()
            except RuntimeError:
                pass

    threading.Thread(target=_run, daemon=True, name="fb-backfill-meta").start()


# ---------- 系统用户目录（兼容 OneDrive 重定向） ----------

_KNOWN = {
    "Desktop": "{754AC886-DF64-4CBA-86B5-F7FBF4FBCEF5}",
    "Documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "Downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "Pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "Videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "Music": "{4BD8D571-6D19-48D3-BE97-4222200AFB54}",
}


def _known_folder(guid_str):
    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    import uuid as _uuid
    g = GUID()
    u = _uuid.UUID(guid_str)
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    for i, b in enumerate(u.bytes[8:16]):
        g.Data4[i] = b
    ptr = ctypes.c_wchar_p()
    if ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(g), 0, None, ctypes.byref(ptr)) != 0:
        return None
    try:
        return ptr.value
    finally:
        ctypes.windll.ole32.CoTaskMemFree(ptr)


def default_roots():
    """系统用户目录（存在且可访问的）。"""
    roots = []
    for label, guid in _KNOWN.items():
        p = _known_folder(guid)
        if p and os.path.isdir(p):
            roots.append((p, label))
    if not roots:  # 兜底
        home = os.path.expanduser("~")
        for name in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
            p = os.path.join(home, name)
            if os.path.isdir(p):
                roots.append((p, name))
    return roots


# ---------- 监控根目录管理 ----------

def enumerate_drives():
    """枚举所有本地固定盘（C:\\ D:\\ ...），跳过 CD-ROM / 网络盘 / U 盘（DRIVE_FIXED=3）。
    用户首次启动后开箱即扫描全盘，不需要手动加监控根。"""
    import ctypes
    import string
    drives = []
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                letter = string.ascii_uppercase[i]
                root = f"{letter}:\\"
                try:
                    dtype = ctypes.windll.kernel32.GetDriveTypeW(root)
                except Exception:
                    continue
                if dtype == 3 and os.path.isdir(root):
                    drives.append(root)
    except Exception:
        pass
    return drives


# ---------- 默认排除规则 ----------
# 新用户首次全盘扫描会把 C:\Windows 等系统目录整个吸进索引：实测这类噪音约占
# 索引行数 39%，且毫无检索价值。这里预置一组默认 exclude_rules，写库时机在
# ensure_default_roots()：仅当「从没播过种（settings: default_excludes_seeded）
# 且 exclude_rules 为空」（即首次新装）时写入；老用户已有规则则完全不动。
# 播过种就落标记，之后用户删光默认规则也不回种——与 known_drives 防回补同一思路。
#
# 匹配语义见 scanner._path_excluded / fileindex._under_skip_dir：规则 normcase
# 后与路径整段相等、或路径以 <规则>\ 开头——纯路径前缀，不支持通配。因此规则
# 必须是绝对目录路径，这也正是手动 add_exclude（api.py）写入并校验的形态，
# 保证预置规则在设置页能被正常展示和删除。
#
# 注意三个「目录名级」的默认排除不必也不能入库：node_modules / .git /
# __pycache__ 是任意位置的目录名而非固定路径，前缀规则表达不了（写入只会成为
# 永不命中的死规则，还会在设置页里误导用户）；它们由 scanner.SKIP_DIRS 按目录
# 名兜底，任何位置都生效。$Recycle.Bin 与 System Volume Information 在
# SKIP_DIRS 里同样有名字兜底，但仍按盘展开成绝对路径入库，让用户能在设置页
# 看到这层排除并可自行管理。
DEFAULT_EXCLUDES = [
    r"C:\Windows",               # 系统目录：数十万文件，纯噪音
    r"C:\Program Files",         # 已安装软件本体
    r"C:\Program Files (x86)",
    r"C:\ProgramData",           # 应用共享数据（缓存/清单为主）
]
# 每块固定盘根下都要排除的目录（播种时按 enumerate_drives() 的结果展开成绝对路径）
_PER_DRIVE_EXCLUDES = (r"$Recycle.Bin", r"System Volume Information")


def _default_exclude_rules(drives):
    """把默认排除清单展开成可直接入库的绝对路径列表（与手动 add_exclude 同形态）。"""
    rules = list(DEFAULT_EXCLUDES)
    for d in drives:
        rules.extend(os.path.join(d, name) for name in _PER_DRIVE_EXCLUDES)
    rules.append(os.path.join(os.path.expanduser("~"), "AppData", "Local", "Temp"))
    return rules


def ensure_default_roots():
    """首次运行写入默认用户目录 + 全部本地盘根（开箱即用）；之后只补「没见过的新盘」。

    老实现每次启动都无条件补全所有盘根，后果是用户在设置里删掉的盘根下次启动又回来，
    而且 watch_roots 恒等于全部盘 → 缩略图服务的白名单形同虚设。现在把见过的盘记在
    settings(known_drives) 里，只有从未出现过的盘（新装/新分区）才自动补入。
    """
    drives = enumerate_drives()
    # 读在写事务开始之前：get_setting 会另开一条连接
    known = {x for x in (db.get_setting("known_drives", "") or "").split("|") if x}
    exclude_seeded = bool(db.get_setting("default_excludes_seeded", ""))
    conn = db.get_conn()
    try:
        conn.executescript(SCHEMA_EXTRA)
        # file_index 表此刻才存在：全新安装时 init_db 里的 FTS 建表
        # 因表缺失被整体跳过，这里补建（老库幂等无副作用）
        db.ensure_fts()
        _ensure_indexes_async()
        n = conn.execute("SELECT COUNT(*) c FROM watch_roots").fetchone()["c"]
        now = time.time()
        added = False
        first_run = n == 0
        if first_run:
            # 首次：加用户目录（Desktop/Documents/...）
            for p, label in default_roots():
                conn.execute("INSERT OR IGNORE INTO watch_roots(path,label,added_at) VALUES(?,?,?)",
                             (p, label, now))
            added = True
        for drive in drives:
            if not first_run and drive in known:
                continue          # 这块盘见过：不在监控里就说明用户主动删过，不补回
            if conn.execute("SELECT 1 FROM watch_roots WHERE path=?",
                            (drive,)).fetchone():
                continue
            conn.execute("INSERT INTO watch_roots(path,label,added_at) VALUES(?,?,?)",
                         (drive, f"{drive[:-1]}（自动）", now))
            added = True
        # 预置默认排除规则（仅当从未播过种且规则表为空；见 DEFAULT_EXCLUDES 注释）。
        # exclude_rules 与 settings 一样在 init_db 的主 SCHEMA 里，此处必然已建表。
        # 规则表非空（老用户已有规则）时不写任何规则行，但同样落标记，
        # 避免他们之后清空规则时默认清单突然冒出来。
        if not exclude_seeded:
            if conn.execute("SELECT COUNT(*) c FROM exclude_rules").fetchone()["c"] == 0:
                for path in _default_exclude_rules(drives):
                    conn.execute(
                        "INSERT OR IGNORE INTO exclude_rules(path,added_at) VALUES(?,?)",
                        (path, now))
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("default_excludes_seeded", "1"))
        # 记下「当前插着的盘 + 已在监控中的目录」，下次据此判断谁是新盘
        seen = set(drives)
        for r in conn.execute("SELECT path FROM watch_roots").fetchall():
            seen.add(r["path"])
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("known_drives", "|".join(sorted(seen))))
        conn.commit()
        # 存量行的拼音/拍摄时间补齐（一次性后台任务，无待补行时线程空转即退）
        backfill_async()
        return added
    finally:
        conn.close()


def list_roots(only_enabled=True):
    conn = db.get_conn()
    try:
        sql = "SELECT * FROM watch_roots"
        if only_enabled:
            sql += " WHERE enabled=1"
        rows = conn.execute(sql + " ORDER BY id").fetchall()
        counts = {
            r["root_id"]: r["c"]
            for r in conn.execute("SELECT root_id, COUNT(*) c FROM file_index GROUP BY root_id")
        }
        result = []
        for r in rows:
            d = dict(r)
            d["n_files"] = counts.get(r["id"], 0)
            result.append(d)
        return result
    finally:
        conn.close()


def add_root(path):
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return {"error": "不是有效目录"}
    conn = db.get_conn()
    try:
        conn.execute("INSERT OR IGNORE INTO watch_roots(path,label,added_at) VALUES(?,?,?)",
                     (path, os.path.basename(path) or path, time.time()))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


def remove_root(root_id, delete_index=True):
    conn = db.get_conn()
    try:
        # 先取出 path（用于同步删 KB auto 引用）
        row = conn.execute("SELECT path FROM watch_roots WHERE id=?", (root_id,)).fetchone()
        path = row["path"] if row else None
        if delete_index:
            conn.execute("DELETE FROM file_index WHERE root_id=?", (root_id,))
        conn.execute("DELETE FROM watch_roots WHERE id=?", (root_id,))
        # 级联删 KB：auto 来源 + path 已从 watch_roots 删除的 kb_folder
        if path:
            conn.execute("DELETE FROM kb_folders WHERE path=? AND source='auto'", (path,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


def cleanup_orphan_kb_folders():
    """清理孤儿自动知识库目录：kb_folders 里 source='auto' 且不在当前 AI 索引范围
    （或属于整盘根路径）的条目，同时级联清理其 kb_files 与 chunks。
    启动时 / 每次 rescan 后调用，与 indexer.sync_auto_folders() 规则严格一致。"""
    from backend import ai_scope
    valid = {
        os.path.normcase(os.path.abspath(p))
        for p in ai_scope.get_scope_dirs()
        if not ai_scope.is_drive_root(p)
    }
    conn = db.get_conn()
    removed = 0
    try:
        rows = conn.execute(
            "SELECT id, path FROM kb_folders WHERE source='auto'"
        ).fetchall()
        orphan_ids = [
            r["id"] for r in rows
            if os.path.normcase(os.path.abspath(r["path"])) not in valid
        ]
        if orphan_ids:
            marks = ",".join("?" * len(orphan_ids))
            conn.execute(
                f"DELETE FROM chunks WHERE file_id IN (SELECT id FROM kb_files WHERE folder_id IN ({marks}))",
                orphan_ids,
            )
            conn.execute(f"DELETE FROM kb_files WHERE folder_id IN ({marks})", orphan_ids)
            conn.execute(f"DELETE FROM kb_folders WHERE id IN ({marks})", orphan_ids)
            conn.commit()
            removed = len(orphan_ids)
    finally:
        conn.close()
    if removed:
        db.vec_index.invalidate()
    return removed


def enabled_root_paths():
    conn = db.get_conn()
    try:
        return [r["path"] for r in
                conn.execute("SELECT path FROM watch_roots WHERE enabled=1")]
    finally:
        conn.close()


# ---------- 索引维护 ----------

def _classify(fi, rules):
    hit = rules_mod.classify_by_ext(fi["ext"], rules)
    if hit:
        return hit[0]
    return "其他"


# ---------- 高频路径缓存 ----------
# upsert_file 由 watcher 对每个文件事件调用（一次事件原本要查 5 次库：
# roots + 每根 COUNT + rules + excludes + 写入）。roots/rules/excludes 变化极少，
# 10 秒 TTL 缓存后单个事件只剩一次写入。
_CACHE_TTL = 10.0
_env_cache = {"t": 0.0, "roots": None, "rules": None, "excludes": None}


def _get_env():
    now = time.time()
    c = _env_cache
    if c["t"] and now - c["t"] < _CACHE_TTL:
        return c
    c["roots"] = [(r["id"], r["path"], os.path.normcase(r["path"]))
                  for r in list_roots()]
    c["rules"] = rules_mod.load_user_rules()
    try:
        conn = db.get_conn()
        try:
            c["excludes"] = [os.path.normcase(r["path"]) for r in
                             conn.execute("SELECT path FROM exclude_rules")]
        finally:
            conn.close()
    except Exception:
        c["excludes"] = []
    c["t"] = now
    return c


def _root_id_of(path, root_map):
    """path 属于哪个监控根（最长前缀匹配）。root_map: [(id, path, normpath)]"""
    best_id, best_len = None, -1
    norm = os.path.normcase(os.path.abspath(path))
    for rid, rp, rn in root_map:
        if norm.startswith(rn.rstrip("\\") + os.sep) or norm == rn:
            if len(rn) > best_len:
                best_id, best_len = rid, len(rn)
    return best_id


def _under_skip_dir(path):
    """路径的某级父目录命中跳过名单（应用数据/缓存目录 + 用户自定义排除）则不入索引。"""
    drive, tail = os.path.splitdrive(os.path.abspath(path))
    parts = [p for p in tail.split(os.sep) if p]
    # 最后一级是文件名本身，只检查目录部分
    for part in parts[:-1]:
        if part.lower() in scanner.SKIP_DIRS:
            return True
    # 自定义排除规则（走 TTL 缓存）
    excludes = _get_env()["excludes"]
    if excludes:
        norm = os.path.normcase(os.path.abspath(path))
        for rn in excludes:
            if norm == rn or norm.startswith(rn.rstrip(os.sep) + os.sep):
                return True
    return False


def upsert_file(path):
    """单个文件增量入库（watcher 调用）。返回类别或 None（不存在/临时文件时删除记录）。"""
    path = os.path.abspath(path)
    if is_temp_file(path) or _under_skip_dir(path):
        remove_file(path)
        return None
    if not os.path.exists(path) or not os.path.isfile(path):
        remove_file(path)
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    env = _get_env()
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    fi = {"path": path, "name": os.path.basename(path), "ext": ext,
          "size": int(st.st_size or 0), "mtime": float(st.st_mtime or 0.0)}
    cat = _classify(fi, env["rules"])
    rid = _root_id_of(path, env["roots"])
    # 拼音与拍摄时间：watcher 单文件路径读得起（EXIF 只读文件头）；
    # 拿不到（无 EXIF/pypinyin 缺失）写空标记，不阻塞入库
    full, ini = _pinyin_pair(fi["name"])
    pt = _photo_time_of(path) if ext in IMAGE_EXTS else 0
    pname = _parent_name(path)
    conn = db.get_conn()
    try:
        conn.execute(
            "INSERT INTO file_index(root_id,path,name,ext,category,size,mtime,"
            "pinyin,pinyin_ini,photo_time,parent_name) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET root_id=excluded.root_id, name=excluded.name, "
            "ext=excluded.ext, category=excluded.category, size=excluded.size, "
            "mtime=excluded.mtime, pinyin=excluded.pinyin, pinyin_ini=excluded.pinyin_ini, "
            "photo_time=excluded.photo_time, parent_name=excluded.parent_name",
            (rid, path, fi["name"], ext, cat, fi["size"], fi["mtime"],
             full or "", ini or "", pt or 0, pname))
        conn.commit()
    finally:
        conn.close()
    mem_index.upsert_one(path, fi["name"], ext, cat, fi["size"], fi["mtime"],
                         full or "", ini or "", pt or 0)
    return cat


def upsert_files_batch(items):
    """批量写入扫描到的文件元数据（供 watcher.move_dir 使用，避免每文件一次事务 commit）。"""
    if not items:
        return 0
    env = _get_env()
    rows = []
    mem_rows = []
    for fi in items:
        p = os.path.abspath(fi["path"])
        if is_temp_file(p) or _under_skip_dir(p):
            continue
        ext = (fi.get("ext") or os.path.splitext(p)[1].lstrip(".")).lower()
        name = fi.get("name") or os.path.basename(p)
        cat = _classify({"ext": ext}, env["rules"])
        rid = _root_id_of(p, env["roots"])
        full, ini = _pinyin_pair(name)
        pt = _photo_time_of(p) if ext in IMAGE_EXTS else 0
        pname = _parent_name(p)
        sz = int(fi.get("size") or 0)
        mt = float(fi.get("mtime") or 0.0)
        rows.append((rid, p, name, ext, cat, sz, mt, full or "", ini or "", pt or 0, pname))
        mem_rows.append((p, name, ext, cat, sz, mt, full or "", ini or "", pt or 0))
    if not rows:
        return 0
    conn = db.get_conn()
    try:
        conn.executemany(
            "INSERT INTO file_index(root_id,path,name,ext,category,size,mtime,"
            "pinyin,pinyin_ini,photo_time,parent_name) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET root_id=excluded.root_id, name=excluded.name, "
            "ext=excluded.ext, category=excluded.category, size=excluded.size, "
            "mtime=excluded.mtime, pinyin=excluded.pinyin, pinyin_ini=excluded.pinyin_ini, "
            "photo_time=excluded.photo_time, parent_name=excluded.parent_name",
            rows)
        conn.commit()
    finally:
        conn.close()
    mem_index.upsert_batch(mem_rows)
    return len(rows)


def remove_file(path):
    ap = os.path.abspath(path)
    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM file_index WHERE path=?", (ap,))
        conn.commit()
    finally:
        conn.close()
    mem_index.remove_path(ap)


def like_dir_prefix(dir_path):
    """目录路径 → SQLite LIKE 前缀模式（配合 ESCAPE '\\'）。
    强制带尾部分隔符并转义 % / _，避免 D:\\foo 误伤 D:\\foobar 或 D:\\a_b 匹配 D:\\axb。"""
    base = os.path.abspath(dir_path).rstrip("\\/") + os.sep
    esc = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc + "%"


def remove_under(dir_path):
    conn = db.get_conn()
    try:
        conn.execute(
            "DELETE FROM file_index WHERE path LIKE ? ESCAPE '\\'",
            (like_dir_prefix(dir_path),),
        )
        conn.commit()
    finally:
        conn.close()
    mem_index.remove_under(dir_path)


class ScanCancelled(Exception):
    """全量扫描被叫停（恢复备份/搬迁数据目录前必须停掉一切写库任务）。"""


def full_scan(progress_cb=None, stop_event=None):
    """全量扫描所有启用根目录。增量：mtime/size 未变的跳过。
    流式处理：边扫边批量写库，不把全部文件攒进内存。
    差异对比放 SQLite 临时表做（scan_old 里被扫到的行当场删掉，剩的即
    已删除文件）——旧实现把 83 万条已知文件装进 Python dict，峰值 ~200MB。
    progress_cb(stage, i, n, detail)。返回统计。
    stop_event 置位时抛 ScanCancelled（写完当前批保证不留半批脏数据）。"""
    rules = rules_mod.load_user_rules()
    roots = list_roots()
    stats = {"added": 0, "updated": 0, "removed": 0, "total": 0}

    def _cancelled():
        return stop_event is not None and stop_event.is_set()

    conn = db.get_conn()
    try:
        conn.execute("DROP TABLE IF EXISTS temp.scan_old")
        conn.execute("CREATE TEMP TABLE scan_old("
                     "path TEXT PRIMARY KEY, size INTEGER, mtime REAL, category TEXT)")
        conn.execute("INSERT INTO scan_old(path,size,mtime,category) "
                     "SELECT path,size,mtime,category FROM file_index")
        conn.commit()
    finally:
        conn.close()

    root_map = [(r["id"], r["path"], os.path.normcase(r["path"])) for r in roots]
    batch = []
    seen_del = []  # scan_old 中已确认仍存在的行，批量删
    n_estimate = 0
    try:
        conn = db.get_conn()
        n_estimate = conn.execute("SELECT COUNT(*) c FROM scan_old").fetchone()["c"]
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass

    def _flush():
        if batch:
            _write_batch(batch)
            batch.clear()
        _purge_seen(seen_del)
        seen_del.clear()

    def _process_chunk(chunk_items):
        if not chunk_items:
            return
        marks = ",".join("?" * len(chunk_items))
        paths = [fi["path"] for fi, _ in chunk_items]
        conn = db.get_conn()
        try:
            old_map = {
                r["path"]: r
                for r in conn.execute(
                    f"SELECT path, size, mtime, category FROM scan_old WHERE path IN ({marks})",
                    paths).fetchall()
            }
        finally:
            conn.close()
        for fi, cat in chunk_items:
            old = old_map.get(fi["path"])
            changed = True
            if old is not None:
                seen_del.append((fi["path"],))
                try:
                    same = (abs((old["mtime"] or 0) - fi["mtime"]) < 1
                            and old["size"] == fi["size"] and old["category"] == cat)
                except (TypeError, ValueError):
                    same = False
                if same:
                    changed = False
                if len(seen_del) >= 2000:
                    _purge_seen(seen_del)
                    seen_del.clear()
            if changed:
                full, ini = _pinyin_pair(fi["name"])
                batch.append((_root_id_of(fi["path"], root_map), fi["path"],
                              fi["name"], fi["ext"], cat, fi["size"], fi["mtime"],
                              full, ini, _parent_name(fi["path"])))
                stats["added" if old is None else "updated"] += 1
                if len(batch) >= 2000:
                    if progress_cb:
                        progress_cb("index", stats["total"], max(n_estimate, stats["total"]),
                                    fi["name"])
                    _flush()
                    _purge_seen(seen_del)
                    seen_del.clear()

    pending_check = []
    last_cb_ts = 0.0
    for r in roots:
        if _cancelled():
            raise ScanCancelled()
        root_lbl = f"扫描 {r['label'] or r['path']}"
        if progress_cb:
            progress_cb("scan", stats["total"], max(n_estimate, stats["total"]), root_lbl)
            last_cb_ts = time.time()
        for fi in scanner.iter_scan_folder(r["path"], max_files=1_000_000):
            if _cancelled():
                _process_chunk(pending_check)
                pending_check.clear()
                _flush()  # 已攒的批写干净再停，不留半批
                raise ScanCancelled()
            if is_temp_file(fi["path"]):
                continue
            stats["total"] += 1
            pending_check.append((fi, _classify(fi, rules)))
            if len(pending_check) >= 500:
                _process_chunk(pending_check)
                pending_check.clear()
                if progress_cb:
                    now_ts = time.time()
                    if now_ts - last_cb_ts >= 0.35:
                        progress_cb("scan", stats["total"], max(n_estimate, stats["total"]),
                                    f"{root_lbl} · {fi['name']}")
                        last_cb_ts = now_ts
    _process_chunk(pending_check)
    pending_check.clear()

    _flush()
    _purge_seen(seen_del)
    seen_del.clear()

    # scan_old 里剩下的 = 本次扫描没见到的 = 已删除文件（批量删除）
    dead_total = 0
    try:
        conn = db.get_conn()
        dead_total = conn.execute("SELECT COUNT(*) c FROM scan_old").fetchone()["c"]
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if progress_cb:
        progress_cb("clean", 0, dead_total, "")
    dead = 0
    while True:
        if _cancelled():
            raise ScanCancelled()
        conn = db.get_conn()
        try:
            rows = conn.execute("SELECT path FROM scan_old LIMIT 2000").fetchall()
            if not rows:
                break
            conn.executemany("DELETE FROM file_index WHERE path=?",
                             [(r["path"],) for r in rows])
            conn.executemany("DELETE FROM scan_old WHERE path=?",
                             [(r["path"],) for r in rows])
            conn.commit()
            for r in rows:
                db.sync_path_removed(r["path"])
                mem_index.remove_path(r["path"])
            dead += len(rows)
            if progress_cb:
                progress_cb("clean", dead, dead_total, "")
        finally:
            conn.close()
    stats["removed"] = dead

    if progress_cb:
        progress_cb("done", stats["total"], stats["total"], "")
    return stats


def _purge_seen(rows):
    """scan_old 批量删除已见过的行（分批，避免单事务过大）。"""
    if not rows:
        return
    for i in range(0, len(rows), 2000):
        conn = db.get_conn()
        try:
            conn.executemany("DELETE FROM scan_old WHERE path=?", rows[i:i + 2000])
            conn.commit()
        finally:
            conn.close()


def _write_batch(batch):
    conn = db.get_conn()
    try:
        conn.executemany(
            "INSERT INTO file_index(root_id,path,name,ext,category,size,mtime,"
            "pinyin,pinyin_ini,parent_name) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET root_id=excluded.root_id, name=excluded.name, "
            "ext=excluded.ext, category=excluded.category, size=excluded.size, "
            "mtime=excluded.mtime, pinyin=excluded.pinyin, pinyin_ini=excluded.pinyin_ini, "
            "parent_name=excluded.parent_name",
            batch)
        conn.commit()
    finally:
        conn.close()
    if mem_index.is_ready():
        mem_index.upsert_batch([
            (r[1], r[2], r[3], r[4], r[5], r[6], r[7] or "", r[8] or "", 0.0)
            for r in batch
        ])


# ---------- 搜索与浏览 ----------

import re as _re
import time as _time


def parse_query(query, disabled_chips=None):
    """解析搜索词（兼容 ext:/size:/dm:/path:/cat: 极客语法 + 中文大白话自然语言）。
    返回 (纯文本关键词, {exts, min_size, max_size, mtime_from, mtime_to, days, path_sub, category})。"""
    from backend import nlquery
    parsed = nlquery.parse_natural_query(query, disabled_chips=disabled_chips)
    return parsed["text"], parsed["filters"]


_fts_ok_memo = False


def _fts_available():
    global _fts_ok_memo
    if _fts_ok_memo:
        return True
    try:
        conn = db.get_conn()
        try:
            conn.execute("SELECT COUNT(*) c FROM file_fts LIMIT 1").fetchone()
            _fts_ok_memo = True  # 只记忆成功：瞬时的库锁不该把 FTS 永久降级成 LIKE
            return True
        finally:
            conn.close()
    except Exception:
        return False


# 纯文本 FTS 搜索的计数封顶：file_fts 与 file_index 由触发器一一对应，
# 命中数可以脱离主表直接数，极端高频子串因此不再拖慢列表页。
_FTS_COUNT_CAP = 5000
_SQL_FTS_COUNT_CAPPED = ("SELECT COUNT(*) c FROM "
                         "(SELECT 1 FROM file_fts WHERE file_fts MATCH ? LIMIT ?)")

# 时间过滤（mtime_from/to/dm:）按「拍摄时间优先」：有 EXIF 拍摄时间（photo_time>0）
# 的照片用它，其余退回修改时间——「上个月的照片」按拍摄时间才算对，拷贝/整理
# 文件不改拍摄时间。排序不套用（sort_by=mtime 的字段语义保持原样）。
_MT_FILTER = ("CASE WHEN file_index.photo_time>0 THEN file_index.photo_time "
              "ELSE file_index.mtime END")


def _tag_paths_for_ids(tag_ids):
    """查询命中任一 tag_id 的文件路径集合（供内存索引极速过滤）。"""
    if not tag_ids:
        return None
    marks = ",".join("?" * len(tag_ids))
    conn = db.get_conn()
    try:
        rows = conn.execute(
            f"SELECT DISTINCT path FROM file_tags WHERE tag_id IN ({marks})",
            list(tag_ids),
        ).fetchall()
        return [r["path"] for r in rows]
    finally:
        conn.close()


def search(query=None, category=None, ext=None, min_size=None, is_image=None,
           limit=300, offset=0, sort_by="mtime", sort_order="desc", tag_ids=None,
           mtime_from=None, mtime_to=None, disabled_chips=None):
    """文件搜索：支持极客语法与自然语言大白话；内存索引就绪时优先走毫秒级内存引擎，
    未就绪时自动回退 SQLite（长关键词走 FTS5，短关键词退回 LIKE）。
    sort_by: mtime/name/size/ext/relevance。
    tag_ids: 命中任一标签即返回。
    mtime_from/mtime_to: 修改/拍摄时间区间（epoch 秒，左闭右开）。"""
    from backend import nlquery
    parsed = nlquery.parse_natural_query(query, disabled_chips=disabled_chips)
    text = parsed["text"]
    f = parsed["filters"]
    chips = parsed["chips"]

    eff_mt_from = mtime_from if mtime_from is not None else f.get("mtime_from")
    eff_mt_to = mtime_to if mtime_to is not None else f.get("mtime_to")
    if f.get("days") and eff_mt_from is None:
        eff_mt_from = _time.time() - f["days"] * 86400
    eff_exts = f["exts"] if f["exts"] else ([ext.lower()] if ext else None)
    eff_min_size = f["min_size"]
    if min_size is not None:
        eff_min_size = max(eff_min_size, min_size) if eff_min_size is not None else min_size
    eff_max_size = f["max_size"]
    eff_cat = f["category"] or category

    # 极速通道：轻量常驻内存文件名索引就绪时直接走内存检索（1~15ms，零 GPU / 零磁盘 IO）
    if mem_index.is_ready():
        tag_paths = _tag_paths_for_ids(tag_ids) if tag_ids else None
        res = mem_index.search(
            text=text, exts=eff_exts, min_size=eff_min_size, max_size=eff_max_size,
            mtime_from=eff_mt_from, mtime_to=eff_mt_to, path_sub=f.get("path_sub"),
            category=eff_cat, is_image=bool(is_image), tag_paths=tag_paths,
            limit=limit, offset=offset, sort_by=sort_by, sort_order=sort_order,
        )
        if res is not None:
            res["parsed_chips"] = chips
            res["parsed_text"] = text
            return res

    conds, params = [], []
    if eff_mt_from is not None:
        conds.append(f"{_MT_FILTER}>=?")
        params.append(float(eff_mt_from))
    if eff_mt_to is not None:
        conds.append(f"{_MT_FILTER}<?")
        params.append(float(eff_mt_to))
    if eff_exts:
        marks = ",".join("?" * len(eff_exts))
        conds.append(f"file_index.ext IN ({marks})")
        params.extend(eff_exts)
    if eff_min_size is not None:
        conds.append("file_index.size>=?")
        params.append(eff_min_size)
    if eff_max_size is not None:
        conds.append("file_index.size<=?")
        params.append(eff_max_size)
    if f["path_sub"]:
        conds.append("lower(file_index.path) LIKE ?")
        params.append(f"%{f['path_sub'].lower()}%")
    if eff_cat:
        conds.append("file_index.category=?")
        params.append(eff_cat)
    if is_image:
        marks = ",".join("?" * len(IMAGE_EXTS))
        conds.append(f"file_index.ext IN ({marks})")
        params.extend(sorted(IMAGE_EXTS))
    if tag_ids:
        marks = ",".join("?" * len(tag_ids))
        conds.append(
            "EXISTS(SELECT 1 FROM file_tags ft WHERE ft.path=file_index.path "
            f"AND ft.tag_id IN ({marks}))")
        params.extend(tag_ids)

    join_fts = ""
    if text:
        toks = [t for t in text.split() if t]
        if len(text) >= 3 and _fts_available() and all(len(t) >= 3 for t in toks):
            phrases = ['"' + t.replace('"', '""') + '"' for t in toks]
            join_fts = " JOIN file_fts ON file_fts.rowid = file_index.id AND file_fts MATCH ?"
            fts_params = [" AND ".join(phrases)]
        elif len(text) >= 3 and _fts_available():
            fts_phrases, like_toks = [], []
            for t in toks:
                if len(t) >= 3:
                    fts_phrases.append('"' + t.replace('"', '""') + '"')
                else:
                    like_toks.append(t.lower())
            if fts_phrases:
                join_fts = " JOIN file_fts ON file_fts.rowid = file_index.id AND file_fts MATCH ?"
                fts_params = [" AND ".join(fts_phrases)]
            else:
                conds.append("(lower(file_index.name) LIKE ? "
                             "OR lower(file_index.pinyin_ini) LIKE ?)")
                fts_params = []
                params.append(f"%{text.lower()}%")
                params.append(f"%{text.lower()}%")
            for t in like_toks:
                conds.append("(lower(file_index.name) LIKE ? "
                             "OR lower(file_index.pinyin_ini) LIKE ?)")
                params.append(f"%{t}%")
                params.append(f"%{t}%")
        else:
            conds.append("(lower(name) LIKE ? OR lower(pinyin_ini) LIKE ?)")
            fts_params = []
            params.append(f"%{text.lower()}%")
            params.append(f"%{text.lower()}%")
    else:
        fts_params = []

    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    sql_total = f"SELECT COUNT(*) c FROM file_index{join_fts}{where}"
    _sort_cols = {"mtime": "mtime", "name": "name", "size": "size", "ext": "ext"}
    if sort_by == "relevance" and join_fts:
        col, order = "file_fts.rank", "ASC"
    else:
        col = "file_index." + _sort_cols.get(sort_by, "mtime")
        order = "DESC" if (sort_order or "desc").lower() == "desc" else "ASC"
    sql_rows = (f"SELECT file_index.path, file_index.name, file_index.ext, "
                f"file_index.category, file_index.size, file_index.mtime, "
                f"file_index.photo_time, "
                f"(SELECT GROUP_CONCAT(t.name,'|') FROM file_tags ft "
                f"JOIN tags t ON t.id=ft.tag_id WHERE ft.path=file_index.path) AS tags "
                f"FROM file_index{join_fts}{where} "
                f"ORDER BY {col} {order} LIMIT ? OFFSET ?")
    conn = db.get_conn()
    try:
        rows = conn.execute(sql_rows, fts_params + params + [limit, offset]).fetchall()
        items = [dict(r) for r in rows]
        capped = False
        if offset == 0 and len(items) < limit:
            total = len(items)
        elif join_fts and not conds:
            total = conn.execute(_SQL_FTS_COUNT_CAPPED,
                                 (fts_params[0], _FTS_COUNT_CAP)).fetchone()["c"]
            capped = total >= _FTS_COUNT_CAP
        else:
            total = conn.execute(sql_total, fts_params + params).fetchone()["c"]
        return {"total": total, "items": items, "total_capped": capped,
                "parsed_chips": chips, "parsed_text": text}
    finally:
        conn.close()


_stats_cache = {"t": 0.0, "index": None, "category": None}
_STATS_TTL = 15.0  # 83 万行 COUNT/SUM/GROUP BY 每次都算要 0.5-2s（机械盘）


def invalidate_stats_cache():
    """全量扫描/批量写入后调用，让统计缓存立即失效。"""
    _stats_cache["t"] = 0.0
    _stats_cache["index"] = None
    _stats_cache["category"] = None


def category_stats():
    """按类别统计文件数和体积（15s TTL 缓存，扫描完成时主动失效）。"""
    now = time.time()
    if _stats_cache["category"] is not None and now - _stats_cache["t"] < _STATS_TTL:
        return _stats_cache["category"]
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT category, COUNT(*) n, SUM(size) s FROM file_index "
            "GROUP BY category ORDER BY n DESC").fetchall()
        result = [dict(r) for r in rows]
    finally:
        conn.close()
    _stats_cache["t"] = now
    _stats_cache["category"] = result
    return result


def index_stats():
    now = time.time()
    if _stats_cache["index"] is not None and now - _stats_cache["t"] < _STATS_TTL:
        return _stats_cache["index"]
    conn = db.get_conn()
    try:
        n = conn.execute("SELECT COUNT(*) c FROM file_index").fetchone()["c"]
        size = conn.execute("SELECT COALESCE(SUM(size),0) s FROM file_index").fetchone()["s"]
        last = conn.execute("SELECT COALESCE(MAX(mtime),0) m FROM file_index").fetchone()["m"]
        result = {"files": n, "total_size": size, "newest_mtime": last}
    finally:
        conn.close()
    _stats_cache["t"] = now
    _stats_cache["index"] = result
    return result
