"""轻量常驻内存文件名索引层（零 GPU、免提权、毫秒级响应）。

设计目标：
- 20 万文件常驻内存 < 25 MB：
  1) 目录前缀去重池（dir_pool + array('I')），避免 90% 重复路径前缀占用内存；
  2) 扩展名 / 类别字符串驻留表（intern pool + array('I')）；
  3) 数值列使用紧凑 array('Q') / array('d') 存储；
  4) 软删除位图 + 阈值自动紧凑，增删改 O(1)。
- 后台流式从 SQLite file_index 加载，不阻塞应用启动；加载完成前 ready=False，
  调用方透明回退 SQLite。
- 日常由 fileindex / watcher 增量同步，切换数据目录或恢复备份时自动失效。
"""
from array import array
import heapq
import os
import threading
import time

from backend import db

IMAGE_EXTS = frozenset({
    "jpg", "jpeg", "png", "gif", "bmp", "webp",
    "heic", "heif", "tif", "tiff", "ico", "svg",
})


def _parent_name(dir_path):
    """提取目录的末级目录名（小写），盘根如 'C:\\' 返回 ''。"""
    if not dir_path:
        return ""
    trimmed = dir_path.rstrip("\\/")
    if not trimmed or trimmed.endswith(":"):
        return ""
    return os.path.basename(trimmed).lower()


def _split_dir_name(path):
    """把绝对路径拆为 (dir_path, name)，保留原始大小写。"""
    d, n = os.path.split(path)
    return d, n


class MemFileIndex:
    """紧凑列式内存文件名索引。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._loading = False
        self._ready = False
        self._db_path = ""
        self._reset_storage()

    def _reset_storage(self):
        self._dir_pool = []          # id -> 原始目录路径
        self._dir_pool_lc = []       # id -> 小写目录路径
        self._dir_parent_lc = []     # id -> 小写末级目录名
        self._dir_to_id = {}         # normcase(dir) -> id

        self._ext_pool = [""]
        self._ext_to_id = {"": 0}
        self._cat_pool = [""]
        self._cat_to_id = {"": 0}

        self._dir_ids = array("I")
        self._names = []
        self._names_lc = []
        self._pinyins = []
        self._pinyin_inis = []
        self._ext_ids = array("I")
        self._cat_ids = array("I")
        self._sizes = array("Q")
        self._mtimes = array("d")
        self._photo_times = array("d")
        self._alive = bytearray()
        self._path_to_idx = {}       # (dir_id, name_lc) -> idx（复用引用，不存完整路径省 60%+ 内存）
        self._live_count = 0
        self._dead_count = 0

    def _intern_dir(self, dir_path):
        key = os.path.normcase(dir_path)
        did = self._dir_to_id.get(key)
        if did is not None:
            return did
        did = len(self._dir_pool)
        self._dir_to_id[key] = did
        self._dir_pool.append(dir_path)
        self._dir_pool_lc.append(dir_path.lower())
        self._dir_parent_lc.append(_parent_name(dir_path))
        return did

    def _intern_ext(self, ext):
        e = (ext or "").lower()
        eid = self._ext_to_id.get(e)
        if eid is not None:
            return eid
        eid = len(self._ext_pool)
        self._ext_to_id[e] = eid
        self._ext_pool.append(e)
        return eid

    def _intern_cat(self, cat):
        c = cat or ""
        cid = self._cat_to_id.get(c)
        if cid is not None:
            return cid
        cid = len(self._cat_pool)
        self._cat_to_id[c] = cid
        self._cat_pool.append(c)
        return cid

    def _full_path(self, idx):
        d = self._dir_pool[self._dir_ids[idx]]
        n = self._names[idx]
        if not d:
            return n
        if d.endswith(("\\", "/")):
            return d + n
        return d + os.sep + n

    # ---------- 生命周期与加载 ----------

    def is_ready(self):
        with self._lock:
            if not self._ready:
                return False
            # 若数据库路径已切换，自动失效
            if self._db_path and self._db_path != db.DB_PATH:
                self._ready = False
                self._reset_storage()
                return False
            return True

    def invalidate(self):
        with self._lock:
            self._ready = False
            self._db_path = ""
            self._reset_storage()

    def load_sync(self, batch=20000):
        """从当前 SQLite file_index 流式加载到内存（构建完原子替换）。"""
        target_db = db.DB_PATH
        fresh = MemFileIndex()
        fresh._db_path = target_db
        conn = db.get_conn()
        try:
            # 确认 file_index 表已存在
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_index'"
            ).fetchone():
                with self._lock:
                    self._ready = False
                    self._db_path = target_db
                    self._reset_storage()
                return 0
            last_id = 0
            while True:
                rows = conn.execute(
                    "SELECT id, path, name, ext, category, size, mtime, "
                    "pinyin, pinyin_ini, photo_time "
                    "FROM file_index WHERE id > ? ORDER BY id LIMIT ?",
                    (last_id, batch),
                ).fetchall()
                if not rows:
                    break
                for r in rows:
                    p = r["path"] or ""
                    if not p:
                        continue
                    fresh._upsert_unlocked(
                        p,
                        r["name"] or os.path.basename(p),
                        r["ext"] or "",
                        r["category"] or "",
                        int(r["size"] or 0),
                        float(r["mtime"] or 0.0),
                        r["pinyin"] or "",
                        r["pinyin_ini"] or "",
                        float(r["photo_time"] or 0.0),
                    )
                last_id = rows[-1]["id"]
                # 每批短暂让出 GIL 与磁盘 IO，百万级大库后台加载时绝不卡死主窗口渲染
                if batch >= 10000:
                    time.sleep(0.01)
        finally:
            conn.close()

        with self._lock:
            # 若加载期间 DB_PATH 已被切换，丢弃本次旧库快照
            if db.DB_PATH != target_db:
                return 0
            self._dir_pool = fresh._dir_pool
            self._dir_pool_lc = fresh._dir_pool_lc
            self._dir_parent_lc = fresh._dir_parent_lc
            self._dir_to_id = fresh._dir_to_id
            self._ext_pool = fresh._ext_pool
            self._ext_to_id = fresh._ext_to_id
            self._cat_pool = fresh._cat_pool
            self._cat_to_id = fresh._cat_to_id
            self._dir_ids = fresh._dir_ids
            self._names = fresh._names
            self._names_lc = fresh._names_lc
            self._pinyins = fresh._pinyins
            self._pinyin_inis = fresh._pinyin_inis
            self._ext_ids = fresh._ext_ids
            self._cat_ids = fresh._cat_ids
            self._sizes = fresh._sizes
            self._mtimes = fresh._mtimes
            self._photo_times = fresh._photo_times
            self._alive = fresh._alive
            self._path_to_idx = fresh._path_to_idx
            self._live_count = fresh._live_count
            self._dead_count = fresh._dead_count
            self._db_path = target_db
            self._ready = True
            return self._live_count

    def is_loading(self):
        with self._lock:
            return bool(self._loading)

    def load_async(self, on_ready=None):
        """后台线程异步加载，不阻塞应用启动；加载完成后可选触发 on_ready(count) 回调。"""
        with self._lock:
            if self._loading:
                return
            self._loading = True

        def _worker():
            # 礼让首屏：等主窗口完成创建与首屏渲染后再开始后台加载内存索引
            time.sleep(2.0)
            t0 = time.time()
            loaded_n = None
            try:
                loaded_n = self.load_sync()
                print(f"[memindex] loaded {loaded_n} files in {(time.time() - t0) * 1000:.0f}ms")
            except Exception as e:
                print("[memindex] load failed:", e)
            finally:
                with self._lock:
                    self._loading = False
            if loaded_n is not None and callable(on_ready):
                try:
                    on_ready(loaded_n)
                except Exception as e:
                    print("[memindex] on_ready error:", e)

        threading.Thread(target=_worker, daemon=True, name="fb-memindex-load").start()

    # ---------- 增量同步 ----------

    def _path_key(self, path):
        d, n = _split_dir_name(path)
        did = self._dir_to_id.get(os.path.normcase(d))
        if did is None:
            return None
        return (did, n.lower())

    def _upsert_unlocked(self, path, name, ext, category, size, mtime,
                         pinyin="", pinyin_ini="", photo_time=0.0):
        d, base = _split_dir_name(path)
        nm = name or base
        did = self._intern_dir(d)
        eid = self._intern_ext(ext)
        cid = self._intern_cat(category)
        sz = max(0, int(size or 0))
        mt = float(mtime or 0.0)
        pt = float(photo_time or 0.0)
        nlc = nm if nm.islower() else nm.lower()
        py = (pinyin or "").lower()
        if py == nlc:
            py = ""  # 纯英文文件名不重复存一份全拼，省内存
        pi = (pinyin_ini or "").lower()
        if pi == nlc or pi == py:
            pi = ""
        key = (did, nlc)

        idx = self._path_to_idx.get(key)
        if idx is not None:
            self._dir_ids[idx] = did
            self._names[idx] = nm
            self._names_lc[idx] = nlc
            self._pinyins[idx] = py
            self._pinyin_inis[idx] = pi
            self._ext_ids[idx] = eid
            self._cat_ids[idx] = cid
            self._sizes[idx] = sz
            self._mtimes[idx] = mt
            self._photo_times[idx] = pt
            if not self._alive[idx]:
                self._alive[idx] = 1
                self._live_count += 1
                self._dead_count = max(0, self._dead_count - 1)
            return

        idx = len(self._names)
        self._path_to_idx[key] = idx
        self._dir_ids.append(did)
        self._names.append(nm)
        self._names_lc.append(nlc)
        self._pinyins.append(py)
        self._pinyin_inis.append(pi)
        self._ext_ids.append(eid)
        self._cat_ids.append(cid)
        self._sizes.append(sz)
        self._mtimes.append(mt)
        self._photo_times.append(pt)
        self._alive.append(1)
        self._live_count += 1

    def upsert_one(self, path, name, ext, category, size, mtime,
                   pinyin="", pinyin_ini="", photo_time=0.0):
        with self._lock:
            if not self._ready or self._db_path != db.DB_PATH:
                return
            self._upsert_unlocked(path, name, ext, category, size, mtime,
                                  pinyin, pinyin_ini, photo_time)

    def upsert_batch(self, rows):
        """批量增量写入：rows 为 dict 或 tuple(path, name, ext, category, size, mtime, pinyin, pinyin_ini, photo_time)。"""
        if not rows:
            return
        with self._lock:
            if not self._ready or self._db_path != db.DB_PATH:
                return
            for r in rows:
                if isinstance(r, dict):
                    self._upsert_unlocked(
                        r["path"], r.get("name") or "", r.get("ext") or "",
                        r.get("category") or "", r.get("size") or 0,
                        r.get("mtime") or 0.0, r.get("pinyin") or "",
                        r.get("pinyin_ini") or "", r.get("photo_time") or 0.0,
                    )
                else:
                    self._upsert_unlocked(*r)

    def remove_path(self, path):
        if not path:
            return
        ap = os.path.abspath(path)
        with self._lock:
            if not self._ready or self._db_path != db.DB_PATH:
                return
            key = self._path_key(ap)
            idx = self._path_to_idx.pop(key, None) if key is not None else None
            if idx is not None and self._alive[idx]:
                self._alive[idx] = 0
                self._live_count -= 1
                self._dead_count += 1
                self._maybe_compact_unlocked()

    def remove_under(self, dir_path):
        if not dir_path:
            return
        prefix = os.path.normcase(os.path.abspath(dir_path).rstrip("\\/") + os.sep)
        with self._lock:
            if not self._ready or self._db_path != db.DB_PATH:
                return
            dead_dids = {
                did for did, d in enumerate(self._dir_pool)
                if os.path.normcase(d) == prefix[:-1]
                or os.path.normcase(d).startswith(prefix)
            }
            if not dead_dids:
                return
            alive = self._alive
            dir_ids = self._dir_ids
            names_lc = self._names_lc
            for idx in range(len(alive)):
                if alive[idx] and dir_ids[idx] in dead_dids:
                    alive[idx] = 0
                    self._live_count -= 1
                    self._dead_count += 1
                    self._path_to_idx.pop((dir_ids[idx], names_lc[idx]), None)
            self._maybe_compact_unlocked()

    def _maybe_compact_unlocked(self):
        total = len(self._alive)
        if total < 1000:
            return
        if self._dead_count > 5000 or (self._dead_count / total) > 0.25:
            self._compact_unlocked()

    def _compact_unlocked(self):
        """回收已删除槽位，保持数组紧凑。"""
        alive = self._alive
        new_dir_ids = array("I")
        new_names = []
        new_names_lc = []
        new_pinyins = []
        new_pinyin_inis = []
        new_ext_ids = array("I")
        new_cat_ids = array("I")
        new_sizes = array("Q")
        new_mtimes = array("d")
        new_photo_times = array("d")
        new_alive = bytearray()
        new_map = {}

        for idx in range(len(alive)):
            if not alive[idx]:
                continue
            new_idx = len(new_names)
            did = self._dir_ids[idx]
            nm = self._names[idx]
            nlc = self._names_lc[idx]
            new_map[(did, nlc)] = new_idx
            new_dir_ids.append(did)
            new_names.append(nm)
            new_names_lc.append(self._names_lc[idx])
            new_pinyins.append(self._pinyins[idx])
            new_pinyin_inis.append(self._pinyin_inis[idx])
            new_ext_ids.append(self._ext_ids[idx])
            new_cat_ids.append(self._cat_ids[idx])
            new_sizes.append(self._sizes[idx])
            new_mtimes.append(self._mtimes[idx])
            new_photo_times.append(self._photo_times[idx])
            new_alive.append(1)

        self._dir_ids = new_dir_ids
        self._names = new_names
        self._names_lc = new_names_lc
        self._pinyins = new_pinyins
        self._pinyin_inis = new_pinyin_inis
        self._ext_ids = new_ext_ids
        self._cat_ids = new_cat_ids
        self._sizes = new_sizes
        self._mtimes = new_mtimes
        self._photo_times = new_photo_times
        self._alive = new_alive
        self._path_to_idx = new_map
        self._live_count = len(new_names)
        self._dead_count = 0

    # ---------- 极速检索 ----------

    def _score_relevance(self, idx, toks, names_lc, pinyins, pinyin_inis,
                         dir_parent_lc, dir_ids, mtimes):
        """计算文本相关度分值（越大越靠前）：完全匹配 > 前缀 > 文件名包含 > 首字母 > 全拼 > 末级目录。"""
        nlc = names_lc[idx]
        score = 0
        for t in toks:
            if nlc == t:
                score += 100
            elif nlc.startswith(t):
                score += 60
            elif t in nlc:
                score += 35
            elif t in pinyin_inis[idx]:
                score += 20
            elif t in pinyins[idx]:
                score += 15
            elif t in dir_parent_lc[dir_ids[idx]]:
                score += 8
        return (score, mtimes[idx])

    def _collect_matches_unlocked(self, text="", exts=None, min_size=None,
                                  max_size=None, mtime_from=None, mtime_to=None,
                                  path_sub=None, category=None, is_image=False,
                                  tag_paths=None):
        """在锁内执行过滤，返回命中的槽位索引列表。"""
        n = len(self._alive)
        if n == 0:
            return []

        # 1. 预计算整数集合 / 小写匹配串，将热循环内开销压到极致
        ext_id_set = None
        if exts:
            ext_id_set = {self._ext_to_id[e.lower()] for e in exts if e.lower() in self._ext_to_id}
            if not ext_id_set:
                return []
        elif is_image:
            ext_id_set = {self._ext_to_id[e] for e in IMAGE_EXTS if e in self._ext_to_id}
            if not ext_id_set:
                return []

        cat_id = None
        if category:
            cat_id = self._cat_to_id.get(category)
            if cat_id is None:
                return []

        dir_id_set = None
        if path_sub:
            ps_lc = path_sub.lower()
            dir_id_set = {
                did for did, dlc in enumerate(self._dir_pool_lc)
                if ps_lc in dlc
            }
            if not dir_id_set:
                return []

        toks = [t.lower() for t in (text or "").split() if t]

        # 若指定了 tag_paths（通常只有几十到几百条），直接从 tag_paths 映射到槽位集合
        if tag_paths is not None:
            cand_indices = []
            for tp in tag_paths:
                key = self._path_key(tp)
                idx = self._path_to_idx.get(key) if key is not None else None
                if idx is not None and self._alive[idx]:
                    cand_indices.append(idx)
        else:
            cand_indices = None

        alive = self._alive
        dir_ids = self._dir_ids
        names_lc = self._names_lc
        pinyins = self._pinyins
        pinyin_inis = self._pinyin_inis
        dir_parent_lc = self._dir_parent_lc
        ext_ids = self._ext_ids
        cat_ids = self._cat_ids
        sizes = self._sizes
        mtimes = self._mtimes
        photo_times = self._photo_times

        has_min_sz = min_size is not None
        has_max_sz = max_size is not None
        has_mt_from = mtime_from is not None
        has_mt_to = mtime_to is not None
        has_time = has_mt_from or has_mt_to

        matched = []
        it = cand_indices if cand_indices is not None else range(n)
        for idx in it:
            if not alive[idx]:
                continue
            if cat_id is not None and cat_ids[idx] != cat_id:
                continue
            if ext_id_set is not None and ext_ids[idx] not in ext_id_set:
                continue
            if dir_id_set is not None and dir_ids[idx] not in dir_id_set:
                continue
            if has_min_sz and sizes[idx] < min_size:
                continue
            if has_max_sz and sizes[idx] > max_size:
                continue
            if has_time:
                pt = photo_times[idx]
                eff_t = pt if pt > 0 else mtimes[idx]
                if has_mt_from and eff_t < mtime_from:
                    continue
                if has_mt_to and eff_t >= mtime_to:
                    continue
            if toks:
                nlc = names_lc[idx]
                py = pinyins[idx]
                pi = pinyin_inis[idx]
                pdir = dir_parent_lc[dir_ids[idx]]
                ok = True
                for t in toks:
                    if t not in nlc and t not in pi and t not in py and t not in pdir:
                        ok = False
                        break
                if not ok:
                    continue
            matched.append(idx)
        return matched

    def _materialize_rows_unlocked(self, indices):
        items = []
        for idx in indices:
            items.append({
                "path": self._full_path(idx),
                "name": self._names[idx],
                "ext": self._ext_pool[self._ext_ids[idx]],
                "category": self._cat_pool[self._cat_ids[idx]],
                "size": int(self._sizes[idx]),
                "mtime": float(self._mtimes[idx]),
                "photo_time": float(self._photo_times[idx]),
                "tags": None,
            })
        return items

    def search(self, text="", exts=None, min_size=None, max_size=None,
               mtime_from=None, mtime_to=None, path_sub=None, category=None,
               is_image=False, tag_paths=None, limit=300, offset=0,
               sort_by="mtime", sort_order="desc"):
        """执行内存检索并分页，返回与 fileindex.search 兼容的字典。"""
        toks = [t.lower() for t in (text or "").split() if t]
        desc = (sort_order or "desc").lower() == "desc"

        with self._lock:
            if not self._ready or self._db_path != db.DB_PATH:
                return None
            matched = self._collect_matches_unlocked(
                text=text, exts=exts, min_size=min_size, max_size=max_size,
                mtime_from=mtime_from, mtime_to=mtime_to, path_sub=path_sub,
                category=category, is_image=is_image, tag_paths=tag_paths,
            )
            total = len(matched)
            if total == 0:
                return {"total": 0, "items": [], "total_capped": False}

            need = offset + limit
            if sort_by == "relevance" and toks:
                key_fn = lambda i: self._score_relevance(
                    i, toks, self._names_lc, self._pinyins,
                    self._pinyin_inis, self._dir_parent_lc,
                    self._dir_ids, self._mtimes,
                )
                if need < total // 4 and need <= 2000:
                    top = heapq.nlargest(need, matched, key=key_fn)
                    page_ids = top[offset:need]
                else:
                    matched.sort(key=key_fn, reverse=True)
                    page_ids = matched[offset:need]
            else:
                if sort_by == "name":
                    key_fn = lambda i: self._names_lc[i]
                elif sort_by == "size":
                    key_fn = lambda i: self._sizes[i]
                elif sort_by == "ext":
                    key_fn = lambda i: self._ext_pool[self._ext_ids[i]]
                else:
                    key_fn = lambda i: self._mtimes[i]

                if need < total // 4 and need <= 2000:
                    top = (heapq.nlargest(need, matched, key=key_fn)
                           if desc else heapq.nsmallest(need, matched, key=key_fn))
                    page_ids = top[offset:need]
                else:
                    matched.sort(key=key_fn, reverse=desc)
                    page_ids = matched[offset:need]

            items = self._materialize_rows_unlocked(page_ids)

        # 仅对当前页最多 limit 条批量补齐 tags（极低开销）
        if items:
            _attach_tags(items)
        return {"total": total, "items": items, "total_capped": False}

    def quick_search(self, text="", exts=None, min_size=None, max_size=None,
                     mtime_from=None, mtime_to=None, path_sub=None,
                     category=None, is_image=False, limit=8):
        """快速唤起专用检索：相关度优先 + top-k 堆取，毫秒返回。"""
        return self.search(
            text=text, exts=exts, min_size=min_size, max_size=max_size,
            mtime_from=mtime_from, mtime_to=mtime_to, path_sub=path_sub,
            category=category, is_image=is_image,
            limit=limit, offset=0,
            sort_by="relevance" if (text or "").strip() else "mtime",
            sort_order="desc",
        )

    def dir_stats(self):
        """毫秒级聚合每个目录的文件数与体积（供 api._dir_tree_compute 复用，免扫 SQLite 百万行）。"""
        with self._lock:
            if not self._ready or self._db_path != db.DB_PATH:
                return None
            n_dirs = len(self._dir_pool)
            counts = [0] * n_dirs
            totals = [0] * n_dirs
            alive = self._alive
            dir_ids = self._dir_ids
            sizes = self._sizes
            for idx in range(len(alive)):
                if alive[idx]:
                    did = dir_ids[idx]
                    counts[did] += 1
                    totals[did] += sizes[idx]
            out = {}
            for did, d in enumerate(self._dir_pool):
                c = counts[did]
                if c > 0 and len(d) >= 2 and d[1] == ":" and d[0].isalpha():
                    out[d] = {"files": c, "size": totals[did]}
            return out

    def scope_counts(self, dir_paths, doc_exts, img_exts, max_doc_bytes, min_img_bytes):
        """毫秒级统计多个候选目录内的有效文档数与图片数（供 ai_scope.scope_overview 复用，
        彻底避免百万行 SQLite 全表扫描与 idx_fi_size 误选）。返回 [(doc_count, img_count), ...] 或 None。"""
        with self._lock:
            if not self._ready or self._db_path != db.DB_PATH:
                return None
            n_cand = len(dir_paths)
            if n_cand == 0:
                return []
            # 规范化候选目录前缀（小写 + 反斜杠结尾，精确匹配目录本身或其子目录）
            cand_exact = []
            cand_pref = []
            sep = os.sep
            for p in dir_paths:
                norm = os.path.normcase(os.path.abspath(p)).rstrip("\\/")
                cand_exact.append(norm)
                cand_pref.append(norm + sep)

            # 仅遍历目录池（远小于文件数），建立 dir_id -> 命中的候选下标元组
            n_dirs = len(self._dir_pool)
            dir_hits = [None] * n_dirs
            for did, d in enumerate(self._dir_pool):
                if not d:
                    continue
                dn = os.path.normcase(d).rstrip("\\/")
                hits = []
                for ci in range(n_cand):
                    if dn == cand_exact[ci] or dn.startswith(cand_pref[ci]):
                        hits.append(ci)
                if hits:
                    dir_hits[did] = tuple(hits)

            ext_to_id = self._ext_to_id
            doc_eids = {ext_to_id[e.lower()] for e in doc_exts if e.lower() in ext_to_id}
            img_eids = {ext_to_id[e.lower()] for e in img_exts if e.lower() in ext_to_id}

            doc_cnt = [0] * n_cand
            img_cnt = [0] * n_cand
            alive = self._alive
            dir_ids = self._dir_ids
            ext_ids = self._ext_ids
            sizes = self._sizes
            for idx in range(len(alive)):
                if not alive[idx]:
                    continue
                hits = dir_hits[dir_ids[idx]]
                if not hits:
                    continue
                eid = ext_ids[idx]
                sz = sizes[idx]
                if eid in doc_eids and 0 < sz <= max_doc_bytes:
                    for ci in hits:
                        doc_cnt[ci] += 1
                elif eid in img_eids and sz >= min_img_bytes:
                    for ci in hits:
                        img_cnt[ci] += 1
            return list(zip(doc_cnt, img_cnt))

    def stats(self):
        with self._lock:
            n = self._live_count
            # 粗略估算常驻内存（MB）：列式数组 + 紧凑字符串 + path_to_idx 哈希表
            est_bytes = (
                len(self._dir_ids) * 4
                + len(self._ext_ids) * 4
                + len(self._cat_ids) * 4
                + len(self._sizes) * 8
                + len(self._mtimes) * 8
                + len(self._photo_times) * 8
                + len(self._alive)
                + n * 96
                + len(self._dir_pool) * 80
            )
            return {
                "ready": self._ready,
                "loading": self._loading,
                "count": n,
                "dirs": len(self._dir_pool),
                "estimated_mb": round(est_bytes / (1024 * 1024), 2),
            }


def _attach_tags(items):
    """为当前页文件批量补齐 tags 字段（与 SQLite GROUP_CONCAT 契约一致）。"""
    paths = [it["path"] for it in items if it.get("path")]
    if not paths:
        return
    try:
        marks = ",".join("?" * len(paths))
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT ft.path, GROUP_CONCAT(t.name, '|') AS tags "
                "FROM file_tags ft JOIN tags t ON t.id = ft.tag_id "
                f"WHERE ft.path IN ({marks}) GROUP BY ft.path",
                paths,
            ).fetchall()
        finally:
            conn.close()
        tmap = {r["path"]: r["tags"] for r in rows}
        for it in items:
            it["tags"] = tmap.get(it["path"])
    except Exception:
        pass


# 全局单例
mem_index = MemFileIndex()
