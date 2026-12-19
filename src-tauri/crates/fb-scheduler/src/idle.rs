//! 系统空闲时间检测（Win32 `GetLastInputInfo`）与纯逻辑阈值判定。
//!
//! 严格对齐既有 `backend/idle.py` 语义：
//! - 通过 Win32 `GetLastInputInfo` + `GetTickCount` 计算距离上次键鼠输入的毫秒数，
//!   并使用 32 位无符号回绕减法安全处理 49.7 天 tick 溢出；
//! - 默认空闲阈值 120 秒，合法范围 `15..=3600` 秒；
//! - 非 Windows 或系统调用失败时 [`SystemIdleProvider`] 返回 `u64::MAX`（视为空闲，避免后台永久饿死）。

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use serde::{Deserialize, Serialize};
#[cfg(windows)]
use windows::Win32::System::SystemInformation::GetTickCount;
#[cfg(windows)]
use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};

/// 默认判定为空闲的无键鼠操作秒数（对齐 `backend/idle.py`）。
pub const DEFAULT_IDLE_THRESHOLD_SECS: u64 = 120;

/// 允许配置的最小空闲阈值（秒）。
pub const MIN_IDLE_THRESHOLD_SECS: u64 = 15;

/// 允许配置的最大空闲阈值（秒）。
pub const MAX_IDLE_THRESHOLD_SECS: u64 = 3600;

/// 将空闲阈值钳位到 `[15, 3600]` 秒区间（对齐 `backend/idle.py:idle_threshold_seconds`）。
pub fn clamp_idle_threshold_secs(secs: u64) -> u64 {
    secs.clamp(MIN_IDLE_THRESHOLD_SECS, MAX_IDLE_THRESHOLD_SECS)
}

/// 纯函数：根据 32 位 `GetTickCount()` 当前值与 `LASTINPUTINFO.dwTime` 计算已空闲毫秒数。
///
/// 使用 `wrapping_sub` 正确处理 Windows 连续运行 49.7 天后的 32 位 tick 回绕。
pub fn elapsed_since_last_input_ms(current_tick_ms: u32, last_input_tick_ms: u32) -> u64 {
    u64::from(current_tick_ms.wrapping_sub(last_input_tick_ms))
}

/// 纯函数：判断当前空闲毫秒数是否达到或超过阈值毫秒数。
pub fn is_idle_ms(idle_ms: u64, threshold_ms: u64) -> bool {
    idle_ms >= threshold_ms
}

/// 空闲策略评估结果（纯逻辑输出，便于日志、UI 展示与单元测试）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct IdleDecision {
    /// 是否应暂停等待系统空闲。
    pub should_pause: bool,
    /// 当前系统已空闲毫秒数。
    pub idle_ms: u64,
    /// 生效的空闲阈值毫秒数。
    pub threshold_ms: u64,
    /// 距离满足空闲阈值还剩多少毫秒（无需等待时为 `0`）。
    pub remaining_ms: u64,
}

/// 纯函数：综合「任务是否尊重空闲」「全局是否开启仅空闲运行」「当前空闲时长」「阈值秒数」做出判定。
pub fn evaluate_idle_policy(
    respect_idle: bool,
    idle_only: bool,
    idle_ms: u64,
    threshold_secs: u64,
) -> IdleDecision {
    let threshold_ms = clamp_idle_threshold_secs(threshold_secs).saturating_mul(1000);
    if !respect_idle || !idle_only {
        return IdleDecision {
            should_pause: false,
            idle_ms,
            threshold_ms,
            remaining_ms: 0,
        };
    }
    if is_idle_ms(idle_ms, threshold_ms) {
        IdleDecision {
            should_pause: false,
            idle_ms,
            threshold_ms,
            remaining_ms: 0,
        }
    } else {
        IdleDecision {
            should_pause: true,
            idle_ms,
            threshold_ms,
            remaining_ms: threshold_ms.saturating_sub(idle_ms),
        }
    }
}

/// 调用 Win32 `GetLastInputInfo` 真实读取当前系统距离上次键鼠输入的空闲毫秒数。
///
/// 调用失败时返回 `None`。
#[cfg(windows)]
pub fn system_idle_ms() -> Option<u64> {
    let mut info = LASTINPUTINFO {
        cbSize: std::mem::size_of::<LASTINPUTINFO>() as u32,
        dwTime: 0,
    };
    // SAFETY: `info` 已正确填写结构体字节大小 `cbSize`，指针在调用期间有效且独占。
    let ok = unsafe { GetLastInputInfo(&mut info) }.as_bool();
    if !ok {
        return None;
    }
    // SAFETY: `GetTickCount` 无前置不变量，与 `LASTINPUTINFO.dwTime` 同属 32 位毫秒时基。
    let now_tick = unsafe { GetTickCount() };
    Some(elapsed_since_last_input_ms(now_tick, info.dwTime))
}

/// 非 Windows 平台占位实现（本项目目标为 Windows 桌面端）。
#[cfg(not(windows))]
pub fn system_idle_ms() -> Option<u64> {
    None
}

/// 以 [`Duration`] 形式返回当前系统空闲时长。
pub fn system_idle_duration() -> Option<Duration> {
    system_idle_ms().map(Duration::from_millis)
}

/// 空闲时长读取抽象（生产走 [`SystemIdleProvider`]，测试可注入 [`AtomicIdleProvider`]）。
pub trait IdleProvider: Send + Sync {
    /// 返回当前距离上次用户键鼠输入的毫秒数。
    fn idle_ms(&self) -> u64;
}

/// 真实 Windows 系统空闲时间提供器。
///
/// 若 `GetLastInputInfo` 在受限会话中返回失败，按 `backend/idle.py` 约定返回 `u64::MAX`（视为空闲）。
#[derive(Debug, Default, Clone, Copy)]
pub struct SystemIdleProvider;

impl IdleProvider for SystemIdleProvider {
    fn idle_ms(&self) -> u64 {
        system_idle_ms().unwrap_or(u64::MAX)
    }
}

/// 可动态更新的原子空闲时间提供器（适用于确定性测试与外部信号桥接）。
#[derive(Debug)]
pub struct AtomicIdleProvider {
    idle_ms: AtomicU64,
}

impl AtomicIdleProvider {
    /// 以初始空闲毫秒数创建。
    pub fn new(initial_idle_ms: u64) -> Self {
        Self {
            idle_ms: AtomicU64::new(initial_idle_ms),
        }
    }

    /// 实时更新模拟空闲毫秒数（如 `0` 表示用户刚动鼠标，`300_000` 表示空闲 5 分钟）。
    pub fn set_idle_ms(&self, ms: u64) {
        self.idle_ms.store(ms, Ordering::SeqCst);
    }
}

impl IdleProvider for AtomicIdleProvider {
    fn idle_ms(&self) -> u64 {
        self.idle_ms.load(Ordering::SeqCst)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tick_wraparound_49_days_handled_accurately() {
        assert_eq!(elapsed_since_last_input_ms(10_500, 10_000), 500);
        // 32 位 u32::MAX 回绕后过去 100ms
        assert_eq!(elapsed_since_last_input_ms(50, u32::MAX - 49), 100);
        assert_eq!(elapsed_since_last_input_ms(0, u32::MAX), 1);
        assert_eq!(elapsed_since_last_input_ms(42, 42), 0);
    }

    #[test]
    fn clamp_and_policy_evaluation_boundaries() {
        assert_eq!(clamp_idle_threshold_secs(0), MIN_IDLE_THRESHOLD_SECS);
        assert_eq!(clamp_idle_threshold_secs(14), MIN_IDLE_THRESHOLD_SECS);
        assert_eq!(clamp_idle_threshold_secs(120), 120);
        assert_eq!(clamp_idle_threshold_secs(9999), MAX_IDLE_THRESHOLD_SECS);

        // respect_idle=false（如 P1Manual）即使 idle_only=true 且刚动鼠标也不暂停
        let manual = evaluate_idle_policy(false, true, 0, 120);
        assert!(!manual.should_pause);
        assert_eq!(manual.remaining_ms, 0);

        // idle_only=false 时后台任务不暂停
        let disabled = evaluate_idle_policy(true, false, 0, 120);
        assert!(!disabled.should_pause);

        // 未达阈值 -> 暂停并给出剩余等待毫秒数
        let busy = evaluate_idle_policy(true, true, 119_999, 120);
        assert!(busy.should_pause);
        assert_eq!(busy.threshold_ms, 120_000);
        assert_eq!(busy.remaining_ms, 1);

        // 恰好达到阈值 -> 放行
        let at_edge = evaluate_idle_policy(true, true, 120_000, 120);
        assert!(!at_edge.should_pause);
        assert_eq!(at_edge.remaining_ms, 0);

        // 超过阈值 -> 放行
        let idle = evaluate_idle_policy(true, true, 300_000, 120);
        assert!(!idle.should_pause);
    }

    #[test]
    fn win32_get_last_input_info_returns_valid_reading() {
        // 真实调用 Win32 GetLastInputInfo：在交互桌面会话中应返回 Some(ms)；
        // 即使在无交互会话 CI 中也绝不 panic。
        let reading = system_idle_ms();
        println!("[idle] Win32 GetLastInputInfo system_idle_ms={reading:?}");
        if let Some(ms) = reading {
            // 32 位 tick 差值上限为 u32::MAX 毫秒（约 49.7 天）
            assert!(ms <= u64::from(u32::MAX));
        }
        let provider = SystemIdleProvider;
        let _ = provider.idle_ms();
    }
}
