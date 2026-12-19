"""FileButler v2.0.0 Python Sidecar 独立启动入口。

用法示例：
  python -m worker --pipe \\\\.\\pipe\\filebutler-worker-1234-abc --data-dir <dir> --token-stdin
  FB_WORKER_TOKEN=<secret> python -m worker --pipe filebutler-worker-1234-abc --data-dir <dir>

安全约定：
- 一次性 Session Token 仅支持从 --token-stdin 或环境变量 FB_WORKER_TOKEN 读取，
  绝不接受命令行明文传参，也绝不写入日志、stdout 或 stderr；
- 传入 --data-dir 时，在导入任何 backend 模块前完成数据目录隔离，绝不触碰宿主真实数据目录。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
from typing import Optional, Sequence

from worker.pipe_server import NamedPipeServer, normalize_pipe_name
from worker.rpc import ApiBridge, DEFAULT_BRIDGE_OWNERS, RpcDispatcher

TOKEN_ENV_VAR = "FB_WORKER_TOKEN"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m worker",
        description="FileButler v2.0.0 Windows Named Pipe JSON-RPC 2.0 Sidecar",
    )
    parser.add_argument(
        "--pipe",
        default="",
        help="Windows Named Pipe 名称（如 \\\\.\\pipe\\filebutler-worker-... 或短名；--migrate-only 时可省略）",
    )
    parser.add_argument(
        "--data-dir",
        default="",
        help="隔离数据目录路径（设置后所有数据库与状态均落在该目录下）",
    )
    parser.add_argument(
        "--migrate-only",
        action="store_true",
        help="仅执行 v1→v2 无损只读分库迁移（逐行输出 JSON 进度到 stdout 后退出）",
    )
    parser.add_argument(
        "--no-archive-v1",
        action="store_true",
        help="配合 --migrate-only 使用：迁移完成后不将 filebutler.db 移入 backups/",
    )
    parser.add_argument(
        "--token-stdin",
        action="store_true",
        help="从 stdin 首行读取一次性 Session Token（不读取 FB_WORKER_TOKEN）",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=8,
        help="并发 RPC 工作线程池大小（默认 8）",
    )
    parser.add_argument(
        "--owners",
        default=",".join(DEFAULT_BRIDGE_OWNERS),
        help="ApiBridge 挂载的契约 owner 集合（逗号分隔，默认 sidecar,hybrid,rust）",
    )
    parser.add_argument(
        "--no-api",
        action="store_true",
        help="仅启动 JSON-RPC 控制面，不初始化 backend.api.Api",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        help="stderr 日志级别（默认 WARNING）",
    )
    return parser


def _read_session_token(from_stdin: bool) -> str:
    """从 stdin 或环境变量读取一次性密钥；读取后立即从环境变量中擦除。"""
    if from_stdin:
        if sys.stdin is None:
            return ""
        line = sys.stdin.readline()
        return line.rstrip("\r\n")
    return os.environ.pop(TOKEN_ENV_VAR, "").strip()


def _configure_data_dir(data_dir: str) -> Optional[str]:
    """在导入 backend.db 前隔离 APPDATA，导入后将 db 路径精确绑定到指定目录。"""
    raw = (data_dir or "").strip()
    if not raw:
        return None
    abs_dir = os.path.abspath(raw)
    os.makedirs(abs_dir, exist_ok=True)
    # 在首次导入 backend.db 前覆盖 APPDATA，避免模块初始化时读取宿主真实 datadir.txt
    os.environ["APPDATA"] = abs_dir
    from backend import db

    db.DEFAULT_DIR = abs_dir
    db.MARKER_FILE = os.path.join(abs_dir, "datadir.txt")
    db.APP_DIR = abs_dir
    has_v1_only = (
        os.path.isfile(os.path.join(abs_dir, "filebutler.db"))
        and not os.path.isfile(os.path.join(abs_dir, "v2_ready.json"))
        and not os.path.isfile(os.path.join(abs_dir, "knowledge.db"))
    )
    if has_v1_only:
        db.DB_PATH = os.path.join(abs_dir, "filebutler.db")
    else:
        db.enable_v2_multi_db(abs_dir)
    return abs_dir


def _init_api_bridge(
    dispatcher: RpcDispatcher,
    data_dir: Optional[str],
    owners: Sequence[str],
) -> tuple[object, ApiBridge]:
    if data_dir:
        _configure_data_dir(data_dir)
    from backend.api import Api

    api = Api()
    try:
        from backend import db as _db
        if _db._V2_MULTI_DB_DIR:
            from backend.knowledge import indexer as _kb_indexer
            _kb_indexer.purge_legacy_auto_and_noise()
    except Exception:
        pass
    bridge = ApiBridge(api, dispatcher, owners=owners)
    bridge.bind()
    return api, bridge


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    # 保留原始 stdout 专用于结构化就绪信号，业务库内的 print() 统一导流至 stderr，
    # 避免第三方库或旧代码 stdout 输出污染宿主协议握手流。
    # 打包为 GUI 子系统（console=False）且未被父进程重定向时，stdout/stderr 可能为 None。
    devnull_handles: list[object] = []
    if sys.stderr is None:
        dn_err = open(os.devnull, "w", encoding="utf-8")
        devnull_handles.append(dn_err)
        sys.stderr = dn_err
    if sys.stdout is None:
        dn_out = open(os.devnull, "w", encoding="utf-8")
        devnull_handles.append(dn_out)
        proto_stdout = dn_out
    else:
        proto_stdout = sys.stdout
    for _stream in (proto_stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    sys.stdout = sys.stderr

    logging.basicConfig(
        level=getattr(logging, args.log_level, logging.WARNING),
        format="%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    log = logging.getLogger("filebutler.worker")

    if args.migrate_only:
        target_dir = (args.data_dir or "").strip()
        if not target_dir:
            sys.stderr.write("error: --migrate-only requires --data-dir\n")
            sys.stderr.flush()
            return 2
        from worker.storage.migrate_v1 import migrate_v1_to_v2

        def _emit_mig(ev: dict) -> None:
            proto_stdout.write(json.dumps({"progress": ev}, ensure_ascii=True, separators=(",", ":")) + "\n")
            proto_stdout.flush()

        try:
            res = migrate_v1_to_v2(
                target_dir,
                progress_cb=_emit_mig,
                archive_v1=not args.no_archive_v1,
            )
            proto_stdout.write(json.dumps({"done": True, "result": res}, ensure_ascii=True, separators=(",", ":")) + "\n")
            proto_stdout.flush()
            return 0 if res.get("ok") else 1
        except Exception as exc:
            err_msg = str(exc)
            proto_stdout.write(
                json.dumps({"done": True, "result": {"ok": False, "error": err_msg}}, ensure_ascii=True, separators=(",", ":")) + "\n"
            )
            proto_stdout.flush()
            sys.stderr.write(f"migration error: {err_msg}\n")
            sys.stderr.flush()
            return 1
        finally:
            sys.stdout = proto_stdout
            for fh in devnull_handles:
                try:
                    fh.close()
                except Exception:
                    pass

    if not (args.pipe or "").strip():
        sys.stderr.write("error: --pipe is required unless --migrate-only is set\n")
        sys.stderr.flush()
        return 2

    token = _read_session_token(args.token_stdin)
    if not token:
        sys.stderr.write(
            "error: missing session token (provide via --token-stdin or FB_WORKER_TOKEN)\n"
        )
        sys.stderr.flush()
        return 2

    try:
        pipe_name = normalize_pipe_name(args.pipe)
    except ValueError as e:
        sys.stderr.write(f"error: {e}\n")
        sys.stderr.flush()
        return 2

    owners = [o.strip() for o in (args.owners or "").split(",") if o.strip()]
    configured_dir = _configure_data_dir(args.data_dir) if args.data_dir else None

    api_holder: list[object] = []
    bridge_holder: list[ApiBridge] = []
    api_init_lock = threading.Lock()
    ollama_boot_started = [False]

    def _boot_ollama_async(api_obj: object) -> None:
        if os.environ.get("FB_DISABLE_AUTO_OLLAMA", "").strip() == "1":
            return
        if ollama_boot_started[0]:
            return
        ollama_boot_started[0] = True

        def _run() -> None:
            try:
                fn = getattr(api_obj, "_maybe_start_ollama", None)
                if callable(fn):
                    fn()
                from backend import db as _db
                if _db.get_setting("ollama_preload", "0") == "1":
                    from backend.ollama_client import OllamaClient as _OC
                    _OC().preload_models()
            except Exception:
                pass

        threading.Thread(target=_run, daemon=True, name="fb-sidecar-ollama").start()

    def _on_handshake(hs_data_dir: Optional[str], _protocol_ver: Optional[str]) -> None:
        if args.no_api:
            return
        with api_init_lock:
            if not bridge_holder:
                target_dir = configured_dir or hs_data_dir
                api_obj, bridge_obj = _init_api_bridge(dispatcher, target_dir, owners)
                api_holder.append(api_obj)
                bridge_holder.append(bridge_obj)
            if api_holder:
                _boot_ollama_async(api_holder[0])

    dispatcher = RpcDispatcher(
        session_token=token,
        max_workers=args.max_workers,
        data_dir=configured_dir,
        on_handshake=_on_handshake,
    )
    # 密钥已交由 dispatcher 以字节保存，尽快清掉局部变量引用
    token = ""

    # 若启动时已给出 --data-dir 且未禁用 Api，立即完成初始化与挂载
    if not args.no_api and configured_dir:
        api_obj, bridge_obj = _init_api_bridge(dispatcher, configured_dir, owners)
        api_holder.append(api_obj)
        bridge_holder.append(bridge_obj)

    server = NamedPipeServer(pipe_name, dispatcher.handle_connection, owner_only=True)

    def _request_stop(_signum=None, _frame=None) -> None:
        dispatcher.shutdown_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _request_stop)
            except (OSError, ValueError):
                pass

    try:
        server.start()
        log.info(
            "Sidecar 已监听 %s (pid=%d, dacl=%s)",
            server.pipe_name,
            os.getpid(),
            server.security_note,
        )
        # 输出单行就绪信号到原始 stdout（绝不含任何密钥信息）
        ready_msg = json.dumps(
            {
                "ready": True,
                "pid": os.getpid(),
                "pipe": server.pipe_name,
                "security_applied": server.security_applied,
            },
            ensure_ascii=True,
            separators=(",", ":"),
        )
        proto_stdout.write(ready_msg + "\n")
        proto_stdout.flush()

        while not dispatcher.shutdown_event.wait(timeout=0.2):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        server.stop(timeout=3.0)
        dispatcher.shutdown(wait=True)
        for bridge in bridge_holder:
            try:
                bridge.unbind()
            except Exception:
                pass
        for api_obj in api_holder:
            thumb = getattr(api_obj, "thumb", None)
            srv = getattr(thumb, "server", None)
            if srv is not None and hasattr(srv, "stop"):
                try:
                    srv.stop()
                except Exception:
                    pass
        sys.stdout = proto_stdout
        for fh in devnull_handles:
            try:
                fh.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
