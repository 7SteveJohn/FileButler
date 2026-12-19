"""JSON-RPC 2.0 调度器与 backend.api.Api 透明桥接层。

协议契约以 contracts/rpc-protocol-v2.json 为唯一真相源：
- 握手鉴权：$/handshake 使用 hmac.compare_digest 恒定时间比对 Session Token，
  未认证连接拒绝一切其他方法（返回 -32001 Unauthorized），错误 Token 立即断开；
- 控制平面不阻塞：$/handshake、$/ping、$/cancel、$/shutdown 均在读帧循环内联处理，
  即使业务线程池被长任务占满也能毫秒级响应；
- 并发与取消：业务请求进入 ThreadPoolExecutor，自动绑定 per-request threading.Event，
  支持 ContextVar (current_cancel_event / is_cancelled) 与 cancel_event 形参注入两种感知模式；
- 事件流：emit_event 线程安全地向全部已认证连接推送 $/event 通知；
- ApiBridge：按 contracts/rpc-protocol-v2.json 透明挂载 backend.api.Api 方法，
  兼容位置参数 (list) 与关键字参数 (dict)，并劫持 Api._emit 转发为 $/event。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextvars
import ctypes
from ctypes import wintypes
import hmac
import inspect
import json
import logging
import os
from pathlib import Path
import sys
import threading
from typing import Any, Callable, Iterable, Optional

from worker.pipe_server import FrameDecodeError, PipeClosedError, PipeConnection

logger = logging.getLogger("filebutler.worker.rpc")

PROTOCOL_VERSION = "2.0.0"

# 标准 JSON-RPC 2.0 错误码
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

# 应用扩展错误码
ERR_UNAUTHORIZED = -32001
ERR_CANCELLED = -32002
ERR_HANDSHAKE_FAILED = -32003

# 当前工作线程关联的请求取消令牌
_CURRENT_CANCEL_EVENT: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "fb_rpc_cancel_event", default=None
)


def current_cancel_event() -> Optional[threading.Event]:
    """返回当前 RPC 请求绑定的 threading.Event（非 RPC 上下文返回 None）。"""
    return _CURRENT_CANCEL_EVENT.get()


def is_cancelled() -> bool:
    """检查当前 RPC 请求是否已收到 $/cancel 取消信号。"""
    ev = _CURRENT_CANCEL_EVENT.get()
    return bool(ev is not None and ev.is_set())


# ---------- 异常类型 ----------

class RpcError(Exception):
    """可结构化回传客户端的 JSON-RPC 错误。"""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


class InvalidParamsError(RpcError):
    def __init__(self, message: str, data: Any = None) -> None:
        super().__init__(ERR_INVALID_PARAMS, message, data=data)


class RpcCancelledError(RpcError):
    def __init__(self, message: str = "Request cancelled", data: Any = None) -> None:
        super().__init__(ERR_CANCELLED, message, data=data)


# ---------- 进程真实 RSS 采集（纯 ctypes，零第三方依赖） ----------

class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_GET_PROC_MEM_INFO = None
_GET_CURRENT_PROCESS = None

if sys.platform == "win32":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.GetCurrentProcess.argtypes = []
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _GET_CURRENT_PROCESS = _k32.GetCurrentProcess

    for _dll_name, _fn_name in (
        ("psapi", "GetProcessMemoryInfo"),
        ("kernel32", "K32GetProcessMemoryInfo"),
    ):
        try:
            _dll = ctypes.WinDLL(_dll_name, use_last_error=True)
            _fn = getattr(_dll, _fn_name)
            _fn.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            _fn.restype = wintypes.BOOL
            _GET_PROC_MEM_INFO = _fn
            break
        except (OSError, AttributeError):
            continue


def get_process_rss_mb() -> float:
    """读取当前进程的真实常驻工作集内存（MB）。"""
    if sys.platform == "win32" and _GET_PROC_MEM_INFO is not None and _GET_CURRENT_PROCESS is not None:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        if _GET_PROC_MEM_INFO(_GET_CURRENT_PROCESS(), ctypes.byref(pmc), pmc.cb):
            return round(pmc.WorkingSetSize / (1024.0 * 1024.0), 2)
    return 0.0


# ---------- 契约加载 ----------

def default_contract_path() -> Path:
    return Path(__file__).resolve().parent.parent / "contracts" / "rpc-protocol-v2.json"


def load_rpc_contract(contract_path: Optional[str | os.PathLike[str]] = None) -> dict[str, Any]:
    path = Path(contract_path) if contract_path is not None else default_contract_path()
    return json.loads(path.read_text(encoding="utf-8"))


# ---------- 参数解析与绑定辅助 ----------

def _extract_control_params(
    params: Any,
    names: tuple[str, ...],
    *,
    required: tuple[str, ...] = (),
) -> dict[str, Any]:
    """解析控制方法参数，同时兼容 None / dict / list 三种形态。"""
    if params is None:
        out: dict[str, Any] = {}
    elif isinstance(params, dict):
        unknown = set(params.keys()) - set(names)
        if unknown:
            raise InvalidParamsError(f"未知参数: {', '.join(sorted(unknown))}")
        out = dict(params)
    elif isinstance(params, list):
        if len(params) > len(names):
            raise InvalidParamsError(f"参数过多：期望最多 {len(names)} 个，收到 {len(params)} 个")
        out = {names[i]: params[i] for i in range(len(params))}
    else:
        raise InvalidParamsError("params 必须为 object、array 或 null")

    for req in required:
        if req not in out or out[req] is None:
            raise InvalidParamsError(f"缺少必需参数: {req}")
    return out


class _MethodEntry:
    __slots__ = ("name", "handler", "signature", "accepts_cancel", "meta")

    def __init__(
        self,
        name: str,
        handler: Callable[..., Any],
        *,
        accepts_cancel: Optional[bool] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        self.name = name
        self.handler = handler
        self.signature = inspect.signature(handler)
        if accepts_cancel is None:
            self.accepts_cancel = "cancel_event" in self.signature.parameters
        else:
            self.accepts_cancel = bool(accepts_cancel)
        self.meta = dict(meta) if meta else {}

    def invoke(self, params: Any, cancel_event: threading.Event) -> Any:
        if params is None:
            args: tuple[Any, ...] = ()
            kwargs: dict[str, Any] = {}
        elif isinstance(params, list):
            args = tuple(params)
            kwargs = {}
        elif isinstance(params, dict):
            args = ()
            kwargs = dict(params)
        else:
            raise InvalidParamsError("params 必须为 array、object 或 null")

        if self.accepts_cancel and "cancel_event" not in kwargs:
            # 仅当位置参数尚未占满 cancel_event 时自动注入
            param_names = list(self.signature.parameters.keys())
            if "cancel_event" in param_names:
                idx = param_names.index("cancel_event")
                if len(args) <= idx:
                    kwargs["cancel_event"] = cancel_event
            else:
                kwargs["cancel_event"] = cancel_event

        try:
            bound = self.signature.bind(*args, **kwargs)
        except TypeError as e:
            raise InvalidParamsError(f"方法 {self.name} 参数不匹配: {e}") from e

        return self.handler(*bound.args, **bound.kwargs)


class _ConnectionSession:
    """单条 Named Pipe 连接的认证状态与在飞请求取消表。"""

    def __init__(self, conn: PipeConnection) -> None:
        self.conn = conn
        self.authenticated = False
        self.lock = threading.Lock()
        self.active_cancels: dict[Any, tuple[str, threading.Event]] = {}

    def register_cancel(self, req_id: Any, method: str, ev: threading.Event) -> None:
        with self.lock:
            self.active_cancels[req_id] = (method, ev)

    def unregister_cancel(self, req_id: Any) -> None:
        with self.lock:
            self.active_cancels.pop(req_id, None)

    def cancel_request(self, req_id: Any) -> tuple[bool, Optional[str]]:
        with self.lock:
            entry = self.active_cancels.get(req_id)
        if entry is None:
            return False, None
        method, ev = entry
        ev.set()
        return True, method

    def cancel_all(self) -> None:
        with self.lock:
            entries = list(self.active_cancels.values())
            self.active_cancels.clear()
        for _method, ev in entries:
            ev.set()


# ---------- JSON-RPC 2.0 调度器 ----------

class RpcDispatcher:
    """线程安全、读写分离的 JSON-RPC 2.0 调度器。"""

    def __init__(
        self,
        session_token: str,
        *,
        max_workers: int = 8,
        protocol_version: str = PROTOCOL_VERSION,
        data_dir: Optional[str] = None,
        on_handshake: Optional[Callable[[Optional[str], Optional[str]], None]] = None,
        on_sync_outbox: Optional[Callable[[int], int]] = None,
        on_shutdown: Optional[Callable[[str], None]] = None,
    ) -> None:
        if not isinstance(session_token, str) or not session_token:
            raise ValueError("session_token 必须为非空字符串")
        self._token_bytes = session_token.encode("utf-8")
        self.protocol_version = str(protocol_version)
        self.data_dir = data_dir
        self._on_handshake = on_handshake
        self._on_sync_outbox = on_sync_outbox
        self._on_shutdown = on_shutdown

        self._executor = ThreadPoolExecutor(
            max_workers=max(2, int(max_workers)),
            thread_name_prefix="fb-rpc-worker",
        )
        self._handlers_lock = threading.RLock()
        self._handlers: dict[str, _MethodEntry] = {}
        self._cancel_hooks: list[Callable[[Any, str], None]] = []

        self._state_lock = threading.Lock()
        self._auth_conns: set[PipeConnection] = set()
        self._sessions: set[_ConnectionSession] = set()
        self._active_jobs = 0
        self._last_acked_outbox_id = 0
        self._shutting_down = False

        self.shutdown_event = threading.Event()
        self.shutdown_reason: str = ""

    def __repr__(self) -> str:
        # 绝不将 session_token 暴露到 repr / 日志中
        return f"<RpcDispatcher protocol={self.protocol_version!r} methods={len(self._handlers)}>"

    @property
    def active_jobs(self) -> int:
        with self._state_lock:
            return self._active_jobs

    def register(
        self,
        name: str,
        handler: Callable[..., Any],
        *,
        accepts_cancel: Optional[bool] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        if not name or name.startswith("$/"):
            raise ValueError(f"非法业务方法名: {name!r}")
        entry = _MethodEntry(name, handler, accepts_cancel=accepts_cancel, meta=meta)
        with self._handlers_lock:
            self._handlers[name] = entry

    def unregister(self, name: str) -> None:
        with self._handlers_lock:
            self._handlers.pop(name, None)

    def add_cancel_hook(self, hook: Callable[[Any, str], None]) -> None:
        with self._handlers_lock:
            self._cancel_hooks.append(hook)

    def methods(self) -> list[str]:
        with self._handlers_lock:
            return sorted(self._handlers.keys())

    # ---------- 事件推送 ----------

    def emit_event(self, name: str, payload: Any) -> int:
        """线程安全地向所有已认证客户端推送 $/event 通知。返回成功发送的连接数。"""
        frame = {
            "jsonrpc": "2.0",
            "method": "$/event",
            "params": {
                "name": str(name),
                "payload": payload,
            },
        }
        with self._state_lock:
            conns = list(self._auth_conns)
        sent = 0
        for conn in conns:
            try:
                conn.send_message(frame)
                sent += 1
            except (PipeClosedError, OSError):
                continue
            except Exception as e:
                logger.warning("推送 $/event(%s) 失败: %s", name, e)
        return sent

    # ---------- 响应辅助 ----------

    @staticmethod
    def _send_result(conn: PipeConnection, req_id: Any, result: Any) -> None:
        conn.send_message({"jsonrpc": "2.0", "id": req_id, "result": result})

    @staticmethod
    def _send_error(conn: PipeConnection, req_id: Any, code: int, message: str, data: Any = None) -> None:
        err: dict[str, Any] = {"code": int(code), "message": str(message)}
        if data is not None:
            err["data"] = data
        conn.send_message({"jsonrpc": "2.0", "id": req_id, "error": err})

    # ---------- 控制方法 ----------

    def _verify_token(self, provided: Any) -> bool:
        if not isinstance(provided, str) or not provided:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), self._token_bytes)

    def _check_protocol_version(self, version: Any) -> bool:
        if version is None or version == "":
            return True
        if not isinstance(version, str):
            return False
        expected_major = self.protocol_version.split(".", 1)[0]
        got_major = version.split(".", 1)[0]
        return got_major == expected_major

    def _handle_handshake(
        self,
        session: _ConnectionSession,
        req_id: Any,
        params: Any,
        is_notification: bool,
    ) -> bool:
        """处理 $/handshake。返回 True 表示连接可继续；False 表示鉴权失败需立即断开。"""
        try:
            parsed = _extract_control_params(
                params,
                ("token", "data_dir", "protocol_version"),
                required=("token",),
            )
        except RpcError as e:
            if not is_notification:
                self._send_error(session.conn, req_id, e.code, e.message, e.data)
            return False

        if not self._verify_token(parsed.get("token")):
            logger.warning("$/handshake 鉴权失败：无效 Session Token，拒绝连接")
            if not is_notification:
                self._send_error(
                    session.conn,
                    req_id,
                    ERR_UNAUTHORIZED,
                    "Unauthorized: invalid session token",
                )
            return False

        client_ver = parsed.get("protocol_version")
        if not self._check_protocol_version(client_ver):
            if not is_notification:
                self._send_error(
                    session.conn,
                    req_id,
                    ERR_HANDSHAKE_FAILED,
                    f"Incompatible protocol_version: expected {self.protocol_version}",
                )
            return False

        client_data_dir = parsed.get("data_dir")
        if isinstance(client_data_dir, str) and client_data_dir.strip():
            self.data_dir = client_data_dir.strip()

        if self._on_handshake is not None:
            try:
                self._on_handshake(self.data_dir, client_ver)
            except Exception as e:
                logger.exception("on_handshake 回调异常: %s", e)
                if not is_notification:
                    self._send_error(session.conn, req_id, ERR_INTERNAL, f"Handshake hook failed: {e}")
                return False

        session.authenticated = True
        with self._state_lock:
            self._auth_conns.add(session.conn)

        if not is_notification:
            self._send_result(
                session.conn,
                req_id,
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "version": self.protocol_version,
                },
            )
        return True

    def _handle_ping(self, conn: PipeConnection, req_id: Any, is_notification: bool) -> None:
        if is_notification:
            return
        self._send_result(
            conn,
            req_id,
            {
                "ok": True,
                "pid": os.getpid(),
                "rss_mb": get_process_rss_mb(),
                "active_jobs": self.active_jobs,
            },
        )

    def _handle_cancel(
        self,
        session: _ConnectionSession,
        req_id: Any,
        params: Any,
        is_notification: bool,
    ) -> None:
        try:
            parsed = _extract_control_params(params, ("id",), required=("id",))
        except RpcError as e:
            if not is_notification:
                self._send_error(session.conn, req_id, e.code, e.message, e.data)
            return

        target_id = parsed["id"]
        found, method = session.cancel_request(target_id)
        if found and method is not None:
            with self._handlers_lock:
                hooks = list(self._cancel_hooks)
            for hook in hooks:
                try:
                    hook(target_id, method)
                except Exception as e:
                    logger.warning("cancel hook 异常(%s): %s", method, e)

        if not is_notification:
            self._send_result(session.conn, req_id, {"ok": True, "cancelled": found})

    def _handle_sync_outbox(self, params: Any) -> dict[str, Any]:
        parsed = _extract_control_params(params, ("max_id",), required=("max_id",))
        raw_max_id = parsed["max_id"]
        if isinstance(raw_max_id, bool) or not isinstance(raw_max_id, int) or raw_max_id < 0:
            raise InvalidParamsError("max_id 必须为非负整数")

        if self._on_sync_outbox is not None:
            acked = int(self._on_sync_outbox(raw_max_id))
            return {"acked": acked}

        with self._state_lock:
            if raw_max_id > self._last_acked_outbox_id:
                acked = raw_max_id - self._last_acked_outbox_id
                self._last_acked_outbox_id = raw_max_id
            else:
                acked = 0
        return {"acked": acked}

    @staticmethod
    def _flush_with_timeout(conn: PipeConnection, timeout: float = 0.25) -> None:
        """短暂等待客户端读走响应缓冲区，避免立即 DisconnectNamedPipe 导致尾帧丢失。"""
        done = threading.Event()

        def _do_flush() -> None:
            try:
                conn.flush()
            except Exception:
                pass
            finally:
                done.set()

        t = threading.Thread(target=_do_flush, name="fb-rpc-flush", daemon=True)
        t.start()
        done.wait(timeout=timeout)

    def _handle_shutdown(
        self,
        session: _ConnectionSession,
        req_id: Any,
        params: Any,
        is_notification: bool,
    ) -> None:
        reason = ""
        try:
            parsed = _extract_control_params(params, ("reason",))
            if parsed.get("reason") is not None:
                reason = str(parsed["reason"])
        except RpcError as e:
            if not is_notification:
                self._send_error(session.conn, req_id, e.code, e.message, e.data)
            return

        if not is_notification:
            try:
                self._send_result(session.conn, req_id, {"ok": True})
                self._flush_with_timeout(session.conn, timeout=0.25)
            except (PipeClosedError, OSError):
                pass

        self.shutdown_reason = reason
        self.shutdown_event.set()
        if self._on_shutdown is not None:
            try:
                self._on_shutdown(reason)
            except Exception as e:
                logger.warning("on_shutdown 回调异常: %s", e)

    # ---------- 业务请求工作线程执行 ----------

    def _run_job(
        self,
        session: _ConnectionSession,
        req_id: Any,
        is_notification: bool,
        method: str,
        fn: Callable[[threading.Event], Any],
        cancel_event: threading.Event,
    ) -> None:
        token = _CURRENT_CANCEL_EVENT.set(cancel_event)
        try:
            result = fn(cancel_event)
            if not is_notification:
                try:
                    self._send_result(session.conn, req_id, result)
                except (TypeError, ValueError) as ser_err:
                    self._send_error(
                        session.conn,
                        req_id,
                        ERR_INTERNAL,
                        f"结果序列化失败: {ser_err}",
                    )
        except RpcError as e:
            if not is_notification:
                try:
                    self._send_error(session.conn, req_id, e.code, e.message, e.data)
                except (PipeClosedError, OSError):
                    pass
        except Exception as e:
            logger.exception("RPC 方法 %s 执行异常", method)
            if not is_notification:
                try:
                    self._send_error(
                        session.conn,
                        req_id,
                        ERR_INTERNAL,
                        str(e),
                        data={"type": type(e).__name__},
                    )
                except (PipeClosedError, OSError):
                    pass
        except (PipeClosedError, OSError):
            pass
        finally:
            _CURRENT_CANCEL_EVENT.reset(token)
            if not is_notification:
                session.unregister_cancel(req_id)
            with self._state_lock:
                self._active_jobs = max(0, self._active_jobs - 1)

    def _submit_job(
        self,
        session: _ConnectionSession,
        req_id: Any,
        is_notification: bool,
        method: str,
        fn: Callable[[threading.Event], Any],
    ) -> None:
        cancel_event = threading.Event()
        if not is_notification:
            session.register_cancel(req_id, method, cancel_event)
        with self._state_lock:
            if self._shutting_down:
                if not is_notification:
                    session.unregister_cancel(req_id)
                    self._send_error(session.conn, req_id, ERR_INTERNAL, "Server is shutting down")
                return
            self._active_jobs += 1
        try:
            self._executor.submit(
                self._run_job,
                session,
                req_id,
                is_notification,
                method,
                fn,
                cancel_event,
            )
        except RuntimeError:
            with self._state_lock:
                self._active_jobs = max(0, self._active_jobs - 1)
            if not is_notification:
                session.unregister_cancel(req_id)
                self._send_error(session.conn, req_id, ERR_INTERNAL, "Worker pool closed")

    # ---------- 连接主循环 ----------

    def handle_connection(self, conn: PipeConnection) -> None:
        """单条 Named Pipe 连接的读帧与分发循环（供 NamedPipeServer 回调）。"""
        session = _ConnectionSession(conn)
        with self._state_lock:
            self._sessions.add(session)
        try:
            while not self.shutdown_event.is_set():
                try:
                    msg = conn.recv_message()
                except FrameDecodeError as e:
                    try:
                        self._send_error(conn, None, ERR_PARSE, f"Parse error: {e}")
                    except (PipeClosedError, OSError):
                        break
                    continue
                except (PipeClosedError, OSError):
                    break

                if msg is None:
                    break

                if not isinstance(msg, dict):
                    try:
                        self._send_error(conn, None, ERR_INVALID_REQUEST, "Invalid Request: expected JSON object")
                    except (PipeClosedError, OSError):
                        break
                    continue

                is_notification = "id" not in msg
                req_id = msg.get("id")
                method = msg.get("method")
                params = msg.get("params")

                if msg.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
                    if not is_notification:
                        try:
                            self._send_error(conn, req_id, ERR_INVALID_REQUEST, "Invalid Request")
                        except (PipeClosedError, OSError):
                            break
                    continue

                # 1. 未认证门禁：只允许 $/handshake
                if not session.authenticated:
                    if method == "$/handshake":
                        try:
                            ok = self._handle_handshake(session, req_id, params, is_notification)
                        except (PipeClosedError, OSError):
                            break
                        if not ok:
                            # 短暂刷新确保客户端读到错误响应后再断开，但不被恶意客户端无限卡住
                            self._flush_with_timeout(conn, timeout=0.25)
                            break
                    else:
                        if not is_notification:
                            try:
                                self._send_error(
                                    conn,
                                    req_id,
                                    ERR_UNAUTHORIZED,
                                    "Unauthorized: handshake required",
                                )
                            except (PipeClosedError, OSError):
                                break
                    continue

                # 2. 已认证控制方法（内联响应，永不被线程池阻塞）
                if method == "$/handshake":
                    try:
                        ok = self._handle_handshake(session, req_id, params, is_notification)
                    except (PipeClosedError, OSError):
                        break
                    if not ok:
                        break
                    continue

                if method == "$/ping":
                    try:
                        self._handle_ping(conn, req_id, is_notification)
                    except (PipeClosedError, OSError):
                        break
                    continue

                if method == "$/cancel":
                    try:
                        self._handle_cancel(session, req_id, params, is_notification)
                    except (PipeClosedError, OSError):
                        break
                    continue

                if method == "$/shutdown":
                    self._handle_shutdown(session, req_id, params, is_notification)
                    break

                if method == "$/sync_outbox":
                    self._submit_job(
                        session,
                        req_id,
                        is_notification,
                        method,
                        lambda _ev, p=params: self._handle_sync_outbox(p),
                    )
                    continue

                # 3. 业务方法派发
                with self._handlers_lock:
                    entry = self._handlers.get(method)

                if entry is None:
                    if not is_notification:
                        try:
                            self._send_error(conn, req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")
                        except (PipeClosedError, OSError):
                            break
                    continue

                self._submit_job(
                    session,
                    req_id,
                    is_notification,
                    method,
                    lambda ev, e=entry, p=params: e.invoke(p, ev),
                )
        finally:
            session.cancel_all()
            with self._state_lock:
                self._auth_conns.discard(conn)
                self._sessions.discard(session)
            conn.close()

    def shutdown(self, *, wait: bool = True) -> None:
        """置位关闭状态、取消所有在飞请求并释放线程池。"""
        with self._state_lock:
            self._shutting_down = True
            sessions = list(self._sessions)
        self.shutdown_event.set()
        for session in sessions:
            session.cancel_all()
        self._executor.shutdown(wait=wait, cancel_futures=True)


# ---------- backend.api.Api 透明桥接 ----------

DEFAULT_BRIDGE_OWNERS = ("sidecar", "hybrid", "rust")


class ApiBridge:
    """将 backend.api.Api 实例按 contracts/rpc-protocol-v2.json 透明挂载到 RpcDispatcher。

    同时劫持 Api._emit(name, payload) 实时转发为 JSON-RPC $/event 通知。
    """

    def __init__(
        self,
        api: Any,
        dispatcher: RpcDispatcher,
        *,
        contract_path: Optional[str | os.PathLike[str]] = None,
        owners: Iterable[str] = DEFAULT_BRIDGE_OWNERS,
    ) -> None:
        self.api = api
        self.dispatcher = dispatcher
        self.contract = load_rpc_contract(contract_path)
        self.owners = frozenset(owners)
        self.contract_methods: dict[str, dict[str, Any]] = dict(self.contract.get("methods", {}))
        self.registered_methods: list[str] = []
        self._orig_emit: Optional[Callable[[str, Any], None]] = None
        self._bound = False

    def bind(self) -> list[str]:
        """按契约注册业务方法并劫持 Api._emit。返回成功挂载的方法名列表。"""
        if self._bound:
            return list(self.registered_methods)

        mounted: list[str] = []
        for method_name, spec in self.contract_methods.items():
            owner = spec.get("owner")
            if owner == "host_internal" or owner not in self.owners:
                continue
            fn = getattr(self.api, method_name, None)
            if not callable(fn):
                continue
            self.dispatcher.register(method_name, fn, meta=spec)
            mounted.append(method_name)

        # 劫持 Api._emit -> $/event 推送
        self._orig_emit = getattr(self.api, "_emit", None)

        def _rpc_emit(name: str, payload: Any) -> None:
            self.dispatcher.emit_event(name, payload)

        setattr(self.api, "_emit", _rpc_emit)

        # 协同取消钩子：$/cancel 命中 ask 时同步置位 Api 的流式问答取消令牌
        def _on_cancel(_req_id: Any, method_name: str) -> None:
            if method_name == "ask":
                cancel_fn = getattr(self.api, "ask_cancel", None)
                if callable(cancel_fn):
                    cancel_fn()

        self.dispatcher.add_cancel_hook(_on_cancel)
        self.registered_methods = sorted(mounted)
        self._bound = True
        return list(self.registered_methods)

    def unbind(self) -> None:
        """卸载已挂载的方法并恢复 Api._emit。"""
        if not self._bound:
            return
        for method_name in self.registered_methods:
            self.dispatcher.unregister(method_name)
        if self._orig_emit is not None:
            setattr(self.api, "_emit", self._orig_emit)
        self.registered_methods = []
        self._bound = False
