"""pywebview JS 桥接 API：前端 window.pywebview.api.<method>() 调用的全部方法。

长时间任务（索引/拉模型/问答）通过 window.__fbEvent(name, payload) 向前端推送进度。
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote as _urlquote

try:
    import webview
except ImportError:
    webview = None

from backend import contentindex, db, fileindex
from backend.core import classifier, cleanup, dedupe, executor, planner, rules as rules_mod, scanner
from backend.knowledge import indexer, imgsearch, rag
from backend import ollama_client as ollama_mod
from backend.ollama_client import OllamaClient, OllamaNotRunning
from backend import thumbserver, watcher

# ---------- Win32 标题栏主题 ----------
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36


def _win_hwnd(window):
    """pywebview 窗口的 Win32 句柄（winforms 后端在 window.native.Handle）。"""
    if window is None:
        return None
    try:
        native = getattr(window, "native", None)
        h = getattr(native, "Handle", None)
        if h is None:
            return None
        try:
            return int(h.ToInt64())
        except AttributeError:
            return int(h)
    except Exception:
        return None


def _parse_hex_color(s):
    """'#rrggbb' → COLORREF (0x00BBGGRR)。非法输入返回 None。"""
    s = (s or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) == 6:
        s += "ff"
    if len(s) != 8:
        return None
    try:
        r, g, b, _a = (int(s[i:i + 2], 16) for i in (0, 2, 4, 6))
    except ValueError:
        return None
    return r | (g << 8) | (b << 16)


def _apply_titlebar_theme(window, dark, bg="", fg=""):
    """DWM 深色标题栏 + Win11 标题栏着色；老系统不支持颜色属性时静默忽略。"""
    import ctypes
    hwnd = _win_hwnd(window)
    if hwnd is None:
        return
    dwm = ctypes.windll.dwmapi
    val = ctypes.c_int(1 if dark else 0)
    for attr in (19, 20):  # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE，旧版 Win10 用 19
        try:
            dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), attr,
                                      ctypes.byref(val), 4)
        except Exception:
            pass
    for attr, color in ((_DWMWA_CAPTION_COLOR, bg), (_DWMWA_TEXT_COLOR, fg)):
        cref = _parse_hex_color(color)
        if cref is None:
            continue
        cval = ctypes.c_int(cref)
        try:
            dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), attr,
                                      ctypes.byref(cval), 4)
        except Exception:
            pass


class ThumbServerHolder:
    def __init__(self):
        self.server = None
        self.port = None
        self.token = ""

    def start(self):
        self.token = secrets.token_urlsafe(24)
        self.server = thumbserver.ThumbServer(token=self.token)
        self.port = self.server.start()

    def base_url(self):
        if not self.port:
            return None
        if self.token:
            return f"http://127.0.0.1:{self.port}/t/{self.token}"
        return f"http://127.0.0.1:{self.port}"


# ---------- Ollama 生命周期绑定 ----------
# 只靠退出时 taskkill 不够：用户可能从任务管理器结束进程、或程序崩溃，
# 这些路径都不走 quit_app。Job Object 的 KILL_ON_JOB_CLOSE 由系统兜底——
# 本进程一消失（任何原因），job 内的 ollama 与 llama-server 全部终止。
_JOB_HANDLE = None


def _make_kill_on_close_job():
    global _JOB_HANDLE
    if _JOB_HANDLE is not None:
        return _JOB_HANDLE
    try:
        import ctypes
        from ctypes import wintypes

        class _IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in
                        ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                         "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _EXT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _BASIC),
                        ("IoInfo", _IO),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.windll.kernel32
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _EXT()
        info.BasicLimitInformation.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return None
        _JOB_HANDLE = job
        return job
    except Exception:
        return None


def _attach_to_job(pid):
    """把进程拉进本应用的 job；它后续 spawn 的子进程自动继承。"""
    job = _make_kill_on_close_job()
    if not job or not pid:
        return False
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x0100 | 0x0001, False, int(pid))   # SET_QUOTA | TERMINATE
        if not h:
            return False
        ok = bool(k32.AssignProcessToJobObject(job, h))
        k32.CloseHandle(h)
        return ok
    except Exception:
        return False


class Api:
    def __init__(self):
        self._window = None
        db.init_db()
        self.watch_engine = None
        self.thumb = ThumbServerHolder()
        # dir_tree 缓存：[last_compute_ts, valid, result] + 全量父目录→子目录懒加载索引
        self._dir_tree_cache = [0.0, False, {"tree": []}]
        self._dir_tree_children_map = {}
        self._space_cache = {}   # root -> (ts, result)（space_analysis 缓存）
        self._swr_lock = threading.Lock()
        self._swr_running = set()  # stale-while-revalidate 单飞标记
        self._visible = True     # 窗口可见性（托盘隐藏时为 False）
        self._restart_handler = None  # main.py 注入：真正执行重启的收尾函数
        self._hide_to_tray_handler = None  # main.py 注入：隐藏到托盘
        self._win_maximized = False  # 最大化状态（由 pywebview 事件维护）
        self._scan_stop = threading.Event()  # 恢复备份/搬迁前叫停全量扫描
        self._img_desc_stop = threading.Event()  # 随时停止后台图片语义描述
        self._clip_idx_stop = threading.Event()  # 随时停止后台 Chinese-CLIP 图片建库
        self._clip_idx_running = False
        self._clip_idx_prog = {"running": False, "i": 0, "n": 0, "name": ""}
        self._scan_thread = None     # 在飞的全量扫描线程（配合 _scan_stop 等它退出）
        self._quit_handler = None    # main.py 注入：退出应用（自动更新装完后用）
        self._hotkey_handler = None  # main.py 注入：Win32 全局热键控制器 apply(enabled, combo)
        self._updating = False       # 自动更新下载中（防重入）
        self._kb_cancel = {}         # folder_id -> Event（知识库索引可取消）
        self._kb_index_lock = threading.Lock()
        self._ask_cancel = None      # 当前流式问答取消事件

    def set_window(self, window):
        self._window = window
        # 最大化/还原状态由 pywebview 事件维护（on_resize 时从 UI 线程触发），
        # win_state 不再跨线程读 WinForms 属性
        try:
            window.events.maximized += lambda: setattr(self, "_win_maximized", True)
            window.events.restored += lambda: setattr(self, "_win_maximized", False)
        except Exception:
            pass

    def set_restart_handler(self, fn):
        """main.py 注入：释放单实例锁 → 拉起新进程 → 退出本进程 的完整收尾。"""
        self._restart_handler = fn

    def set_hide_to_tray_handler(self, fn):
        """main.py 注入：隐藏到托盘（自绘标题栏的关闭按钮用）。"""
        self._hide_to_tray_handler = fn

    def set_quit_handler(self, fn):
        """main.py 注入：退出应用（自动更新拉起安装器后调用）。"""
        self._quit_handler = fn

    def set_hotkey_handler(self, fn):
        """main.py 注入：动态应用全局热键（RegisterHotKey / UnregisterHotKey）。"""
        self._hotkey_handler = fn

    # ---------- 自绘标题栏的窗口控制（frameless 窗口） ----------
    # 注意：WinForms 控件只能由 UI 线程操作——必须走 pywebview 的
    # maximize()/restore()/minimize()（内部已 Invoke 封送），
    # 直接在 API 线程设置 native.WindowState 会把整个应用卡死。

    def win_minimize(self):
        try:
            if self._window is not None:
                self._window.minimize()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def win_toggle_maximize(self):
        try:
            if self._win_maximized:
                self._window.restore()
                self._win_maximized = False
            else:
                self._window.maximize()
                self._win_maximized = True
            return {"ok": True, "maximized": self._win_maximized}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def win_state(self):
        return {"ok": True, "maximized": bool(self._win_maximized)}

    def win_close(self):
        """自绘标题栏的 ✕：隐藏到托盘（与原 Alt+F4/点 X 行为一致）。"""
        try:
            if self._hide_to_tray_handler is not None:
                hidden = self._hide_to_tray_handler()
                return {"ok": True, "hidden": hidden}
            return {"ok": False, "error": "托盘处理器未就绪"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def set_visible(self, visible):
        """窗口显示/隐藏切换（main.py 托盘最小化时调用）。
        隐藏期间 _emit 不再向 WebView 推 JS：5 块盘的后台文件变动会持续唤醒
        隐藏的渲染器（CPU 占用 + pywebview evaluate_js 已知泄漏向量，
        r0x0r/pywebview#137）。重新显示时发 lib_resync 让前端自愈。"""
        was = getattr(self, "_visible", True)
        self._visible = visible
        if visible and not was:
            self._emit("lib_resync", {})

    # ---------- 后台服务启动（main.py 调用） ----------

    def start_services(self):
        """全量索引 + 实时监控 + 缩略图服务 + 自动知识库。幂等。"""
        fileindex.ensure_default_roots()
        # 启动时清理孤儿 KB（用户从监控根删了根，但 KB auto 引用没同步）
        n = fileindex.cleanup_orphan_kb_folders()
        if n:
            print(f"[start] cleaned {n} orphan KB folders")
        if self.thumb.server is None:
            self.thumb.start()
        if self.watch_engine is None:
            self.watch_engine = watcher.WatchEngine(
                on_event=lambda kind, path, cat: self._emit("lib_file_event",
                                                            {"kind": kind, "path": path,
                                                             "category": cat}),
                on_docs=self._auto_kb_hook,
                on_imgs=self._auto_img_hook,
                on_removed=self._auto_removed_hook,
                on_organize=self._auto_organize_hook,
            )
            self.watch_engine.start()

        # Ollama 状态后台预热：本机回环被安全软件拦截时探测要 2s，
        # 提前探好等前端 get_status 时 30s 缓存已热，首屏不等
        threading.Thread(target=self._warm_status, daemon=True,
                         name="fb-warm-status").start()
        # 轻量常驻内存文件名索引：后台流式加载，加载完成后自动从内存瞬算目录树并推送前端
        try:
            from backend.memindex import mem_index as _mem_idx
            _mem_idx.load_async(on_ready=self._on_memindex_ready)
        except Exception as e:
            print("[start] memindex load skipped:", e)

        def after_scan():
            # 文件总索引就绪后：再次清理孤儿 KB（rescan 可能删除过时的 auto 根）
            try:
                fileindex.cleanup_orphan_kb_folders()
            except Exception:
                pass
            # 文件总索引就绪后：仅在用户主动开启 auto_kb 时增量索引已有知识源，绝不擅自添加系统目录
            try:
                if self._auto_kb_enabled():
                    self.index_all_auto_folders()
                if self._img_semantic_enabled():
                    from backend.knowledge import winocr as _winocr
                    if imgsearch.vl_ready() or _winocr.available():
                        self.describe_backlog()
            except Exception as e:
                print("after_scan error:", e)
            # 预热重缓存：dir_tree / space_analysis 各要全表聚合 2-5s（机械盘），
            # 扫描完后台算好，用户首次打开页面即秒回
            threading.Thread(target=self._warm_caches, daemon=True,
                             name="fb-warm-caches").start()

        # 启动收尾（上次退出时排队的备份 / 数据迁移后待删的旧目录）放后台，
        # 不阻塞首屏
        threading.Thread(target=self._startup_chores, daemon=True,
                         name="fb-startup-chores").start()

        # 24 小时内扫过就不再全盘重扫（5 块盘 83 万文件 walk 一遍代价太高；
        # 运行期变动由 watcher 实时维护，兜底重扫见 main.py 的每周检查）
        try:
            last_scan = float(db.get_setting("last_full_scan_at", "0") or "0")
        except (TypeError, ValueError):
            last_scan = 0.0
        if time.time() - last_scan < 24 * 3600:
            print("[start] skip full rescan (scanned <24h ago)")
            threading.Thread(target=after_scan, daemon=True).start()
        else:
            self.rescan_library(after=after_scan)

    def _startup_chores(self):
        """上次退出时排队的每日备份 + 「迁移模式」遗留的旧数据目录删除。"""
        self._lower_thread_priority()
        try:
            if db.get_setting("backup_pending", "0") == "1":
                db.backup_db(only_if_changed=True)
                db.set_setting("backup_pending", "0")
                db.set_setting("last_backup_at", str(time.time()))
        except Exception as e:
            print("startup backup error:", e)
        try:
            old = db.consume_pending_delete_dir()
            if old:
                db.remove_data_dir_tree(old)
                print(f"[start] removed migrated old data dir: {old}")
        except Exception as e:
            print("pending dir cleanup error:", e)

    @staticmethod
    def _pid_listening(port):
        """反查监听某端口的进程 PID（netstat 输出是 GBK，必须显式解码）。"""
        try:
            r = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                               text=True, encoding="gbk", errors="ignore", timeout=5,
                               creationflags=0x08000000)
            for line in (r.stdout or "").splitlines():
                if f":{port}" in line and "LISTENING" in line.upper():
                    return int(line.split()[-1])
        except Exception:
            pass
        return None

    @staticmethod
    def _ollama_app_running():
        """官方托盘程序是否在（在的话 ollama 归用户管，退出时绝不碰）。"""
        try:
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ollama app.exe", "/NH"],
                               capture_output=True, text=True, encoding="gbk",
                               errors="ignore", timeout=5, creationflags=0x08000000)
            return "ollama app.exe" in (r.stdout or "").lower()
        except Exception:
            return False

    @staticmethod
    def _ollama_serve_env():
        """拉起 `ollama serve` 用的环境：把用户设置的模型目录作为 OLLAMA_MODELS 带上。

        模型默认落在 C 盘用户目录，很多人为了省 C 盘把它搬到别的盘，靠的是
        OLLAMA_MODELS 这个变量——它通常不在系统环境里，而是「谁启动 ollama 时带了，
        谁才看得到模型」。应用自己拉起的服务必须带上，否则读空目录、界面一直显示未安装。
        没设置时原样继承（用户可能已经在系统里配好了）。
        """
        env = os.environ.copy()
        models_dir = (db.get_setting("ollama_models_dir", "") or "").strip()
        if models_dir:
            env["OLLAMA_MODELS"] = models_dir
        return env

    def _restart_ollama(self):
        """重启「应用自己拉起」的 ollama serve，让新的模型目录立刻生效。

        只动 self._ollama_pid 记录的那个进程；用户手动开的 Ollama（含官方托盘）不碰。
        """
        pid = getattr(self, "_ollama_pid", None)
        if not pid:
            return False
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           creationflags=0x08000000, timeout=6,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        self._ollama_pid = None
        self._ollama_proc = None
        time.sleep(1)   # 等端口放开，否则下面会 adopt 到正在退出的那个进程
        threading.Thread(target=self._maybe_start_ollama, daemon=True,
                         name="fb-ollama-restart").start()
        return True

    def _maybe_start_ollama(self):
        """设置开启时：Ollama 没在运行就拉起 `ollama serve`，并把它绑进本应用的
        Job Object——应用消失（正常退出 / 崩溃 / 任务管理器强杀）它都跟着结束。
        用户痛点：首屏要等 Ollama 冷启动 + 模型加载几十秒；服务先起，
        配合 preload 预载模型，首屏几乎不等。"""
        try:
            if db.get_setting("auto_start_ollama", "1") != "1":
                return
            if (db.get_setting("llm_mode", "local") or "local").strip().lower() == "api":
                return
            running = False
            try:
                # 首次检查强制穿透缓存，避免误判已启动/未启动
                running = bool(OllamaClient().status(fresh=True).get("running"))
            except Exception:
                pass
            if running:
                # 已有裸 serve 在跑（多半是上次没回收干净的残留）：接管它，
                # 让本次退出能收掉。有官方托盘程序时不动，那是用户自己的。
                if not self._ollama_app_running():
                    pid = self._pid_listening(11434)
                    if pid and _attach_to_job(pid):
                        self._ollama_pid = pid
                        print(f"[ollama] adopted existing serve pid={pid}")
                return
            exe = shutil.which("ollama")
            if not exe:
                # ollama 安装器不一定写 PATH，补两个常见位置
                for p in (os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
                          r"C:\Program Files\Ollama\ollama.exe"):
                    if os.path.exists(p):
                        exe = p
                        break
            if not exe:
                return
            _make_kill_on_close_job()   # 先建 job，下面的 attach 才有意义
            proc = subprocess.Popen([exe, "serve"], env=self._ollama_serve_env(),
                                    creationflags=0x08000000,  # CREATE_NO_WINDOW，不弹黑框
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # 记录 PID 并绑进 job：退出回收 + 崩溃/强杀兜底（用户自己开的 Ollama 不动）
            self._ollama_proc = proc
            self._ollama_pid = proc.pid
            _attach_to_job(proc.pid)
            # 轮询等就绪（最多 20s），每次强制穿透离线缓存以便秒级感知就绪
            for _ in range(40):
                time.sleep(0.5)
                try:
                    if OllamaClient().status(fresh=True).get("running"):
                        self._emit("ollama_ready", {})   # 前端收到后重拉 get_status，离线态自动转在线
                        return
                except Exception:
                    continue
        except Exception:
            pass

    def _warm_status(self):
        """后台预热 Ollama 状态缓存（30s TTL 的第一次探测）。
        设置开启时顺带把对话/向量模型预载进显存（配合 keep_alive 常驻），
        首次问答/向量化不再等几十秒的模型载入。"""
        self._maybe_start_ollama()
        try:
            OllamaClient().status()
        except Exception:
            pass
        try:
            if db.get_setting("ollama_preload", "0") == "1":
                threading.Thread(target=OllamaClient().preload_models,
                                 daemon=True, name="fb-preload-models").start()
        except Exception:
            pass
        try:
            self._lib_stats()   # 预热库聚合缓存：首屏 get_status 直接命中
        except Exception:
            pass

    def _on_memindex_ready(self, _count=0):
        """内存索引加载完成后，零磁盘 IO 瞬算目录树、持久化轻量快照并通知前端静默刷新。"""
        import re as _re
        import time as _t
        import json as _json
        try:
            result = self._dir_tree_compute(_re)
            if result.get("tree"):
                self._dir_tree_cache[0] = _t.time()
                self._dir_tree_cache[1] = True
                self._dir_tree_cache[2] = result
                try:
                    db.set_setting(
                        "dir_tree_snapshot_v2",
                        _json.dumps(result["tree"], ensure_ascii=False, separators=(",", ":")),
                    )
                except Exception:
                    pass
                self._emit("dir_tree_ready", result)
        except Exception as e:
            print("[dir_tree] memindex refresh skipped:", e)

    def _warm_caches(self):
        """后台预热聚合缓存：绝不与正在流式加载的 mem_index 争抢机械盘磁头。"""
        import time as _t
        self._lower_thread_priority()
        from backend.memindex import mem_index as _mem_idx
        # 若 mem_index 正在后台加载，礼让等待其完成后直接复用内存（最多等 60s）
        waited = 0
        while _mem_idx.is_loading() and waited < 60:
            _t.sleep(1.0)
            waited += 1
        try:
            if _mem_idx.is_ready() and not self._dir_tree_cache[1]:
                self._on_memindex_ready()
        except Exception:
            pass
        try:
            self.space_analysis()
        except Exception:
            pass

    # ---------- 自动知识库 / 图片语义钩子 ----------

    def _auto_kb_enabled(self):
        from backend import db as _db
        return _db.get_setting("auto_kb", "0") == "1"  # 默认关：自动 KB 会扫描全文 + 调 embedding 极易撑爆内存

    def _img_semantic_enabled(self):
        from backend import db as _db
        return _db.get_setting("img_semantic", "0") == "1"  # 默认关

    def _auto_kb_hook(self, paths):
        if not self._auto_kb_enabled():
            return
        # 关键：watcher 把所有新文件（包括总索引里非 KB 的文件）都 emit added，
        # 自动 KB 钩子必须过滤：只对在 KB auto 文件夹内的文件做 AI（避免全盘爆炸）
        from backend import db as _db
        from backend.knowledge import indexer as _idx
        kb_paths = [p for p in paths if _db.file_in_any_kb_folder(p)]
        if not kb_paths:
            return
        try:
            result = _idx.index_files(kb_paths)
            if result.get("indexed"):
                self._emit("auto_kb_done", result)
        except Exception as e:
            print("auto_kb error:", e)

    def _auto_img_hook(self, paths):
        # 1. 本地轻量 Chinese-CLIP 实时增量入库（后台新增图片礼让空闲并顺带做免费 WinOCR）
        try:
            from backend.knowledge import clip_img
            if clip_img.active():
                clip_img.index_images(paths, skip_noisy=True, respect_idle=True, with_ocr=True)
        except Exception as e:
            print("auto_clip_img error:", e)
        # 2. 旧版 7B 图片语义描述（仅显式启用时）
        if self._img_semantic_enabled():
            try:
                imgsearch.describe_files(paths, skip_noisy=True)
            except Exception as e:
                print("auto_img error:", e)

    def _auto_removed_hook(self, path):
        try:
            indexer.remove_kb_file(path)
            db.remove_img(path)
            db.img_vec_index.invalidate()
            db.remove_clip_img(path)
            db.sync_path_removed(path)
        except Exception:
            pass

    def _auto_organize_hook(self, path, category):
        """新文件出现 → 自动整理（仅当设置开启；report/move 两种模式）。"""
        try:
            from backend.core import autoorganize
            r = autoorganize.maybe_organize(path)
            if r:
                self._emit("auto_organize", r)
        except Exception:
            pass

    def index_all_auto_folders(self):
        """后台依次增量索引全部已添加的知识库文件夹。"""
        def worker():
            try:
                for f in indexer.list_folders():
                    self._emit("kb_index_start", {"folder_id": f["id"], "auto": True})

                    def cb(stage, i, n, detail, fid=f["id"]):
                        self._emit("kb_index_progress",
                                   {"folder_id": fid, "stage": stage, "i": i, "n": n,
                                    "detail": detail, "auto": True})

                    result = indexer.index_folder(f["id"], cb)
                    self._emit("kb_index_done", {"folder_id": f["id"], "result": result,
                                                 "auto": True})
            except Exception as e:
                self._emit("kb_index_error", str(e))

        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}

    def describe_backlog(self):
        """为全部未描述图片生成语义描述（后台，进度走事件，支持 stop_img_describe 随时中止）。"""
        self._img_desc_stop.clear()

        def worker():
            self._lower_thread_priority()
            try:
                vl_ok = False
                try:
                    vl_ok = bool(imgsearch.vl_ready())
                except Exception:
                    vl_ok = False
                paths = imgsearch.pending_images(include_ocr_only=vl_ok)
                if not paths:
                    self._emit("img_desc_done", {"described": 0, "pending": 0})
                    return
                self._emit("img_desc_start", {"pending": len(paths)})

                def cb(i, n, name):
                    self._emit("img_desc_progress", {"i": i, "n": n, "name": name})

                result = imgsearch.describe_files(paths, cb, cancel=self._img_desc_stop, skip_noisy=True)
                self._emit("img_desc_done", result)
            except Exception as e:
                self._emit("img_desc_error", str(e))

        t = threading.Thread(target=worker, daemon=True, name="fb-img-desc")
        self._img_desc_thread = t
        t.start()
        return {"started": True}

    def stop_img_describe(self):
        """停止正在运行的图片语义描述（处理完当前张立即安全退出并卸载视觉模型）。"""
        self._img_desc_stop.set()
        return {"ok": True}

    def rescan_library(self, after=None):
        """后台全量扫描（启动时与手动刷新时调用）。after: 扫描完成后的回调。"""
        self._scan_stop.clear()

        def worker():
            self._lower_thread_priority()  # 扫描 65 万+文件不应抢占前台 CPU
            try:
                self._emit("lib_scan_start", {})

                def cb(stage, i, n, detail):
                    self._emit("lib_scan_progress", {"stage": stage, "i": i, "n": n,
                                                     "detail": detail})

                result = fileindex.full_scan(cb, stop_event=self._scan_stop)
                db.set_setting("last_full_scan_at", str(time.time()))
                # 扫描后只标记过期、保留旧树：dir_tree 的 SWR 会立即返回旧值再后台重算，
                # 清成空表会让用户每次扫描完都干等 0.7s 重新聚合。
                if self._dir_tree_cache[1]:
                    self._dir_tree_cache[0] = 0.0
                self._space_cache.clear()
                fileindex.invalidate_stats_cache()
                # 扫描期间 WAL 会涨到几百 MB（写入多、checkpoint 被读事务挡），
                # 扫完立刻回收，避免后续读都穿过巨大的 -wal
                try:
                    # 不 close：get_conn 返回线程缓存的连接，关掉会让本线程后续调用拿到失效句柄
                    db.get_conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
                self._emit("lib_scan_done", {"result": result,
                                             "stats": fileindex.index_stats()})
                if after:
                    after()
            except fileindex.ScanCancelled:
                self._emit("lib_scan_error", "扫描已被取消（恢复备份/搬迁数据目录）")
            except Exception as e:
                self._emit("lib_scan_error", str(e))

        self._scan_thread = threading.Thread(target=worker, daemon=True,
                                             name="fb-rescan")
        self._scan_thread.start()
        return {"started": True}

    def _stop_background_writers(self):
        """恢复备份/搬迁数据目录前停掉所有会写库的后台任务：
        watcher（含在飞的自动知识库/图片钩子线程）、全量扫描、内容索引、
        Chinese-CLIP 建库、7B 图片描述以及手动知识库索引任务。"""
        self._scan_stop.set()
        self._clip_idx_stop.set()
        self._img_desc_stop.set()
        for ev in list(self._kb_cancel.values()):
            try:
                ev.set()
            except Exception:
                pass
        try:
            contentindex.stop()
        except Exception:
            pass
        if self.watch_engine:
            try:
                self.watch_engine.stop()  # 内部会等在飞的钩子线程收尾
            except Exception:
                pass
        for t in (
            self._scan_thread,
            getattr(self, "_clip_idx_thread", None),
            getattr(self, "_img_desc_thread", None),
        ):
            if t and t.is_alive():
                t.join(timeout=15)
        self._scan_stop.clear()

    def _restart_watch_engine(self):
        """恢复/搬迁失败后把监控重新拉起来（成功路径反正要重启应用，不用管）。"""
        if self.watch_engine:
            try:
                self.watch_engine.start()
            except Exception:
                pass

    # ---------- 全盘内容索引（正文进 FTS；默认不自动跑，设置页手动启动） ----------

    def content_index_status(self, with_plan=True):
        """进度 + 计划摘要。跑动中不重复算 plan（要扫一遍 83 万行候选集）。"""
        st = contentindex.status()
        return {"status": st,
                "plan": contentindex.plan() if (with_plan and not st["running"]) else None}

    def content_index_budget(self, max_docs=None, max_body_bytes=None):
        """读/写预算上限（不传参 = 读）。"""
        if max_docs is not None or max_body_bytes is not None:
            contentindex.set_budgets(max_docs, max_body_bytes)
        n, b = contentindex.budgets()
        return {"max_docs": n, "max_body_bytes": b}

    def content_index_start(self):
        if contentindex.is_running():
            return {"ok": True, "already": True}
        r = contentindex.start(progress_cb=lambda stage, i, n, detail: self._emit(
            "content_index_progress", {"stage": stage, "i": i, "n": n, "detail": detail}))
        if not r.get("ok"):
            return r

        def waiter():
            while contentindex.is_running():
                time.sleep(1.0)
            self._emit("content_index_done", contentindex.status())

        self._emit("content_index_start", {})
        threading.Thread(target=waiter, daemon=True, name="fb-content-notify").start()
        return {"ok": True}

    def content_index_stop(self):
        return contentindex.stop()

    def content_index_reset(self):
        """清空正文索引：预算触顶想换一批、或想重建时用。跑动中拒绝。"""
        if contentindex.is_running():
            return {"ok": False, "error": "索引正在进行，请先停止"}
        return contentindex.reset()

    def content_search(self, query, limit=20):
        return contentindex.search(query, limit)

    # ---------- 事件推送 ----------

    @staticmethod
    def _lower_thread_priority():
        """把当前线程降到 BELOW_NORMAL：后台扫描/索引不与前台 UI 抢 CPU。"""
        try:
            import ctypes
            THREAD_PRIORITY_BELOW_NORMAL = -1
            handle = ctypes.c_void_p(-2)  # GetCurrentThread() 伪句柄
            ctypes.windll.kernel32.SetThreadPriority(handle, THREAD_PRIORITY_BELOW_NORMAL)
        except Exception:
            pass

    # 隐藏期间仍允许推送的事件：问答流式 token 丢了无法补发（答案会截断）
    _EMIT_ALWAYS = {"ask_delta", "ask_done"}

    def _emit(self, name, payload):
        if self._window is None:
            return
        if not getattr(self, "_visible", True) and name not in self._EMIT_ALWAYS:
            return  # 托盘隐藏期间不唤醒渲染器；显示时用 lib_resync 补偿
        try:
            data = json.dumps({"name": name, "payload": payload}, ensure_ascii=True)
            self._window.evaluate_js(f"window.__fbEvent && window.__fbEvent({data})")
        except Exception:
            pass

    # ---------- 通用 ----------

    # 库统计 15s TTL 缓存：COUNT/SUM/GROUP BY 在 83 万行上要 0.5-2s（机械盘），
    # Dashboard/Files/Settings 每次挂载都调 get_status，不能每次都全表聚合
    _lib_stats_cache = [0.0, None]

    @classmethod
    def _lib_stats(cls):
        now = time.time()
        if cls._lib_stats_cache[1] is not None and now - cls._lib_stats_cache[0] < 15:
            return cls._lib_stats_cache[1]
        lib = fileindex.index_stats()
        lib["categories"] = fileindex.category_stats()
        cls._lib_stats_cache = [now, lib]
        return lib

    @classmethod
    def _lib_stats_or_none(cls):
        """有缓存（含过期）返回缓存、过期同时后台刷新；从未算过返回 None 并触发
        后台计算。保证 get_status 永不等聚合查询——首屏速度与库大小、是否扫描无关。"""
        now = time.time()
        cached = cls._lib_stats_cache[1]
        if cached is not None:
            if now - cls._lib_stats_cache[0] >= 15:
                threading.Thread(target=cls._lib_stats, daemon=True,
                                 name="fb-lib-stats-refresh").start()
            return cached
        threading.Thread(target=cls._lib_stats, daemon=True,
                         name="fb-lib-stats-first").start()
        return None

    def lib_stats(self):
        """前端异步取库统计（get_status 不再内联聚合）。"""
        return self._lib_stats()

    def thumb_base(self):
        """缩略图服务地址（Files 页每次挂载要拿，不能走重量级 get_status）。"""
        return {"base": self.thumb.base_url()}

    # ---------- LLM 接入方式（本地 Ollama / 云端 API） ----------

    def llm_provider_status(self):
        from backend import llm as llm_mod
        return {"summary": llm_mod.provider_summary(), "presets": llm_mod.API_PRESETS}

    def save_llm_provider(self, mode, api_base="", api_key="", chat_model="",
                          embed_source="follow", embed_model=""):
        """保存接入配置。mode: ollama|api；embed_source: follow|ollama|api。
        密钥对云端必填；本机服务（LM Studio 等）不需要，留空即可。"""
        from backend import llm as llm_mod
        if mode not in ("ollama", "api"):
            return {"ok": False, "error": "无效模式"}
        if embed_source not in ("follow", "ollama", "api"):
            return {"ok": False, "error": "无效的向量化来源"}
        base = api_base.strip().rstrip("/")
        if mode == "api":
            if not (base and chat_model.strip()):
                return {"ok": False, "error": "API 模式需要填写服务地址和对话模型名"}
            if not base.lower().startswith(("http://", "https://")):
                return {"ok": False, "error": "服务地址必须以 http:// 或 https:// 开头"}
            # 密钥留空 = 沿用已保存的（前端不回显明文，只回打码值），无存密才拦
            if (not llm_mod.is_local_base(base) and not api_key.strip()
                    and not llm_mod.api_key()):
                return {"ok": False,
                        "error": "云端服务需要填写密钥（本机服务如 LM Studio 可留空）"}
        if embed_source == "api" and not embed_model.strip():
            return {"ok": False, "error": "API 向量化需要填写向量模型名（或改用本地 bge-m3）"}
        db.set_setting("llm_mode", mode)
        db.set_setting("embed_source", embed_source)
        db.set_setting("api_base", base)
        if api_key.strip():
            llm_mod.save_api_key(api_key.strip())  # DPAPI 加密落盘；不填则保留原密钥
        db.set_setting("api_chat_model", chat_model.strip())
        db.set_setting("api_embed_model", embed_model.strip())
        try:
            from backend.knowledge import user_memory
            user_memory.on_model_changed()
        except Exception:
            pass
        return {"ok": True, "summary": llm_mod.provider_summary()}

    def list_api_models(self, base="", key=""):
        """拉取 OpenAI 兼容端点的模型列表（LM Studio / 云端服务商），
        供设置页下拉选择对话/向量模型。"""
        from backend import llm as llm_mod
        return llm_mod.list_remote_models(base or None, key or None)

    def reveal_api_key(self):
        """设置页点「眼睛」查看已保存的密钥明文。密钥本就明文存在本机库，
        本机界面按需查看不增加暴露面；仅经 pywebview JS API 本机可达。"""
        from backend import llm as llm_mod
        return {"key": llm_mod.api_key()}

    def detect_local_llm(self):
        """探测本机 Ollama(11434) / LM Studio(1234)，供设置页一键填入。"""
        from backend import llm as llm_mod
        return llm_mod.detect_local()

    def test_llm_provider(self):
        from backend import llm as llm_mod
        return llm_mod.test_chat()

    def get_status(self):
        """全局状态：模型接入、知识库统计、文件总索引。"""
        from backend import llm as llm_mod
        client = OllamaClient()
        ollama_status = client.status()
        # 服务在跑却一个模型都没有：多半是它读的不是装模型的那个目录
        # （OLLAMA_MODELS 没跟着进程带过来）。把装了模型的目录找出来给前端提示，
        # 别让用户对着「未安装」三个字干瞪眼。
        if ollama_status.get("running") and not ollama_status.get("models"):
            ollama_status["model_dirs"] = ollama_mod.installed_model_dirs()
        # 内置能力（不依赖 Ollama）：Windows 系统 OCR（图片文字/扫描件 PDF）
        try:
            from backend.knowledge import winocr as _winocr
            winocr_status = {"available": _winocr.available(),
                             "languages": _winocr.languages()[:4]}
        except Exception:
            winocr_status = {"available": False, "languages": []}
        return {
            "ollama": ollama_status,
            "ollama_models_dir": db.get_setting("ollama_models_dir", ""),
            "chat_model": client.chat_model(),
            "embed_model": client.embed_model(),
            "ollama_keep_alive": db.get_setting("ollama_keep_alive", "30m"),
            "ollama_preload": db.get_setting("ollama_preload", "0") == "1",
            "ollama_num_ctx": db.get_setting("ollama_num_ctx", "8192"),
            "ocr_model": db.get_setting("ocr_model", ""),
            "kb": db.stats(),
            "winocr": winocr_status,
            "images_by_year": db.get_setting("images_by_year", "1"),
            "auto_kb": db.get_setting("auto_kb", "0") == "1",
            "auto_start_ollama": db.get_setting("auto_start_ollama", "1") == "1",
            "stop_ollama_on_exit": db.get_setting("stop_ollama_on_exit", "1") == "1",
            "img_semantic": db.get_setting("img_semantic", "0") == "1",
            "library": None if db._V2_MULTI_DB_DIR else self._lib_stats_or_none(),
            "thumb_base": self.thumb.base_url(),
            "watching": len(fileindex.enabled_root_paths()),
            "llm": llm_mod.provider_summary(),
        }

    def pick_folder(self):
        """系统文件夹选择对话框。"""
        if webview is None or self._window is None:
            return None
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        if result and len(result) > 0:
            return str(result[0])
        return None

    def open_path(self, path):
        """用系统默认程序打开文件/文件夹（双击行为）。"""
        if path:
            os.startfile(os.path.normpath(path))

    def open_location(self, path):
        """在资源管理器中打开并选中文件（或打开文件夹）。"""
        if os.path.isfile(path):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif os.path.isdir(path):
            os.startfile(path)

    def summarize_file(self, path, max_chars=8000):
        """AI 总结文档（pdf/docx/pptx/xlsx/txt 等）：提取文本 → 本地/云端模型总结。
        扫描版 PDF（无文本层）自动 fallback 到图片语义 OCR（描述 + 总结）。"""
        from backend.knowledge.parsers import parse_file, SUPPORTED
        from backend import llm as llm_mod
        import backend.knowledge.imgsearch as _imgsearch

        ext = os.path.splitext(path or "")[1].lstrip(".").lower()
        if ext not in SUPPORTED:
            return {"ok": False, "error": f"暂不支持总结 {ext or '未知'} 格式文件"}
        try:
            text = parse_file(path) or ""
        except Exception as e:
            return {"ok": False, "error": f"读取文件失败：{str(e)[:120]}"}

        # 扫描版 PDF（无文本层）→ 先尝试 winocr 提字走文本摘要，或渲染首两页 PNG 走视觉模型
        # （绝不能把 .pdf 字节直接当图片发给 describe_image）
        if not text.strip():
            if ext == "pdf":
                try:
                    from backend.knowledge import winocr as _winocr
                    if _winocr.available():
                        ocr_t = (_winocr.ocr_pdf(path, max_pages=3, dpi=180) or "").strip()
                        if ocr_t:
                            text = ocr_t
                except Exception:
                    pass
            if not text.strip():
                if ext == "pdf" and _imgsearch.vl_ready():
                    tmp_png = None
                    try:
                        import fitz
                        doc = fitz.open(path)
                        try:
                            if len(doc) > 0:
                                pix = doc[0].get_pixmap(dpi=180)
                                fd, tmp_png = tempfile.mkstemp(suffix=".png")
                                os.close(fd)
                                pix.save(tmp_png)
                        finally:
                            doc.close()
                        if tmp_png:
                            chat = llm_mod.get_chat_client()
                            descr, ocr = chat.describe_image(tmp_png, _imgsearch.vl_model())
                            if (descr or "").strip():
                                return {"ok": True,
                                        "summary": (f"【图片描述】{descr}\n【图中文字】{ocr}" if ocr else descr).strip(),
                                        "source": "image_ocr",
                                        "note": "扫描版 PDF 首页，由图片语义 OCR 描述生成"}
                    except Exception as e:
                        return {"ok": False, "error": f"扫描版 PDF OCR 失败：{e}"}
                    finally:
                        if tmp_png and os.path.exists(tmp_png):
                            try:
                                os.remove(tmp_png)
                            except OSError:
                                pass
                elif ext in ("png", "jpg", "jpeg", "bmp", "webp", "heic", "heif", "tif", "tiff") and _imgsearch.vl_ready():
                    try:
                        chat = llm_mod.get_chat_client()
                        descr, ocr = chat.describe_image(path, _imgsearch.vl_model())
                        if (descr or "").strip():
                            return {"ok": True,
                                    "summary": (f"【图片描述】{descr}\n【图中文字】{ocr}" if ocr else descr).strip(),
                                    "source": "image_ocr",
                                    "note": "扫描版文件，由图片语义 OCR 描述生成"}
                    except Exception as e:
                        return {"ok": False, "error": f"图片语义 OCR 失败：{e}；可安装 VL 模型或换文本版 PDF"}
                return {"ok": False, "error": "未能从文件中提取到文本（可能为扫描版 PDF，可用图片语义 OCR）"}

        text = text[:max_chars]
        if not llm_mod.chat_available():
            return {"ok": False, "error": "对话模型不可用：" + llm_mod.chat_status()["reason"]}
        try:
            client = llm_mod.get_chat_client()
            reply = client.chat([
                {"role": "system",
                 "content": "你是 FileButler 的文件摘要助手。请用简洁中文总结文档要点，输出 3-5 条编号列表。"
                            "严格禁止使用任何 markdown 符号（不要用 **加粗**、# 标题、- 列表符号、星号、下划线等），"
                            "只用纯文本，编号用「1. 2. 3.」即可，句子之间用换行分隔。"},
                {"role": "user", "content": f"文档内容（前 {max_chars} 字）：\n{text}"},
            ], options={"temperature": 0.2, "num_predict": 600})
            if not (reply or "").strip():
                return {"ok": False, "error": "模型未返回总结内容"}
            return {"ok": True, "summary": reply.strip(), "source_len": len(text)}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def open_url(self, url):
        import webbrowser
        u = (url or "").strip()
        if not u.lower().startswith(("http://", "https://", "mailto:")):
            return {"ok": False, "error": "仅允许打开 http/https/mailto 链接"}
        webbrowser.open(u)
        return {"ok": True}

    # ---------- UI 状态持久化（跟随数据目录，跨重启稳定） ----------
    # pywebview 每次启动用随机端口伺服前端，localStorage 的 origin 每次都变，
    # 前端偏好必须存后端。前端仍可写 localStorage 做即时缓存。

    _UI_STATE_KEYS = {"theme", "last_view", "sider_collapsed", "view_mode", "onboarded", "lang", "index_mode"}

    def get_ui_state(self):
        out = {}
        for k in self._UI_STATE_KEYS:
            v = db.get_setting("ui_" + k)
            if v is not None:
                out[k] = v
        return {"state": out}

    def set_ui_state(self, key, value):
        if key not in self._UI_STATE_KEYS:
            return {"ok": False, "error": "未知的状态项"}
        try:
            db.set_setting("ui_" + key, str(value))
        except Exception as e:
            # 纯 UI 偏好（列宽/排序/视图），写不进去下次再写即可，不要弹错打断操作
            print(f"[ui_state] skip {key}: {e}")
            return {"ok": False, "error": "busy"}
        return {"ok": True}

    # ---------- 文件工具（右键菜单「工具」） ----------

    _OCR_EXTS = ("jpg", "jpeg", "png", "bmp", "webp", "tif", "tiff", "gif", "heic", "heif")

    def ocr_status(self):
        """系统 OCR 可用性（轻量，结果在后端缓存；供右键菜单置灰用）。"""
        from backend.knowledge import winocr
        return winocr.status()

    def ocr_extract(self, path):
        """图片 OCR 取字（Windows 系统内置引擎，零模型依赖）。"""
        from backend.knowledge import winocr
        if not path or not os.path.isfile(path):
            return {"ok": False, "error": "文件不存在"}
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        if ext not in self._OCR_EXTS:
            return {"ok": False, "error": f".{ext} 不是支持的图片格式"}
        st = winocr.status()
        if not st["available"]:
            return {"ok": False, "error": f"{st['reason']}：{st['hint']}"}
        try:
            text = winocr.ocr_file(path)
            return {"ok": True, "text": text or "（未识别到文字）"}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def file_hash(self, path, algo="sha256"):
        """计算文件哈希（1MB 分块流式读取，大文件友好）。"""
        import hashlib
        algo = (algo or "sha256").lower()
        if algo not in ("sha256", "sha1", "md5"):
            return {"ok": False, "error": "不支持的算法"}
        if not path or not os.path.isfile(path):
            return {"ok": False, "error": "文件不存在"}
        h = hashlib.new(algo)
        try:
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        except OSError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "algo": algo, "hash": h.hexdigest()}

    # ---------- 冲突副本检测 ----------

    def find_conflict_files(self):
        """全索引扫出冲突/副本文件：
        - 文件名含「冲突 / conflict」（OneDrive、坚果云等同步冲突）
        - 「xxx (n).ext」编号副本，且同名原始文件确实存在于同目录
        返回 [{path, reason, size, mtime, related}]。"""
        import re as _re
        conn = db.get_conn()
        items, candidates = [], []
        try:
            for r in conn.execute("SELECT path, name, size, mtime FROM file_index"):
                name = r["name"] or ""
                if "冲突" in name or "conflict" in name.lower():
                    items.append({"path": r["path"], "reason": "同步冲突",
                                  "size": r["size"] or 0, "mtime": r["mtime"] or 0,
                                  "related": ""})
                    continue
                m = _re.match(r"^(.*?) \((\d+)\)(\.[^.]*)$", name)
                if m and int(m.group(2)) >= 1:
                    d = os.path.dirname(r["path"])
                    candidates.append({
                        "path": r["path"], "size": r["size"] or 0,
                        "mtime": r["mtime"] or 0,
                        "orig": os.path.join(d, m.group(1) + m.group(3))})
        finally:
            conn.close()
        # 编号副本只有在「原始文件也在同目录」时才算冲突/重复
        for c in candidates:
            if os.path.isfile(c["orig"]):
                items.append({"path": c["path"], "reason": "编号副本",
                              "size": c["size"], "mtime": c["mtime"],
                              "related": c["orig"]})
        items.sort(key=lambda x: x["mtime"], reverse=True)
        return {"items": items}

    # ---------- 配置导出 / 导入 ----------

    def export_config(self):
        """导出用户配置为 JSON 字符串（规则/模板/标签/收藏/排除/保存的筛选）。"""
        conn = db.get_conn()
        try:
            rules = [dict(r) for r in conn.execute(
                "SELECT pattern, category, sub FROM rules WHERE enabled=1")]
            templates = [dict(r) for r in conn.execute(
                "SELECT name, target_root, images_by_year FROM organize_templates")]
            tags = [dict(r) for r in conn.execute("SELECT id, name FROM tags")]
            file_tags = [dict(r) for r in conn.execute(
                "SELECT path, tag_id FROM file_tags")]
            excludes = [dict(r) for r in conn.execute("SELECT path FROM exclude_rules")]
            favorites = [dict(r) for r in conn.execute(
                "SELECT path, note FROM favorites")]
        finally:
            conn.close()
        saved = self.list_saved_searches().get("items", [])
        from backend import __version__
        payload = {"app": "FileButler", "version": 1, "app_version": __version__,
                   "exported_at": time.time(),
                   "rules": rules, "templates": templates, "tags": tags,
                   "file_tags": file_tags, "excludes": excludes,
                   "favorites": favorites, "saved_searches": saved}
        return {"ok": True, "json": json.dumps(payload, ensure_ascii=False, indent=1)}

    def import_config(self, payload_str):
        """合并导入配置：同名的跳过/按内容去重，绝不删除已有数据。"""
        try:
            data = json.loads(payload_str)
        except Exception as e:
            return {"ok": False, "error": "JSON 解析失败：" + str(e)[:100]}
        if data.get("app") != "FileButler":
            return {"ok": False, "error": "不是 FileButler 导出的配置文件"}
        counts = {}
        conn = db.get_conn()
        try:
            n = 0
            for r in data.get("rules", []):
                pat = str(r.get("pattern") or "").strip().lower().lstrip(".")
                if not pat:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO rules(pattern,category,sub,enabled) VALUES(?,?,?,1)",
                    (pat, r.get("category") or "其他", r.get("sub") or ""))
                if cur.rowcount:
                    n += 1
            counts["rules"] = n
            n = 0
            for t in data.get("templates", []):
                if not t.get("name"):
                    continue
                cur = conn.execute("SELECT 1 FROM organize_templates WHERE name=?",
                                   (t["name"],)).fetchone()
                if not cur:
                    conn.execute("INSERT INTO organize_templates(name,target_root,images_by_year) VALUES(?,?,?)",
                                 (t["name"], t.get("target_root") or "",
                                  1 if t.get("images_by_year") else 0))
                    n += 1
            counts["templates"] = n
            id_map = {}
            n = 0
            for t in data.get("tags", []):
                if t.get("name") is None:
                    continue
                existed = conn.execute("SELECT 1 FROM tags WHERE name=?",
                                       (t["name"],)).fetchone()
                conn.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (t["name"],))
                if not existed:
                    n += 1
                row = conn.execute("SELECT id FROM tags WHERE name=?",
                                   (t["name"],)).fetchone()
                id_map[t.get("id")] = row["id"] if row else None
            counts["tags"] = n
            n = 0
            for ft in data.get("file_tags", []):
                tid = id_map.get(ft.get("tag_id"))
                if tid and ft.get("path"):
                    cur = conn.execute("SELECT 1 FROM file_tags WHERE path=? AND tag_id=?",
                                       (ft["path"], tid)).fetchone()
                    if not cur:
                        conn.execute("INSERT INTO file_tags(path, tag_id) VALUES(?,?)",
                                     (ft["path"], tid))
                        n += 1
            counts["file_tags"] = n
            n = 0
            for x in data.get("excludes", []):
                if not x.get("path"):
                    continue
                cur = conn.execute("SELECT 1 FROM exclude_rules WHERE path=?",
                                   (x["path"],)).fetchone()
                if not cur:
                    conn.execute("INSERT OR IGNORE INTO exclude_rules(path) VALUES(?)",
                                 (x["path"],))
                    n += 1
            counts["excludes"] = n
            n = 0
            for x in data.get("favorites", []):
                if not x.get("path"):
                    continue
                cur = conn.execute("SELECT 1 FROM favorites WHERE path=?",
                                   (x["path"],)).fetchone()
                if not cur:
                    conn.execute("INSERT OR IGNORE INTO favorites(path, note) VALUES(?,?)",
                                 (x["path"], x.get("note") or ""))
                    n += 1
            counts["favorites"] = n
            conn.commit()
        finally:
            conn.close()
        existing = self.list_saved_searches().get("items", [])
        names = {x["name"] for x in existing}
        added = 0
        for s in data.get("saved_searches", []):
            if s.get("name") and s["name"] not in names and s.get("query"):
                existing.insert(0, s)
                names.add(s["name"])
                added += 1
        if added:
            db.set_setting("saved_searches",
                           json.dumps(existing[:20], ensure_ascii=False))
        counts["saved_searches"] = added
        return {"ok": True, "counts": counts}

    def quick_search(self, query, limit=8, disabled_chips=None):
        """快速唤起（Ctrl+K/热键）专用搜索：优先走常驻内存文件名索引（1~5ms），
        并实时解析自然语言大白话条件返回理解胶囊；未就绪时回退 SQLite FTS / LIKE。"""
        from backend import nlquery
        from backend.memindex import mem_index
        raw = (query or "").strip()
        try:
            parsed = nlquery.parse_natural_query(raw, disabled_chips=disabled_chips)
            text = parsed["text"]
            f = parsed["filters"]
            chips = parsed["chips"]

            if mem_index.is_ready():
                mt_from = f.get("mtime_from")
                if f.get("days") and mt_from is None:
                    mt_from = time.time() - f["days"] * 86400
                r = mem_index.quick_search(
                    text=text, exts=f.get("exts"), min_size=f.get("min_size"),
                    max_size=f.get("max_size"), mtime_from=mt_from,
                    mtime_to=f.get("mtime_to"), path_sub=f.get("path_sub"),
                    category=f.get("category"), limit=int(limit),
                )
                if r is not None:
                    return {"items": r["items"], "total": r["total"],
                            "parsed_chips": chips, "parsed_text": text}

            # 回退 SQLite：纯长文本走 FTS 快路径，带结构化条件/短词走 fileindex.search
            if (len(text) >= 3 and not nlquery.has_active_filters(f)
                    and fileindex._fts_available()):
                q = '"' + text.replace('"', '""') + '"'
                conn = db.get_conn()
                try:
                    rows = conn.execute(
                        "SELECT f.path, f.name, f.ext, f.category, f.size, f.mtime "
                        "FROM file_fts JOIN file_index f ON f.id = file_fts.rowid "
                        "WHERE file_fts MATCH ? "
                        "ORDER BY file_fts.rank LIMIT ?",
                        (q, int(limit))).fetchall()
                finally:
                    conn.close()
                return {"items": [dict(r) for r in rows], "total": -1,
                        "parsed_chips": chips, "parsed_text": text}
            r = fileindex.search(query=raw or None, limit=int(limit),
                                 sort_by="relevance" if text else "mtime",
                                 disabled_chips=disabled_chips)
            return {"items": r["items"], "total": r["total"],
                    "parsed_chips": r.get("parsed_chips", chips),
                    "parsed_text": r.get("parsed_text", text)}
        except Exception as e:
            print("quick_search fallback:", e)
            return {"items": [], "total": 0, "parsed_chips": [], "parsed_text": ""}

    # ---------- 整理引擎 ----------

    def scan_folder(self, path):
        """扫描目录，返回文件列表（含规则分类结果）。"""
        rules = rules_mod.load_user_rules()
        files = scanner.scan_folder(path)
        for fi in files:
            hit = rules_mod.classify_by_ext(fi["ext"], rules)
            if hit:
                fi["category"], fi["sub"] = hit
                fi["rule_hit"] = True
            else:
                fi["category"], fi["sub"] = "其他", ""
                fi["rule_hit"] = False
        return {"root": path, "files": files,
                "ambiguous": sum(1 for f in files if not f["rule_hit"])}

    def ai_classify(self, files):
        """对模糊文件做 AI 分类（后台线程执行，进度走事件）。"""
        def worker():
            try:
                from backend import llm as llm_mod
                if not llm_mod.chat_available():
                    self._emit("ai_classify_error",
                               "对话模型不可用：" + llm_mod.chat_status()["reason"])
                    return
                client = llm_mod.get_chat_client()
                self._emit("ai_classify_start", {"total": len(files)})

                def cb(i, n, name):
                    self._emit("ai_classify_progress", {"i": i, "n": n, "name": name})

                result = classifier.ai_classify(files, client, cb)
                for fi in files:
                    r = result.get(fi["path"])
                    if r:
                        fi["ai_category"], fi["ai_reason"] = r[0], r[1]
                self._emit("ai_classify_done", {"files": files})
            except Exception as e:
                self._emit("ai_classify_error", str(e))

        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}

    def build_plan(self, files, target_root, category_map=None, images_by_year=True):
        """生成整理计划（预览数据）。"""
        plan = planner.build_plan(files, target_root, category_map, images_by_year)
        return {"plan": plan, "summary": planner.summarize(plan)}

    def execute_plan(self, rows):
        """执行勾选的计划行。"""
        return executor.execute(rows)

    def undo_batch(self, batch_id):
        return executor.undo(batch_id)

    def redo_batch(self, batch_id):
        """取消撤销：把已撤销批次的文件重新移回整理后的位置。"""
        return executor.redo(batch_id)

    def history(self):
        return {"batches": db.list_batches()}

    def batch_operations(self, batch_id):
        return {"ops": db.list_operations(batch_id)}

    def find_duplicates(self, files):
        """重复检测（同步执行，文件量一般不大）。"""
        groups = dedupe.find_duplicates(files)
        total_waste = sum(g["size"] * (len(g["paths"]) - 1) for g in groups)
        return {"groups": groups, "total_waste": total_waste}

    def find_similar_images(self, files, threshold=10):
        """相似图片检测：dHash 感知哈希，找出缩放/压缩/连拍等近似重复。"""
        from backend.core import simimg
        groups = simimg.find_similar(files, threshold=threshold)
        total_waste = sum(g["size"] * (len(g["paths"]) - 1) for g in groups)
        return {"groups": groups, "total_waste": total_waste}

    # ---------- 批量文件操作 ----------

    def rename_files(self, rows):
        """批量重命名（改文件名，目录不变）。rows: [{src, new_name}]。
        支持仅大小写改名（readme.md -> README.md）；真实冲突自动加 (1) 序号绝不覆盖；记入操作日志可撤销。"""
        batch_id = db.new_batch_id()
        results = []
        for r in rows:
            src = r["src"]
            new_name = (r.get("new_name") or "").strip()
            try:
                old_name = os.path.basename(src)
                if not new_name or old_name == new_name:
                    continue
                raw_dst = os.path.join(os.path.dirname(src), new_name)
                if os.path.normcase(old_name) == os.path.normcase(new_name):
                    dst = raw_dst
                else:
                    dst = planner._unique_path(raw_dst)
                os.rename(src, dst)
                db.log_operation(batch_id, "rename", src, dst)
                try:
                    fileindex.remove_file(src)
                    fileindex.upsert_file(dst)
                    db.sync_path_moved(src, dst)
                except Exception:
                    pass  # 索引更新失败不影响文件操作，下轮扫描自愈
                results.append({"src": src, "dst": dst, "ok": True})
            except Exception as e:
                results.append({"src": src, "ok": False, "error": str(e)})
        return {"batch_id": batch_id, "results": results}

    def ai_rename(self, files):
        """本地模型批量建议新文件名（≤20 个）。files: [{path, name, ext, category}]。"""
        import json as _json
        from backend import llm as llm_mod
        files = list(files)[:20]
        lines = "\n".join(f"{i + 1}. {f['name']}" for i, f in enumerate(files))
        prompt = (
            "你是文件整理助手。为下列文件各起一个更清晰的中文文件名（保留原扩展名），"
            "按顺序只输出 JSON 数组，例如 [{\"i\":1,\"new_name\":\"旅行照片-1.jpg\"}]：\n"
            + lines
        )
        suggestions = []
        try:
            client = llm_mod.get_chat_client()
            answer = client.chat(
                [{"role": "user", "content": prompt}],
                options={"temperature": 0.2, "num_predict": 400}, think=False)
            text = answer.strip()
            if "```" in text:
                text = text.split("```")[1].lstrip("json").strip()
            arr = _json.loads(text)
            for obj in arr:
                idx = int(obj.get("i", 0)) - 1
                if 0 <= idx < len(files):
                    suggestions.append({"src": files[idx]["path"],
                                        "new_name": str(obj.get("new_name", "")).strip()})
        except Exception:
            suggestions = []
        return {"suggestions": suggestions}

    def transfer_files(self, paths, dest, mode="move"):
        """把选中的文件/文件夹移动或复制到目标目录。
        冲突自动加序号绝不覆盖（复用 planner._unique_path）；目录整体搬移。
        move 记入批次可撤销（executor.undo）；copy 记日志供审计、不可撤销
        （撤销副本等于删副本，风险大于收益）。
        返回 {batch_id, results:[{src, dst?, ok, error?}]}。"""
        from backend.core import planner
        if not paths:
            return {"ok": False, "error": "未选择文件"}
        dest = os.path.abspath((dest or "").strip())
        if not os.path.isdir(dest):
            return {"ok": False, "error": "目标目录无效"}
        if mode not in ("move", "copy"):
            return {"ok": False, "error": "无效操作类型"}
        batch_id = db.new_batch_id()
        results = []
        for src in paths:
            dst = None
            try:
                src = os.path.abspath(src)
                if not os.path.exists(src):
                    raise FileNotFoundError("源文件不存在")
                if mode == "move" and os.path.isdir(src) and \
                        os.path.normcase(dest).startswith(os.path.normcase(src + os.sep)):
                    raise ValueError("不能把目录移动进它自己的子目录")
                dst = os.path.join(dest, os.path.basename(src))
                if os.path.normcase(src) == os.path.normcase(dst):
                    raise ValueError("源与目标在同一位置")
                was_dir = os.path.isdir(src)
                dst = planner._unique_path(dst)
                if mode == "copy":
                    if was_dir:
                        shutil.copytree(src, dst)
                    else:
                        shutil.copy2(src, dst)
                    db.log_operation(batch_id, "copy", src, dst)
                    try:
                        if was_dir:
                            for dp, dns, fns in os.walk(dst):
                                dns[:] = [d for d in dns if d.lower() not in scanner.SKIP_DIRS]
                                for fn in fns:
                                    fileindex.upsert_file(os.path.join(dp, fn))
                        else:
                            fileindex.upsert_file(dst)
                    except Exception:
                        pass
                else:
                    shutil.move(src, dst)
                    db.log_operation(batch_id, "move", src, dst)
                    try:
                        if was_dir:
                            fileindex.remove_under(src)
                            for dp, dns, fns in os.walk(dst):
                                dns[:] = [d for d in dns if d.lower() not in scanner.SKIP_DIRS]
                                for fn in fns:
                                    fileindex.upsert_file(os.path.join(dp, fn))
                        else:
                            fileindex.remove_file(src)
                            fileindex.upsert_file(dst)
                        db.sync_path_moved(src, dst)
                    except Exception:
                        pass  # 索引更新失败不影响文件操作，watcher/下轮扫描自愈
                results.append({"src": src, "dst": dst, "ok": True})
            except Exception as e:
                results.append({"src": src, "dst": dst, "ok": False, "error": str(e)})
        return {"batch_id": batch_id, "results": results}

    def trash_files(self, paths):
        """把文件/文件夹移入系统回收站（可恢复），记入操作日志。"""
        from backend import trash
        batch_id = db.new_batch_id()
        results = []
        for p in paths:
            try:
                was_dir = os.path.isdir(p)
                trash.send_to_recycle_bin(p)
                db.log_operation(batch_id, "trash", p, "回收站")
                try:
                    if was_dir:
                        fileindex.remove_under(p)
                        db.sync_dir_removed(p)
                    else:
                        fileindex.remove_file(p)
                        db.sync_path_removed(p)
                except Exception:
                    pass
                results.append({"path": p, "ok": True})
            except Exception as e:
                results.append({"path": p, "ok": False, "error": str(e)})
        return {"batch_id": batch_id, "results": results}

    def space_analysis(self, root=None):
        """按父目录与类别聚合文件占用空间（TOP 100 目录）。
        83 万行全表聚合在机械盘上约 2s 且 fetchall 有数百 MB 内存尖峰，
        改为：游标流式聚合（不攒行）+ stale-while-revalidate 缓存——
        缓存过期时立即返回旧值，后台重算，页面永不阻塞在聚合上。
        刚启动无内存缓存时先返回持久化的上次统计（立即），后台重算刷新。"""
        import time as _t
        cache = self._space_cache
        now = _t.time()

        def recompute():
            try:
                fresh = self._space_analysis_compute(root)
                cache[root] = (_t.time(), fresh)
            except Exception:
                pass
            finally:
                with self._swr_lock:
                    self._swr_running.discard(root)

        hit = cache.get(root)
        if hit and now - hit[0] < 120:
            return hit[1]
        if hit:
            # 有旧值：立即返回，后台刷新（防重入）
            with self._swr_lock:
                if root in self._swr_running:
                    return hit[1]
                self._swr_running.add(root)
            threading.Thread(target=recompute, daemon=True, name="fb-swr-space").start()
            return hit[1]
        # 无内存缓存（刚启动）：先返回持久化的上次统计（立即），后台重算刷新
        if root is None:
            try:
                cached = json.loads(db.get_setting("cache_space", "") or "")
                if isinstance(cached, dict) and "total" in cached:
                    cache[root] = (0.0, cached)  # 时间戳归零 → 视为过期 → SWR 刷新
                    threading.Thread(target=recompute, daemon=True,
                                     name="fb-swr-space-boot").start()
                    return cached
            except Exception:
                pass
        result = self._space_analysis_compute(root)
        cache[root] = (now, result)
        return result

    def _space_analysis_compute(self, root=None):
        dirs, cats, total = {}, {}, 0
        conn = db.get_conn()
        try:
            cond, params = "", []
            if root:
                cond = "WHERE path LIKE ? ESCAPE '\\'"
                params = [fileindex.like_dir_prefix(root)]
            # 游标迭代代替 fetchall：不把 83 万行一次性搬进 Python 内存
            for r in conn.execute(
                    f"SELECT path, size, category FROM file_index {cond}", params):
                # 防御性：用户数据库里 size 列历史上可能存了 text 类型（脏数据）
                try:
                    size = int(r["size"] or 0)
                except (TypeError, ValueError):
                    size = 0
                total += size
                d = os.path.dirname(r["path"]) or r["path"]
                dirs[d] = dirs.get(d, 0) + size
                c = r["category"] or "其他"
                cats[c] = cats.get(c, 0) + size
        finally:
            conn.close()
        by_dir = [{"dir": d, "size": s} for d, s in
                  sorted(dirs.items(), key=lambda kv: -kv[1])[:100]]
        by_category = [{"category": c, "size": s} for c, s in
                       sorted(cats.items(), key=lambda kv: -kv[1])]
        result = {"by_dir": by_dir, "by_category": by_category, "total": total}
        # 持久化上次统计：下次启动首屏立即有数据（后台重算刷新）
        if root is None:
            try:
                db.set_setting("cache_space", json.dumps(result, ensure_ascii=False))
            except Exception:
                pass
        return result

    # ---------- 文件标签 ----------

    def list_tags(self):
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT t.id, t.name, COUNT(ft.path) AS c FROM tags t "
                "LEFT JOIN file_tags ft ON ft.tag_id = t.id "
                "GROUP BY t.id ORDER BY t.name").fetchall()
            return {"tags": [dict(r) for r in rows]}
        finally:
            conn.close()

    def add_tag(self, name):
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "标签名不能为空"}
        conn = db.get_conn()
        try:
            conn.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (name,))
            conn.commit()
            row = conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
            return {"ok": True, "id": row["id"]}
        finally:
            conn.close()

    def rename_tag(self, tag_id, name):
        """重命名标签（file_tags 关联不受影响）。"""
        name = (name or "").strip()
        if not name:
            return {"ok": False, "error": "标签名不能为空"}
        conn = db.get_conn()
        try:
            cur = conn.execute("SELECT 1 FROM tags WHERE name=?", (name,)).fetchone()
            if cur:
                return {"ok": False, "error": "同名标签已存在"}
            conn.execute("UPDATE tags SET name=? WHERE id=?", (name, tag_id))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def delete_tag(self, tag_id):
        conn = db.get_conn()
        try:
            conn.execute("DELETE FROM file_tags WHERE tag_id=?", (tag_id,))
            conn.execute("DELETE FROM tags WHERE id=?", (tag_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def list_file_tags(self, path):
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT t.id, t.name FROM file_tags ft JOIN tags t ON t.id=ft.tag_id "
                "WHERE ft.path=?", (path,)).fetchall()
            return {"tags": [dict(r) for r in rows]}
        finally:
            conn.close()

    def set_file_tags(self, path, tag_ids):
        path = os.path.abspath(path)
        conn = db.get_conn()
        try:
            conn.execute("DELETE FROM file_tags WHERE path=?", (path,))
            for tid in (tag_ids or []):
                # 防御性：tag_id 必须是整数；脏数据跳过不抛错
                try:
                    tid_int = int(tid) if tid is not None else None
                except (TypeError, ValueError):
                    continue
                if tid_int is None:
                    continue
                conn.execute("INSERT OR IGNORE INTO file_tags(path, tag_id) VALUES(?,?)",
                             (path, tid_int))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    # ---------- 自动整理（可选项） ----------

    def auto_organize_status(self):
        from backend.core import autoorganize
        return autoorganize.status()

    def set_auto_organize(self, enabled, mode="report", root=""):
        db.set_setting("auto_organize_enabled", "1" if enabled else "0")
        db.set_setting("auto_organize_mode", mode)
        db.set_setting("auto_organize_root", root or "")
        return {"ok": True}

    # ---------- 应用信息 ----------

    def app_version(self):
        from backend import __version__, APP_NAME
        return {"name": APP_NAME, "version": __version__}

    # 默认更新源：本仓库的 GitHub Releases 最新版（设置项可覆盖成自建镜像）
    DEFAULT_UPDATE_URL = "https://api.github.com/repos/7SteveJohn/FileButler/releases/latest"
    # 国内下载源加速前缀（仅用于 github.com 安装包资产，所有下载均强制校验 SHA-256）
    DEFAULT_UPDATE_MIRRORS = (
        "https://ghfast.top/",
        "https://gh-proxy.com/",
    )

    @classmethod
    def _update_candidate_urls(cls, url, mode="auto", custom_prefix=""):
        """根据下载源模式生成候选下载 URL 列表。

        只对 https://github.com/ 链接拼接加速前缀；本地/自建源直接返回原 URL。
        """
        url = str(url or "").strip()
        if not url:
            return []
        mode = str(mode or "auto").strip().lower()
        if mode not in ("auto", "direct", "mirror"):
            mode = "auto"
        is_gh = url.lower().startswith("https://github.com/")
        if mode == "direct" or not is_gh:
            return [url]
        prefixes = []
        cp = str(custom_prefix or "").strip()
        if cp:
            if not cp.endswith("/"):
                cp += "/"
            prefixes.append(cp)
        for p in cls.DEFAULT_UPDATE_MIRRORS:
            if p not in prefixes:
                prefixes.append(p)
        mirrors = [p + url for p in prefixes]
        return (mirrors + [url]) if mode == "mirror" else ([url] + mirrors)

    def get_update_settings(self):
        """读取更新源配置：下载模式（auto/mirror/direct）、自定义镜像前缀与检查地址。"""
        mode = db.get_setting("update_mirror_mode", "auto") or "auto"
        if mode not in ("auto", "direct", "mirror"):
            mode = "auto"
        return {
            "mode": mode,
            "mirror_prefix": db.get_setting("update_mirror_prefix", "") or "",
            "check_url": db.get_setting("update_check_url", "") or "",
        }

    def get_index_perf_settings(self):
        """读取索引性能档位、bge-m3 仅用 CPU 开关与空闲调度配置。"""
        from backend.ollama_client import get_index_perf_config
        return get_index_perf_config()

    def set_index_perf_settings(self, profile=None, embed_cpu_only=None,
                                idle_only=None, idle_seconds=None):
        """保存索引性能档位与空闲调度配置。"""
        from backend.ollama_client import INDEX_PERF_PROFILES, get_index_perf_config
        if profile is not None:
            p = str(profile).strip().lower()
            if p not in INDEX_PERF_PROFILES:
                return {"ok": False, "error": "无效的性能档位"}
            db.set_setting("index_perf_profile", p)
            # 切换档位时若未同时显式指定 embed_cpu_only，则清空覆盖项使其跟随新档位
            if embed_cpu_only is None:
                db.set_setting("embed_cpu_only", "")
        if embed_cpu_only is not None:
            db.set_setting("embed_cpu_only", "1" if embed_cpu_only else "0")
        if idle_only is not None:
            db.set_setting("index_only_when_idle", "1" if idle_only else "0")
        if idle_seconds is not None:
            try:
                sec = max(15, min(3600, int(idle_seconds)))
            except (TypeError, ValueError):
                return {"ok": False, "error": "空闲等待秒数无效"}
            db.set_setting("index_idle_seconds", str(sec))
        return {"ok": True, **get_index_perf_config()}

    def system_disks(self):
        """枚举本机固定盘符并给出非系统盘的推荐数据目录。"""
        return db.list_fixed_disks()

    def disk_status(self):
        """返回数据盘水位状态及缩略图缓存体积统计；水位预警时自动触发一次缩略图缓存修剪。"""
        from backend import thumbserver
        st = db.disk_watermark_status()
        if st.get("level") in ("warn", "critical"):
            try:
                thumbserver._run_cleanup()
            except Exception:
                pass
        st["thumb_cache"] = thumbserver.cache_stats()
        return st

    def compress_vectors(self):
        """将历史 float32 向量原地转为 float16 落盘以释放数据库空间。"""
        n = db.compress_legacy_vectors()
        return {"ok": True, "converted": n}

    def get_thumb_cache_settings(self):
        from backend import thumbserver
        return thumbserver.cache_stats()

    def set_thumb_cache_settings(self, max_mb):
        from backend import thumbserver
        try:
            mb = max(64, min(4096, int(max_mb)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "无效的缓存上限"}
        db.set_setting("thumb_cache_max_mb", str(mb))
        thumbserver._run_cleanup()
        return {"ok": True, **thumbserver.cache_stats()}

    def clear_thumb_cache(self):
        from backend import thumbserver
        freed = thumbserver.clear_cache()
        return {"ok": True, "freed_bytes": freed, **thumbserver.cache_stats()}

    def set_update_settings(self, mode=None, mirror_prefix=None, check_url=None):
        """保存更新源配置。"""
        if mode is not None:
            m = str(mode).strip().lower()
            if m not in ("auto", "direct", "mirror"):
                return {"ok": False, "error": "无效的下载源模式"}
            db.set_setting("update_mirror_mode", m)
        if mirror_prefix is not None:
            db.set_setting("update_mirror_prefix", str(mirror_prefix).strip())
        if check_url is not None:
            db.set_setting("update_check_url", str(check_url).strip())
        return {"ok": True, **self.get_update_settings()}

    @staticmethod
    def _parse_release(data, current):
        """把 GitHub Releases JSON 归一成 {latest, download, notes}。

        GitHub 用的是 tag_name / assets[].browser_download_url，而不是早期约定的
        version / download，所以这里两种键都读：自建镜像仍可以返回简化格式。
        """
        latest = str(data.get("tag_name", "") or data.get("version", "") or "").strip()
        # 优先级：安装包资产 > 显式 download > 发布页链接
        download = (str(data.get("download", "") or "").strip()
                    or str(data.get("html_url", "") or "").strip()
                    or str(data.get("url", "") or "").strip())
        digest = ""
        for a in (data.get("assets") or []):
            name = str(a.get("name", ""))
            if name.lower().endswith(".exe"):
                download = a.get("browser_download_url") or download
                digest = str(a.get("digest") or "")   # GitHub: "sha256:<hex>"
                break
        notes = ""
        body = str(data.get("body", "") or data.get("notes", "") or "")
        for line in body.splitlines():
            s = line.strip().lstrip("#*-> ").replace("**", "").replace("`", "").strip()
            if len(s) > 8:
                notes = (s[:77] + "…") if len(s) > 80 else s
                break
        def _num(v):
            return [int(x) for x in str(v).lstrip("vV").split(".")[:3]]
        try:
            outdated = _num(latest) > _num(current)
        except Exception:
            outdated = bool(latest) and latest != current
        return {"latest": latest or None, "download": download or None,
                "digest": digest or None, "notes": notes, "outdated": outdated}

    def check_update(self):
        """检查新版本：默认走本仓库 GitHub Releases，对比本地版本。

        隐私边界：这一步只向 api.github.com 发一个 GET，带的是 FileButler/<版本>
        的 User-Agent，不含路径、文件名或任何库内容；且只在用户点「检查更新」时发生，
        没有后台轮询。未认证时 GitHub 限 60 次/小时/IP，手动点够用。
        """
        from backend import __version__
        url = db.get_setting("update_check_url", "") or self.DEFAULT_UPDATE_URL
        try:
            import json as _json
            import urllib.request as _url
            req = _url.Request(url, headers={
                "User-Agent": "FileButler/" + __version__,
                "Accept": "application/vnd.github+json"})
            with _url.urlopen(req, timeout=10) as resp:
                data = _json.loads(resp.read().decode("utf-8"))
            info = self._parse_release(data, __version__)
            return {"ok": True, "current": __version__, "source": url, **info}
        except Exception as e:
            return {"ok": False, "error": f"检查失败：{e}", "current": __version__}

    # ---------- 自动更新（下载 + 静默安装） ----------

    UPDATE_DIR = os.path.join(tempfile.gettempdir(), "FileButler-update")

    def download_update(self):
        """下载最新安装包到临时目录，进度走 update_progress 事件。

        只有用户点「下载更新」才发起。只接受 .exe 资产；发布页若给了
        sha256 digest 就边下边算，校验不通过直接丢弃半成品。
        """
        if self._updating:
            return {"ok": False, "error": "正在下载中"}
        info = self.check_update()
        if not info.get("ok"):
            return {"ok": False, "error": info.get("error", "检查更新失败")}
        if not info.get("outdated"):
            return {"ok": False, "error": "当前已是最新版本"}
        url = str(info.get("download") or "")
        if not url.split("?")[0].lower().endswith(".exe"):
            return {"ok": False, "error": "更新源没有提供安装包，请到 Releases 页手动下载"}
        self._start_download(url, str(info.get("digest") or ""),
                             str(info.get("latest") or ""), rollback=False)
        return {"ok": True, "started": True}

    def download_rollback(self):
        """下载上一版安装包（新版装坏了退回用），流程与 download_update 一致。"""
        if self._updating:
            return {"ok": False, "error": "正在下载中"}
        t = self.rollback_target()
        if not t.get("ok"):
            return t
        url = str(t.get("download") or "")
        if not url.split("?")[0].lower().endswith(".exe"):
            return {"ok": False, "error": "该版本没有提供安装包，请到 Releases 页手动下载"}
        self._start_download(url, str(t.get("digest") or ""),
                             str(t.get("target") or ""), rollback=True)
        return {"ok": True, "started": True, "target": t.get("target")}

    def rollback_target(self):
        """比当前版本小的最近一个正式版；没有就明确报错。

        只读 releases 列表，不下载。回滚不覆盖设置与数据，装回旧版后
        新版写入的库结构由旧版自己处理（SQLite 前向兼容的追加列除外）。
        """
        from backend import __version__
        cur = self._ver_key(__version__)
        try:
            releases = self._list_releases()
        except Exception as e:
            return {"ok": False, "error": f"读取版本列表失败：{e}"}
        best = None
        for r in releases:
            k = self._ver_key(r.get("tag_name") or r.get("version") or "")
            if k is None or (cur is not None and k >= cur):
                continue
            if best is None or k > best[0]:
                best = (k, r)
        if best is None:
            return {"ok": False, "error": "没有更早的版本可以退回"}
        info = self._parse_release(best[1], __version__)
        return {"ok": True, "current": __version__, "target": info.get("latest"),
                "download": info.get("download"), "digest": info.get("digest")}

    def _list_releases(self, limit=30):
        """正式 releases 列表（新→旧）。DEFAULT_UPDATE_URL 去掉 /latest 即列表接口。"""
        import json as _json
        import urllib.request as _url
        from backend import __version__
        base = self.DEFAULT_UPDATE_URL.rsplit("/", 1)[0]
        req = _url.Request(base + "?per_page=%d" % limit,
                           headers={"User-Agent": "FileButler/" + __version__})
        with _url.urlopen(req, timeout=15) as r:
            data = _json.loads(r.read().decode("utf-8"))
        return data if isinstance(data, list) else []

    @staticmethod
    def _ver_key(v):
        """'v1.4' → [1,4,0]；无法解析返回 None（用于版本比较）。"""
        try:
            parts = [int(x) for x in str(v).lstrip("vV").split(".")[:3]]
        except (TypeError, ValueError):
            return None
        return parts + [0] * (3 - len(parts))

    def _start_download(self, url, digest, version, rollback=False):
        self._updating = True
        threading.Thread(target=self._download_worker,
                         args=(url, digest, version, rollback),
                         daemon=True, name="fb-update").start()

    def _download_worker(self, url, digest, version, rollback):
        import hashlib
        import urllib.request as _url
        from backend import __version__ as ver
        part = None
        try:
            os.makedirs(self.UPDATE_DIR, exist_ok=True)
            name = os.path.basename(url.split("?")[0]) or "FileButler-Setup.exe"
            dest = os.path.join(self.UPDATE_DIR, name)
            part = dest + ".part"
            mode = db.get_setting("update_mirror_mode", "auto") or "auto"
            custom_prefix = db.get_setting("update_mirror_prefix", "") or ""
            candidates = self._update_candidate_urls(url, mode=mode, custom_prefix=custom_prefix)
            last_err = None
            digest_failed = False

            for idx, cand_url in enumerate(candidates):
                h = hashlib.sha256()
                self._emit("update_progress", {"pct": 0, "done": 0, "total": 0,
                                               "mirror": cand_url != url})
                try:
                    req = _url.Request(cand_url, headers={"User-Agent": "FileButler/" + ver})
                    with _url.urlopen(req, timeout=30) as resp, open(part, "wb") as f:
                        total = int(resp.headers.get("Content-Length") or 0)
                        done = 0
                        last = 0.0
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
                            h.update(chunk)
                            done += len(chunk)
                            now = time.time()
                            if now - last > 0.25:
                                last = now
                                self._emit("update_progress", {
                                    "pct": int(done * 100 / total) if total else 0,
                                    "done": done, "total": total,
                                    "mirror": cand_url != url})
                except Exception as e:
                    last_err = e
                    if os.path.exists(part):
                        try:
                            os.remove(part)
                        except OSError:
                            pass
                    continue

                if digest.lower().startswith("sha256:"):
                    want = digest.split(":", 1)[1].strip().lower()
                    if h.hexdigest().lower() != want:
                        digest_failed = True
                        if os.path.exists(part):
                            try:
                                os.remove(part)
                            except OSError:
                                pass
                        # 若还有后续候选源（例如镜像损坏但直连未试），继续尝试下一源
                        if idx + 1 < len(candidates):
                            continue
                        part = None
                        self._emit("update_error", "安装包校验失败（SHA-256 不匹配），已丢弃")
                        return

                os.replace(part, dest)
                part = None
                self._emit("update_done", {"path": dest, "version": version,
                                           "rollback": bool(rollback),
                                           "mirror": cand_url != url})
                return

            if digest_failed:
                self._emit("update_error", "安装包校验失败（SHA-256 不匹配），已丢弃")
            else:
                self._emit("update_error", f"下载失败：{last_err or '所有更新源均不可用'}")
        except Exception as e:
            if part and os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
            self._emit("update_error", f"下载失败：{e}")
        finally:
            self._updating = False

    def install_update(self, path):
        """用已下载的安装包静默升级：先拉起安装器，再退出本进程。

        只接受更新目录下的 FileButler-Setup-*.exe（防任意路径执行）。
        免安装目录没有 unins000.exe，无法判断安装位置，改提示手动下载。
        """
        path = os.path.abspath(str(path or ""))
        updir = os.path.abspath(self.UPDATE_DIR)
        name = os.path.basename(path)
        if (os.path.dirname(path) != updir
                or not name.lower().startswith("filebutler-setup-")
                or not name.lower().endswith(".exe")
                or not os.path.isfile(path)):
            return {"ok": False, "error": "安装包路径无效"}
        if not getattr(sys, "frozen", False):
            return {"ok": False, "error": "开发模式下不执行升级"}
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
        if not os.path.exists(os.path.join(app_dir, "unins000.exe")):
            return {"ok": False, "error": "当前是免安装版本，请到 Releases 页手动下载新版"}
        try:
            subprocess.Popen([path, "/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART",
                              "/LAUNCHAFTER=1", "/DIR=" + app_dir], close_fds=True)
        except Exception as e:
            return {"ok": False, "error": f"无法启动安装器：{e}"}

        def _quit():
            time.sleep(1.2)   # 让安装器先起进程，避免它反被我们占用文件
            if self._quit_handler is not None:
                self._quit_handler()

        threading.Thread(target=_quit, daemon=True, name="fb-update-quit").start()
        return {"ok": True, "restarting": True}

    # ---------- 知识库 ----------

    def kb_folders(self):
        return {"folders": indexer.list_folders()}

    def kb_add_folder(self, path):
        row = indexer.add_folder(path)
        return {"ok": True, "folder": row}

    def kb_failed_files(self, folder_id=None):
        """知识库里没能解析/嵌入成功的文件：回答"为什么这个文件搜不到"。"""
        return {"ok": True, "items": indexer.list_failed(folder_id)}

    def kb_files(self, folder_id=None, limit=2000):
        """已成功索引的文件清单，供问答范围选择（限定到单个文件）。"""
        return {"ok": True, "items": db.kb_file_paths(folder_id=folder_id, limit=limit)}

    def kb_remove_folder(self, folder_id):
        indexer.remove_folder(folder_id)
        return {"ok": True}

    def kb_index(self, folder_id):
        """索引（后台线程，进度走事件 kb_index_*）。可取消，防同目录重复启动。"""
        cancel = threading.Event()
        with self._kb_index_lock:
            if folder_id in self._kb_cancel:
                return {"started": False, "already": True}
            self._kb_cancel[folder_id] = cancel

        def worker():
            t0 = time.time()
            try:
                self._emit("kb_index_start", {"folder_id": folder_id})

                def cb(stage, i, n, detail):
                    eta = 0
                    if stage == "parse" and i > 0 and n > i:
                        # 逐文件处理（解析 + 嵌入），用平均速率估算剩余
                        eta = int((time.time() - t0) / i * (n - i))
                    self._emit("kb_index_progress",
                               {"folder_id": folder_id, "stage": stage, "i": i, "n": n,
                                "detail": detail, "eta": eta})

                result = indexer.index_folder(folder_id, cb, cancel=cancel)
                self._emit("kb_index_done", {"folder_id": folder_id, "result": result})
            except OllamaNotRunning as e:
                self._emit("kb_index_error", str(e))
            except Exception as e:
                self._emit("kb_index_error", str(e))
            finally:
                with self._kb_index_lock:
                    self._kb_cancel.pop(folder_id, None)

        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}

    def kb_index_cancel(self, folder_id):
        """停止索引：置位后处理完当前文件即退出，已入库的保留。"""
        with self._kb_index_lock:
            ev = self._kb_cancel.get(folder_id)
        if ev is None:
            return {"ok": False, "error": "该文件夹没有正在进行的索引"}
        ev.set()
        return {"ok": True}

    def search(self, query, k=8, scope=None):
        return rag.search(query, k, scope=scope)

    def ask(self, query, history=None, scope=None):
        """RAG 问答（同步执行；生成过程经 fb_event 流式推送）。scope 限定范围，支持 ask_cancel 中止。"""
        def cb(tok):
            self._emit("ask_delta", {"token": tok})

        from backend.ollama_client import CancelToken
        ev = CancelToken()
        self._ask_cancel = ev
        try:
            result = rag.ask(query, stream_cb=cb, history=history, scope=scope, cancel_event=ev)
            self._emit("ask_done", result)
            return result
        except OllamaNotRunning as e:
            return {"error": str(e)}
        except Exception as e:
            return {"error": f"问答失败：{e}"}
        finally:
            if self._ask_cancel is ev:
                self._ask_cancel = None

    def ask_cancel(self):
        """中止正在进行的流式生成（ask / kb_action / kb_ask_attachment）。"""
        ev = self._ask_cancel
        if ev is not None:
            ev.set()
            return {"ok": True}
        return {"ok": False}

    # ---------- 知识库 2.0：工作台 / 专题 / 识海星图 / 影子队列 / Markdown 笔记 ----------

    def kb_tree(self, folder_id=None, collection_id=None, tag_ids=None):
        from backend.knowledge import kb_mind
        return kb_mind.kb_tree(folder_id=folder_id, collection_id=collection_id, tag_ids=tag_ids)

    def kb_file_chunks(self, path):
        from backend.knowledge import kb_mind
        return kb_mind.file_chunks(path)

    def kb_file_outline(self, path):
        from backend.knowledge import parsers
        return {"ok": True, "outline": parsers.extract_outline(path) if path and os.path.isfile(path) else []}

    def kb_index_file(self, path):
        return indexer.index_single_file(path)

    def kb_retry_failed(self, folder_id=None):
        return indexer.retry_failed(folder_id=folder_id)

    def kb_embed_drift(self):
        return indexer.embed_drift_info()

    def kb_collections(self):
        from backend.knowledge import kb_mind
        return {"collections": kb_mind.list_collections()}

    def kb_create_collection(self, name, description="", color="#0a7d54", paths=None):
        from backend.knowledge import kb_mind
        return kb_mind.create_collection(name, description=description, color=color, paths=paths)

    def kb_delete_collection(self, collection_id):
        from backend.knowledge import kb_mind
        return kb_mind.delete_collection(collection_id)

    def kb_set_collection_files(self, collection_id, paths, mode="replace"):
        from backend.knowledge import kb_mind
        return kb_mind.set_collection_files(collection_id, paths, mode=mode)

    def kb_facts(self, topic=None, tier=None, state=None, query=None, limit=500):
        from backend.knowledge import kb_mind
        return {"facts": kb_mind.list_facts(topic=topic, tier=tier, state=state, query=query, limit=limit)}

    def kb_fact_add(self, text, topic="通用", tier="note", quote="", src_path="",
                    locator="", pinned=False, supersede_fid=""):
        from backend.knowledge import kb_mind
        return kb_mind.add_fact(
            text, topic=topic, tier=tier, quote=quote, src_path=src_path,
            locator=locator, pinned=bool(pinned), supersede_fid=supersede_fid,
        )

    def kb_fact_edit(self, fid, new_text, topic=None):
        from backend.knowledge import kb_mind
        return kb_mind.edit_fact(fid, new_text, topic=topic)

    def kb_fact_pin(self, fid, pinned=True):
        from backend.knowledge import kb_mind
        return kb_mind.pin_fact(fid, pinned=bool(pinned))

    def kb_fact_tier(self, fid, tier):
        from backend.knowledge import kb_mind
        return kb_mind.set_fact_tier(fid, tier)

    def kb_fact_invalidate(self, fid):
        from backend.knowledge import kb_mind
        return kb_mind.invalidate_fact(fid)

    def kb_fact_restore(self, fid):
        from backend.knowledge import kb_mind
        return kb_mind.restore_fact(fid)

    def kb_fact_delete(self, fid):
        from backend.knowledge import kb_mind
        return kb_mind.delete_fact_permanently(fid)

    def kb_facts_purge_archived(self):
        from backend.knowledge import kb_mind
        return kb_mind.purge_archived_facts()

    def kb_shadow_list(self, status="pending"):
        from backend.knowledge import kb_mind
        return {"items": kb_mind.list_shadow(status=status)}

    def kb_shadow_approve(self, shadow_id="all"):
        from backend.knowledge import kb_mind
        return kb_mind.approve_shadow(shadow_id)

    def kb_shadow_dismiss(self, shadow_id="all"):
        from backend.knowledge import kb_mind
        return kb_mind.dismiss_shadow(shadow_id)

    def kb_extract_shadow(self, question, answer, sources=None, auto_commit=False):
        from backend.knowledge import kb_mind
        return kb_mind.extract_shadow_from_qa(
            question, answer, sources=sources, auto_commit=bool(auto_commit)
        )

    def kb_extract_from_scope(self, scope=None, limit_docs=10, auto_commit=False):
        from backend.knowledge import kb_mind
        return kb_mind.extract_shadow_from_scope(
            scope=scope, limit_docs=limit_docs, auto_commit=bool(auto_commit)
        )

    def kb_graph(self, scope=None, limit_docs=60):
        from backend.knowledge import kb_mind
        return kb_mind.build_graph(scope=scope, limit_docs=limit_docs)

    def kb_link_add(self, src_id, dst_id, label=""):
        from backend.knowledge import kb_mind
        return kb_mind.add_manual_link(src_id, dst_id, label=label)

    def kb_link_remove(self, src_id, dst_id):
        from backend.knowledge import kb_mind
        return kb_mind.remove_manual_link(src_id, dst_id)

    def kb_overview(self, scope=None):
        from backend.knowledge import kb_mind
        return {
            "ok": True,
            "card": kb_mind.context_card(scope=scope),
            "doctor": kb_mind.doctor(),
            "shadow": kb_mind.list_shadow(status="pending"),
        }

    def kb_related_docs(self, path, limit=8):
        from backend.knowledge import kb_mind
        return kb_mind.related_docs(path, limit=limit)

    def kb_save_note(self, folder_id, rel_name, content):
        from backend.knowledge import kb_mind
        return kb_mind.save_markdown_note(folder_id, rel_name, content)

    def kb_update_note(self, path, content):
        from backend.knowledge import kb_mind
        return kb_mind.update_markdown_file(path, content)

    def kb_export_facts_md(self, folder_id=None):
        from backend.knowledge import kb_mind
        return kb_mind.export_facts_markdown(folder_id=folder_id)

    # ---------- 个人长期记忆（Shihai Memory 双轨） ----------

    def mem_list(self, state="active", query="", topic_prefix=""):
        from backend.knowledge import user_memory
        return {
            "ok": True,
            "enabled": user_memory.is_enabled(),
            "facts": user_memory.list_facts(
                state=state, query=query, topic_prefix=topic_prefix
            ),
        }

    def mem_add(self, text, kind="hard", topic=None, pinned=False):
        from backend.knowledge import user_memory
        return user_memory.add_fact(text, kind=kind, topic=topic, pinned=bool(pinned))

    def mem_edit(self, fid, new_text):
        from backend.knowledge import user_memory
        return user_memory.edit_fact(fid, new_text)

    def mem_pin(self, fid, pinned=True):
        from backend.knowledge import user_memory
        return user_memory.pin_fact(fid, on=bool(pinned))

    def mem_forget(self, fid):
        from backend.knowledge import user_memory
        return user_memory.forget_fact(fid)

    def mem_restore(self, fid):
        from backend.knowledge import user_memory
        return user_memory.restore_fact(fid)

    def mem_forget_all(self):
        from backend.knowledge import user_memory
        return user_memory.forget_all()

    def mem_shadow_list(self):
        from backend.knowledge import user_memory
        return {"ok": True, "items": user_memory.shadow_list()}

    def mem_shadow_approve(self, ids=None):
        from backend.knowledge import user_memory
        return user_memory.shadow_approve(ids=ids)

    def mem_doctor(self):
        from backend.knowledge import user_memory
        return {"ok": True, "doctor": user_memory.doctor()}

    def mem_set_enabled(self, enabled):
        from backend.knowledge import user_memory
        return user_memory.set_enabled(bool(enabled))

    def mem_get_enabled(self):
        from backend.knowledge import user_memory
        return {"ok": True, "enabled": user_memory.is_enabled()}

    def mem_graph(self, state="active"):
        from backend.knowledge import user_memory
        return user_memory.build_graph(state=state)

    def kb_action(self, action, scope=None):
        """多文档结构化研读动作：overview | compare | extract。"""
        from backend.ollama_client import CancelToken
        def cb(tok):
            self._emit("ask_delta", {"token": tok})

        ev = CancelToken()
        self._ask_cancel = ev
        try:
            result = rag.run_action(action, scope=scope, stream_cb=cb, cancel_event=ev)
            self._emit("ask_done", result)
            return result
        except OllamaNotRunning as e:
            return {"error": str(e)}
        except Exception as e:
            return {"error": f"研读动作失败：{e}"}
        finally:
            if self._ask_cancel is ev:
                self._ask_cancel = None

    def kb_ask_attachment(self, prompt, file_path=None, image_b64=None):
        """粘贴截图 / 临时文件直传流式问答。"""
        from backend.ollama_client import CancelToken
        def cb(tok):
            self._emit("ask_delta", {"token": tok})

        ev = CancelToken()
        self._ask_cancel = ev
        try:
            result = rag.ask_attachment(
                prompt, file_path=file_path, image_b64=image_b64,
                stream_cb=cb, cancel_event=ev,
            )
            self._emit("ask_done", result)
            return result
        except OllamaNotRunning as e:
            return {"error": str(e)}
        except Exception as e:
            return {"error": f"附件分析失败：{e}"}
        finally:
            if self._ask_cancel is ev:
                self._ask_cancel = None

    # ---------- Ollama 管理 ----------

    def save_ollama_settings(self, host, chat_model, keep_alive="", preload=None,
                             num_ctx="", ocr_model=None):
        if host:
            db.set_setting("ollama_host", host.rstrip("/"))
        if chat_model:
            db.set_setting("chat_model", chat_model)
        if keep_alive:
            db.set_setting("ollama_keep_alive", keep_alive)
        if preload is not None:
            db.set_setting("ollama_preload", "1" if preload else "0")
        if num_ctx != "":
            # "0" 是合法值（=跟随模型默认不干预），只拒绝非数字
            if str(num_ctx).isdigit():
                db.set_setting("ollama_num_ctx", str(num_ctx))
        # OCR 模型：None = 调用方未带该参数，不动设置；字符串（含空串）整体
        # 覆盖，空 = 关闭（扫描件走系统 OCR 链路）。变更会经 parse_ver()
        # 触发旧扫描件下轮索引自动重解析
        if ocr_model is not None:
            db.set_setting("ocr_model", str(ocr_model).strip())
        try:
            from backend.knowledge import user_memory
            user_memory.on_model_changed()
        except Exception:
            pass
        return {"ok": True}

    # ---------- Rerank（检索结果精排，可选增强） ----------

    # ---------- 本地轻量图文搜索（Chinese-CLIP ONNX，0 GPU） ----------

    def clip_img_status(self):
        from backend.knowledge import clip_img
        st = clip_img.status()
        st["indexing"] = dict(self._clip_idx_prog)
        return st

    def clip_img_toggle(self, enabled):
        from backend.knowledge import clip_img
        clip_img.set_enabled(bool(enabled))
        return self.clip_img_status()

    def clip_img_download(self):
        from backend.knowledge import clip_img
        return clip_img.start_download()

    def clip_img_delete(self):
        from backend.knowledge import clip_img
        self._clip_idx_stop.set()
        clip_img.delete_model()
        return self.clip_img_status()

    def clip_img_index_now(self):
        """后台用 Chinese-CLIP 批量编码精选目录内的图片画面（CPU 推理，零 GPU）。
        pending_images 查询也放在后台线程执行，确保前端点击按钮 <5ms 立即响应。"""
        from backend.knowledge import clip_img
        if self._clip_idx_running:
            return {"ok": True, "already": True}
        if not clip_img.active():
            return {"ok": False, "error": "请先下载并启用本地轻量搜图模型"}
        self._clip_idx_stop.clear()
        self._clip_idx_running = True
        self._clip_idx_prog = {"running": True, "i": 0, "n": 0, "name": "正在统计待扫描图片…"}

        def _worker():
            self._lower_thread_priority()
            try:
                paths = clip_img.pending_images(limit=50000)
                if not paths:
                    self._emit("clip_img_done", {"indexed": 0, "done": True})
                    return
                self._clip_idx_prog = {"running": True, "i": 0, "n": len(paths), "name": ""}
                self._emit("clip_img_progress", {"i": 0, "n": len(paths), "name": ""})

                def _cb(i, n, name):
                    self._clip_idx_prog = {"running": True, "i": i, "n": n, "name": name}
                    self._emit("clip_img_progress", {"i": i, "n": n, "name": name})

                # 用户主动点击「扫描图片画面」：立即全速批量编码（respect_idle=False, with_ocr=False），
                # 绝不因「仅空闲时索引」动一下鼠标就静默停等 120s，也不被 WinOCR 拖慢 10~30×
                res = clip_img.index_images(
                    paths, progress_cb=_cb, cancel=self._clip_idx_stop,
                    skip_noisy=True, respect_idle=False, with_ocr=False, batch_size=8,
                )
                self._emit("clip_img_done", res)
            except Exception as e:
                self._emit("clip_img_done", {"error": str(e)})
            finally:
                self._clip_idx_running = False
                self._clip_idx_prog = {"running": False, "i": 0, "n": 0, "name": ""}

        t = threading.Thread(target=_worker, daemon=True, name="fb-clip-index")
        self._clip_idx_thread = t
        t.start()
        return {"ok": True, "started": True}

    def clip_img_stop(self):
        self._clip_idx_stop.set()
        return {"ok": True}

    def search_visual_images(self, query, disabled_chips=None, limit=8):
        """极速本地自然语言搜图片画面（纯 Chinese-CLIP ONNX，~20ms，不走 Ollama）。"""
        from backend import nlquery
        from backend.knowledge import clip_img
        raw = (query or "").strip()
        if not raw or not clip_img.active():
            return {"items": [], "active": clip_img.active()}
        parsed = nlquery.parse_natural_query(raw, disabled_chips=disabled_chips)
        clean_q = (parsed["text"] or "").strip()
        if not clean_q:
            return {"items": [], "active": True}
        filters = parsed["filters"]
        has_f = nlquery.has_active_filters(filters)
        hits = clip_img.search_images(clean_q, k=int(limit) * 2 if has_f else int(limit))
        if has_f and hits:
            hits = self._filter_results_by_meta(hits, filters)
        return {"items": hits[:int(limit)], "active": True}

    def rerank_status(self):
        from backend.knowledge import reranker
        return reranker.status()

    def set_rerank_enabled(self, enabled):
        from backend.knowledge import reranker
        reranker.set_enabled(bool(enabled))
        return reranker.status()

    def rerank_download(self):
        from backend.knowledge import reranker
        return reranker.start_download()

    def rerank_delete(self):
        from backend.knowledge import reranker
        return reranker.delete_model()

    def recommend_model(self):
        """自动探测本机配置（内存/显存），推荐本地 Ollama 模型；同时返回云端各服务商推荐模型。"""
        from backend import model_rec
        cfg = model_rec.detect_config()
        local = model_rec.recommend_local(cfg["ram_gb"], cfg["vram_gb"])
        return {
            "local": local,
            "config": cfg,
            "cloud": model_rec.CLOUD_RECOMMEND,
            # 兼容旧字段
            "model": local["model"],
            "ram_gb": cfg["ram_gb"],
        }

    def pull_model(self, model):
        """拉取模型（后台线程，进度走事件）。"""
        def worker():
            client = OllamaClient()
            try:
                if not client.status()["running"]:
                    self._emit("pull_error", "Ollama 未运行，请先安装并启动 Ollama")
                    return
                self._emit("pull_start", {"model": model})

                def cb(done, total, status):
                    pct = round(done * 100 / total, 1) if total else 0
                    self._emit("pull_progress",
                               {"model": model, "done": done, "total": total,
                                "pct": pct, "status": status})

                client.pull(model, cb)
                self._emit("pull_done", {"model": model})
            except Exception as e:
                self._emit("pull_error", f"{model}: {e}")

        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}

    # ---------- 规则与设置 ----------

    def get_rules(self):
        return rules_mod.all_rules()

    def add_rule(self, pattern, category, sub=""):
        db.add_rule(pattern, category, sub)
        return {"ok": True}

    def delete_rule(self, pattern):
        """删除用户自定义规则（按 pattern 匹配）。"""
        for r in db.get_rules():
            if r["pattern"] == pattern.lstrip(".").lower():
                db.delete_rule(r["id"])
        return {"ok": True}

    def set_images_by_year(self, enabled):
        db.set_setting("images_by_year", "1" if enabled else "0")
        return {"ok": True}

    # ---------- 文件总索引（Everything 式，只读） ----------

    def _filter_results_by_meta(self, items, filters):
        """将自然语言解析出的时间/大小/格式/目录条件下推过滤正文/向量/图片结果。"""
        from backend import nlquery
        if not items or not nlquery.has_active_filters(filters):
            return items
        # contentindex / rag 返回路径键为 file_path，fileindex / clip 返回 path，统一兼容
        paths = list({
            (it.get("file_path") or it.get("path"))
            for it in items
            if (it.get("file_path") or it.get("path"))
        })
        meta_map = {}
        if paths:
            marks = ",".join("?" * len(paths))
            conn = db.get_conn()
            try:
                rows = conn.execute(
                    "SELECT path, ext, category, size, mtime, photo_time "
                    f"FROM file_index WHERE path IN ({marks})",
                    paths,
                ).fetchall()
                meta_map = {r["path"]: dict(r) for r in rows}
            finally:
                conn.close()
        out = []
        for it in items:
            p = it.get("file_path") or it.get("path") or ""
            meta = meta_map.get(p) or {"path": p}
            if nlquery.matches_filters(meta, filters):
                out.append(it)
        return out

    def global_search(self, query, disabled_chips=None):
        """全局搜索：自然语言解析后四路下推（文件名 + 正文 FTS + 知识库向量 + 图片 OCR/描述）。"""
        from backend import nlquery
        parsed = nlquery.parse_natural_query(query, disabled_chips=disabled_chips)
        clean_q = (parsed["text"] or "").strip()
        filters = parsed["filters"]
        has_f = nlquery.has_active_filters(filters)

        filename = fileindex.search(query=query, limit=200, disabled_chips=disabled_chips)
        q_for_content = clean_q or (query or "").strip()
        fulltext = contentindex.search(
            q_for_content, limit=24 if has_f else 8
        ) if q_for_content else {"results": []}
        content = rag.search(
            q_for_content, k=16 if has_f else 6
        ) if q_for_content else {"mode": "vector", "results": [], "images": []}

        ft_res = self._filter_results_by_meta(fulltext.get("results", []), filters)[:8]
        kb_res = self._filter_results_by_meta(content.get("results", []), filters)[:6]
        rag_imgs = self._filter_results_by_meta(content.get("images", []), filters)
        clip_imgs = []
        if clean_q:
            try:
                from backend.knowledge import clip_img
                if clip_img.active():
                    clip_imgs = self._filter_results_by_meta(
                        clip_img.search_images(clean_q, k=12 if has_f else 6), filters
                    )
            except Exception:
                clip_imgs = []
        # 合并图片结果：Chinese-CLIP 画面匹配优先，按路径去重
        img_res = []
        seen_img = set()
        for it in clip_imgs + rag_imgs:
            p = it.get("file_path") or it.get("path") or ""
            if p and p not in seen_img:
                seen_img.add(p)
                img_res.append(it)
            if len(img_res) >= 8:
                break

        merged = rag.rrf_merge_by_file([ft_res, kb_res])
        return {"query": query,
                "parsed_text": clean_q,
                "parsed_chips": parsed["chips"],
                "filename": filename,
                "content": {"mode": "keyword" if ft_res else content.get("mode"),
                            "results": merged,
                            "images": img_res,
                            "fulltext_reason": fulltext.get("reason") or ""}}

    def ai_parse_query(self, query):
        """复杂长句可选 LLM 深度拆解兜底（仅用户主动触发，支持本地模型与云端 API）。"""
        from backend import nlquery
        import json as _json
        import re as _re
        raw = (query or "").strip()
        local = nlquery.parse_natural_query(raw)
        if not raw:
            return {"ok": False, "error": "搜索词为空", "fallback": local}
        try:
            from backend import llm as llm_mod
            if not llm_mod.chat_available():
                return {"ok": False, "error": "未配置对话模型，已使用本地解析", "fallback": local}
            client = llm_mod.get_chat_client()
            prompt = (
                "你是文件搜索意图解析器。把用户的一句中文/英文搜文件描述转成严格 JSON（不要输出其他文字）：\n"
                '{"keywords":"核心文件名或内容关键词(空格分隔)","exts":["pdf"],'
                '"category":"图片|视频|音频|文档|压缩包|代码|空字符串",'
                '"min_size_mb":null,"max_size_mb":null,"days":null,"path_sub":""}\n'
                "规则：未提及的字段填 null 或空字符串/空数组；days 为最近天数整数。\n"
                f"用户输入：{raw}"
            )
            reply = client.chat([{"role": "user", "content": prompt}])
            m = _re.search(r"\{[\s\S]*\}", reply or "")
            if not m:
                return {"ok": False, "error": "模型未返回有效结构", "fallback": local}
            data = _json.loads(m.group(0))
            parts = []
            exts = [str(e).lower().lstrip(".") for e in (data.get("exts") or []) if e]
            if exts:
                parts.append(f"ext:{','.join(exts)}")
            cat = (data.get("category") or "").strip()
            if cat and not exts:
                parts.append(f"cat:{cat}")
            if data.get("min_size_mb"):
                parts.append(f"size:>{data['min_size_mb']}mb")
            if data.get("max_size_mb"):
                parts.append(f"size:<{data['max_size_mb']}mb")
            days = data.get("days")
            if isinstance(days, (int, float)) and days > 0:
                if days <= 1:
                    parts.append("dm:today")
                elif days <= 7:
                    parts.append("dm:week")
                elif days <= 31:
                    parts.append("dm:month")
                else:
                    parts.append("dm:year")
            psub = (data.get("path_sub") or "").strip()
            if psub:
                parts.append(f'path:"{psub}"' if " " in psub else f"path:{psub}")
            kw = (data.get("keywords") or "").strip()
            if kw:
                parts.append(kw)
            suggested = " ".join(parts).strip() or raw
            parsed_ai = nlquery.parse_natural_query(suggested)
            return {"ok": True, "suggested_query": suggested,
                    "parsed": parsed_ai, "raw_json": data}
        except Exception as e:
            return {"ok": False, "error": str(e), "fallback": local}

    def browse_files(self, query=None, category=None, is_image=None, offset=0, limit=200,
                     sort_by="mtime", sort_order="desc", tag_ids=None,
                     mtime_from=None, mtime_to=None, disabled_chips=None):
        """分页浏览文件总索引。mtime_from/to 为修改时间区间（epoch 秒，左闭右开）。"""
        try:
            return fileindex.search(query=query or None, category=category or None,
                                    is_image=is_image or None, offset=offset, limit=limit,
                                    sort_by=sort_by, sort_order=sort_order, tag_ids=tag_ids,
                                    mtime_from=mtime_from, mtime_to=mtime_to,
                                    disabled_chips=disabled_chips)
        except Exception as e:
            # 临时状态（如 FTS 触发器异常）返回空结果，不弹错
            print(f"browse_files fallback: {e}")
            return {"items": [], "total": 0, "parsed_chips": [], "parsed_text": ""}

    def export_csv(self, query=None, category=None, sort_by="mtime", sort_order="desc"):
        """当前筛选结果导出 CSV（utf-8-sig BOM，Excel 直接打开不乱码）。"""
        import csv as _csv
        import io as _io
        try:
            r = fileindex.search(query=query or None, category=category or None,
                                 limit=100000, sort_by=sort_by, sort_order=sort_order)
        except Exception:
            r = {"items": []}
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["路径", "文件名", "扩展名", "类别", "大小(B)", "修改时间", "标签"])
        for it in r["items"]:
            ts = ""
            try:
                if it.get("mtime"):
                    ts = time.strftime("%Y-%m-%d %H:%M",
                                       time.localtime(it["mtime"]))
            except Exception:
                ts = ""
            w.writerow([it.get("path", ""), it.get("name", ""), it.get("ext", ""),
                        it.get("category", ""), it.get("size", 0), ts,
                        (it.get("tags") or "") or ""])
        return {"csv": "\ufeff" + buf.getvalue(), "count": len(r["items"])}

    def watch_roots(self):
        return {"roots": fileindex.list_roots(only_enabled=False)}

    # ---------- AI 语义层「精准圈地」作用域 ----------

    def get_ai_scope(self):
        """获取 AI 语义层精选目录配置、待处理文档/图片数与预计耗时。"""
        from backend import ai_scope
        return ai_scope.scope_overview()

    def set_ai_scope(self, dirs):
        """保存 AI 语义层精选目录列表（仅影响正文/图片语义范围，不自动向知识库塞目录）。"""
        from backend import ai_scope
        ai_scope.set_scope_dirs(dirs)
        return ai_scope.scope_overview()

    def reset_ai_scope(self):
        """恢复默认 AI 语义精选范围（不自动向知识库塞目录）。"""
        from backend import ai_scope
        ai_scope.set_scope_dirs(None)
        return ai_scope.scope_overview()

    def pick_ai_scope_dir(self):
        """弹出文件夹选择框并追加到 AI 语义层精选目录（不自动向知识库塞目录）。"""
        folder = self.pick_folder()
        if not folder:
            return {"cancelled": True}
        from backend import ai_scope
        cur = ai_scope.get_scope_dirs()
        cur.append(folder)
        ai_scope.set_scope_dirs(cur)
        return {"cancelled": False, "overview": ai_scope.scope_overview()}

    # ---------- 目录树 + 搜索历史 ----------

    def _dir_tree_skeleton(self):
        """毫秒级盘符骨架（仅首次升级冷启动且内存索引仍在加载时兜底返回，绝不白屏转圈）。"""
        conn = db.get_conn()
        try:
            roots = [r["path"] for r in conn.execute(
                "SELECT path FROM watch_roots WHERE enabled=1").fetchall()]
        finally:
            conn.close()
        drives = sorted({
            os.path.splitdrive(os.path.abspath(r))[0].upper()
            for r in roots if len(r) >= 2 and r[1] == ":" and r[0].isalpha()
        })
        return {
            "tree": [
                {"name": drv, "path": drv, "files": 0, "size": 0,
                 "children": [], "has_children": True}
                for drv in drives
            ],
            "pending": True,
        }

    def dir_tree(self):
        """按父目录聚合生成目录树（每目录含递归累加文件数与占用大小）。

        性能保证（百万级机械盘零卡死）：
        1. 命中 120s 内存缓存 → <1ms 返回；
        2. 内存索引 mem_index 已就绪 → 直接从内存聚合（~100ms，零磁盘 IO），并持久化轻量快照；
        3. mem_index 仍在后台加载 → 优先秒回上次持久化快照（<5ms），无快照时秒回盘符骨架
           (pending=True)，绝不再起第二条全表 SQL 扫描互抢磁盘；加载完成后经 dir_tree_ready 自动推送。
        4. 首屏仅下发前 3 层（每层按文件数保留 Top 60 再自然排序，JSON ~80KB），更深目录通过
           dir_tree_children(parent_path) 毫秒懒加载，彻底消除几十 MB JSON 拖死 WebView2 IPC。
        """
        import json as _json
        import re as _re
        import time as _t
        from backend.memindex import mem_index

        cache = self._dir_tree_cache
        now = _t.time()
        if cache[1] and now - cache[0] < 120:
            return cache[2]
        if cache[1]:
            if mem_index.is_ready():
                with self._swr_lock:
                    if "dir_tree" in self._swr_running:
                        return cache[2]
                    self._swr_running.add("dir_tree")

                def recompute():
                    try:
                        self._on_memindex_ready()
                    finally:
                        with self._swr_lock:
                            self._swr_running.discard("dir_tree")

                threading.Thread(target=recompute, daemon=True, name="fb-swr-dirtree").start()
            return cache[2]

        # 内存索引未就绪时：优先秒回上次持久化快照，其次秒回盘符骨架，绝不并发全表扫大库
        if not mem_index.is_ready():
            try:
                snap_raw = db.get_setting("dir_tree_snapshot_v2", "")
                if snap_raw:
                    snap_tree = _json.loads(snap_raw)
                    if isinstance(snap_tree, list) and snap_tree:
                        return {"tree": snap_tree, "stale": True,
                                "pending": mem_index.is_loading()}
            except Exception:
                pass
            if mem_index.is_loading():
                return self._dir_tree_skeleton()

        result = self._dir_tree_compute(_re)
        if result.get("tree"):
            cache[0] = now
            cache[1] = True
            cache[2] = result
            try:
                db.set_setting(
                    "dir_tree_snapshot_v2",
                    _json.dumps(result["tree"], ensure_ascii=False, separators=(",", ":")),
                )
            except Exception:
                pass
        return result

    def dir_tree_children(self, parent_path):
        """懒加载任意深层目录的直接子目录（<1ms 内存查表；冷启动未就绪时走 path 索引兜底）。"""
        import re as _re
        if not parent_path:
            return {"children": []}
        key = os.path.normcase(str(parent_path).strip().rstrip("\\/"))
        cmap = getattr(self, "_dir_tree_children_map", None) or {}
        if key in cmap:
            return {"children": cmap[key]}
        from backend.memindex import mem_index
        if mem_index.is_ready():
            self._dir_tree_compute(_re)
            cmap = getattr(self, "_dir_tree_children_map", None) or {}
            return {"children": cmap.get(key, [])}
        # 尚未建好内存表时（刚打开使用快照），用 path 范围索引秒查该目录直接子目录
        try:
            from backend import ai_scope
            base = str(parent_path).strip().rstrip("\\/")
            d_clause, d_params = ai_scope.sql_dir_clause("path", base + "\\")
            plen = len(base) + 1
            conn = db.get_conn()
            try:
                rows = conn.execute(
                    f"SELECT path, size FROM file_index WHERE {d_clause} LIMIT 50000",
                    d_params,
                )
                sub_agg = {}
                sub_has_grand = set()
                for r in rows:
                    rel = r["path"][plen:]
                    pos = rel.find("\\")
                    if pos <= 0:
                        continue
                    cname = rel[:pos]
                    ck = cname.lower()
                    e = sub_agg.get(ck)
                    sz = int(r["size"] or 0)
                    if e is None:
                        sub_agg[ck] = [cname, 1, sz]
                    else:
                        e[1] += 1
                        e[2] += sz
                    if rel.find("\\", pos + 1) > 0:
                        sub_has_grand.add(ck)
            finally:
                conn.close()
            items = [
                {"name": v[0], "path": f"{base}\\{v[0]}", "files": v[1], "size": v[2],
                 "children": [], "has_children": ck in sub_has_grand}
                for ck, v in sub_agg.items()
            ]
            items.sort(key=lambda x: (-x["files"], x["name"].lower()))
            items = items[:120]
            items.sort(key=lambda x: x["name"].lower())
            return {"children": items}
        except Exception:
            return {"children": []}

    def _dir_tree_compute(self, _re=None, max_depth=3, per_level=60):
        import re as _re_mod
        _re = _re or _re_mod
        from backend.memindex import mem_index

        dirs = mem_index.dir_stats() if mem_index.is_ready() else None
        conn = db.get_conn()
        try:
            watch_roots = [r["path"] for r in conn.execute(
                "SELECT path FROM watch_roots WHERE enabled=1").fetchall()]
            if dirs is None:
                # 仅在未启用后台 mem_index 加载时回退 SQLite 顺序扫描
                cur = conn.execute("SELECT path, size FROM file_index")
                dirs = {}
                for r in cur:
                    path = r["path"] or ""
                    if len(path) < 3 or path[1] != ":" or not path[0].isalpha():
                        continue
                    idx = path.rfind("\\")
                    d = path[:idx] if idx > 2 else path[:3]
                    e = dirs.get(d)
                    sz = int(r["size"] or 0)
                    if e is None:
                        dirs[d] = {"files": 1, "size": sz}
                    else:
                        e["files"] += 1
                        e["size"] += sz
        finally:
            conn.close()

        # 把 enabled 盘符根也作为 0 文件节点入树，保证所有监控盘符可见
        norm_dirs = {}
        for d, e in dirs.items():
            clean = d.rstrip("\\/")
            if not clean:
                continue
            prev = norm_dirs.get(clean)
            if prev is None:
                norm_dirs[clean] = [int(e["files"]), int(e["size"])]
            else:
                prev[0] += int(e["files"])
                prev[1] += int(e["size"])
        for root in watch_roots:
            drv = os.path.splitdrive(os.path.normpath(root))[0]
            if drv and drv not in norm_dirs:
                parts = [p for p in root.replace("\\", "/").split("/") if p]
                if len(parts) == 1:
                    norm_dirs[drv] = [0, 0]

        nodes = {}
        for d, (fc, sc) in norm_dirs.items():
            parts = [p for p in d.replace("\\", "/").split("/") if p]
            cur = nodes
            node_ref = None
            for i, p in enumerate(parts):
                full = "\\".join(parts[:i + 1])
                entry = cur.get(p)
                if entry is None:
                    entry = {"_dir": full, "_files": 0, "_size": 0, "_children": {}}
                    cur[p] = entry
                node_ref = entry
                cur = entry["_children"]
            if node_ref is not None:
                node_ref["_files"] += fc
                node_ref["_size"] += sc

        _num_re = _re.compile(r"(\d+)")

        def _nat_key(name):
            return [int(tok) if tok.isdigit() else tok.lower()
                    for tok in _num_re.split(name or "")]

        children_map = {}

        def _aggregate_and_build(container, depth):
            items = []
            for name, sub in container.items():
                full = sub["_dir"]
                sub_children_dict = sub["_children"]
                child_items = _aggregate_and_build(sub_children_dict, depth + 1) if sub_children_dict else []
                total_files = sub["_files"] + sum(c[0] for c in child_items)
                total_size = sub["_size"] + sum(c[1] for c in child_items)
                has_kids = bool(child_items)

                if has_kids:
                    # 保留文件数最多的前 150 个直接子目录供任意深度懒加载，再做自然排序
                    kept_all = child_items
                    if len(kept_all) > 150:
                        kept_all = sorted(kept_all, key=lambda x: -x[0])[:150]
                    kept_all = sorted(kept_all, key=lambda x: _nat_key(x[2]["name"]))
                    children_map[os.path.normcase(full)] = [
                        {
                            "name": c[2]["name"],
                            "path": c[2]["path"],
                            "files": c[0],
                            "size": c[1],
                            "children": [],
                            "has_children": c[2]["has_children"],
                        }
                        for c in kept_all
                    ]

                if depth < max_depth:
                    shown_kids = child_items
                    if len(shown_kids) > per_level:
                        shown_kids = sorted(shown_kids, key=lambda x: -x[0])[:per_level]
                    shown_kids = sorted(shown_kids, key=lambda x: _nat_key(x[2]["name"]))
                    node_obj = {
                        "name": name,
                        "path": full,
                        "files": total_files,
                        "size": total_size,
                        "children": [c[2] for c in shown_kids] if depth + 1 < max_depth else [],
                        "has_children": has_kids,
                    }
                else:
                    node_obj = {
                        "name": name,
                        "path": full,
                        "files": total_files,
                        "size": total_size,
                        "children": [],
                        "has_children": has_kids,
                    }
                items.append((total_files, total_size, node_obj))
            return items

        top_items = _aggregate_and_build(nodes, 0)
        top_items.sort(key=lambda x: _nat_key(x[2]["name"]))
        self._dir_tree_children_map = children_map
        return {"tree": [x[2] for x in top_items]}

    def save_search_history(self, q):
        """记录搜索历史（最近 20 条去重）。"""
        q = (q or "").strip()
        if not q or len(q) > 100:
            return {"ok": True}
        import json as _json
        try:
            hist = _json.loads(db.get_setting("search_history", "[]") or "[]")
        except Exception:
            hist = []
        if q in hist:
            hist.remove(q)
        hist.insert(0, q)
        db.set_setting("search_history", _json.dumps(hist[:20]))
        return {"ok": True}

    def search_history(self):
        """最近搜索词（新→旧）。"""
        import json as _json
        try:
            hist = _json.loads(db.get_setting("search_history", "[]") or "[]")
        except Exception:
            hist = []
        return {"history": hist}

    def delete_search_history(self, q):
        """删除单条搜索历史。"""
        import json as _json
        q = (q or "").strip()
        try:
            hist = _json.loads(db.get_setting("search_history", "[]") or "[]")
        except Exception:
            hist = []
        hist = [x for x in hist if x != q]
        db.set_setting("search_history", _json.dumps(hist))
        return {"ok": True, "history": hist}

    def clear_search_history(self):
        """清空全部搜索历史。"""
        db.set_setting("search_history", "[]")
        return {"ok": True, "history": []}

    # ---------- 保存的智能筛选 ----------

    def list_saved_searches(self):
        """保存的搜索筛选（名称 + 查询语句，存 settings）。"""
        import json as _json
        try:
            items = _json.loads(db.get_setting("saved_searches", "[]") or "[]")
        except Exception:
            items = []
        return {"items": items}

    def save_search(self, name, query):
        import json as _json
        name = (name or "").strip()[:30]
        query = (query or "").strip()
        if not name or not query:
            return {"ok": False, "error": "名称和搜索条件不能为空"}
        try:
            items = _json.loads(db.get_setting("saved_searches", "[]") or "[]")
        except Exception:
            items = []
        items = [x for x in items if x.get("name") != name]  # 同名覆盖
        items.insert(0, {"name": name, "query": query})
        db.set_setting("saved_searches", _json.dumps(items[:20], ensure_ascii=False))
        return {"ok": True}

    def delete_saved_search(self, name):
        import json as _json
        try:
            items = _json.loads(db.get_setting("saved_searches", "[]") or "[]")
        except Exception:
            items = []
        items = [x for x in items if x.get("name") != name]
        db.set_setting("saved_searches", _json.dumps(items, ensure_ascii=False))
        return {"ok": True}

    # ---------- 空文件夹清理 ----------

    def list_empty_dirs(self, root=None):
        """列出监控根目录下所有空目录（跳过内置排除目录）。"""
        roots = [root] if root else [r["path"] for r in fileindex.list_roots(only_enabled=True)]
        found = []
        for base in roots:
            if not base or not os.path.isdir(base):
                continue
            for dp, dns, fns in os.walk(base):
                parts = set(p.lower() for p in dp.split(os.sep))
                if parts & scanner.SKIP_DIRS:
                    continue
                if not dns and not fns:
                    found.append(dp)
        found.sort()
        return {"dirs": found}

    def trash_empty_dirs(self, paths):
        """把空目录送入系统回收站（仅接受真实存在的空目录，可恢复）。"""
        from backend import trash
        batch_id = db.new_batch_id()
        results = []
        for p in paths:
            try:
                if os.path.isdir(p) and not os.listdir(p):
                    trash.send_to_recycle_bin(p)
                    db.log_operation(batch_id, "trash", p, "回收站(空目录)")
                    results.append({"path": p, "ok": True})
                else:
                    results.append({"path": p, "ok": False, "error": "目录不存在或非空"})
            except Exception as e:
                results.append({"path": p, "ok": False, "error": str(e)})
        return {"batch_id": batch_id, "results": results}

    def add_watch_root(self, path):
        r = fileindex.add_root(path)
        if r.get("ok"):
            self.rescan_library()
        return r

    def remove_watch_root(self, root_id):
        fileindex.remove_root(root_id)
        if self.watch_engine:
            self.watch_engine.start()  # 重启观察者应用新根目录
        return {"ok": True}

    def is_image_file(self, path):
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        return ext in fileindex.IMAGE_EXTS

    # ---------- 模型管理（含删除权） ----------

    def delete_model(self, model):
        """删除本地 Ollama 模型，释放磁盘空间。"""
        client = OllamaClient()
        if not client.status()["running"]:
            return {"ok": False, "error": "Ollama 未运行"}
        result = client.delete_model(model)
        return result

    def list_models_detail(self):
        """带大小/时间的模型列表（设置页模型管理）。"""
        client = OllamaClient()
        st = client.status()
        models = []
        for name in st["models"]:
            info = st.get("model_info", {}).get(name, {})
            models.append({
                "name": name,
                "size": info.get("size", 0),
                "modified": info.get("modified", ""),
                "is_chat": name == st["chat_model"],
                "is_embed": name.startswith("bge") or "embed" in name,
                "is_vl": name.startswith("qwen2.5vl") or "vl" in name.split(":")[0],
            })
        return {"models": models, "running": st["running"],
                "chat_model": st["chat_model"]}

    # ---------- 功能开关 ----------

    def set_auto_kb(self, enabled):
        """自动知识库增量监控开关：仅对用户已手动添加的知识源生效，绝不自动塞入系统目录。"""
        db.set_setting("auto_kb", "1" if enabled else "0")
        if enabled:
            self.index_all_auto_folders()
        return {"ok": True}

    def set_auto_start_ollama(self, enabled):
        """启动时自动拉起 ollama serve（Ollama 没在运行时），默认开。"""
        db.set_setting("auto_start_ollama", "1" if enabled else "0")
        return {"ok": True}

    def set_stop_ollama_on_exit(self, enabled):
        """退出应用时是否结束由应用拉起的 ollama serve，默认开。"""
        db.set_setting("stop_ollama_on_exit", "1" if enabled else "0")
        return {"ok": True}

    def set_ollama_models_dir(self, path):
        """设置 Ollama 模型目录（空 = 跟随 Ollama 默认位置）。

        只对「应用自己拉起」的 serve 生效：改完立刻重启它，让它带新的
        OLLAMA_MODELS 起来。用户手动开的 Ollama 不在管辖内（官方托盘更是碰都不碰），
        那种情况只能保存设置，前端如实提示用户去那边配。
        """
        path = (path or "").strip()
        if path:
            try:
                os.makedirs(path, exist_ok=True)
            except Exception as e:
                return {"ok": False, "error": f"这个目录用不了：{e}"}
        db.set_setting("ollama_models_dir", path)
        return {"ok": True, "path": path, "restarted": self._restart_ollama()}

    def onnx_models_dir_status(self):
        """返回统一 ONNX 模型目录、Ollama 模型目录及旧目录遗留模型状态。"""
        from backend.knowledge import model_paths
        return model_paths.onnx_models_dir_status()

    def set_onnx_models_dir(self, path="", migrate=True):
        """设置统一 ONNX 模型目录（空串 = 自动跟随 Ollama 模型目录），可选无损搬迁已有模型。"""
        from backend.knowledge import model_paths
        return model_paths.set_onnx_models_dir(path, migrate=bool(migrate))

    def shutdown_ollama(self):
        """退出收尾：只回收「应用自己拉起」的 serve，用户手动开的 Ollama 不动。
        Ollama 用 llama-server.exe 跑模型，子进程不会随父进程退出，必须 taskkill /T。"""
        try:
            if db.get_setting("stop_ollama_on_exit", "1") != "1":
                return
            pid = getattr(self, "_ollama_pid", None)
            if not pid:
                proc = getattr(self, "_ollama_proc", None)
                pid = proc.pid if proc is not None and proc.poll() is None else None
            if not pid:
                return
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               creationflags=0x08000000, timeout=6,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                proc.terminate()
        except Exception:
            pass

    def set_img_semantic(self, enabled):
        """图片语义搜索开关。支持 VL 视觉模型或 Windows 系统 OCR 兜底。"""
        from backend import llm as llm_mod
        from backend.knowledge import winocr as _winocr
        db.set_setting("img_semantic", "1" if enabled else "0")
        if enabled:
            vl_ok = bool(llm_mod.chat_available() and imgsearch.vl_ready())
            ocr_ok = bool(_winocr.available())
            if vl_ok or ocr_ok:
                self.describe_backlog()
            return {"ok": True, "model_ready": vl_ok, "winocr_ready": ocr_ok,
                    "vl_model": imgsearch.vl_model()}
        return {"ok": True}

    def img_semantic_status(self):
        from backend.knowledge import winocr as _winocr
        ready = imgsearch.vl_ready()
        return {"enabled": self._img_semantic_enabled(),
                "vl_model": imgsearch.vl_model(),
                "model_ready": ready,
                "winocr_ready": _winocr.available(),
                "described": db.img_index_stats(),
                "pending": len(imgsearch.pending_images(limit=100000, include_ocr_only=ready))}

    # ---------- 开机自启 ----------

    _RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    _RUN_NAME = "FileButler"

    def _exe_path(self):
        if getattr(sys, "frozen", False):
            return os.path.abspath(sys.executable)
        return os.path.abspath(sys.argv[0])

    def autostart_status(self):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY) as k:
                val, _ = winreg.QueryValueEx(k, self._RUN_NAME)
                return {"enabled": True, "target": val}
        except OSError:
            return {"enabled": False, "target": None}

    # ---------- 数据目录管理 ----------

    def data_dir_status(self):
        """当前数据目录、大小、是否默认位置。"""
        cur = db.get_data_dir()
        size = 0
        for root, _, names in os.walk(cur):
            for n in names:
                try:
                    size += os.path.getsize(os.path.join(root, n))
                except OSError:
                    pass
        # 当前库空着、别处却有一个装着数据的 filebutler.db → 极可能是数据目录指针
        # 丢了（迁移半途、或指针文件被删）。用户只会看到"库空了"，所以主动找出来提示。
        # 扫描是有界的（见 db.find_data_dirs），且只在库确实为空时才跑。
        try:
            conn = db.get_conn()
            try:
                n_index = conn.execute("SELECT COUNT(*) c FROM file_index").fetchone()["c"]
            finally:
                conn.close()
        except Exception:
            n_index = -1
        alts = (db.find_data_dirs(fileindex.enumerate_drives(), exclude=db.DB_PATH)
                if n_index == 0 else [])
        return {"current": cur, "default_dir": db.DEFAULT_DIR,
                "is_default": os.path.normcase(cur) == os.path.normcase(db.DEFAULT_DIR),
                "total_size": size, "db_path": db.DB_PATH,
                "pointer_issue": db.pointer_issue(),
                "n_indexed": n_index, "alternatives": alts}
    def open_data_dir(self):
        os.startfile(db.get_data_dir())
        return {"ok": True}

    def switch_data_dir(self, new_dir, overwrite=False, mode="copy"):
        """搬迁数据库与缓存到新目录，需重启生效。
        mode=copy：旧目录数据保留作为备份（默认，安全）。
        mode=move：搬迁成功并重启后自动删除旧目录，不占双份空间。
        （删除放到下次启动执行：本进程还握着旧库文件句柄，立即删必失败）"""
        try:
            # 停掉 watcher / 全量扫描 / 内容索引，复制期间不能有任何写库
            self._stop_background_writers()
            result = db.switch_data_dir(
                new_dir, overwrite=overwrite, mode=mode,
                on_status=lambda m: self._emit("data_switch_status", m))
            if not result.get("ok"):
                self._restart_watch_engine()  # 失败要把监控恢复，否则索引静默停摆
            if result.get("ok"):
                result["need_restart"] = True
                result["mode"] = mode
            return result
        except Exception as e:
            self._restart_watch_engine()
            return {"ok": False, "error": str(e)}

    def reset_data_dir(self, overwrite=False):
        """恢复默认数据目录（若默认位置仍有数据文件）。"""
        default = db.DEFAULT_DIR
        if db.pointer_issue():
            # 指针指向的目录已经没了：应用实际已在用默认位置，删掉失效指针即可，
            # 不能走下面的搬迁分支（会报「新目录与当前目录相同」）
            db.set_data_dir(None)
            db._apply_data_dir()
            return {"ok": True}
        if db.get_data_dir() != default:
            # 默认目录若残留旧库，直接换指针即可；否则先搬回去
            if os.path.exists(os.path.join(default, "filebutler.db")):
                db.set_data_dir(None)
                db._apply_data_dir()
                return {"ok": True, "need_restart": True}
            return self.switch_data_dir(default, overwrite=overwrite)
        return {"ok": True}

    def restart_app(self):
        """重启应用（切换数据目录/恢复备份后生效用）。
        必须先释放单实例锁 socket 再拉起新进程：新进程 bind 不了 47928 端口
        会走「二次实例」分支静默退出，表现为点重启毫无反应。收尾统一走
        main.py 注入的 handler（停监控/缩略图/托盘 → 关锁 → spawn → 退出）。"""
        if self._restart_handler is None:
            return {"ok": False, "error": "重启处理器未就绪"}
        threading.Thread(target=self._restart_handler, daemon=True,
                         name="fb-restart").start()
        return {"ok": True}

    # ---------- 标题栏主题（Win32 DWM） ----------

    def set_titlebar_theme(self, dark, bg="", fg=""):
        """让系统标题栏跟随应用主题，消除「内容深色 + 标题栏白色」的割裂感。
        dark: 深色模式开关（DWMWA_USE_IMMERSIVE_DARK_MODE）；
        bg/fg: 标题栏背景/文字颜色（DWMWA_CAPTION_COLOR/TEXT_COLOR，Win11+）。
        同时把颜色记入设置，下次启动的窗口 background_color 直接用它，
        避免深色主题启动时白底闪烁。"""
        try:
            db.set_setting("ui_dark", "1" if dark else "0")
            if bg:
                db.set_setting("ui_caption_bg", str(bg))
        except Exception:
            pass
        _apply_titlebar_theme(self._window, bool(dark), bg, fg)
        return {"ok": True}

    # ---------- 内置文件预览 ----------

    def preview_file(self, path):
        """返回预览信息：text/markdown/pdf/image/unknown。
        URL 里的路径必须 quote：文件名含 & # ? 空格时原样拼接会被
        服务端截断成残缺 query，预览白屏。"""
        from backend.core.scanner import TEXT_EXTS
        from backend.knowledge import parsers as _parsers
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        base_url = self.thumb.base_url() or "http://127.0.0.1:0"
        p = _urlquote(path, safe="")
        if ext == "pdf":
            return {"type": "pdf",
                    "url": f"{base_url}/preview?p={p}"}
        if ext in fileindex.IMAGE_EXTS:
            return {"type": "image",
                    "url": f"{base_url}/preview?p={p}"}
        if ext in ("mp4", "m4v", "webm", "mov"):
            # 浏览器可直接解码的容器才给内置播放（mkv/avi 不支持，走系统打开）
            return {"type": "video",
                    "url": f"{base_url}/preview?p={p}",
                    "name": os.path.basename(path)}
        if ext in ("mp3", "wav", "flac", "ogg", "m4a", "aac"):
            return {"type": "audio",
                    "url": f"{base_url}/preview?p={p}",
                    "name": os.path.basename(path)}
        if ext in ("docx", "xlsx", "pptx", "zip", "tar", "gz", "tgz", "bz2", "xz"):
            try:
                from backend import office_preview
                content = office_preview.to_html(path, ext)
                if content:
                    return {"type": "html", "content": content,
                            "name": os.path.basename(path)}
                return {"type": "unknown", "name": os.path.basename(path)}
            except Exception as e:
                return {"error": str(e), "name": os.path.basename(path)}
        if ext in TEXT_EXTS:
            try:
                content = _parsers._read_decoded(path, limit=500_000)
                kind = "markdown" if ext in ("md", "markdown") else "text"
                return {"type": kind, "content": content,
                        "name": os.path.basename(path)}
            except OSError as e:
                return {"error": str(e)}
        return {"type": "unknown", "name": os.path.basename(path)}

    # ---------- 问答历史 ----------

    def qa_new_session(self, title="新对话"):
        import time as _t
        conn = db.get_conn()
        try:
            cur = conn.execute(
                "INSERT INTO qa_sessions(title, created_at, updated_at) VALUES(?,?,?)",
                (title[:60], _t.time(), _t.time()))
            conn.commit()
            return {"id": cur.lastrowid}
        finally:
            conn.close()

    def qa_list_sessions(self):
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT s.id, s.title, s.updated_at, "
                "(SELECT COUNT(*) FROM qa_messages m WHERE m.session_id=s.id) AS n_msgs "
                "FROM qa_sessions s ORDER BY s.updated_at DESC LIMIT 100").fetchall()
            return {"sessions": [dict(r) for r in rows]}
        finally:
            conn.close()

    def qa_messages(self, session_id):
        import json as _json
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT role, content, sources, ts FROM qa_messages "
                "WHERE session_id=? ORDER BY id", (session_id,)).fetchall()
            msgs = []
            for r in rows:
                m = {"role": r["role"], "content": r["content"], "ts": r["ts"]}
                if r["sources"]:
                    try:
                        m["sources"] = _json.loads(r["sources"])
                    except Exception:
                        pass
                msgs.append(m)
            return {"messages": msgs}
        finally:
            conn.close()

    def qa_save_message(self, session_id, role, content, sources=None):
        import json as _json
        import time as _t
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT INTO qa_messages(session_id, role, content, sources, ts) "
                "VALUES(?,?,?,?,?)",
                (session_id, role, content,
                 _json.dumps(sources, ensure_ascii=False) if sources else None,
                 _t.time()))
            conn.execute("UPDATE qa_sessions SET updated_at=? WHERE id=?",
                         (_t.time(), session_id))
            # 首条用户消息自动成为会话标题
            if role == "user":
                first = conn.execute(
                    "SELECT COUNT(*) c FROM qa_messages WHERE session_id=?",
                    (session_id,)).fetchone()["c"]
                if first <= 1:
                    conn.execute("UPDATE qa_sessions SET title=? WHERE id=?",
                                 (content[:40], session_id))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def qa_delete_session(self, session_id):
        conn = db.get_conn()
        try:
            conn.execute("DELETE FROM qa_messages WHERE session_id=?", (session_id,))
            conn.execute("DELETE FROM qa_sessions WHERE id=?", (session_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    # ---------- 重复文件清理 ----------

    def dedupe_cleanup(self, groups, keep_rule="newest", dry_run=False, keep_paths=None):
        """重复文件安全清理：每组保留一个，其余移入待清理文件夹（可撤销）。
        keep_paths：对比预览里人工指定要保留的文件，优先于 keep_rule。"""
        return cleanup.dedupe_cleanup(groups, keep_rule=keep_rule, dry_run=dry_run,
                                      keep_paths=keep_paths)

    def quarantine_status(self):
        """查看「待清理」隔离区的批次列表与空间占用。"""
        return cleanup.list_quarantine()

    def quarantine_purge(self, names=None):
        """把「待清理」指定批次（names=None 表示全部）送入系统回收站释放空间。"""
        return cleanup.purge_quarantine(names)

    # ---------- 每周报告 ----------

    def weekly_report(self, force=False):
        from backend.core import report as report_mod
        r = report_mod.generate_weekly(force=force)
        if r.get("cached"):
            return r
        return report_mod.latest_report() or r

    def weekly_report_html(self):
        """周报导出为 HTML，返回 html 内容。"""
        from backend.core import report as report_mod
        html = report_mod.export_html()
        if not html:
            return {"error": "暂无周报数据"}
        return {"html": html}

    def save_weekly_report(self):
        """保存周报 HTML 到数据目录 reports/ 下，返回路径。"""
        from backend.core import report as report_mod
        html = report_mod.export_html()
        if not html:
            return {"error": "暂无周报数据"}
        r = report_mod.latest_report()
        ws = r["week_start"] if r else "unknown"
        out_dir = os.path.join(db.get_data_dir(), "reports")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"weekly-{ws}.html")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(html)
        return {"ok": True, "path": out_path}

    # ---------- 备份 ----------

    def backup_now(self):
        try:
            path = db.backup_db()
            if not path:
                ds = db.disk_watermark_status()
                return {"ok": False,
                        "error": f"数据盘剩余空间不足（仅剩 {ds['free_gb']} GB），已暂停备份"}
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def list_backups(self):
        return {"backups": db.list_backups()}

    def restore_backup(self, backup_path):
        """恢复备份：先停掉 watcher/扫描/内容索引（恢复期间不能有任何写库），
        失败时把监控拉起来；成功则 need_restart，应用随重启收尾。"""
        self._stop_background_writers()
        result = db.restore_backup(backup_path)
        if not result.get("ok"):
            self._restart_watch_engine()
        return result

    # ---------- 数据库维护 ----------

    _vacuum_running = False

    def db_maintenance_info(self):
        """库大小 / WAL 大小 / 空洞率 / 内存索引状态 / 备份份数与总占用（设置页维护卡片）。"""
        sizes = db.db_file_sizes()
        bk = db.list_backups()
        frag = db.db_fragmentation()
        try:
            from backend.memindex import mem_index as _mem_idx
            mem_st = _mem_idx.stats()
        except Exception:
            mem_st = {"ready": False, "count": 0, "estimated_mb": 0.0}
        return {"db_size": sizes["db"], "wal_size": sizes["wal"],
                "backups": len(bk),
                "backups_size": sum(b.get("size", 0) for b in bk),
                "backup_keep": db.BACKUP_KEEP,
                "backup_max_total": db.BACKUP_MAX_TOTAL,
                "vacuum_running": Api._vacuum_running,
                "waste_ratio": frag["waste_ratio"],
                "waste_bytes": frag["waste_bytes"],
                "suggest_vacuum": frag["suggest_vacuum"],
                "mem_index": mem_st}

    def vacuum_db(self):
        """后台 VACUUM 压缩数据库（约需 2 倍库大小空闲磁盘），完成发事件。"""
        if Api._vacuum_running:
            return {"ok": False, "error": "压缩正在进行中"}

        def on_done(result):
            Api._vacuum_running = False
            self._emit("db_vacuum_done", result)

        Api._vacuum_running = True
        threading.Thread(target=lambda: db.vacuum(on_done=on_done),
                         daemon=True, name="fb-vacuum").start()
        return {"ok": True, "started": True}

    # ---------- 整理方案模板 ----------

    def list_templates(self):
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT id, name, target_root, images_by_year FROM organize_templates "
                "ORDER BY id DESC").fetchall()
            return {"templates": [dict(r) for r in rows]}
        finally:
            conn.close()

    def save_template(self, name, target_root, images_by_year=True):
        import time as _t
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT INTO organize_templates(name, target_root, images_by_year, created_at) "
                "VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                "target_root=excluded.target_root, images_by_year=excluded.images_by_year",
                (name[:40], target_root, 1 if images_by_year else 0, _t.time()))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def delete_template(self, template_id):
        conn = db.get_conn()
        try:
            conn.execute("DELETE FROM organize_templates WHERE id=?", (template_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def set_autostart(self, enabled):
        """开机自启（HKCU Run 注册表，仅当前用户，无管理员权限要求）。
        注册命令带 --tray：开机静默驻留托盘，不弹主窗口。"""
        import winreg
        try:
            if enabled:
                cmd = f'"{self._exe_path()}" --tray'
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY) as k:
                    winreg.SetValueEx(k, self._RUN_NAME, 0, winreg.REG_SZ, cmd)
            else:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as k:
                    try:
                        winreg.DeleteValue(k, self._RUN_NAME)
                    except OSError:
                        pass
            return {"ok": True, "enabled": enabled}
        except OSError as e:
            return {"ok": False, "error": str(e)}

    # ---------- 全局热键 ----------

    def hotkey_status(self):
        return {"enabled": db.get_setting("hotkey_enabled", "0") == "1",
                "hotkey": db.get_setting("hotkey_combo", "Alt+Space")}

    def set_hotkey(self, enabled, combo="Alt+Space"):
        from backend import hotkey as hotkey_mod
        combo = (combo or "Alt+Space").strip() or "Alt+Space"
        if enabled and not hotkey_mod.parse_combo(combo):
            return {"ok": False, "error": f"无效的快捷键格式：{combo}"}
        if self._hotkey_handler is not None:
            res = self._hotkey_handler(bool(enabled), combo)
            if isinstance(res, dict) and not res.get("ok", True):
                return res
        db.set_setting("hotkey_enabled", "1" if enabled else "0")
        db.set_setting("hotkey_combo", combo)
        self._emit("hotkey_changed", {"enabled": bool(enabled), "combo": combo})
        return {"ok": True, "enabled": bool(enabled), "hotkey": combo}

    # ---------- 自定义排除目录 ----------

    def list_excludes(self):
        conn = db.get_conn()
        try:
            rows = conn.execute("SELECT id, path, added_at FROM exclude_rules ORDER BY id").fetchall()
            return {"rules": [dict(r) for r in rows]}
        finally:
            conn.close()

    def add_exclude(self, path):
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            return {"ok": False, "error": "不是有效目录"}
        import time as _t
        conn = db.get_conn()
        try:
            conn.execute("INSERT OR IGNORE INTO exclude_rules(path,added_at) VALUES(?,?)",
                         (path, _t.time()))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def remove_exclude(self, rule_id):
        conn = db.get_conn()
        try:
            conn.execute("DELETE FROM exclude_rules WHERE id=?", (rule_id,))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    # ---------- 收藏夹 ----------

    def list_favorites(self):
        conn = db.get_conn()
        try:
            rows = conn.execute(
                "SELECT path, note, created_at FROM favorites ORDER BY created_at DESC").fetchall()
            return {"items": [dict(r) for r in rows]}
        finally:
            conn.close()

    def add_favorite(self, path, note=""):
        path = os.path.abspath(path)
        import time as _t
        conn = db.get_conn()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO favorites(path,note,created_at) VALUES(?,?,?)",
                (path, note, _t.time()))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def remove_favorite(self, path):
        conn = db.get_conn()
        try:
            conn.execute("DELETE FROM favorites WHERE path=?", (os.path.abspath(path),))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}

    def set_favorite_note(self, path, note=""):
        """修改收藏备注；路径未收藏时返回错误（不隐式新建收藏）。
        纯空白按空处理，否则前端会把它渲染成一条看着是空的备注行。"""
        conn = db.get_conn()
        try:
            cur = conn.execute("UPDATE favorites SET note=? WHERE path=?",
                               ((note or "").strip(), os.path.abspath(path)))
            conn.commit()
            if cur.rowcount == 0:
                return {"ok": False, "error": "该路径未在收藏夹中"}
        finally:
            conn.close()
        return {"ok": True}

    def is_favorite(self, path):
        conn = db.get_conn()
        try:
            r = conn.execute("SELECT 1 FROM favorites WHERE path=?", (os.path.abspath(path),)).fetchone()
            return {"favorited": r is not None}
        finally:
            conn.close()
