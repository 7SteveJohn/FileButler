"""FileButler v2.0.0 Phase 1 Lane C 全链路真实 Windows Named Pipe RPC 验收测试。

验证清单：
1. Owner-only DACL 安全描述符（含真实内核句柄 DACL 校验）与同用户连接；
2. 拒绝未握手调用与错误 Session Token（恒定时间校验 + 断连 + 不泄露密钥）；
3. 正确 Token 握手 + $/ping 返回真实 PID / RSS / active_jobs + 控制方法与错误码；
4. 读写分离并发调用 + 模拟长任务运行中 $/ping 不阻塞 + $/cancel 毫秒级生效；
5. $/event 线程安全实时流式推送（多线程并发 + UTF-8 中文完整送达）；
6. 位置参数 (list) & 关键字参数 (dict) + ApiBridge 真实沙盒调用 app_version/add_tag/list_tags 及 _emit 劫持；
7. 真实子进程端到端测试（python -m worker --pipe ... --data-dir ... --token-stdin）及 $/shutdown 干净退出；
8. FB_WORKER_TOKEN 环境变量模式与缺失 Token 拒绝启动。

所有测试均使用独立临时 APPDATA 沙盒与随机 UUID Named Pipe，绝不触碰任何真实用户数据目录。
"""
from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import queue
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

# ---- 在导入任何 backend 模块前完成 APPDATA 沙盒隔离 ----
_SANDBOX_ROOT = tempfile.mkdtemp(prefix="fb_v200_rpc_")
os.environ["APPDATA"] = _SANDBOX_ROOT
os.environ["FB_SKIP_WATCHER"] = "1"
atexit.register(lambda: shutil.rmtree(_SANDBOX_ROOT, ignore_errors=True))

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.pipe_server import (  # noqa: E402
    NamedPipeClient,
    NamedPipeServer,
    build_owner_only_sddl,
    get_current_user_sid,
)
from worker.rpc import (  # noqa: E402
    ERR_CANCELLED,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    ERR_UNAUTHORIZED,
    PROTOCOL_VERSION,
    ApiBridge,
    RpcCancelledError,
    RpcDispatcher,
    is_cancelled,
)

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {name}" + (f" -> {detail}" if detail else ""), flush=True)


def _new_pipe_name() -> str:
    return f"\\\\.\\pipe\\filebutler-test-{uuid.uuid4().hex}"


def _is_process_alive(pid: int) -> bool:
    """使用 Win32 OpenProcess + GetExitCodeProcess 检查指定 PID 是否仍在运行。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return int(code.value) == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(h)


def _query_handle_dacl_sddl(handle: int) -> str:
    """使用 Win32 GetSecurityInfo 读取已打开内核句柄的真实 DACL SDDL 字符串。"""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    SE_KERNEL_OBJECT = 6
    DACL_SECURITY_INFORMATION = 0x00000004
    SDDL_REVISION_1 = 1

    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD

    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    sd_ptr = wintypes.LPVOID()
    rc = advapi32.GetSecurityInfo(
        handle,
        SE_KERNEL_OBJECT,
        DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(sd_ptr),
    )
    if rc != 0 or not sd_ptr.value:
        return ""
    try:
        sddl_ptr = wintypes.LPWSTR()
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd_ptr,
            SDDL_REVISION_1,
            DACL_SECURITY_INFORMATION,
            ctypes.byref(sddl_ptr),
            None,
        )
        if not ok or not sddl_ptr.value:
            return ""
        try:
            return str(sddl_ptr.value)
        finally:
            kernel32.LocalFree(sddl_ptr)
    finally:
        kernel32.LocalFree(sd_ptr)


class _AsyncRpcClient:
    """支持并发请求与实时 $/event 接收的测试客户端辅助。"""

    def __init__(self, pipe_name: str, timeout: float = 5.0) -> None:
        self._client = NamedPipeClient(pipe_name, timeout=timeout)
        self._lock = threading.Lock()
        self._next_id = 1
        self._waiters: dict[int, queue.Queue] = {}
        self.events: queue.Queue = queue.Queue()
        self.parse_errors: queue.Queue = queue.Queue()
        self._eof = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        try:
            while True:
                msg = self._client.recv()
                if msg is None:
                    break
                if isinstance(msg, dict) and msg.get("method") == "$/event":
                    self.events.put(msg)
                    continue
                if isinstance(msg, dict) and "id" in msg:
                    req_id = msg.get("id")
                    if req_id is None:
                        self.parse_errors.put(msg)
                        continue
                    with self._lock:
                        q = self._waiters.get(req_id)
                    if q is not None:
                        q.put(msg)
        except Exception:
            pass
        finally:
            self._eof.set()
            with self._lock:
                for q in self._waiters.values():
                    q.put(None)

    def send_request(self, method: str, params=None) -> tuple[int, queue.Queue]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            q: queue.Queue = queue.Queue()
            self._waiters[req_id] = q
        frame: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            frame["params"] = params
        self._client.send(frame)
        return req_id, q

    def wait_response(self, req_id: int, q: queue.Queue, timeout: float = 5.0):
        try:
            return q.get(timeout=timeout)
        finally:
            with self._lock:
                self._waiters.pop(req_id, None)

    def call(self, method: str, params=None, timeout: float = 5.0):
        req_id, q = self.send_request(method, params)
        return self.wait_response(req_id, q, timeout=timeout)

    def notify(self, method: str, params=None) -> None:
        frame: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            frame["params"] = params
        self._client.send(frame)

    def send_raw(self, raw: bytes) -> None:
        self._client.send_raw(raw)

    def wait_eof(self, timeout: float = 3.0) -> bool:
        return self._eof.wait(timeout=timeout)

    def close(self) -> None:
        self._client.close()
        self._reader.join(timeout=2.0)

    def __enter__(self) -> "_AsyncRpcClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


# ---------- 用例 1：Owner-only 安全描述符与 Named Pipe DACL 核验 ----------

def test_owner_only_security_descriptor() -> None:
    sid = get_current_user_sid()
    sddl = build_owner_only_sddl()
    check("获取当前用户 SID 成功", bool(sid and sid.startswith("S-1-")), str(sid))
    check("Owner-only SDDL 含受保护 DACL 与当前用户 SID",
          sddl.startswith("D:P") and (sid in sddl) and "WD" not in sddl,
          sddl)

    pipe_name = _new_pipe_name()
    token = secrets.token_hex(24)
    dispatcher = RpcDispatcher(token)
    with NamedPipeServer(pipe_name, dispatcher.handle_connection, owner_only=True) as server:
        check("NamedPipeServer 成功应用安全描述符",
              server.security_applied and server.security_sddl == sddl,
              f"applied={server.security_applied} note={server.security_note}")
        with NamedPipeClient(pipe_name) as client:
            kernel_dacl = _query_handle_dacl_sddl(client.conn._handle)
            # 在 Windows 内置 Administrator 账号（RID -500，如 GitHub Actions runneradmin）下，
            # ConvertSecurityDescriptorToStringSecurityDescriptorW 会将该 SID 缩写为 SDDL 别名 LA。
            owner_in_dacl = (sid in kernel_dacl) or (sid.endswith("-500") and ";LA)" in kernel_dacl)
            check("内核 Named Pipe 句柄 DACL 含当前用户 SID 且不含 Everyone(WD)",
                  bool(kernel_dacl) and kernel_dacl.startswith("D:P") and owner_in_dacl and ";WD)" not in kernel_dacl,
                  kernel_dacl)
    dispatcher.shutdown()


# ---------- 用例 2：未握手拒绝 & 错误 Token 拒绝 ----------

def test_auth_and_handshake_security() -> None:
    pipe_name = _new_pipe_name()
    token = secrets.token_hex(32)
    dispatcher = RpcDispatcher(token)
    dispatcher.register("echo", lambda text: {"echo": text})
    check("RpcDispatcher.__repr__ 绝不暴露 Token", token not in repr(dispatcher))

    with NamedPipeServer(pipe_name, dispatcher.handle_connection, owner_only=True):
        # 2.1 未握手调用 $/ping 与业务方法一律拒绝
        with _AsyncRpcClient(pipe_name) as cli:
            r_ping = cli.call("$/ping")
            check("未握手调用 $/ping 返回 -32001",
                  isinstance(r_ping, dict) and r_ping.get("error", {}).get("code") == ERR_UNAUTHORIZED,
                  str(r_ping))
            r_echo = cli.call("echo", ["hello"])
            check("未握手调用业务方法返回 -32001",
                  isinstance(r_echo, dict) and r_echo.get("error", {}).get("code") == ERR_UNAUTHORIZED,
                  str(r_echo))
            r_shut = cli.call("$/shutdown", {"reason": "unauth"})
            check("未握手调用 $/shutdown 返回 -32001 且不触发关闭",
                  isinstance(r_shut, dict)
                  and r_shut.get("error", {}).get("code") == ERR_UNAUTHORIZED
                  and not dispatcher.shutdown_event.is_set(),
                  str(r_shut))

        # 2.2 错误 Token 握手拒绝并断开连接
        with _AsyncRpcClient(pipe_name) as cli:
            wrong_token = token[:-1] + ("0" if token[-1] != "0" else "1")
            r_bad = cli.call("$/handshake", {"token": wrong_token, "protocol_version": PROTOCOL_VERSION})
            err = (r_bad or {}).get("error", {})
            check("错误 Token 返回 -32001 且错误文本不含真实密钥",
                  err.get("code") == ERR_UNAUTHORIZED and token not in json.dumps(r_bad),
                  str(r_bad))
            check("错误 Token 后服务端主动断开管道连接", cli.wait_eof(timeout=3.0))

        # 2.3 正确 Token 握手成功 + $/ping 返回真实 PID / RSS
        with _AsyncRpcClient(pipe_name) as cli:
            r_ok = cli.call(
                "$/handshake",
                {"token": token, "data_dir": _SANDBOX_ROOT, "protocol_version": PROTOCOL_VERSION},
            )
            res = (r_ok or {}).get("result", {})
            check("正确 Token 握手成功返回 ok/pid/version",
                  res.get("ok") is True and res.get("pid") == os.getpid() and res.get("version") == PROTOCOL_VERSION,
                  str(r_ok))

            r_ping = cli.call("$/ping")
            ping_res = (r_ping or {}).get("result", {})
            check("$/ping 返回真实 PID、正数 RSS(MB) 与 active_jobs=0",
                  ping_res.get("ok") is True
                  and ping_res.get("pid") == os.getpid()
                  and isinstance(ping_res.get("rss_mb"), (int, float))
                  and ping_res["rss_mb"] > 0.0
                  and ping_res.get("active_jobs") == 0,
                  str(r_ping))

            # 控制方法 $/sync_outbox & 协议错误处理
            r_sync1 = cli.call("$/sync_outbox", {"max_id": 15})
            r_sync2 = cli.call("$/sync_outbox", [20])
            r_sync_bad = cli.call("$/sync_outbox", {"max_id": -1})
            check("$/sync_outbox 正确累计 acked 并校验参数",
                  (r_sync1 or {}).get("result") == {"acked": 15}
                  and (r_sync2 or {}).get("result") == {"acked": 5}
                  and (r_sync_bad or {}).get("error", {}).get("code") == ERR_INVALID_PARAMS,
                  f"{r_sync1} / {r_sync2} / {r_sync_bad}")

            # 错误码校验：未知方法、参数不匹配、非法 JSON、非法请求
            r_nf = cli.call("nonexistent_method_xyz")
            check("未知方法返回 -32601",
                  (r_nf or {}).get("error", {}).get("code") == ERR_METHOD_NOT_FOUND, str(r_nf))
            r_ip = cli.call("echo", {"bad_kw": 1})
            check("参数不匹配返回 -32602",
                  (r_ip or {}).get("error", {}).get("code") == ERR_INVALID_PARAMS, str(r_ip))

            cli.send_raw(b"{broken-json\n")
            parse_err = cli.parse_errors.get(timeout=3.0)
            check("非法 JSON 帧返回 -32700 Parse error",
                  isinstance(parse_err, dict) and parse_err.get("error", {}).get("code") == ERR_PARSE,
                  str(parse_err))

            r_inv = cli.call("echo", ["after_parse_err"])
            check("Parse error 后同一连接仍可正常继续服务",
                  (r_inv or {}).get("result") == {"echo": "after_parse_err"}, str(r_inv))

        # 独立测 -32600 Invalid Request
        with NamedPipeClient(pipe_name) as raw_cli:
            raw_cli.send({"jsonrpc": "1.0", "id": 42, "method": "echo"})
            resp_inv = raw_cli.recv(timeout_ms=3000)
            check("非法 JSON-RPC 版本返回 -32600 Invalid Request",
                  isinstance(resp_inv, dict)
                  and resp_inv.get("id") == 42
                  and resp_inv.get("error", {}).get("code") == ERR_INVALID_REQUEST,
                  str(resp_inv))

    dispatcher.shutdown()


# ---------- 用例 3：并发长任务 + 不阻塞 $/ping + $/cancel 毫秒级取消 ----------

def test_concurrency_and_cancel() -> None:
    pipe_name = _new_pipe_name()
    token = secrets.token_hex(24)
    # 故意设置 max_workers=2 并同时提交 2 个长任务占满线程池，验证控制面 $/ping 与 $/cancel 绝不被阻塞
    dispatcher = RpcDispatcher(token, max_workers=2)

    started_a = threading.Event()
    started_b = threading.Event()

    def slow_param_cancel(tag: str, wait_sec: float = 10.0, cancel_event=None):
        t0 = time.perf_counter()
        started_a.set()
        if cancel_event is not None and cancel_event.wait(timeout=wait_sec):
            raise RpcCancelledError(f"cancelled:{tag}", data={"elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)})
        return {"tag": tag, "finished": True}

    def slow_ctx_cancel(wait_sec: float = 10.0):
        t0 = time.perf_counter()
        started_b.set()
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if is_cancelled():
                return {"cancelled": True, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
            time.sleep(0.01)
        return {"cancelled": False}

    def quick_add(a: int, b: int = 10):
        return {"sum": a + b}

    dispatcher.register("slow_param_cancel", slow_param_cancel)
    dispatcher.register("slow_ctx_cancel", slow_ctx_cancel)
    dispatcher.register("quick_add", quick_add)

    with NamedPipeServer(pipe_name, dispatcher.handle_connection, owner_only=True):
        with _AsyncRpcClient(pipe_name) as cli:
            hs = cli.call("$/handshake", [token, _SANDBOX_ROOT, PROTOCOL_VERSION])
            check("list 形式参数 $/handshake 成功", (hs or {}).get("result", {}).get("ok") is True, str(hs))

            id_a, q_a = cli.send_request("slow_param_cancel", {"tag": "jobA", "wait_sec": 10.0})
            id_b, q_b = cli.send_request("slow_ctx_cancel", [10.0])

            check("两个并发长任务均已进入执行态（占满 max_workers=2）",
                  started_a.wait(timeout=3.0) and started_b.wait(timeout=3.0))

            # 线程池 100% 满载期间，控制面 $/ping 必须毫秒级响应
            t_ping = time.perf_counter()
            r_ping = cli.call("$/ping", timeout=2.0)
            ping_ms = (time.perf_counter() - t_ping) * 1000.0
            check("线程池满载期间 $/ping 毫秒级响应且反映 active_jobs>=2",
                  (r_ping or {}).get("result", {}).get("ok") is True
                  and (r_ping or {}).get("result", {}).get("active_jobs", 0) >= 2
                  and ping_ms < 500.0,
                  f"ping_ms={ping_ms:.1f} resp={r_ping}")

            # 下发 $/cancel 通知，验证线程池满载下两个长任务均在毫秒级取消
            t_cancel = time.perf_counter()
            cli.notify("$/cancel", {"id": id_a})
            cli.notify("$/cancel", [id_b])

            resp_a = cli.wait_response(id_a, q_a, timeout=3.0)
            resp_b = cli.wait_response(id_b, q_b, timeout=3.0)
            cancel_ms = (time.perf_counter() - t_cancel) * 1000.0

            check("cancel_event 参数模式长任务收到 -32002 Cancelled",
                  isinstance(resp_a, dict) and resp_a.get("error", {}).get("code") == ERR_CANCELLED,
                  str(resp_a))
            check("ContextVar is_cancelled() 模式长任务及时感知取消",
                  isinstance(resp_b, dict) and resp_b.get("result", {}).get("cancelled") is True,
                  str(resp_b))
            check("$/cancel 取消响应时间 < 500ms（毫秒级）",
                  cancel_ms < 500.0, f"cancel_ms={cancel_ms:.1f}")

            # 取消释放工作线程后，并发短任务与长任务并发校验
            started_a.clear()
            id_a2, q_a2 = cli.send_request("slow_param_cancel", {"tag": "jobA2", "wait_sec": 10.0})
            check("第二轮单长任务进入执行态", started_a.wait(timeout=3.0))
            r_quick = cli.call("quick_add", [7, 8], timeout=2.0)
            check("长任务运行期间短 RPC 在空闲工作线程正常并发返回",
                  (r_quick or {}).get("result") == {"sum": 15}, str(r_quick))
            cli.notify("$/cancel", {"id": id_a2})
            resp_a2 = cli.wait_response(id_a2, q_a2, timeout=3.0)
            check("第二轮长任务也被 $/cancel 取消",
                  isinstance(resp_a2, dict) and resp_a2.get("error", {}).get("code") == ERR_CANCELLED,
                  str(resp_a2))

            # 稍等工作线程 finally 递减 active_jobs
            deadline = time.monotonic() + 2.0
            active_after = -1
            while time.monotonic() < deadline:
                p_after = cli.call("$/ping")
                active_after = (p_after or {}).get("result", {}).get("active_jobs", -1)
                if active_after == 0:
                    break
                time.sleep(0.02)
            check("取消完成后 active_jobs 归零", active_after == 0, f"active_after={active_after}")

    dispatcher.shutdown()


# ---------- 用例 4：$/event 线程安全实时流式推送 ----------

def test_streaming_events() -> None:
    pipe_name = _new_pipe_name()
    token = secrets.token_hex(24)
    dispatcher = RpcDispatcher(token)

    with NamedPipeServer(pipe_name, dispatcher.handle_connection, owner_only=True):
        with _AsyncRpcClient(pipe_name) as cli:
            hs = cli.call("$/handshake", {"token": token})
            check("事件测试握手成功", (hs or {}).get("result", {}).get("ok") is True)

            def producer(worker_idx: int) -> None:
                for seq in range(10):
                    dispatcher.emit_event(
                        "ask_delta",
                        {"worker": worker_idx, "seq": seq, "token": f"片段-{worker_idx}-{seq}"},
                    )

            threads = [threading.Thread(target=producer, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            received = []
            deadline = time.monotonic() + 5.0
            while len(received) < 40 and time.monotonic() < deadline:
                try:
                    ev = cli.events.get(timeout=0.2)
                    received.append(ev)
                except queue.Empty:
                    continue

            pairs = {
                (e["params"]["payload"]["worker"], e["params"]["payload"]["seq"])
                for e in received
                if e.get("jsonrpc") == "2.0"
                and e.get("method") == "$/event"
                and e.get("params", {}).get("name") == "ask_delta"
            }
            check("多线程并发推送 40 条含中文 $/event 全部实时完整送达",
                  len(received) == 40 and len(pairs) == 40,
                  f"received={len(received)} unique_pairs={len(pairs)}")

    dispatcher.shutdown()


# ---------- 用例 5：ApiBridge 真实沙盒挂载、位置/关键字参数与 _emit 劫持 ----------

def test_api_bridge_in_sandbox() -> None:
    from backend import db
    from backend.api import Api

    # 双重防线：绝不允许沙盒外任何路径
    sandbox_norm = os.path.normcase(os.path.abspath(_SANDBOX_ROOT))
    check("backend.db.APP_DIR 严格隔离在临时沙盒内",
          os.path.normcase(os.path.abspath(db.APP_DIR)).startswith(sandbox_norm),
          f"APP_DIR={db.APP_DIR} DB_PATH={db.DB_PATH}")

    api = Api()
    token = secrets.token_hex(24)
    dispatcher = RpcDispatcher(token)
    bridge = ApiBridge(api, dispatcher)
    mounted = bridge.bind()

    check("ApiBridge 挂载全部非 host_internal 契约方法",
          len(mounted) >= 200 and "app_version" in mounted and "list_tags" in mounted and "ask" in mounted,
          f"mounted_count={len(mounted)}")
    check("ApiBridge 排除 host_internal 方法（如 set_window）",
          "set_window" not in dispatcher.methods() and "start_services" not in dispatcher.methods())

    pipe_name = _new_pipe_name()
    with NamedPipeServer(pipe_name, dispatcher.handle_connection, owner_only=True):
        with _AsyncRpcClient(pipe_name) as cli:
            cli.call("$/handshake", {"token": token, "protocol_version": PROTOCOL_VERSION})

            r_ver = cli.call("app_version")
            ver_res = (r_ver or {}).get("result", {})
            check("ApiBridge 真实调用 app_version 成功",
                  ver_res.get("name") == "FileButler" and bool(ver_res.get("version")),
                  str(r_ver))

            # 位置参数 list 调用 add_tag
            r_add1 = cli.call("add_tag", ["财务报销"])
            # 关键字参数 dict 调用 add_tag
            r_add2 = cli.call("add_tag", {"name": "科研论文"})
            r_list = cli.call("list_tags", [])
            tag_names = [t["name"] for t in (r_list or {}).get("result", {}).get("tags", [])]
            check("ApiBridge 同时支持位置参数与关键字参数调用 add_tag / list_tags",
                  (r_add1 or {}).get("result", {}).get("ok") is True
                  and (r_add2 or {}).get("result", {}).get("ok") is True
                  and "财务报销" in tag_names and "科研论文" in tag_names,
                  f"add1={r_add1} add2={r_add2} tags={tag_names}")

            # 劫持 Api._emit -> $/event
            api._emit("kb_index_progress", {"folder_id": 1, "i": 3, "n": 10, "detail": "索引中"})
            ev = cli.events.get(timeout=3.0)
            check("Api._emit 被劫持并实时推送为 $/event 通知",
                  ev.get("method") == "$/event"
                  and ev.get("params", {}).get("name") == "kb_index_progress"
                  and ev.get("params", {}).get("payload", {}).get("detail") == "索引中",
                  str(ev))

    bridge.unbind()
    dispatcher.shutdown()


# ---------- 用例 6：子进程端到端测试（--token-stdin + $/shutdown 干净退出） ----------

def test_subprocess_e2e_token_stdin() -> None:
    pipe_name = _new_pipe_name()
    token = secrets.token_hex(32)
    sub_data_dir = os.path.join(_SANDBOX_ROOT, f"sub_stdin_{uuid.uuid4().hex[:8]}")
    os.makedirs(sub_data_dir, exist_ok=True)

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["FB_SKIP_WATCHER"] = "1"
    env.pop("FB_WORKER_TOKEN", None)

    cmd = [
        sys.executable,
        "-m",
        "worker",
        "--pipe",
        pipe_name,
        "--data-dir",
        sub_data_dir,
        "--token-stdin",
    ]
    check("命令行参数绝不包含 Session Token", all(token not in arg for arg in cmd))

    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    stdout_rest = ""
    stderr_text = ""
    ready_line = ""
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(token + "\n")
        proc.stdin.flush()
        proc.stdin.close()

        # 读取就绪行（带超时保护，防阻塞）
        ready_q: queue.Queue = queue.Queue()

        def _read_ready() -> None:
            try:
                ready_q.put(proc.stdout.readline())
            except Exception as e:
                ready_q.put(e)

        t_rd = threading.Thread(target=_read_ready, daemon=True)
        t_rd.start()
        try:
            item = ready_q.get(timeout=15.0)
            if isinstance(item, str):
                ready_line = item.strip()
        except queue.Empty:
            ready_line = ""

        try:
            ready_obj = json.loads(ready_line) if ready_line else {}
        except json.JSONDecodeError:
            ready_obj = {}
        # Windows .venv/Scripts/python.exe 为 venvlauncher stub，真实解释器 PID 为其子进程 PID
        worker_pid = ready_obj.get("pid")
        check("子进程输出合法 JSON 就绪信号（真实独立存活 PID 且不含 Token）",
              ready_obj.get("ready") is True
              and isinstance(worker_pid, int)
              and worker_pid > 0
              and worker_pid != os.getpid()
              and _is_process_alive(worker_pid)
              and ready_obj.get("security_applied") is True
              and token not in ready_line,
              ready_line)

        # 1) 未握手 & 错误 Token 验证
        with _AsyncRpcClient(pipe_name, timeout=5.0) as cli:
            r_unauth = cli.call("app_version")
            check("子进程拒绝未握手业务调用",
                  (r_unauth or {}).get("error", {}).get("code") == ERR_UNAUTHORIZED, str(r_unauth))
            r_bad = cli.call("$/handshake", {"token": "wrong-token"})
            check("子进程拒绝错误 Token 并断连",
                  (r_bad or {}).get("error", {}).get("code") == ERR_UNAUTHORIZED
                  and cli.wait_eof(timeout=3.0),
                  str(r_bad))

        # 2) 正确 Token 握手 + $/ping + ApiBridge 真实调用 + $/shutdown
        with _AsyncRpcClient(pipe_name, timeout=5.0) as cli:
            r_hs = cli.call(
                "$/handshake",
                {"token": token, "data_dir": sub_data_dir, "protocol_version": PROTOCOL_VERSION},
            )
            check("子进程正确 Token 握手返回真实子进程 PID",
                  (r_hs or {}).get("result", {}).get("ok") is True
                  and (r_hs or {}).get("result", {}).get("pid") == worker_pid,
                  str(r_hs))

            r_ping = cli.call("$/ping")
            p_res = (r_ping or {}).get("result", {})
            check("子进程 $/ping 返回真实子进程 PID 与正数 RSS",
                  p_res.get("ok") is True
                  and p_res.get("pid") == worker_pid
                  and isinstance(p_res.get("rss_mb"), (int, float))
                  and p_res["rss_mb"] > 0.0,
                  str(r_ping))

            r_ver = cli.call("app_version")
            check("子进程真实调用 app_version 返回 FileButler 版本",
                  (r_ver or {}).get("result", {}).get("name") == "FileButler", str(r_ver))

            cli.call("add_tag", ["子进程位置标签"])
            cli.call("add_tag", {"name": "子进程关键字标签"})
            r_tags = cli.call("list_tags")
            names = [t["name"] for t in (r_tags or {}).get("result", {}).get("tags", [])]
            has_v2_dbs = (
                os.path.isfile(os.path.join(sub_data_dir, "user.db"))
                and os.path.isfile(os.path.join(sub_data_dir, "knowledge.db"))
            )
            check("子进程真实调用 add_tag / list_tags 并落盘到隔离沙盒四库目录",
                  "子进程位置标签" in names
                  and "子进程关键字标签" in names
                  and has_v2_dbs,
                  f"names={names} has_v2_dbs={has_v2_dbs}")

            # 在 with 块内发送 $/shutdown 并直接等进程退出（验证无 flush 死锁且无残留进程）
            r_shut = cli.call("$/shutdown", {"reason": "e2e_done"})
            check("子进程 $/shutdown 返回 ok=True",
                  (r_shut or {}).get("result") == {"ok": True}, str(r_shut))
            rc = proc.wait(timeout=5.0)
            check("子进程收到 $/shutdown 后干净退出（exit code 0 且真实 worker PID 无残留）",
                  rc == 0 and not _is_process_alive(worker_pid),
                  f"rc={rc} worker_alive={_is_process_alive(worker_pid)}")

        stdout_rest = proc.stdout.read()
        stderr_text = proc.stderr.read() if proc.stderr is not None else ""
        check("子进程 stdout/stderr 绝不包含 Session Token",
              token not in ready_line and token not in stdout_rest and token not in stderr_text,
              f"stderr={stderr_text[:200]!r}")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


# ---------- 用例 7：FB_WORKER_TOKEN 环境变量启动 & 缺 Token 拒绝 ----------

def test_subprocess_env_token_and_missing_token() -> None:
    env_no_tok = os.environ.copy()
    env_no_tok.pop("FB_WORKER_TOKEN", None)
    env_no_tok["PYTHONUTF8"] = "1"
    p_fail = subprocess.run(
        [sys.executable, "-m", "worker", "--pipe", _new_pipe_name(), "--no-api"],
        cwd=str(ROOT),
        env=env_no_tok,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        timeout=15.0,
    )
    check("未提供 Token 时 Sidecar 拒绝启动（退出码非 0）",
          p_fail.returncode == 2, f"rc={p_fail.returncode} stderr={p_fail.stderr!r}")

    pipe_name = _new_pipe_name()
    token = secrets.token_hex(24)
    env_ok = env_no_tok.copy()
    env_ok["FB_WORKER_TOKEN"] = token
    proc = subprocess.Popen(
        [sys.executable, "-m", "worker", "--pipe", pipe_name, "--no-api"],
        cwd=str(ROOT),
        env=env_ok,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().strip()
        try:
            ready_obj = json.loads(ready_line) if ready_line else {}
        except json.JSONDecodeError:
            ready_obj = {}
        check("FB_WORKER_TOKEN 模式启动就绪且输出不含 Token",
              ready_obj.get("ready") is True and token not in ready_line, ready_line)

        with _AsyncRpcClient(pipe_name, timeout=5.0) as cli:
            hs = cli.call("$/handshake", {"token": token})
            check("FB_WORKER_TOKEN 模式握手成功",
                  (hs or {}).get("result", {}).get("ok") is True, str(hs))
            shut = cli.call("$/shutdown", ["env_test_done"])
            check("FB_WORKER_TOKEN 模式 $/shutdown 返回 ok=True",
                  (shut or {}).get("result") == {"ok": True}, str(shut))
            rc = proc.wait(timeout=5.0)
            check("FB_WORKER_TOKEN 模式子进程退出码为 0", rc == 0, f"rc={rc}")

        err_out = proc.stderr.read() if proc.stderr is not None else ""
        check("FB_WORKER_TOKEN 模式 stderr 不含 Token", token not in err_out)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def main() -> int:
    test_owner_only_security_descriptor()
    test_auth_and_handshake_security()
    test_concurrency_and_cancel()
    test_streaming_events()
    test_api_bridge_in_sandbox()
    test_subprocess_e2e_token_stdin()
    test_subprocess_env_token_and_missing_token()

    print(f"test_v200_sidecar_rpc: {PASS} passed, {FAIL} failed", flush=True)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
