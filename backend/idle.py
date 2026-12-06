"""系统空闲检测与后台索引调度。

基于 Windows GetLastInputInfo 获取用户无键鼠操作时长（零外部依赖），
供文档知识库索引、图片语义索引等重后台任务在「仅电脑空闲时运行」模式下错峰执行。
"""
import sys
import time

from backend import db


def get_idle_seconds():
    """返回距离上次键鼠输入的秒数；非 Windows 或调用失败时返回极大值（视为空闲）。"""
    if sys.platform != "win32":
        return 999999.0
    try:
        import ctypes
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 999999.0
        tick = ctypes.windll.kernel32.GetTickCount()
        elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    except Exception:
        return 999999.0


def idle_schedule_enabled():
    """是否开启「仅电脑空闲时运行后台索引」。"""
    return db.get_setting("index_only_when_idle", "0") == "1"


def idle_threshold_seconds():
    """判定为空闲的最小无操作秒数（默认 120 秒，范围 15~3600）。"""
    try:
        v = int(db.get_setting("index_idle_seconds", "120") or 120)
    except (TypeError, ValueError):
        v = 120
    return max(15, min(3600, v))


def wait_until_idle(cancel=None, on_wait=None, poll_interval=1.0, force_event=None):
    """若开启了空闲调度且用户正在操作，则阻塞等待直到空闲或取消。

    返回 True 表示可以继续执行；返回 False 表示已被 cancel 取消。
    """
    if not idle_schedule_enabled():
        return True
    threshold = idle_threshold_seconds()
    notified = False
    while True:
        if cancel is not None and cancel.is_set():
            return False
        if force_event is not None and force_event.is_set():
            return True
        idle_s = get_idle_seconds()
        if idle_s >= threshold:
            return True
        if on_wait is not None and not notified:
            notified = True
            try:
                on_wait(idle_s, threshold)
            except Exception:
                pass
        step = min(max(0.05, float(poll_interval)), 1.0)
        if cancel is not None and hasattr(cancel, "wait"):
            if cancel.wait(step):
                return False
        else:
            time.sleep(step)
