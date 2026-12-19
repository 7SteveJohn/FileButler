//! Windows Named Mutex 单实例锁与已有实例唤醒机制。
//!
//! - 默认使用会话局部命名空间 `Local\FileButler_SingleInstance_v2`（不跨会话，无需管理员权限）；
//! - 搭配同名后缀 `_WakeEvent` 的 Win32 Auto-Reset Event 实现零端口冲突的二次启动唤醒；
//! - 支持调用方注入自定义 mutex 名称以便单元测试隔离运行。

use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};

use tracing::debug;

#[cfg(windows)]
use windows::core::HSTRING;
#[cfg(windows)]
use windows::Win32::Foundation::{
    CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, HANDLE, WAIT_OBJECT_0,
};
#[cfg(windows)]
use windows::Win32::System::Threading::{
    CreateEventW, CreateMutexW, OpenEventW, SetEvent, WaitForMultipleObjects,
    EVENT_MODIFY_STATE, INFINITE,
};

/// FileButler v2.0.0 默认单实例互斥量名称（会话内局部命名空间）。
pub const DEFAULT_MUTEX_NAME: &str = r"Local\FileButler_SingleInstance_v2";

/// 唤醒回调类型（由主实例在二次进程拉起时触发）。
pub type WakeCallback = Arc<dyn Fn() + Send + Sync>;

/// 单实例抢占结果。
pub enum AcquireOutcome {
    /// 成功成为唯一主实例；守卫在 Drop 时自动释放 Mutex 与监听线程。
    Primary(SingleInstanceGuard),
    /// 已有主实例在运行；已尝试通知已有实例唤起窗口。
    AlreadyRunning { wake_signaled: bool },
}

/// 跨线程传递 Win32 HANDLE 的轻量封装（仅封装内核对象句柄值）。
#[cfg(windows)]
#[derive(Clone, Copy, Debug)]
struct SendHandle(isize);

#[cfg(windows)]
impl SendHandle {
    fn from_handle(h: HANDLE) -> Self {
        Self(h.0 as isize)
    }

    fn as_handle(self) -> HANDLE {
        HANDLE(self.0 as *mut std::ffi::c_void)
    }
}

/// 生成与互斥量配套的唤醒事件名称。
pub fn wake_event_name(mutex_name: &str) -> String {
    format!("{mutex_name}_WakeEvent")
}

/// 主实例持有的单实例守卫；Drop 时停止唤醒监听并释放 Win32 内核句柄。
pub struct SingleInstanceGuard {
    mutex_name: String,
    #[cfg(windows)]
    mutex_handle: Option<SendHandle>,
    #[cfg(windows)]
    wake_event: Option<SendHandle>,
    #[cfg(windows)]
    stop_event: Option<SendHandle>,
    wake_cb: Arc<Mutex<Option<WakeCallback>>>,
    listener: Option<JoinHandle<()>>,
}

impl SingleInstanceGuard {
    /// 使用默认 mutex 名 `Local\FileButler_SingleInstance_v2` 尝试抢占单实例。
    pub fn try_acquire_default() -> Result<AcquireOutcome, String> {
        Self::try_acquire(DEFAULT_MUTEX_NAME)
    }

    /// 使用指定 mutex 名尝试抢占单实例（单元测试请传入独立随机名称）。
    pub fn try_acquire(mutex_name: &str) -> Result<AcquireOutcome, String> {
        Self::try_acquire_with_callback(mutex_name, None)
    }

    /// 使用指定 mutex 名抢占单实例，并可选立即绑定唤醒回调。
    #[cfg(windows)]
    pub fn try_acquire_with_callback(
        mutex_name: &str,
        callback: Option<WakeCallback>,
    ) -> Result<AcquireOutcome, String> {
        if mutex_name.trim().is_empty() {
            return Err("mutex_name 不能为空".to_string());
        }

        let wide_mutex = HSTRING::from(mutex_name);
        let handle = unsafe { CreateMutexW(None, false, &wide_mutex) }
            .map_err(|e| format!("CreateMutexW 失败: {e}"))?;

        let last_err = unsafe { GetLastError() };
        if last_err == ERROR_ALREADY_EXISTS {
            unsafe {
                let _ = CloseHandle(handle);
            }
            let wake_signaled = signal_existing_instance(mutex_name);
            return Ok(AcquireOutcome::AlreadyRunning { wake_signaled });
        }

        let wide_wake = HSTRING::from(wake_event_name(mutex_name));
        let wake_event = unsafe { CreateEventW(None, false, false, &wide_wake) }
            .map_err(|e| {
                unsafe {
                    let _ = CloseHandle(handle);
                }
                format!("CreateEventW(wake) 失败: {e}")
            })?;

        let stop_event = unsafe { CreateEventW(None, true, false, None) }.map_err(|e| {
            unsafe {
                let _ = CloseHandle(wake_event);
                let _ = CloseHandle(handle);
            }
            format!("CreateEventW(stop) 失败: {e}")
        })?;

        let wake_cb: Arc<Mutex<Option<WakeCallback>>> = Arc::new(Mutex::new(callback));
        let cb_for_thread = wake_cb.clone();
        let stop_h = SendHandle::from_handle(stop_event);
        let wake_h = SendHandle::from_handle(wake_event);
        let thread_label = mutex_name.to_string();

        let listener = thread::Builder::new()
            .name("fb-single-instance-wake".to_string())
            .spawn(move || {
                let handles = [stop_h.as_handle(), wake_h.as_handle()];
                loop {
                    let waited = unsafe { WaitForMultipleObjects(&handles, false, INFINITE) };
                    if waited == WAIT_OBJECT_0 {
                        // stop_event 触发，优雅退出监听线程
                        break;
                    }
                    if waited.0 == WAIT_OBJECT_0.0 + 1 {
                        debug!("收到二次实例唤醒信号: {thread_label}");
                        let cb = cb_for_thread
                            .lock()
                            .ok()
                            .and_then(|guard| guard.clone());
                        if let Some(f) = cb {
                            f();
                        }
                    } else {
                        break;
                    }
                }
            })
            .map_err(|e| {
                unsafe {
                    let _ = CloseHandle(stop_event);
                    let _ = CloseHandle(wake_event);
                    let _ = CloseHandle(handle);
                }
                format!("启动唤醒监听线程失败: {e}")
            })?;

        Ok(AcquireOutcome::Primary(Self {
            mutex_name: mutex_name.to_string(),
            mutex_handle: Some(SendHandle::from_handle(handle)),
            wake_event: Some(SendHandle::from_handle(wake_event)),
            stop_event: Some(SendHandle::from_handle(stop_event)),
            wake_cb,
            listener: Some(listener),
        }))
    }

    /// 绑定或更新二次实例触发时的主窗口唤醒回调（可在 Tauri `.setup()` 中延迟注入）。
    pub fn set_wake_callback(&self, cb: WakeCallback) {
        if let Ok(mut guard) = self.wake_cb.lock() {
            *guard = Some(cb);
        }
    }

    /// 返回当前持有的 mutex 名称。
    #[allow(dead_code)]
    pub fn mutex_name(&self) -> &str {
        &self.mutex_name
    }
}

/// 二次实例向已有主实例发送唤醒信号。
#[cfg(windows)]
pub fn signal_existing_instance(mutex_name: &str) -> bool {
    let wide_wake = HSTRING::from(wake_event_name(mutex_name));
    match unsafe { OpenEventW(EVENT_MODIFY_STATE, false, &wide_wake) } {
        Ok(evt) => {
            let ok = unsafe { SetEvent(evt).is_ok() };
            unsafe {
                let _ = CloseHandle(evt);
            }
            ok
        }
        Err(_) => false,
    }
}

impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        #[cfg(windows)]
        {
            if let Some(stop) = self.stop_event {
                unsafe {
                    let _ = SetEvent(stop.as_handle());
                }
            }
            if let Some(handle) = self.listener.take() {
                let _ = handle.join();
            }
            if let Some(stop) = self.stop_event.take() {
                unsafe {
                    let _ = CloseHandle(stop.as_handle());
                }
            }
            if let Some(wake) = self.wake_event.take() {
                unsafe {
                    let _ = CloseHandle(wake.as_handle());
                }
            }
            if let Some(m) = self.mutex_handle.take() {
                unsafe {
                    let _ = CloseHandle(m.as_handle());
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::time::{Duration, Instant};

    #[test]
    fn default_mutex_uses_local_namespace() {
        assert!(DEFAULT_MUTEX_NAME.starts_with(r"Local\"));
        assert!(wake_event_name(DEFAULT_MUTEX_NAME).ends_with("_WakeEvent"));
    }

    #[cfg(windows)]
    #[test]
    fn single_instance_detects_second_process_wakes_primary_and_releases_on_drop() {
        let name = format!(r"Local\FileButler_TestMutex_{}", uuid::Uuid::new_v4());
        let wake_hits = Arc::new(AtomicUsize::new(0));
        let hits_clone = wake_hits.clone();

        let primary = match SingleInstanceGuard::try_acquire(&name).expect("first acquire") {
            AcquireOutcome::Primary(g) => g,
            AcquireOutcome::AlreadyRunning { .. } => panic!("unexpected AlreadyRunning on unique name"),
        };
        assert_eq!(primary.mutex_name(), name);
        primary.set_wake_callback(Arc::new(move || {
            hits_clone.fetch_add(1, Ordering::SeqCst);
        }));

        // 二次获取必须检测冲突并成功唤醒主实例
        match SingleInstanceGuard::try_acquire(&name).expect("second acquire") {
            AcquireOutcome::Primary(_) => panic!("second acquire should not succeed"),
            AcquireOutcome::AlreadyRunning { wake_signaled } => {
                assert!(wake_signaled, "wake event should be signaled");
            }
        }

        let deadline = Instant::now() + Duration::from_secs(2);
        while wake_hits.load(Ordering::SeqCst) < 1 && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }
        assert_eq!(wake_hits.load(Ordering::SeqCst), 1);

        // 释放主实例守卫后，同名锁应可再次获取
        drop(primary);

        match SingleInstanceGuard::try_acquire(&name).expect("reacquire after drop") {
            AcquireOutcome::Primary(_g2) => {}
            AcquireOutcome::AlreadyRunning { .. } => {
                panic!("mutex should be re-acquirable after dropping primary guard");
            }
        }
    }
}
