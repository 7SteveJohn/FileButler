//! Win32 Job Object 进程树托管封装（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）。
//!
//! 将 Sidecar 子进程绑定到匿名 Win32 Job Object：
//! - 子进程及其派生出的所有后代进程（含 `.venv\Scripts\python.exe` venvlauncher 启动的真实解释器）自动继承该 Job；
//! - 一旦宿主崩溃或 [`JobGuard`] 被 `Drop` 关闭内核句柄，Windows 内核立即终止该 Job 内全部进程，确保 0 僵尸进程残留。

use crate::error::SidecarError;
use std::ffi::c_void;
use std::mem::size_of;
use std::sync::Mutex;
use windows::core::PCWSTR;
use windows::Win32::Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE};
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, TerminateJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
use windows::Win32::System::Threading::{
    GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SET_QUOTA,
    PROCESS_TERMINATE,
};

/// Win32 `STILL_ACTIVE` 退出码（259）。
const STILL_ACTIVE_EXIT_CODE: u32 = 259;

/// RAII Win32 Job Object 守卫。
///
/// 在构造时启用 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`；当 [`JobGuard`] 被释放（或显式调用 [`JobGuard::close`]）时，
/// 内核立即终止所有关联的子进程及后代进程。
#[derive(Debug)]
pub struct JobGuard {
    /// 以原始指针值（`isize`）存储句柄并用互斥锁保护，确保幂等关闭且天然满足 `Send + Sync`。
    handle: Mutex<Option<isize>>,
}

impl JobGuard {
    /// 创建一个新的匿名 Win32 Job Object，并配置 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`。
    pub fn new() -> Result<Self, SidecarError> {
        // SAFETY: 调用标准 Win32 API 创建匿名 Job Object 并立即校验句柄有效性。
        let job = unsafe { CreateJobObjectW(None, PCWSTR::null()) }
            .map_err(|e| SidecarError::JobObject(format!("CreateJobObjectW failed: {e}")))?;

        if job.is_invalid() || job == INVALID_HANDLE_VALUE {
            return Err(SidecarError::JobObject(
                "CreateJobObjectW returned invalid handle".into(),
            ));
        }

        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;

        // SAFETY: `info` 内存布局与 `JobObjectExtendedLimitInformation` 完全匹配，大小由 `size_of` 精确提供。
        let set_res = unsafe {
            SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const c_void,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
        };

        if let Err(e) = set_res {
            // 配置失败时立刻释放已创建的 Job 句柄，防止句柄泄漏。
            unsafe {
                let _ = CloseHandle(job);
            }
            return Err(SidecarError::JobObject(format!(
                "SetInformationJobObject(KILL_ON_JOB_CLOSE) failed: {e}"
            )));
        }

        Ok(Self {
            handle: Mutex::new(Some(job.0 as isize)),
        })
    }

    /// 将已有 Win32 进程句柄绑定到当前 Job Object。
    pub fn assign_process_handle(&self, process_handle: HANDLE) -> Result<(), SidecarError> {
        if process_handle.is_invalid() || process_handle == INVALID_HANDLE_VALUE {
            return Err(SidecarError::JobObject(
                "cannot assign invalid process handle to job".into(),
            ));
        }

        let guard = self
            .handle
            .lock()
            .map_err(|_| SidecarError::JobObject("job handle mutex poisoned".into()))?;
        let raw = guard
            .ok_or_else(|| SidecarError::JobObject("job object already closed".into()))?;
        let job = HANDLE(raw as *mut c_void);

        // SAFETY: `job` 在持锁期间有效，`process_handle` 由调用方保证有效且未关闭。
        unsafe { AssignProcessToJobObject(job, process_handle) }.map_err(|e| {
            SidecarError::JobObject(format!("AssignProcessToJobObject failed: {e}"))
        })
    }

    /// 将来自 `std::os::windows::io::AsRawHandle` / `tokio::process::Child::raw_handle()` 的裸指针绑定到 Job。
    pub fn assign_raw_handle(&self, raw_handle: *mut c_void) -> Result<(), SidecarError> {
        if raw_handle.is_null() {
            return Err(SidecarError::JobObject(
                "cannot assign null process handle to job".into(),
            ));
        }
        self.assign_process_handle(HANDLE(raw_handle))
    }

    /// 按进程 PID 打开临时句柄并将其绑定到当前 Job Object。
    pub fn assign_pid(&self, pid: u32) -> Result<(), SidecarError> {
        // SAFETY: 仅申请 AssignProcessToJobObject 所需的最小权限，并在作用域结束前关闭临时句柄。
        let proc_handle =
            unsafe { OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, false, pid) }.map_err(
                |e| SidecarError::JobObject(format!("OpenProcess(pid={pid}) failed: {e}")),
            )?;

        let assign_res = self.assign_process_handle(proc_handle);
        unsafe {
            let _ = CloseHandle(proc_handle);
        }
        assign_res
    }

    /// 显式终止 Job 内所有进程（不关闭 Job 句柄本身）。
    pub fn terminate(&self, exit_code: u32) -> Result<(), SidecarError> {
        let guard = self
            .handle
            .lock()
            .map_err(|_| SidecarError::JobObject("job handle mutex poisoned".into()))?;
        let Some(raw) = *guard else {
            return Ok(());
        };
        let job = HANDLE(raw as *mut c_void);
        // SAFETY: `job` 在持锁期间为有效 Job Object 句柄。
        unsafe { TerminateJobObject(job, exit_code) }
            .map_err(|e| SidecarError::JobObject(format!("TerminateJobObject failed: {e}")))
    }

    /// 立即关闭 Job Object 句柄（幂等）。由于设置了 `KILL_ON_JOB_CLOSE`，内核将立刻终止所有关联进程。
    pub fn close(&self) {
        let raw_opt = match self.handle.lock() {
            Ok(mut guard) => guard.take(),
            Err(poisoned) => poisoned.into_inner().take(),
        };
        if let Some(raw) = raw_opt {
            let handle = HANDLE(raw as *mut c_void);
            if !handle.is_invalid() && handle != INVALID_HANDLE_VALUE {
                // SAFETY: 句柄通过 `Option::take` 保证全局仅关闭一次。
                unsafe {
                    let _ = CloseHandle(handle);
                }
            }
        }
    }

    /// 返回 Job 句柄是否仍然打开。
    pub fn is_open(&self) -> bool {
        match self.handle.lock() {
            Ok(guard) => guard.is_some(),
            Err(poisoned) => poisoned.into_inner().is_some(),
        }
    }
}

impl Drop for JobGuard {
    fn drop(&mut self) {
        self.close();
    }
}

/// 查询指定 Windows 进程 PID 当前是否仍存活（`GetExitCodeProcess == STILL_ACTIVE`）。
pub fn is_process_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    // SAFETY: 仅查询受限进程信息并立即关闭句柄。
    let Ok(handle) = (unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) })
    else {
        return false;
    };

    let mut exit_code: u32 = 0;
    let alive = unsafe { GetExitCodeProcess(handle, &mut exit_code).is_ok() }
        && exit_code == STILL_ACTIVE_EXIT_CODE;
    unsafe {
        let _ = CloseHandle(handle);
    }
    alive
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::windows::process::CommandExt;
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};
    use windows::Win32::System::Threading::CREATE_NO_WINDOW;

    #[test]
    fn job_guard_drop_kills_child_process_immediately() {
        let job = JobGuard::new().expect("create win32 job object");
        assert!(job.is_open());

        // 启动一个长期睡眠的子进程（无黑框，完全不碰任何用户文件）
        let mut child = Command::new("cmd.exe")
            .args(["/C", "ping -n 60 127.0.0.1 >nul"])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(CREATE_NO_WINDOW.0)
            .spawn()
            .expect("spawn dummy cmd child");

        let pid = child.id();
        job.assign_pid(pid).expect("assign child pid to job");
        assert!(is_process_alive(pid), "child should be alive before drop");

        // Drop JobGuard -> Win32 内核立即终止整个进程树（cmd.exe + ping.exe）
        drop(job);

        let deadline = Instant::now() + Duration::from_secs(3);
        let mut exited = false;
        while Instant::now() < deadline {
            if let Ok(Some(_)) = child.try_wait() {
                if !is_process_alive(pid) {
                    exited = true;
                    break;
                }
            }
            std::thread::sleep(Duration::from_millis(25));
        }
        if !exited {
            let _ = child.kill();
        }
        let _ = child.wait();
        assert!(
            exited,
            "child pid={pid} should be terminated by Win32 Job Object on drop"
        );
    }
}
