"""纯 ctypes Windows Named Pipe 服务端与客户端辅助。

核心特性：
- 全双工异步 Overlapped I/O：读线程与写线程可在同一 Pipe 句柄上并发运行不互相阻塞；
- Owner-only DACL：通过 ConvertStringSecurityDescriptorToSecurityDescriptorW 仅允许当前用户
  （及 SYSTEM / Administrators）接入，拒绝同机其他非特权用户与远程 SMB 客户端；
- NDJSON UTF-8 帧读写：写侧加锁保证原子帧输出，读侧带帧长上限与精确解析错误反馈；
- 优雅退出中断：通过 Win32 Event + CancelIoEx 立即唤醒阻塞中的 ConnectNamedPipe / ReadFile，
  并以引用计数保证无未决 I/O 时才关闭内核句柄。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import sys
import threading
import time
from typing import Any, Callable, Optional

# ---------- 常量 ----------

PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000

PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
SECURITY_SQOS_PRESENT = 0x00100000
SECURITY_IDENTIFICATION = 0x00010000

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0x00000000
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF

ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_BROKEN_PIPE = 109
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_MORE_DATA = 234
ERROR_PIPE_CONNECTED = 535
ERROR_OPERATION_ABORTED = 995
ERROR_IO_PENDING = 997

SDDL_REVISION_1 = 1
TOKEN_QUERY = 0x0008
TokenUser = 1

DEFAULT_BUFFER_SIZE = 65536
MAX_FRAME_BYTES = 32 * 1024 * 1024  # 单帧上限 32 MiB，防内存耗尽


# ---------- 异常 ----------

class PipeError(OSError):
    """Named Pipe 传输层基础异常。"""


class PipeClosedError(PipeError):
    """管道已关闭或对端断开。"""


class FrameDecodeError(ValueError):
    """收到无法解析为 UTF-8 JSON 对象的 NDJSON 帧。"""

    def __init__(self, message: str, raw: bytes = b"") -> None:
        super().__init__(message)
        self.raw = raw


# ---------- Win32 结构体与 API 绑定 ----------

class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", wintypes.LPVOID),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _OVERLAPPED_OFFSET(ctypes.Structure):
    _fields_ = [
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
    ]


class _OVERLAPPED_UNION(ctypes.Union):
    _fields_ = [
        ("_offset", _OVERLAPPED_OFFSET),
        ("Pointer", wintypes.LPVOID),
    ]


class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("_u", _OVERLAPPED_UNION),
        ("hEvent", wintypes.HANDLE),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Sid", wintypes.LPVOID),
        ("Attributes", wintypes.DWORD),
    ]


class TOKEN_USER(ctypes.Structure):
    _fields_ = [
        ("User", SID_AND_ATTRIBUTES),
    ]


if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(SECURITY_ATTRIBUTES),
    ]
    _kernel32.CreateNamedPipeW.restype = wintypes.HANDLE

    _kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
    _kernel32.ConnectNamedPipe.restype = wintypes.BOOL

    _kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _kernel32.DisconnectNamedPipe.restype = wintypes.BOOL

    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(SECURITY_ATTRIBUTES),
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE

    _kernel32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _kernel32.WaitNamedPipeW.restype = wintypes.BOOL

    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(OVERLAPPED),
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL

    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(OVERLAPPED),
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL

    _kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _kernel32.FlushFileBuffers.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.CreateEventW.argtypes = [
        ctypes.POINTER(SECURITY_ATTRIBUTES),
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    _kernel32.CreateEventW.restype = wintypes.HANDLE

    _kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.SetEvent.restype = wintypes.BOOL

    _kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.ResetEvent.restype = wintypes.BOOL

    _kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    _kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

    _kernel32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    _kernel32.GetOverlappedResult.restype = wintypes.BOOL

    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
    _kernel32.CancelIoEx.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL

    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL

    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL

    _advapi32.ConvertSidToStringSidW.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
else:
    _kernel32 = None
    _advapi32 = None


def _ensure_windows() -> None:
    if sys.platform != "win32" or _kernel32 is None or _advapi32 is None:
        raise PipeError("Windows Named Pipe 仅支持 win32 平台")


def normalize_pipe_name(pipe_name: str) -> str:
    """规范化 Named Pipe 名称为 \\\\.\\pipe\\<name>。"""
    name = (pipe_name or "").strip()
    if not name:
        raise ValueError("pipe_name 不能为空")
    prefix = "\\\\.\\pipe\\"
    if name.lower().startswith(prefix):
        suffix = name[len(prefix):]
    else:
        suffix = name.lstrip("\\")
    if not suffix or "\\" in suffix:
        raise ValueError(f"非法 Named Pipe 名称: {pipe_name!r}")
    return prefix + suffix


# ---------- Owner-only 安全描述符 ----------

def get_current_user_sid() -> Optional[str]:
    """通过 OpenProcessToken + GetTokenInformation(TokenUser) 读取当前进程用户 SID。"""
    _ensure_windows()
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        needed = wintypes.DWORD(0)
        _advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not _advapi32.GetTokenInformation(
            token, TokenUser, buf, needed.value, ctypes.byref(needed)
        ):
            return None
        token_user = ctypes.cast(buf, ctypes.POINTER(TOKEN_USER)).contents
        sid_ptr = wintypes.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(token_user.User.Sid, ctypes.byref(sid_ptr)):
            return None
        try:
            return sid_ptr.value
        finally:
            _kernel32.LocalFree(sid_ptr)
    finally:
        _kernel32.CloseHandle(token)


def build_owner_only_sddl(user_sid: Optional[str] = None) -> str:
    """构造受保护的 Owner-only DACL SDDL（仅允许当前用户 + SYSTEM + Built-in Admin）。"""
    sid = user_sid if user_sid is not None else get_current_user_sid()
    if sid:
        return f"D:P(A;;GA;;;{sid})(A;;GA;;;SY)(A;;GA;;;BA)"
    return "D:P(A;;GA;;;OW)(A;;GA;;;SY)(A;;GA;;;BA)"


class _OwnerSecurityAttributes:
    """管理由 ConvertStringSecurityDescriptorToSecurityDescriptorW 分配的安全描述符生命周期。"""

    def __init__(self, sddl: Optional[str] = None) -> None:
        self.sddl = sddl or build_owner_only_sddl()
        self.sd_ptr = wintypes.LPVOID()
        self.sa: Optional[SECURITY_ATTRIBUTES] = None
        self.applied = False
        self.error: Optional[str] = None

    def __enter__(self) -> "_OwnerSecurityAttributes":
        _ensure_windows()
        sd = wintypes.LPVOID()
        ok = _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            self.sddl,
            SDDL_REVISION_1,
            ctypes.byref(sd),
            None,
        )
        if ok and sd.value:
            self.sd_ptr = sd
            self.sa = SECURITY_ATTRIBUTES(
                nLength=ctypes.sizeof(SECURITY_ATTRIBUTES),
                lpSecurityDescriptor=sd.value,
                bInheritHandle=False,
            )
            self.applied = True
        else:
            err = ctypes.get_last_error()
            self.error = f"ConvertStringSecurityDescriptorToSecurityDescriptorW failed: winerr={err}"
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.sd_ptr and self.sd_ptr.value:
            _kernel32.LocalFree(self.sd_ptr)
            self.sd_ptr = wintypes.LPVOID()
        self.sa = None


def _create_manual_event() -> int:
    ev = _kernel32.CreateEventW(None, True, False, None)
    if not ev:
        err = ctypes.get_last_error()
        raise PipeError(err, f"CreateEventW 失败: winerr={err}")
    return int(ev)


def _wait_overlapped(
    handle: int,
    ov: OVERLAPPED,
    io_event: int,
    stop_event: int,
    timeout_ms: int = INFINITE,
) -> tuple[bool, int, int]:
    """等待 Overlapped I/O 或 stop_event。

    返回 (completed, bytes_transferred, win_error)。
    若 stop_event 触发或超时，会先 CancelIoEx 并等待内核取消完成，防止 OVERLAPPED 提前释放。
    """
    handles = (wintypes.HANDLE * 2)(io_event, stop_event)
    rc = _kernel32.WaitForMultipleObjects(2, handles, False, timeout_ms)
    transferred = wintypes.DWORD(0)

    if rc == WAIT_OBJECT_0:
        if _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(transferred), False):
            return True, int(transferred.value), 0
        return False, int(transferred.value), ctypes.get_last_error()

    # stop_event 触发、超时或等待异常：取消未决 I/O 并等待内核归还 OVERLAPPED 所有权
    _kernel32.CancelIoEx(handle, ctypes.byref(ov))
    _kernel32.GetOverlappedResult(handle, ctypes.byref(ov), ctypes.byref(transferred), True)
    if rc == WAIT_OBJECT_0 + 1:
        return False, 0, ERROR_OPERATION_ABORTED
    if rc == WAIT_TIMEOUT:
        return False, 0, WAIT_TIMEOUT
    return False, 0, ctypes.get_last_error()


# ---------- 全双工 NDJSON 管道连接 ----------

class PipeConnection:
    """单条全双工 Overlapped Named Pipe 连接（读写分离，写侧线程安全）。"""

    def __init__(
        self,
        handle: int,
        *,
        is_server: bool,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        _ensure_windows()
        self._handle: Optional[int] = int(handle)
        self._is_server = is_server
        self._buffer_size = max(4096, int(buffer_size))
        self._max_frame_bytes = max(4096, int(max_frame_bytes))

        self._read_event: Optional[int] = _create_manual_event()
        self._write_event: Optional[int] = _create_manual_event()
        self._stop_event: Optional[int] = _create_manual_event()

        self._state_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._active_ops = 0
        self._closed = False
        self._released = False
        self._recv_buf = bytearray()

    @property
    def closed(self) -> bool:
        with self._state_lock:
            return self._closed

    def _acquire_io(self) -> tuple[int, int, int, int]:
        with self._state_lock:
            if self._closed or self._handle is None:
                raise PipeClosedError("Named Pipe 连接已关闭")
            self._active_ops += 1
            return (
                self._handle,
                self._read_event,
                self._write_event,
                self._stop_event,
            )

    def _release_io(self) -> None:
        to_release = None
        with self._state_lock:
            self._active_ops -= 1
            if self._closed and self._active_ops == 0 and not self._released:
                self._released = True
                to_release = (
                    self._handle,
                    self._read_event,
                    self._write_event,
                    self._stop_event,
                )
                self._handle = None
                self._read_event = None
                self._write_event = None
                self._stop_event = None
        if to_release is not None:
            self._close_handles(*to_release)

    def _close_handles(
        self,
        handle: Optional[int],
        read_ev: Optional[int],
        write_ev: Optional[int],
        stop_ev: Optional[int],
    ) -> None:
        if handle is not None and handle != INVALID_HANDLE_VALUE:
            if self._is_server:
                _kernel32.DisconnectNamedPipe(handle)
            _kernel32.CloseHandle(handle)
        for ev in (read_ev, write_ev, stop_ev):
            if ev is not None and ev != INVALID_HANDLE_VALUE:
                _kernel32.CloseHandle(ev)

    def close(self) -> None:
        """线程安全、幂等关闭连接；立即取消并唤醒阻塞中的读写。"""
        to_release = None
        handle_to_cancel = None
        stop_ev = None
        with self._state_lock:
            if not self._closed:
                self._closed = True
                stop_ev = self._stop_event
                handle_to_cancel = self._handle
            if self._active_ops == 0 and not self._released:
                self._released = True
                to_release = (
                    self._handle,
                    self._read_event,
                    self._write_event,
                    self._stop_event,
                )
                self._handle = None
                self._read_event = None
                self._write_event = None
                self._stop_event = None
        if stop_ev is not None:
            _kernel32.SetEvent(stop_ev)
        if handle_to_cancel is not None and to_release is None:
            _kernel32.CancelIoEx(handle_to_cancel, None)
        if to_release is not None:
            self._close_handles(*to_release)

    def send_bytes(self, data: bytes, *, flush: bool = False, timeout_ms: int = INFINITE) -> None:
        """线程安全地将整块字节同步写入管道。"""
        if not data:
            return
        with self._write_lock:
            handle, _read_ev, write_ev, stop_ev = self._acquire_io()
            try:
                view = memoryview(data)
                total = len(data)
                sent = 0
                while sent < total:
                    chunk = bytes(view[sent:])
                    _kernel32.ResetEvent(write_ev)
                    ov = OVERLAPPED()
                    ov.hEvent = write_ev
                    written = wintypes.DWORD(0)
                    ok = _kernel32.WriteFile(
                        handle,
                        chunk,
                        len(chunk),
                        ctypes.byref(written),
                        ctypes.byref(ov),
                    )
                    if ok:
                        n = int(written.value)
                    else:
                        err = ctypes.get_last_error()
                        if err == ERROR_IO_PENDING:
                            done, n, wait_err = _wait_overlapped(
                                handle, ov, write_ev, stop_ev, timeout_ms=timeout_ms
                            )
                            if not done:
                                if wait_err in (
                                    ERROR_BROKEN_PIPE,
                                    ERROR_NO_DATA,
                                    ERROR_OPERATION_ABORTED,
                                ):
                                    raise PipeClosedError(wait_err, f"管道写中断: winerr={wait_err}")
                                raise PipeError(wait_err, f"WriteFile 失败: winerr={wait_err}")
                        elif err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_OPERATION_ABORTED):
                            raise PipeClosedError(err, f"管道写关闭: winerr={err}")
                        else:
                            raise PipeError(err, f"WriteFile 失败: winerr={err}")
                    if n <= 0:
                        raise PipeClosedError("WriteFile 写入 0 字节")
                    sent += n
                if flush:
                    _kernel32.FlushFileBuffers(handle)
            finally:
                self._release_io()

    def send_message(self, payload: dict[str, Any], *, flush: bool = False) -> None:
        """序列化为单行 UTF-8 NDJSON 帧并原子写入管道。"""
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        self.send_bytes(raw, flush=flush)

    def flush(self) -> bool:
        """等待对端读走当前内核写缓冲区中的数据（若对端已断开或连接关闭则返回 False）。"""
        try:
            handle, _read_ev, _write_ev, _stop_ev = self._acquire_io()
        except PipeClosedError:
            return False
        try:
            return bool(_kernel32.FlushFileBuffers(handle))
        finally:
            self._release_io()

    def _read_chunk(self, timeout_ms: int = INFINITE) -> Optional[bytes]:
        handle, read_ev, _write_ev, stop_ev = self._acquire_io()
        try:
            buf = ctypes.create_string_buffer(self._buffer_size)
            _kernel32.ResetEvent(read_ev)
            ov = OVERLAPPED()
            ov.hEvent = read_ev
            nread = wintypes.DWORD(0)
            ok = _kernel32.ReadFile(
                handle,
                buf,
                self._buffer_size,
                ctypes.byref(nread),
                ctypes.byref(ov),
            )
            if ok:
                n = int(nread.value)
                return buf.raw[:n] if n > 0 else None
            err = ctypes.get_last_error()
            if err == ERROR_MORE_DATA:
                n = int(nread.value)
                return buf.raw[:n] if n > 0 else b""
            if err == ERROR_IO_PENDING:
                done, n, wait_err = _wait_overlapped(
                    handle, ov, read_ev, stop_ev, timeout_ms=timeout_ms
                )
                if done:
                    return buf.raw[:n] if n > 0 else None
                if wait_err == ERROR_MORE_DATA:
                    return buf.raw[:n] if n > 0 else b""
                if wait_err == WAIT_TIMEOUT:
                    raise TimeoutError("Named Pipe 读取超时")
                if wait_err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_OPERATION_ABORTED):
                    return None
                raise PipeError(wait_err, f"ReadFile 失败: winerr={wait_err}")
            if err in (ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_OPERATION_ABORTED):
                return None
            raise PipeError(err, f"ReadFile 失败: winerr={err}")
        finally:
            self._release_io()

    def recv_line(self, timeout_ms: int = INFINITE) -> Optional[bytes]:
        """读取下一条非空原始 NDJSON 行（不含尾部换行）；连接关闭返回 None。"""
        with self._read_lock:
            while True:
                nl = self._recv_buf.find(b"\n")
                if nl != -1:
                    line = bytes(self._recv_buf[:nl]).rstrip(b"\r")
                    del self._recv_buf[:nl + 1]
                    if line:
                        return line
                    continue
                if len(self._recv_buf) > self._max_frame_bytes:
                    self._recv_buf.clear()
                    raise FrameDecodeError("单帧长度超过限制")
                chunk = self._read_chunk(timeout_ms=timeout_ms)
                if chunk is None:
                    # 处理对端未尾随换行的最后一帧
                    if self._recv_buf:
                        tail = bytes(self._recv_buf).strip()
                        self._recv_buf.clear()
                        if tail:
                            return tail
                    return None
                if chunk:
                    self._recv_buf.extend(chunk)

    def recv_message(self, timeout_ms: int = INFINITE) -> Optional[Any]:
        """读取并解析下一条 UTF-8 JSON 帧；对端断开返回 None，非法 JSON 抛 FrameDecodeError。"""
        raw = self.recv_line(timeout_ms=timeout_ms)
        if raw is None:
            return None
        try:
            text = raw.decode("utf-8")
            return json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise FrameDecodeError(f"JSON 帧解码失败: {e}", raw=raw) from e

    def __enter__(self) -> "PipeConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# ---------- Windows Named Pipe 服务端 ----------

class NamedPipeServer:
    """多线程异步 Overlapped Windows Named Pipe 服务端。"""

    def __init__(
        self,
        pipe_name: str,
        on_connection: Callable[[PipeConnection], None],
        *,
        max_instances: int = PIPE_UNLIMITED_INSTANCES,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        owner_only: bool = True,
        sddl: Optional[str] = None,
    ) -> None:
        _ensure_windows()
        self.pipe_name = normalize_pipe_name(pipe_name)
        self._on_connection = on_connection
        self._max_instances = max(1, min(int(max_instances), PIPE_UNLIMITED_INSTANCES))
        self._buffer_size = max(4096, int(buffer_size))
        self._owner_only = owner_only
        self._sddl = sddl

        self.security_sddl: str = ""
        self.security_applied: bool = False
        self.security_note: str = ""

        self._stop_event: Optional[int] = None
        self._stopping = threading.Event()
        self._accept_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._connections: set[PipeConnection] = set()
        self._client_threads: set[threading.Thread] = set()
        self._first_instance_created = False

    def _create_pipe_instance(self, first: bool) -> int:
        open_mode = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED
        if first:
            open_mode |= FILE_FLAG_FIRST_PIPE_INSTANCE
        pipe_mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS

        if self._owner_only:
            with _OwnerSecurityAttributes(self._sddl) as sec:
                self.security_sddl = sec.sddl
                self.security_applied = sec.applied
                self.security_note = sec.error or "owner_only_dacl_applied"
                sa_ptr = ctypes.byref(sec.sa) if sec.sa is not None else None
                handle = _kernel32.CreateNamedPipeW(
                    self.pipe_name,
                    open_mode,
                    pipe_mode,
                    self._max_instances,
                    self._buffer_size,
                    self._buffer_size,
                    0,
                    sa_ptr,
                )
                err = ctypes.get_last_error()
        else:
            self.security_sddl = ""
            self.security_applied = False
            self.security_note = "owner_only_disabled"
            handle = _kernel32.CreateNamedPipeW(
                self.pipe_name,
                open_mode,
                pipe_mode,
                self._max_instances,
                self._buffer_size,
                self._buffer_size,
                0,
                None,
            )
            err = ctypes.get_last_error()

        if handle is None or handle == INVALID_HANDLE_VALUE:
            raise PipeError(err, f"CreateNamedPipeW({self.pipe_name}) 失败: winerr={err}")
        return int(handle)

    def _wait_for_client(self, handle: int, connect_ev: int, stop_ev: int) -> bool:
        _kernel32.ResetEvent(connect_ev)
        ov = OVERLAPPED()
        ov.hEvent = connect_ev
        ok = _kernel32.ConnectNamedPipe(handle, ctypes.byref(ov))
        if ok:
            return True
        err = ctypes.get_last_error()
        if err == ERROR_PIPE_CONNECTED:
            return True
        if err == ERROR_IO_PENDING:
            done, _n, wait_err = _wait_overlapped(handle, ov, connect_ev, stop_ev, timeout_ms=INFINITE)
            if done:
                return True
            if wait_err == ERROR_PIPE_CONNECTED:
                return True
            return False
        return False

    def _run_connection(self, conn: PipeConnection) -> None:
        try:
            self._on_connection(conn)
        finally:
            conn.close()
            with self._lock:
                self._connections.discard(conn)
                self._client_threads.discard(threading.current_thread())

    def _accept_loop(self, initial_handle: int) -> None:
        connect_ev = _create_manual_event()
        stop_ev = self._stop_event
        pending_handle: Optional[int] = initial_handle
        try:
            while not self._stopping.is_set():
                if pending_handle is None:
                    try:
                        pending_handle = self._create_pipe_instance(first=False)
                    except PipeError:
                        if self._stopping.is_set():
                            break
                        time.sleep(0.05)
                        continue

                handle = pending_handle
                pending_handle = None

                connected = self._wait_for_client(handle, connect_ev, stop_ev)
                if not connected or self._stopping.is_set():
                    _kernel32.CloseHandle(handle)
                    if self._stopping.is_set():
                        break
                    continue

                conn = PipeConnection(handle, is_server=True, buffer_size=self._buffer_size)
                t = threading.Thread(
                    target=self._run_connection,
                    args=(conn,),
                    name="fb-pipe-conn",
                    daemon=True,
                )
                with self._lock:
                    if self._stopping.is_set():
                        conn.close()
                        break
                    self._connections.add(conn)
                    self._client_threads.add(t)
                t.start()
        finally:
            if pending_handle is not None:
                _kernel32.CloseHandle(pending_handle)
            _kernel32.CloseHandle(connect_ev)

    def start(self) -> None:
        """同步创建首个 Named Pipe 实例后，启动后台 accept 线程。"""
        if self._accept_thread is not None and self._accept_thread.is_alive():
            return
        self._stopping.clear()
        self._stop_event = _create_manual_event()
        # 在返回前同步创建首个实例，调用方立即连接无需竞态等待
        first_handle = self._create_pipe_instance(first=not self._first_instance_created)
        self._first_instance_created = True
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            args=(first_handle,),
            name="fb-pipe-accept",
            daemon=True,
        )
        self._accept_thread.start()

    def serve_forever(self, stop_event: Optional[threading.Event] = None) -> None:
        """启动服务端并阻塞直到 stop() 或外部 stop_event 置位。"""
        self.start()
        try:
            while not self._stopping.is_set():
                if stop_event is not None and stop_event.wait(timeout=0.1):
                    break
                if stop_event is None:
                    time.sleep(0.1)
        finally:
            self.stop()

    def stop(self, timeout: float = 5.0) -> None:
        """优雅中断 accept 与全部连接并回收所有内核句柄。"""
        if self._stopping.is_set() and self._accept_thread is None:
            return
        self._stopping.set()
        stop_ev = self._stop_event
        if stop_ev is not None:
            _kernel32.SetEvent(stop_ev)

        with self._lock:
            conns = list(self._connections)
            threads = list(self._client_threads)

        for conn in conns:
            conn.close()

        accept_thread = self._accept_thread
        if accept_thread is not None and accept_thread is not threading.current_thread():
            accept_thread.join(timeout=timeout)
        self._accept_thread = None

        deadline = time.monotonic() + max(0.2, timeout)
        for t in threads:
            if t is threading.current_thread():
                continue
            rem = max(0.05, deadline - time.monotonic())
            t.join(timeout=rem)

        if self._stop_event is not None:
            _kernel32.CloseHandle(self._stop_event)
            self._stop_event = None

    def __enter__(self) -> "NamedPipeServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


# ---------- 测试与宿主辅助客户端 ----------

def connect_pipe(
    pipe_name: str,
    *,
    timeout: float = 5.0,
    buffer_size: int = DEFAULT_BUFFER_SIZE,
) -> PipeConnection:
    """以全双工 Overlapped 模式连接到指定 Windows Named Pipe。"""
    _ensure_windows()
    full_name = normalize_pipe_name(pipe_name)
    deadline = time.monotonic() + max(0.1, float(timeout))
    flags = FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION
    last_err = 0

    while True:
        handle = _kernel32.CreateFileW(
            full_name,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            flags,
            None,
        )
        if handle is not None and handle != INVALID_HANDLE_VALUE:
            return PipeConnection(int(handle), is_server=False, buffer_size=buffer_size)

        last_err = ctypes.get_last_error()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PipeError(last_err, f"连接 Named Pipe({full_name}) 超时: winerr={last_err}")

        if last_err == ERROR_PIPE_BUSY:
            wait_ms = max(20, min(int(remaining * 1000), 250))
            _kernel32.WaitNamedPipeW(full_name, wait_ms)
        elif last_err == ERROR_FILE_NOT_FOUND:
            time.sleep(min(0.02, remaining))
        elif last_err == ERROR_ACCESS_DENIED:
            raise PermissionError(f"无权访问 Named Pipe({full_name}): winerr={last_err}")
        else:
            raise PipeError(last_err, f"CreateFileW({full_name}) 失败: winerr={last_err}")


class NamedPipeClient:
    """面向测试与上层调用的轻量化 Named Pipe 客户端包装。"""

    def __init__(self, pipe_name: str, *, timeout: float = 5.0) -> None:
        self.pipe_name = normalize_pipe_name(pipe_name)
        self.conn = connect_pipe(self.pipe_name, timeout=timeout)

    def send(self, payload: dict[str, Any], *, flush: bool = False) -> None:
        self.conn.send_message(payload, flush=flush)

    def send_raw(self, raw: bytes) -> None:
        self.conn.send_bytes(raw)

    def recv(self, timeout_ms: int = INFINITE) -> Optional[Any]:
        return self.conn.recv_message(timeout_ms=timeout_ms)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "NamedPipeClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
