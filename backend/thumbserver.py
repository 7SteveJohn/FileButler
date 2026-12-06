"""缩略图服务：本机回环 HTTP 服务，按需生成图片缩略图并缓存。

安全边界：
- 只绑定 127.0.0.1，随机端口
- Host 头必须指向回环地址（防 DNS rebinding：把恶意域名解析到 127.0.0.1
  后，浏览器发出的请求 Host 是那个域名，会被拒）
- 只接受 /thumb?p=<编码路径>，路径必须在监控根目录白名单内
- 只从缓存目录回文件，原始图片仅用于生成缩略图
"""
import hashlib
import io
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from backend import db, fileindex


def thumb_dir():
    """缩略图缓存目录（跟随数据目录，切换后自动生效）。"""
    return os.path.join(db.get_data_dir(), "thumbs")


THUMB_SIZE = 256
DEFAULT_CACHE_MB = 512
MAX_CACHE_BYTES = DEFAULT_CACHE_MB * 1024 * 1024  # 512MB 默认上限（可配置）
_LRU_TOUCH_INTERVAL_S = 86400.0  # 命中缓存超 24h 才刷新一次 mtime，实现低写放大 LRU


def max_cache_bytes():
    """读取当前缩略图缓存上限（字节），默认 512MB（范围 64MB~4096MB）。"""
    try:
        mb = int(db.get_setting("thumb_cache_max_mb", str(DEFAULT_CACHE_MB)) or DEFAULT_CACHE_MB)
    except (TypeError, ValueError):
        mb = DEFAULT_CACHE_MB
    mb = max(64, min(4096, mb))
    return mb * 1024 * 1024
_gen_lock = threading.Lock()
_path_locks = {}  # 缓存路径 -> 生成锁（同图并发请求只生成一次）
_cleanup_lock = threading.Lock()
_cleanup_counter = 0
_cleanup_last_ts = 0.0
_CLEANUP_EVERY_N = 200
_CLEANUP_INTERVAL_S = 600.0


def _lock_for(cache_path):
    with _gen_lock:
        lk = _path_locks.get(cache_path)
        if lk is None:
            if len(_path_locks) > 4096:  # 锁对象很小，超限整表换新即可
                _path_locks.clear()
            lk = threading.Lock()
            _path_locks[cache_path] = lk
        return lk


def _cache_path(src_path, mtime):
    # sha256 仅作缓存键命名（非加密用途）；换算法后旧缓存名失配，按需重生成即可
    key = hashlib.sha256(f"{os.path.normcase(src_path)}|{int(mtime)}".encode("utf-8")).hexdigest()
    return os.path.join(thumb_dir(), key + ".jpg")


def generate_thumb(src_path):
    """生成缩略图，返回缓存文件路径；失败返回 None。"""
    try:
        st = os.stat(src_path)
        cache = _cache_path(src_path, st.st_mtime)
    except OSError:
        return None
    if os.path.exists(cache):
        try:
            if time.time() - os.path.getmtime(cache) > _LRU_TOUCH_INTERVAL_S:
                os.utime(cache, None)
        except OSError:
            pass
        return cache
    with _lock_for(cache):
        if os.path.exists(cache):  # 等锁期间别的请求可能已生成
            return cache
        try:
            from PIL import Image, ImageOps
            from backend import imgdecode
            with imgdecode.open_image(src_path) as im:
                im = ImageOps.exif_transpose(im)   # EXIF 方向矫正
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                im.thumbnail((THUMB_SIZE, THUMB_SIZE), Image.LANCZOS)
                os.makedirs(thumb_dir(), exist_ok=True)
                tmp = cache + ".tmp"
                im.save(tmp, "JPEG", quality=75)
                os.replace(tmp, cache)
            _maybe_cleanup()
            return cache
        except Exception:
            return None


def _system_icon_png(ext):
    """Windows 系统文件类型图标 → PNG bytes（SHGetFileInfo + GetDIBits）。"""
    try:
        import ctypes
        from ctypes import wintypes
        from PIL import Image
        import io as _io

        SHGFI_ICON = 0x100
        SHGFI_USEFILEATTRIBUTES = 0x10
        SHGFI_LARGEICON = 0x0

        class SHFILEINFO(ctypes.Structure):
            _fields_ = [("hIcon", ctypes.c_void_p),
                        ("iIcon", ctypes.c_int),
                        ("dwAttributes", wintypes.DWORD),
                        ("szDisplayName", ctypes.c_wchar * 260),
                        ("szTypeName", ctypes.c_wchar * 80)]

        # wintypes 在部分 Python 版本缺少这些结构，自己定义
        class BITMAP(ctypes.Structure):
            _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG),
                        ("bmHeight", wintypes.LONG), ("bmWidthBytes", wintypes.LONG),
                        ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                        ("bmBits", ctypes.c_void_p)]

        class ICONINFO(ctypes.Structure):
            _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                        ("yHotspot", wintypes.DWORD),
                        ("hbmMask", ctypes.c_void_p), ("hbmColor", ctypes.c_void_p)]

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD),
                        ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG),
                        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

        sfi = SHFILEINFO()
        ctypes.windll.shell32.SHGetFileInfoW(
            "." + ext, 0, ctypes.byref(sfi), ctypes.sizeof(sfi),
            SHGFI_ICON | SHGFI_USEFILEATTRIBUTES | SHGFI_LARGEICON)
        if not sfi.hIcon:
            return None

        try:
            info = ICONINFO()
            if not ctypes.windll.user32.GetIconInfo(sfi.hIcon, ctypes.byref(info)):
                return None
            # hbmColor 可能是无效句柄（-1），单色图标只有 hbmMask
            INVALID_HANDLE = 0xFFFFFFFFFFFFFFFF
            hbm = info.hbmColor if (info.hbmColor and info.hbmColor != INVALID_HANDLE) else info.hbmMask
            if not hbm or hbm == INVALID_HANDLE:
                return None
            bm = BITMAP()
            if not ctypes.windll.gdi32.GetObjectW(hbm, ctypes.sizeof(bm), ctypes.byref(bm)):
                return None
            w, h = bm.bmWidth, bm.bmHeight
            if w <= 0 or h <= 0:
                return None
            bmi = BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(bmi)
            bmi.biWidth = w
            bmi.biHeight = -h  # 自上而下
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0  # BI_RGB
            buf = ctypes.create_string_buffer(w * h * 4)
            hdc = ctypes.windll.user32.GetDC(0)
            try:
                ctypes.windll.gdi32.GetDIBits(
                    hdc, hbm, 0, h, buf, ctypes.byref(bmi), 0)
            finally:
                ctypes.windll.user32.ReleaseDC(0, hdc)
            img = Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1)
            img.thumbnail((48, 48), Image.LANCZOS)
            out = _io.BytesIO()
            img.save(out, "PNG")
            return out.getvalue()
        finally:
            # 释放系统图标与位图句柄，避免 GDI 句柄泄漏
            for hbm_obj in (getattr(info, "hbmColor", None), getattr(info, "hbmMask", None)):
                if hbm_obj and hbm_obj != INVALID_HANDLE:
                    try:
                        ctypes.windll.gdi32.DeleteObject(hbm_obj)
                    except Exception:
                        pass
            try:
                ctypes.windll.user32.DestroyIcon(sfi.hIcon)
            except Exception:
                pass
    except Exception:
        return None


def _run_cleanup(limit_bytes=None):
    """缓存超限时按 LRU 删最久未访问的文件（仅由限频或水位预警触发）。"""
    try:
        tdir = thumb_dir()
        if not os.path.isdir(tdir):
            return 0
        limit = max_cache_bytes() if limit_bytes is None else int(limit_bytes)
        files = []
        for fn in os.listdir(tdir):
            if fn.endswith(".tmp"):
                continue
            fp = os.path.join(tdir, fn)
            try:
                files.append((os.path.getmtime(fp), os.path.getsize(fp), fp))
            except OSError:
                continue
        total = sum(s for _, s, _ in files)
        if total <= limit:
            return 0
        files.sort()
        freed = 0
        target = int(limit * 0.8)
        for _, size, fp in files:
            if total <= target:
                break
            try:
                os.remove(fp)
                total -= size
                freed += size
            except OSError:
                pass
        return freed
    except OSError:
        return 0


def cache_stats():
    """统计缩略图缓存体积与文件数。"""
    tdir = thumb_dir()
    total, count = 0, 0
    if os.path.isdir(tdir):
        for fn in os.listdir(tdir):
            if fn.endswith(".tmp"):
                continue
            try:
                total += os.path.getsize(os.path.join(tdir, fn))
                count += 1
            except OSError:
                continue
    return {"bytes": total, "count": count, "limit_mb": max_cache_bytes() // (1024 * 1024)}


def clear_cache():
    """清空缩略图缓存目录，返回释放字节数。"""
    return _run_cleanup(limit_bytes=0)


def _maybe_cleanup():
    """每生成 200 张或间隔 10 分钟才触发一次清理，避免每张图全目录 stat。"""
    global _cleanup_counter, _cleanup_last_ts
    now = time.monotonic()
    with _cleanup_lock:
        _cleanup_counter += 1
        if _cleanup_counter < _CLEANUP_EVERY_N and (now - _cleanup_last_ts) < _CLEANUP_INTERVAL_S:
            return
        _cleanup_counter = 0
        _cleanup_last_ts = now
    threading.Thread(target=_run_cleanup, daemon=True, name="fb-thumb-clean").start()


class _Handler(BaseHTTPRequestHandler):
    server_version = "FBThumb/1.0"

    def _host_ok(self):
        """Host 头必须指向回环地址。服务虽只绑 127.0.0.1，但 DNS rebinding
        可以把恶意域名解析到 127.0.0.1，请求照达——校验 Host 才能拒掉它。"""
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        if host.startswith("["):          # IPv6 字面量 [::1]:port
            h = host.split("]", 1)[0].lstrip("[")
        else:
            h = host.rsplit(":", 1)[0]    # 去掉端口
        return h in ("127.0.0.1", "localhost", "::1")

    def _send_sec_headers(self, is_svg=False):
        self.send_header("X-Content-Type-Options", "nosniff")
        if is_svg:
            # SVG 内可能嵌有恶意脚本，本地预览强制沙箱隔离
            self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")

    def do_GET(self):
        if not self._host_ok():
            self.send_error(403)
            return
        parsed = urlparse(self.path)
        req_path = parsed.path
        tok = getattr(self.server, "_fb_token", "") or ""
        if tok:
            prefix = f"/t/{tok}/"
            if not req_path.startswith(prefix):
                self.send_error(403)
                return
            req_path = "/" + req_path[len(prefix):]
        if req_path == "/thumb":
            self._serve_thumb(parse_qs(parsed.query))
            return
        if req_path == "/preview":
            self._serve_preview(parse_qs(parsed.query))
            return
        if req_path == "/icon":
            self._serve_file_icon(parse_qs(parsed.query))
            return
        self.send_error(404)

    def _serve_file_icon(self, qs):
        """系统文件类型图标（SHGetFileInfo，无 ffmpeg 依赖），用于列表缩略图列。"""
        ext = (qs.get("ext", [""])[0] or "bin").lstrip(".").lower() or "bin"
        key = hashlib.sha256(f"icon|{ext}".encode("utf-8")).hexdigest() + ".png"
        cache = os.path.join(thumb_dir(), key)
        if not os.path.exists(cache):
            with _lock_for(cache):
                if not os.path.exists(cache):
                    png = _system_icon_png(ext)
                    if not png:
                        self.send_error(404)
                        return
                    try:
                        os.makedirs(thumb_dir(), exist_ok=True)
                        tmp = cache + ".tmp"
                        with open(tmp, "wb") as f:
                            f.write(png)
                        os.replace(tmp, cache)
                    except OSError:
                        pass
        try:
            with open(cache, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self._send_sec_headers()
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            self.send_error(500)

    def _serve_preview(self, qs):
        """大图/文档/音视频预览：受监控目录白名单约束，支持 HTTP Range 拖动进度。"""
        src = unquote(qs.get("p", [""])[0])
        if not src or not self._allowed(src):
            self.send_error(403)
            return
        ext = os.path.splitext(src)[1].lstrip(".").lower()
        from backend import imgdecode
        if imgdecode.needs_jpeg_transcode(src):
            # 浏览器不原生解 HEIC/HEIF/TIFF：转成 JPEG 再发
            try:
                data = imgdecode.jpeg_bytes(src)
            except Exception:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        ctype = {
            "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
            "gif": "image/gif", "bmp": "image/bmp", "webp": "image/webp",
            "svg": "image/svg+xml", "ico": "image/x-icon",
            "pdf": "application/pdf",  # 内置预览用（WebView2 原生渲染）
            "mp4": "video/mp4", "m4v": "video/mp4",
            "webm": "video/webm", "mov": "video/quicktime",
            "mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac",
            "ogg": "audio/ogg", "m4a": "audio/mp4", "aac": "audio/aac",
        }.get(ext)
        if not ctype:
            self.send_error(403)
            return
        try:
            size = os.path.getsize(src)
            is_stream_media = ctype.startswith(("video/", "audio/"))
            max_sz = 4 * 1024 * 1024 * 1024 if is_stream_media else 200 * 1024 * 1024
            if size > max_sz:
                self.send_error(413)
                return
            rng = (self.headers.get("Range") or "").strip()
            start, end = 0, size - 1
            partial = False
            if rng.startswith("bytes=") and size > 0:
                spec = rng[6:].split(",", 1)[0].strip()
                if "-" in spec:
                    s_str, e_str = spec.split("-", 1)
                    try:
                        if s_str == "":
                            suffix = int(e_str)
                            start = max(0, size - suffix)
                        else:
                            start = int(s_str)
                            if e_str:
                                end = min(size - 1, int(e_str))
                        if 0 <= start <= end < size:
                            partial = True
                        else:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.end_headers()
                            return
                    except ValueError:
                        partial = False
            length = (end - start + 1) if size > 0 else 0
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", ctype)
            self._send_sec_headers(is_svg=(ext == "svg"))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(length))
            self.end_headers()
            if length <= 0:
                return
            with open(src, "rb") as f:
                if start:
                    f.seek(start)
                remain = length
                while remain > 0:
                    chunk = f.read(min(1 << 20, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass
        except OSError:
            self.send_error(404)

    def _serve_thumb(self, qs):
        src = unquote(qs.get("p", [""])[0])
        if not src or not self._allowed(src):
            self.send_error(403)
            return
        cache = generate_thumb(src)
        if not cache or not os.path.exists(cache):
            self.send_error(404)
            return
        try:
            with open(cache, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self._send_sec_headers()
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            self.send_error(500)

    def _allowed(self, src):
        norm = os.path.normcase(os.path.abspath(src))
        for root in fileindex.enabled_root_paths():
            rn = os.path.normcase(os.path.abspath(root)).rstrip("\\")
            if norm.startswith(rn + os.sep):
                return True
        return False

    def log_message(self, *args):
        pass  # 静默，不刷日志


class ThumbServer:
    def __init__(self, token=None):
        self.httpd = None
        self.port = None
        self.token = token or ""

    def start(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd._fb_token = self.token
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True,
                         name="fb-thumbserver").start()
        return self.port

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd = None
