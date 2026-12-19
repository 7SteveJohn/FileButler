//! Rust ↔ Python 真实跨进程 Named Pipe JSON-RPC 2.0 端到端集成测试。
//!
//! 隔离保证：
//! - 所有测试均使用独立 `tempfile::TempDir` 作为 `--data-dir` 与 `APPDATA` 沙盒；
//! - 所有 Named Pipe 均采用随机 UUID 名称；
//! - 绝不读写 `F:\filebutler\` 或 `%APPDATA%\FileButler\` 等任何真实用户目录。

use crate::client::{
    resolve_workspace_python_and_root, SidecarCommand, SidecarConfig, SidecarManager,
};
use crate::error::{SidecarError, ERR_CANCELLED, ERR_METHOD_NOT_FOUND};
use crate::job::{is_process_alive, JobGuard};
use serde_json::{json, Value};
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tempfile::TempDir;
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::Command;
use windows::Win32::System::Threading::CREATE_NO_WINDOW;

fn python_and_repo() -> (PathBuf, PathBuf) {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    resolve_workspace_python_and_root(&manifest_dir).unwrap_or_else(|| {
        panic!(
            "cannot locate .venv\\Scripts\\python.exe from CARGO_MANIFEST_DIR={:?}",
            manifest_dir
        )
    })
}

fn sandbox_worker_config(temp_dir: &TempDir) -> SidecarConfig {
    let (python_exe, repo_root) = python_and_repo();
    let data_dir = temp_dir.path().join("data");
    SidecarConfig::python_worker(python_exe, repo_root, &data_dir)
        .with_env("FB_SKIP_WATCHER", "1")
        .with_env("APPDATA", data_dir.to_string_lossy().to_string())
}

async fn wait_process_dead(pid: u32, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if !is_process_alive(pid) {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    !is_process_alive(pid)
}

/// 实测 1：`JobGuard` 强杀真实 Python 进程树（覆盖 Windows `.venv\Scripts\python.exe` venvlauncher + 真实子解释器）。
#[tokio::test]
async fn e2e_job_guard_kills_python_process_tree() {
    let (python_exe, repo_root) = python_and_repo();
    let job = JobGuard::new().expect("create win32 JobGuard");

    let mut child = Command::new(&python_exe)
        .args([
            "-u",
            "-c",
            "import os, time; print(os.getpid(), flush=True); time.sleep(60)",
        ])
        .current_dir(&repo_root)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW.0)
        .spawn()
        .expect("spawn python sleeper");

    let launcher_pid = child.id().expect("launcher pid");
    let raw = child.raw_handle().expect("child raw handle");
    job.assign_raw_handle(raw)
        .expect("assign python process to JobGuard");

    let stdout = child.stdout.take().expect("stdout pipe");
    let mut lines = BufReader::new(stdout).lines();
    let line = tokio::time::timeout(Duration::from_secs(10), lines.next_line())
        .await
        .expect("read python pid timeout")
        .expect("read python pid io")
        .expect("python printed its pid");
    let real_python_pid: u32 = line.trim().parse().expect("parse real python pid");

    // 若 venvlauncher 已在极短竞态窗口内启动了子 python，确保验证时二者均受 Job 管理
    if real_python_pid != launcher_pid {
        let _ = job.assign_pid(real_python_pid);
    }

    assert!(
        is_process_alive(real_python_pid),
        "real python pid={real_python_pid} should be alive before JobGuard drop"
    );

    // 释放 JobGuard -> Win32 内核级强杀整个进程树
    drop(job);

    assert!(
        wait_process_dead(real_python_pid, Duration::from_secs(4)).await,
        "real python pid={real_python_pid} survived JobGuard drop!"
    );
    let _ = tokio::time::timeout(Duration::from_secs(3), child.wait()).await;
    assert!(
        wait_process_dead(launcher_pid, Duration::from_secs(3)).await,
        "launcher pid={launcher_pid} survived JobGuard drop!"
    );
}

/// 实测 2 & 3 & 6：Rust ↔ Python Named Pipe 懒启动 + 256-bit Token 握手 + `$/ping` 真实 PID/RSS
/// + 并发调用 `app_version` / `add_tag`（位置与关键字参数）/ `list_tags` + `$/sync_outbox` + 优雅 `$/shutdown` 零僵尸退出。
#[tokio::test]
async fn e2e_lazy_start_handshake_ping_concurrent_rpc_and_graceful_shutdown() {
    let sandbox = TempDir::new().expect("create sandbox tempdir");
    let data_dir = sandbox.path().join("data");
    let cfg = sandbox_worker_config(&sandbox).with_idle_recycle_secs(0);
    let mgr = SidecarManager::new(cfg);

    // 1. 构造阶段严格懒启动：不拉起子进程
    let st0 = mgr.status();
    assert!(!st0.running, "sidecar must NOT start eagerly on new()");
    assert_eq!(st0.generation, 0);
    assert!(st0.worker_pid.is_none());
    assert!(mgr.ping_if_running().await.unwrap().is_none());

    // 2. 首次 `ping()` 触发懒启动 + stdin Token 投递 + `$/handshake`
    let ping = mgr.ping().await.expect("$/ping should succeed");
    let worker_pid = ping.pid.expect("worker $/ping should return real pid");
    assert!(ping.ok);
    assert!(worker_pid > 0 && worker_pid != std::process::id());
    assert!(
        ping.rss_mb > 0.0,
        "expected positive real RSS MB, got {}",
        ping.rss_mb
    );
    assert!(is_process_alive(worker_pid));

    let st1 = mgr.status();
    assert!(st1.running);
    assert_eq!(st1.generation, 1);
    assert_eq!(st1.worker_pid, Some(worker_pid));
    let launcher_pid = st1.launcher_pid;

    // 3. 并发调用 app_version + 位置参数 add_tag + 关键字参数 add_tag + $/ping + $/sync_outbox
    let (ver_res, tag1_res, tag2_res, tag3_res, ping2_res, outbox_res) = tokio::join!(
        mgr.call("app_version", Value::Null),
        mgr.call("add_tag", json!(["Rust并发位置标签"])),
        mgr.call("add_tag", json!({"name": "Rust并发关键字标签"})),
        mgr.call("add_tag", json!(["Phase2Sidecar验证"])),
        mgr.ping(),
        mgr.sync_outbox(42),
    );

    let ver = ver_res.expect("app_version ok");
    assert_eq!(ver["name"], "FileButler");
    tag1_res.expect("add_tag positional ok");
    tag2_res.expect("add_tag keyword ok");
    tag3_res.expect("add_tag second positional ok");
    assert!(ping2_res.expect("concurrent ping ok").ok);
    assert_eq!(outbox_res.expect("sync_outbox ok").acked, 42);

    // 验证 list_tags 与隔离沙盒数据库落盘
    let tags_val = mgr
        .call("list_tags", Value::Null)
        .await
        .expect("list_tags ok");
    let names: Vec<String> = tags_val["tags"]
        .as_array()
        .expect("tags array")
        .iter()
        .filter_map(|t| t["name"].as_str().map(str::to_owned))
        .collect();
    assert!(
        names.iter().any(|n| n == "Rust并发位置标签"),
        "missing positional tag in {names:?}"
    );
    assert!(
        names.iter().any(|n| n == "Rust并发关键字标签"),
        "missing keyword tag in {names:?}"
    );
    assert!(
        names.iter().any(|n| n == "Phase2Sidecar验证"),
        "missing third tag in {names:?}"
    );
    for db_name in ["user.db", "catalog.db", "content.db", "knowledge.db"] {
        assert!(
            data_dir.join(db_name).is_file(),
            "isolated sandbox v2 db {db_name} must exist inside TempDir"
        );
    }

    // 调用未知方法应返回结构化 JSON-RPC -32601
    let err = mgr
        .call("nonexistent_method_v2_test", Value::Null)
        .await
        .expect_err("unknown method must return RPC error");
    match err {
        SidecarError::Rpc(rpc_err) => {
            assert_eq!(rpc_err.code, ERR_METHOD_NOT_FOUND);
        }
        other => panic!("expected SidecarError::Rpc(-32601), got {other:?}"),
    }

    // 4. 优雅 `$/shutdown` 零僵尸退出
    mgr.shutdown("e2e_basic_done")
        .await
        .expect("graceful shutdown ok");
    assert!(!mgr.is_running());
    assert!(
        wait_process_dead(worker_pid, Duration::from_secs(5)).await,
        "worker pid={worker_pid} still alive after graceful shutdown!"
    );
    if let Some(lpid) = launcher_pid {
        assert!(
            wait_process_dead(lpid, Duration::from_secs(5)).await,
            "launcher pid={lpid} still alive after graceful shutdown!"
        );
    }
}

/// 实测 4：接收真实 `python -m worker`（`ApiBridge` 劫持 `Api._emit`）推送的 `$/event` 通知。
#[tokio::test]
async fn e2e_receives_python_worker_pushed_events() {
    let sandbox = TempDir::new().expect("create sandbox tempdir");
    let cfg = sandbox_worker_config(&sandbox).with_idle_recycle_secs(0);
    let mgr = SidecarManager::new(cfg);

    let mut rx = mgr.subscribe_events();
    let cb_events = Arc::new(Mutex::new(Vec::<String>::new()));
    let cb_sink = Arc::clone(&cb_events);
    mgr.set_event_callback(Some(Arc::new(move |ev| {
        cb_sink.lock().unwrap().push(ev.name);
    })));

    let st = mgr.ensure_started().await.expect("start real worker");
    let worker_pid = st.worker_pid.expect("worker pid");

    // 空沙盒库下调用 `content_index_start`：只查空 SQLite 表，零磁盘扫描，立即触发 `content_index_start` 与 `content_index_done` 事件
    let res = mgr
        .call("content_index_start", Value::Null)
        .await
        .expect("content_index_start should succeed");
    assert_eq!(res["ok"], true);

    let mut received_names = Vec::new();
    let deadline = tokio::time::Instant::now() + Duration::from_secs(8);
    while tokio::time::Instant::now() < deadline {
        let rem = deadline.saturating_duration_since(tokio::time::Instant::now());
        match tokio::time::timeout(rem, rx.recv()).await {
            Ok(Ok(ev)) => {
                received_names.push(ev.name.clone());
                if received_names.iter().any(|n| n == "content_index_start")
                    && received_names.iter().any(|n| n == "content_index_done")
                {
                    break;
                }
            }
            Ok(Err(_)) => break,
            Err(_) => break,
        }
    }

    assert!(
        received_names.iter().any(|n| n == "content_index_start"),
        "expected $/event content_index_start, received={received_names:?}"
    );
    assert!(
        received_names.iter().any(|n| n == "content_index_done"),
        "expected $/event content_index_done, received={received_names:?}"
    );
    {
        let cb_list = cb_events.lock().unwrap();
        assert!(
            cb_list.iter().any(|n| n == "content_index_start"),
            "event callback should also receive content_index_start, got {cb_list:?}"
        );
    }

    mgr.shutdown("e2e_events_done").await.unwrap();
    assert!(wait_process_dead(worker_pid, Duration::from_secs(5)).await);
}

/// 实测 5：短阈值（1s）空闲自动回收 + 进程真实退出 + 下次调用透明冷启（且不误计崩溃熔断）。
#[tokio::test]
async fn e2e_idle_auto_recycle_and_transparent_restart() {
    let sandbox = TempDir::new().expect("create sandbox tempdir");
    let mut cfg = sandbox_worker_config(&sandbox)
        .with_idle_recycle_secs(1)
        .with_extra_arg("--no-api");
    cfg.idle_check_interval = Some(Duration::from_millis(150));

    let mgr = SidecarManager::new(cfg);

    // Generation 1 启动
    let ping1 = mgr.ping().await.expect("first ping");
    let pid1 = ping1.pid.expect("pid1");
    assert_eq!(mgr.status().generation, 1);
    assert!(is_process_alive(pid1));

    // 静默等待超过 1s 空闲阈值，确认自动回收并彻底关闭子进程
    let recycle_deadline = Instant::now() + Duration::from_secs(6);
    while Instant::now() < recycle_deadline {
        if !mgr.is_running() && !is_process_alive(pid1) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    assert!(
        !mgr.is_running(),
        "sidecar should have been auto-recycled after 1s idle"
    );
    assert!(
        wait_process_dead(pid1, Duration::from_secs(3)).await,
        "recycled worker pid={pid1} must not linger as zombie"
    );
    // 优雅空闲回收不计入崩溃重启窗口
    let st_idle = mgr.status();
    assert_eq!(st_idle.recent_restarts, 0);
    assert!(!st_idle.circuit_open);

    // 下次调用自动透明冷启 Generation 2
    let ping2 = mgr.ping().await.expect("second ping after idle recycle");
    let pid2 = ping2.pid.expect("pid2");
    assert!(ping2.ok);
    assert_eq!(mgr.status().generation, 2);
    assert_ne!(pid1, pid2, "restarted worker should be a fresh OS process");
    assert!(is_process_alive(pid2));

    mgr.shutdown("e2e_idle_done").await.unwrap();
    assert!(wait_process_dead(pid2, Duration::from_secs(5)).await);
}

/// 实测 7：基于真实 `worker.pipe_server` + `worker.rpc.RpcDispatcher` 验证：
/// - `$/cancel` 毫秒级取消在途长任务（不阻塞 `$/ping`）；
/// - 崩溃自愈（在途请求返回可重试 `PipeDisconnected`，下次调用自动重启）；
/// - 5 分钟窗口内超过 `max_restarts_per_5m` 进入熔断态 + `reset_circuit_breaker()` 恢复。
#[tokio::test]
async fn e2e_cancel_and_crash_self_healing_with_circuit_breaker() {
    let (python_exe, repo_root) = python_and_repo();
    let sandbox = TempDir::new().expect("create sandbox tempdir");
    let data_dir = sandbox.path().join("data");
    let helper_script = sandbox.path().join("test_sidecar_harness.py");

    // 复用仓库真实的 NamedPipeServer 与 RpcDispatcher，注册确定性的慢任务/事件/崩溃方法
    let script_src = r#"
import argparse, json, os, sys, threading
from worker.pipe_server import NamedPipeServer, normalize_pipe_name
from worker.rpc import RpcCancelledError, RpcDispatcher

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--pipe", required=True)
    p.add_argument("--data-dir", default="")
    p.add_argument("--token-stdin", action="store_true")
    args = p.parse_args()

    proto_stdout = sys.stdout
    sys.stdout = sys.stderr
    token = sys.stdin.readline().rstrip("\r\n")
    pipe_name = normalize_pipe_name(args.pipe)
    dispatcher = RpcDispatcher(session_token=token, max_workers=4, data_dir=args.data_dir)

    def slow_job(duration_s, cancel_event):
        if cancel_event.wait(timeout=float(duration_s)):
            raise RpcCancelledError("cancelled by Rust host")
        return {"completed": True}

    def push_event(name, payload):
        dispatcher.emit_event(name, payload)
        return {"emitted": True}

    def crash_now():
        os._exit(99)

    def echo_large(blob):
        return {"len": len(blob), "blob": blob}

    dispatcher.register("slow_job", slow_job)
    dispatcher.register("push_event", push_event)
    dispatcher.register("crash_now", crash_now)
    dispatcher.register("echo_large", echo_large)

    server = NamedPipeServer(pipe_name, dispatcher.handle_connection, owner_only=True)
    server.start()
    proto_stdout.write(json.dumps({
        "ready": True,
        "pid": os.getpid(),
        "pipe": server.pipe_name,
        "security_applied": server.security_applied,
    }) + "\n")
    proto_stdout.flush()
    while not dispatcher.shutdown_event.wait(timeout=0.1):
        pass
    server.stop(timeout=2.0)
    dispatcher.shutdown(wait=True)

if __name__ == "__main__":
    main()
"#;
    std::fs::write(&helper_script, script_src).expect("write test harness script");

    let cfg = SidecarConfig::new(
        SidecarCommand::custom(
            python_exe,
            vec!["-u".into(), helper_script.to_string_lossy().to_string()],
        ),
        &data_dir,
    )
    .with_working_dir(&repo_root)
    .with_env("PYTHONPATH", repo_root.to_string_lossy().to_string())
    .with_idle_recycle_secs(0)
    .with_max_restarts_per_5m(2);

    let mgr = SidecarManager::new(cfg);

    // 7.1 验证自定义 UTF-8 中文 $/event 推送与多 MB 跨语言大消息帧
    let mut ev_rx = mgr.subscribe_events();
    let push_res = mgr
        .call(
            "push_event",
            json!({"name": "custom_progress", "payload": {"msg": "实时事件中文载荷", "pct": 88}}),
        )
        .await
        .expect("push_event ok");
    assert_eq!(push_res["emitted"], true);
    let ev = tokio::time::timeout(Duration::from_secs(3), ev_rx.recv())
        .await
        .expect("event recv timeout")
        .expect("event broadcast ok");
    assert_eq!(ev.name, "custom_progress");
    assert_eq!(ev.payload["msg"], "实时事件中文载荷");
    assert_eq!(ev.payload["pct"], 88);

    // 2.5 MiB 大消息跨 Rust ↔ Python Named Pipe 完整往返
    let large_blob = "X".repeat(2 * 1024 * 1024 + 512 * 1024);
    let large_res = mgr
        .call("echo_large", json!([large_blob]))
        .await
        .expect("echo_large 2.5MiB ok");
    assert_eq!(large_res["len"].as_u64(), Some(large_blob.len() as u64));
    assert_eq!(
        large_res["blob"].as_str().map(str::len),
        Some(large_blob.len())
    );

    // 7.2 验证并发长任务期间 $/ping 不阻塞，且 $/cancel 毫秒级取消
    let pending = mgr
        .start_call("slow_job", json!([10.0]))
        .await
        .expect("start slow_job");
    let req_id = pending.request_id();
    // 给 worker 极短时间开始执行 slow_job
    tokio::time::sleep(Duration::from_millis(80)).await;

    let mid_ping = mgr.ping().await.expect("ping must not block on slow_job");
    assert!(mid_ping.ok);
    assert!(mid_ping.active_jobs >= 1);

    mgr.cancel(req_id).await.expect("send $/cancel");
    let cancel_err = pending
        .wait_timeout(Duration::from_secs(3))
        .await
        .expect_err("slow_job must fail with ERR_CANCELLED");
    match cancel_err {
        SidecarError::Rpc(e) => assert_eq!(e.code, ERR_CANCELLED),
        other => panic!("expected Rpc(ERR_CANCELLED), got {other:?}"),
    }

    // 7.3 崩溃自愈 + 熔断（max_restarts_per_5m = 2）：
    // 崩溃 #1 -> 在途请求返回可重试错误 -> 自动重启 #1 成功
    let crash1 = mgr
        .call("crash_now", Value::Null)
        .await
        .expect_err("crash_now #1 should disconnect");
    assert!(
        crash1.is_retryable(),
        "crash disconnect must be retryable, got {crash1:?}"
    );
    let p_r1 = mgr.ping().await.expect("restart #1 should succeed");
    assert!(p_r1.ok);
    assert_eq!(mgr.status().recent_restarts, 1);

    // 崩溃 #2 -> 自动重启 #2 成功
    let crash2 = mgr
        .call("crash_now", Value::Null)
        .await
        .expect_err("crash_now #2 should disconnect");
    assert!(crash2.is_retryable());
    let p_r2 = mgr.ping().await.expect("restart #2 should succeed");
    assert!(p_r2.ok);
    assert_eq!(mgr.status().recent_restarts, 2);

    // 崩溃 #3 -> 窗口内已重启 2 次，再次拉起触发熔断 CircuitOpen
    let crash3 = mgr
        .call("crash_now", Value::Null)
        .await
        .expect_err("crash_now #3 should disconnect");
    assert!(crash3.is_retryable());

    let circuit_err = mgr
        .ping()
        .await
        .expect_err("3rd restart must trip circuit breaker");
    assert!(
        circuit_err.is_circuit_open(),
        "expected CircuitOpen, got {circuit_err:?}"
    );
    assert!(mgr.status().circuit_open);

    // 7.4 reset_circuit_breaker() 解除熔断并恢复正常调用
    mgr.reset_circuit_breaker();
    assert!(!mgr.status().circuit_open);
    let p_recovered = mgr.ping().await.expect("ping after breaker reset ok");
    let final_pid = p_recovered.pid.expect("recovered pid");
    assert!(p_recovered.ok);

    mgr.shutdown("e2e_breaker_done").await.unwrap();
    assert!(wait_process_dead(final_pid, Duration::from_secs(5)).await);
}

/// 实测 8：并发冷启防惊群（8 个并发请求只拉起 1 个 Sidecar 进程）+ Drop 兜底零僵尸退出。
#[tokio::test]
async fn e2e_concurrent_cold_start_singleflight_and_drop_cleanup() {
    let sandbox = TempDir::new().expect("create sandbox tempdir");
    let cfg = sandbox_worker_config(&sandbox)
        .with_idle_recycle_secs(0)
        .with_extra_arg("--no-api");
    let mgr = SidecarManager::new(cfg);

    let mut handles = Vec::new();
    for _ in 0..8 {
        let m = mgr.clone();
        handles.push(tokio::spawn(async move { m.ping().await }));
    }

    let mut pids = Vec::new();
    for h in handles {
        let p = h.await.expect("join task").expect("concurrent cold ping ok");
        assert!(p.ok);
        pids.push(p.pid.expect("pid present"));
    }

    let first_pid = pids[0];
    assert!(
        pids.iter().all(|&p| p == first_pid),
        "concurrent cold start spawned multiple workers: {pids:?}"
    );
    assert_eq!(mgr.status().generation, 1);
    assert!(is_process_alive(first_pid));

    // 不显式调用 shutdown，直接 drop SidecarManager -> ManagerInner::drop 关闭 JobGuard 立刻清理进程树
    drop(mgr);

    assert!(
        wait_process_dead(first_pid, Duration::from_secs(5)).await,
        "worker pid={first_pid} survived SidecarManager drop!"
    );
}

