"""AI 语义层「精准圈地」作用域管理与图片智能降噪过滤器。

设计原则：
- 全盘文件名索引（file_index + memindex）保持全盘覆盖、轻量毫秒级、零模型；
- 重资源的 AI 语义层（正文索引 / 知识库自动索引 / 图片视觉描述与 OCR）
  默认仅作用于用户核心精选目录（桌面 / 文档 / 下载 / 图片），不扫软件安装目录、
  游戏目录与系统缓存。
- 图片智能降噪：自动跳过 < 15 KB、宽或高 < 128px 或位于程序资源/图标目录的贴图。
"""
import json
import os

from backend import db

CORE_DIR_LABELS = ("Desktop", "Documents", "Downloads", "Pictures")
MIN_IMG_BYTES = 15 * 1024
MIN_IMG_DIM = 128

NOISY_IMG_DIR_PARTS = frozenset({
    "icon", "icons", "ico", "favicon", "favicons",
    "asset", "assets", "sprite", "sprites", "texture", "textures",
    "skin", "skins", "theme", "themes", "emoji", "emojis",
    "sticker", "stickers", "avatar", "avatars",
    "thumb", "thumbs", "thumbnail", "thumbnails",
    "cache", "caches", "code cache", "gpucache",
    "node_modules", "site-packages", "__pycache__", ".git",
    "resources", "res", "drawable", "mipmap",
})

SCREENSHOT_DIR_PARTS = frozenset({
    "screenshots", "screenshot", "屏幕截图", "截图",
})


def is_screenshot_path(path):
    """判断是否为 Win11 截图工具等自动保存的屏幕截图（常含大量重复截屏）。"""
    if not path:
        return False
    try:
        _, tail = os.path.splitdrive(os.path.abspath(path))
        parts = [p.lower() for p in tail.split(os.sep) if p]
        for part in parts[:-1]:
            if part in SCREENSHOT_DIR_PARTS:
                return True
        base = parts[-1] if parts else ""
        if base.startswith(("屏幕截图", "screenshot", "snip")):
            return True
    except Exception:
        pass
    return False


def _norm_dir(p):
    return os.path.abspath(os.path.normpath(p))


def is_drive_root(p):
    """判断路径是否为整块磁盘盘根（如 C:\\、G:\\），盘根绝不自动同步进知识库。"""
    if not p:
        return False
    _, tail = os.path.splitdrive(os.path.abspath(p))
    return not tail.strip("\\/")


def default_core_dirs():
    """系统核心 4 目录（桌面 / 文档 / 下载 / 图片）中真实存在的目录列表 [(path, label), ...]。"""
    from backend import fileindex
    out = []
    for p, lbl in fileindex.default_roots():
        if lbl in CORE_DIR_LABELS and os.path.isdir(p):
            out.append((_norm_dir(p), lbl))
    return out


def get_scope_dirs():
    """返回当前生效的 AI 语义层精选目录列表（绝对路径）。

    规则：
    1) 若用户在 settings 中显式配置了 ai_scope_dirs（JSON 数组），直接使用；
    2) 未配置时，若当前监控根包含系统核心目录或系统盘根，默认圈定到核心 4 目录
       （桌面 / 文档 / 下载 / 图片）；
    3) 若当前监控根仅包含自定义目录（如单测或用户只监控了特定工作盘目录），
       回退返回当前启用的监控根，避免出现 0 候选。
    """
    raw = db.get_setting("ai_scope_dirs", "")
    if raw:
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                return [_norm_dir(p) for p in arr if isinstance(p, str) and p.strip()]
        except Exception:
            pass

    from backend import fileindex
    roots = [r["path"] for r in fileindex.list_roots(only_enabled=True)]
    core = [p for p, _ in default_core_dirs()]
    if not roots:
        return core

    norm_roots = [os.path.normcase(_norm_dir(r)).rstrip("\\/") for r in roots]
    # 判断是否存在至少一个核心目录落在当前监控根内
    covered_core = []
    for cp in core:
        cn = os.path.normcase(cp).rstrip("\\/")
        if any(cn == rn or cn.startswith(rn + os.sep) for rn in norm_roots):
            covered_core.append(cp)
    if covered_core:
        # 若尚未显式配置，且 file_index 非空但核心 4 目录内一条记录都没有
        # （例如隔离单测或用户完全不使用系统 4 目录），则回退到当前启用监控根
        try:
            conn = db.get_conn()
            try:
                has_any = conn.execute("SELECT 1 FROM file_index LIMIT 1").fetchone()
                if has_any:
                    parts = []
                    params = []
                    for d in covered_core:
                        parts.append("path LIKE ? ESCAPE '\\'")
                        params.append(fileindex.like_dir_prefix(d))
                    has_core = conn.execute(
                        "SELECT 1 FROM file_index WHERE " + " OR ".join(parts) + " LIMIT 1",
                        params,
                    ).fetchone()
                    if not has_core:
                        return [_norm_dir(r) for r in roots]
            finally:
                conn.close()
        except Exception:
            pass
        return covered_core
    # 无任何核心目录落在监控根内（如隔离测试目录或用户仅添加自定义业务目录）→ 沿用当前监控根
    return [_norm_dir(r) for r in roots]


def set_scope_dirs(dirs):
    """设置 AI 语义层精选目录；传 None 恢复默认智能圈地。"""
    if dirs is None:
        db.set_setting("ai_scope_dirs", "")
        return get_scope_dirs()
    cleaned = []
    seen = set()
    for p in dirs:
        if not isinstance(p, str) or not p.strip():
            continue
        ap = _norm_dir(p)
        key = os.path.normcase(ap)
        if key not in seen:
            seen.add(key)
            cleaned.append(ap)
    db.set_setting("ai_scope_dirs", json.dumps(cleaned, ensure_ascii=False))
    return cleaned


def is_custom_scope():
    return bool(db.get_setting("ai_scope_dirs", ""))


def in_scope(path, scope_dirs=None):
    """判断文件路径是否落在 AI 语义层精选目录内。"""
    if not path:
        return False
    dirs = get_scope_dirs() if scope_dirs is None else scope_dirs
    if not dirs:
        return False
    norm_p = os.path.normcase(os.path.abspath(path))
    for d in dirs:
        nd = os.path.normcase(os.path.abspath(d)).rstrip("\\/")
        if norm_p == nd or norm_p.startswith(nd + os.sep):
            return True
    return False


def sql_dir_clause(col, dir_path):
    """为单个目录生成走 path BINARY 唯一索引的范围谓词 (col >= lo AND col < hi)。

    SQLite 中 LIKE ... ESCAPE 默认大小写不敏感，无法利用 file_index(path) 的 UNIQUE 索引，
    叠加 size 条件时会误选 idx_fi_size 触发百万行随机回表（>30s）。改用范围扫描仅需 ~0.5s。
    同时覆盖 Windows 盘符大小写（如 C:\\ 与 c:\\），兼顾极少数旧记录或测试数据。
    """
    base = _norm_dir(dir_path).rstrip("\\/")
    sep = os.sep
    hi_ch = chr(ord(sep) + 1)  # '\\'(92) -> ']'(93), '/'(47) -> '0'(48)
    lo = base + sep
    hi = base + hi_ch
    if len(lo) >= 2 and lo[1] == ":" and lo[0].isalpha():
        alt_drv = lo[0].lower() if lo[0].isupper() else lo[0].upper()
        lo2 = alt_drv + lo[1:]
        hi2 = alt_drv + hi[1:]
        return f"(({col} >= ? AND {col} < ?) OR ({col} >= ? AND {col} < ?))", (lo, hi, lo2, hi2)
    return f"({col} >= ? AND {col} < ?)", (lo, hi)


def sql_scope_clause(col="f.path", scope_dirs=None):
    """生成用于 SQLite 查询的目录前缀过滤片段 (clause_sql, params)（走 path 索引范围扫描）。
    当 scope_dirs 为空时返回 ('1=0', ())。"""
    dirs = get_scope_dirs() if scope_dirs is None else scope_dirs
    if not dirs:
        return "1=0", ()
    parts = []
    params = []
    for d in dirs:
        cl, ps = sql_dir_clause(col, d)
        parts.append(cl)
        params.extend(ps)
    return "(" + " OR ".join(parts) + ")", tuple(params)


def is_noisy_image(path, size=None, check_dimensions=True,
                   min_bytes=MIN_IMG_BYTES, min_dim=MIN_IMG_DIM):
    """判断图片是否为低价值图标/UI 贴图/缓存资源，应跳过视觉描述与 OCR。"""
    if not path:
        return True
    # 1. 路径段命中程序资源目录
    try:
        _, tail = os.path.splitdrive(os.path.abspath(path))
        dir_parts = [p.lower() for p in tail.split(os.sep)[:-1] if p]
        for part in dir_parts:
            if part in NOISY_IMG_DIR_PARTS:
                return True
    except Exception:
        pass

    # 2. 文件体积过滤（< 15 KB）
    if min_bytes and min_bytes > 0:
        sz = size
        if sz is None:
            try:
                sz = os.path.getsize(path)
            except OSError:
                return True
        if sz < min_bytes:
            return True

    # 3. 图像分辨率过滤（宽或高 < 128px，仅读文件头不解码像素；走 imgdecode 兼容 HEIC）
    if check_dimensions and min_dim and min_dim > 0:
        try:
            from backend import imgdecode
            with imgdecode.open_image(path) as im:
                w, h = im.size
            if w < min_dim or h < min_dim:
                return True
        except Exception:
            # 无法读取头（如损坏图）不因尺寸误判，交由下游处理
            pass

    return False


def scope_overview():
    """统计可选目录的选中状态、待处理文档数、有效图片数与预计耗时（秒）。"""
    from backend import fileindex
    from backend.knowledge import parsers

    active_dirs = get_scope_dirs()
    active_keys = {os.path.normcase(d).rstrip("\\/") for d in active_dirs}

    # 汇总候选目录：系统核心 4 目录 + 已选目录 + 非盘根监控目录
    candidates = []
    seen = set()

    def _add(path, label, is_core=False):
        ap = _norm_dir(path)
        key = os.path.normcase(ap).rstrip("\\/")
        if key in seen:
            return
        seen.add(key)
        candidates.append({"path": ap, "label": label, "is_core": is_core,
                           "enabled": key in active_keys})

    _CN_LABELS = {"Desktop": "桌面", "Documents": "文档",
                  "Downloads": "下载", "Pictures": "图片"}
    for p, lbl in default_core_dirs():
        _add(p, _CN_LABELS.get(lbl, lbl), is_core=True)
    for d in active_dirs:
        _add(d, os.path.basename(d) or d, is_core=False)
    for r in fileindex.list_roots(only_enabled=True):
        rp = _norm_dir(r["path"])
        # 盘根（如 C:\）不在默认候选列表里鼓励全选，避免用户误点全盘 AI 扫描
        _, tail = os.path.splitdrive(rp)
        if tail.strip("\\/"):
            _add(rp, r.get("label") or os.path.basename(rp) or rp, is_core=False)

    doc_exts = sorted(parsers.SUPPORTED)
    img_exts = sorted(fileindex.IMAGE_EXTS - {"ico", "svg"})
    max_doc_bytes = 10 * 1024 * 1024

    total_docs = 0
    total_imgs = 0
    # 优先走常驻内存索引（~30ms，零 SQLite 磁盘 IO）；未就绪时回退 path 范围索引 SQL
    mem_counts = None
    try:
        from backend.memindex import mem_index
        mem_counts = mem_index.scope_counts(
            [it["path"] for it in candidates],
            doc_exts, img_exts, max_doc_bytes, MIN_IMG_BYTES,
        )
    except Exception:
        mem_counts = None

    if mem_counts is not None:
        for item, (n_doc, n_img) in zip(candidates, mem_counts):
            item["doc_count"] = int(n_doc)
            item["img_count"] = int(n_img)
            if item["enabled"]:
                total_docs += int(n_doc)
                total_imgs += int(n_img)
    else:
        doc_marks = ",".join("?" * len(doc_exts))
        img_marks = ",".join("?" * len(img_exts))
        conn = db.get_conn()
        try:
            for item in candidates:
                d_clause, d_params = sql_dir_clause("path", item["path"])
                # +size 禁用 idx_fi_size，强制走 file_index(path) UNIQUE 范围索引
                n_doc = conn.execute(
                    f"SELECT COUNT(*) c FROM file_index "
                    f"WHERE {d_clause} AND ext IN ({doc_marks}) "
                    f"AND +size > 0 AND +size <= ?",
                    (*d_params, *doc_exts, max_doc_bytes),
                ).fetchone()["c"]
                n_img = conn.execute(
                    f"SELECT COUNT(*) c FROM file_index "
                    f"WHERE {d_clause} AND ext IN ({img_marks}) "
                    f"AND +size >= ?",
                    (*d_params, *img_exts, MIN_IMG_BYTES),
                ).fetchone()["c"]
                item["doc_count"] = int(n_doc)
                item["img_count"] = int(n_img)
                if item["enabled"]:
                    total_docs += int(n_doc)
                    total_imgs += int(n_img)
        finally:
            conn.close()

    # 经验耗时估算：正文提取约 0.08s/篇，图片 OCR/描述约 1.2s/张（仅作量级参考）
    est_doc_sec = int(round(total_docs * 0.08))
    est_img_sec = int(round(total_imgs * 1.2))
    return {
        "custom": is_custom_scope(),
        "active_dirs": active_dirs,
        "dirs": candidates,
        "total_docs": total_docs,
        "total_imgs": total_imgs,
        "est_doc_seconds": est_doc_sec,
        "est_img_seconds": est_img_sec,
        "min_img_kb": MIN_IMG_BYTES // 1024,
        "min_img_dim": MIN_IMG_DIM,
    }
