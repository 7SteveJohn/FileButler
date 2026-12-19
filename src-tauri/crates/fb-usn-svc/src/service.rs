//! 标准 Windows Service 生命周期、免提权只读状态查询、安装/卸载辅助与 CLI 命令生成。
//!
//! - 服务名：`FileButlerUsnSvc`；
//! - 运行模式：`--install` / `--uninstall` / `--status` / `--run-service` / `--console-test`；
//! - `query_service_status()` 仅请求 `SC_MANAGER_CONNECT | SERVICE_QUERY_STATUS`，无需管理员权限；
//! - 单元测试仅调用只读查询与纯函数配置构造器，严禁修改真实 SCM。

use std::ffi::OsString;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use thiserror::Error;
use tokio::sync::watch;
use tracing::{error, info};
use windows::Win32::Foundation::{ERROR_ACCESS_DENIED, ERROR_SERVICE_DOES_NOT_EXIST};
use windows_service::define_windows_service;
use windows_service::service::{
    Service, ServiceAccess, ServiceAction, ServiceActionType, ServiceControl, ServiceControlAccept,
    ServiceErrorControl, ServiceExitCode, ServiceFailureActions, ServiceFailureResetPeriod,
    ServiceInfo, ServiceStartType, ServiceState, ServiceStatus, ServiceType,
};
use windows_service::service_control_handler::{self, ServiceControlHandlerResult};
use windows_service::service_dispatcher;
use windows_service::service_manager::{ServiceManager, ServiceManagerAccess};

use crate::pipe::{PipeServerConfig, RealUsnDataSource, UsnPipeServer};
use crate::protocol::DEFAULT_PIPE_NAME;

/// Windows Service 注册名称。
pub const SERVICE_NAME: &str = "FileButlerUsnSvc";

/// Windows Service 显示名称。
pub const SERVICE_DISPLAY_NAME: &str = "FileButler NTFS USN Read-Only Service";

/// Windows Service 描述（通过 `ChangeServiceConfig2W` 写入）。
pub const SERVICE_DESCRIPTION: &str =
    "Strictly read-only NTFS MFT and USN Journal metadata acceleration service for FileButler.";

/// Win32 `ERROR_SERVICE_EXISTS`（1073）。
const WIN32_ERROR_SERVICE_EXISTS: i32 = 1073;

/// 服务停止等待上限。
const STOP_WAIT_TIMEOUT: Duration = Duration::from_secs(10);

/// 服务控制与管理错误。
#[derive(Debug, Error)]
pub enum ServiceError {
    #[error("access denied communicating with Windows SCM (elevation required)")]
    AccessDenied,
    #[error("windows service error: {0}")]
    Scm(#[from] windows_service::Error),
    #[error("io error: {0}")]
    Io(#[from] io::Error),
    #[error("service did not stop within {0:?}")]
    StopTimeout(Duration),
}

/// 服务安装与运行状态（面向设置页与 CLI `--status` 的稳定 JSON 枚举）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ServiceInstallState {
    NotInstalled,
    Stopped,
    StartPending,
    StopPending,
    Running,
    ContinuePending,
    PausePending,
    Paused,
}

impl From<ServiceState> for ServiceInstallState {
    fn from(value: ServiceState) -> Self {
        match value {
            ServiceState::Stopped => Self::Stopped,
            ServiceState::StartPending => Self::StartPending,
            ServiceState::StopPending => Self::StopPending,
            ServiceState::Running => Self::Running,
            ServiceState::ContinuePending => Self::ContinuePending,
            ServiceState::PausePending => Self::PausePending,
            ServiceState::Paused => Self::Paused,
        }
    }
}

/// 只读服务状态报告。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ServiceStatusReport {
    pub service_name: String,
    pub installed: bool,
    pub running: bool,
    pub state: ServiceInstallState,
    pub process_id: Option<u32>,
}

/// `FileButlerUsnSvc.exe` 支持的命令行模式。
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ServiceCommand {
    Install,
    Uninstall,
    Status,
    RunService,
    ConsoleTest { pipe_name: String },
    Help,
}

/// 供设置页 UAC（`runas`）或安装脚本调用的命令行规格。
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ElevationCommandSpec {
    pub executable: PathBuf,
    pub args: Vec<String>,
    pub requires_elevation: bool,
}

/// 供 Inno Setup `[Run]` / `[UninstallRun]` 使用的安装与卸载条目。
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InnoSetupEntries {
    pub run_install: String,
    pub uninstall_remove: String,
}

/// 解析 CLI 参数（不含 argv[0]）。
pub fn parse_cli_args<I, S>(args: I) -> Result<ServiceCommand, String>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let items: Vec<String> = args.into_iter().map(|s| s.as_ref().to_string()).collect();
    if items.is_empty() {
        return Ok(ServiceCommand::RunService);
    }

    match items[0].as_str() {
        "--install" => {
            ensure_no_extra_args(&items, 1)?;
            Ok(ServiceCommand::Install)
        }
        "--uninstall" => {
            ensure_no_extra_args(&items, 1)?;
            Ok(ServiceCommand::Uninstall)
        }
        "--status" => {
            ensure_no_extra_args(&items, 1)?;
            Ok(ServiceCommand::Status)
        }
        "--run-service" => {
            ensure_no_extra_args(&items, 1)?;
            Ok(ServiceCommand::RunService)
        }
        "--console-test" => {
            if items.len() == 1 {
                Ok(ServiceCommand::ConsoleTest {
                    pipe_name: DEFAULT_PIPE_NAME.to_string(),
                })
            } else if items.len() == 3 && items[1] == "--pipe" {
                let pipe_name = items[2].trim();
                if !pipe_name.starts_with(r"\\.\pipe\") || pipe_name.len() <= r"\\.\pipe\".len() {
                    return Err(format!(
                        "invalid pipe name {pipe_name:?}: must start with \\\\.\\pipe\\"
                    ));
                }
                Ok(ServiceCommand::ConsoleTest {
                    pipe_name: pipe_name.to_string(),
                })
            } else {
                Err("usage: --console-test [--pipe \\\\.\\pipe\\<name>]".to_string())
            }
        }
        "--help" | "-h" => Ok(ServiceCommand::Help),
        other => Err(format!(
            "unknown argument {other:?}; expected --install | --uninstall | --status | --run-service | --console-test"
        )),
    }
}

fn ensure_no_extra_args(items: &[String], expected: usize) -> Result<(), String> {
    if items.len() != expected {
        return Err(format!(
            "unexpected extra argument(s) after {}",
            items[0]
        ));
    }
    Ok(())
}

/// 生成供设置页 UAC 一键安装调用的命令规格。
pub fn build_install_command(exe_path: &Path) -> ElevationCommandSpec {
    ElevationCommandSpec {
        executable: exe_path.to_path_buf(),
        args: vec!["--install".to_string()],
        requires_elevation: true,
    }
}

/// 生成供设置页 UAC 一键卸载调用的命令规格。
pub fn build_uninstall_command(exe_path: &Path) -> ElevationCommandSpec {
    ElevationCommandSpec {
        executable: exe_path.to_path_buf(),
        args: vec!["--uninstall".to_string()],
        requires_elevation: true,
    }
}

/// 生成免提权状态查询命令规格。
pub fn build_status_command(exe_path: &Path) -> ElevationCommandSpec {
    ElevationCommandSpec {
        executable: exe_path.to_path_buf(),
        args: vec!["--status".to_string()],
        requires_elevation: false,
    }
}

/// 生成供 Inno Setup 脚本使用的 `[Run]` / `[UninstallRun]` 声明行。
pub fn build_inno_setup_entries(exe_placeholder: &str) -> InnoSetupEntries {
    InnoSetupEntries {
        run_install: format!(
            "Filename: \"{exe_placeholder}\"; Parameters: \"--install\"; Flags: runhidden waituntilterminated"
        ),
        uninstall_remove: format!(
            "Filename: \"{exe_placeholder}\"; Parameters: \"--uninstall\"; Flags: runhidden waituntilterminated"
        ),
    }
}

/// 构造 `FileButlerUsnSvc` 的标准 `ServiceInfo` 注册描述（纯函数，不访问 SCM）。
pub fn build_service_info(exe_path: PathBuf) -> ServiceInfo {
    ServiceInfo {
        name: OsString::from(SERVICE_NAME),
        display_name: OsString::from(SERVICE_DISPLAY_NAME),
        service_type: ServiceType::OWN_PROCESS,
        start_type: ServiceStartType::AutoStart,
        error_control: ServiceErrorControl::Normal,
        executable_path: exe_path,
        launch_arguments: vec![OsString::from("--run-service")],
        dependencies: vec![],
        account_name: None, // LocalSystem（只读 NTFS USN IOCTL 所需）
        account_password: None,
    }
}

/// 构造异常自动重启策略 `SERVICE_FAILURE_ACTIONS`（5s -> 15s -> 60s，24h 重置失败计数）。
pub fn build_failure_actions() -> ServiceFailureActions {
    ServiceFailureActions {
        reset_period: ServiceFailureResetPeriod::After(Duration::from_secs(86_400)),
        reboot_msg: None,
        command: None,
        actions: Some(vec![
            ServiceAction {
                action_type: ServiceActionType::Restart,
                delay: Duration::from_secs(5),
            },
            ServiceAction {
                action_type: ServiceActionType::Restart,
                delay: Duration::from_secs(15),
            },
            ServiceAction {
                action_type: ServiceActionType::Restart,
                delay: Duration::from_secs(60),
            },
        ]),
    }
}

/// 只读免管理员查询默认服务 `FileButlerUsnSvc` 的安装与运行状态。
///
/// 仅请求 `SC_MANAGER_CONNECT | SERVICE_QUERY_STATUS`，未安装时返回 `installed: false` 而不报错。
pub fn query_service_status() -> Result<ServiceStatusReport, ServiceError> {
    query_service_status_by_name(SERVICE_NAME)
}

/// 只读免管理员查询指定名称的 Windows Service 状态。
pub fn query_service_status_by_name(service_name: &str) -> Result<ServiceStatusReport, ServiceError> {
    let manager =
        ServiceManager::local_computer(None::<&str>, ServiceManagerAccess::CONNECT)
            .map_err(map_scm_error)?;

    let service = match manager.open_service(service_name, ServiceAccess::QUERY_STATUS) {
        Ok(svc) => svc,
        Err(err) if is_service_not_found(&err) => {
            return Ok(ServiceStatusReport {
                service_name: service_name.to_string(),
                installed: false,
                running: false,
                state: ServiceInstallState::NotInstalled,
                process_id: None,
            });
        }
        Err(err) => return Err(map_scm_error(err)),
    };

    let status = service.query_status().map_err(map_scm_error)?;
    let state = ServiceInstallState::from(status.current_state);
    Ok(ServiceStatusReport {
        service_name: service_name.to_string(),
        installed: true,
        running: state == ServiceInstallState::Running,
        state,
        process_id: status.process_id,
    })
}

/// 安装（或幂等更新）`FileButlerUsnSvc` 并配置服务描述与异常自动重启（需要管理员权限）。
///
/// 内部通过 `windows-service` 调用 `CreateServiceW` / `ChangeServiceConfigW` / `ChangeServiceConfig2W`。
pub fn install_service(exe_path: PathBuf) -> Result<(), ServiceError> {
    let manager = ServiceManager::local_computer(
        None::<&str>,
        ServiceManagerAccess::CONNECT | ServiceManagerAccess::CREATE_SERVICE,
    )
    .map_err(map_scm_error)?;

    let info = build_service_info(exe_path);
    let access =
        ServiceAccess::CHANGE_CONFIG | ServiceAccess::QUERY_STATUS | ServiceAccess::START;

    let service = match manager.create_service(&info, access) {
        Ok(svc) => svc,
        Err(err) if is_service_already_exists(&err) => {
            let existing = manager
                .open_service(SERVICE_NAME, access)
                .map_err(map_scm_error)?;
            existing.change_config(&info).map_err(map_scm_error)?;
            existing
        }
        Err(err) => return Err(map_scm_error(err)),
    };

    // 写入服务描述（ChangeServiceConfig2W: SERVICE_CONFIG_DESCRIPTION）
    service
        .set_description(SERVICE_DESCRIPTION)
        .map_err(map_scm_error)?;

    // 配置异常自动重启（ChangeServiceConfig2W: SERVICE_CONFIG_FAILURE_ACTIONS）
    service
        .update_failure_actions(build_failure_actions())
        .map_err(map_scm_error)?;
    service
        .set_failure_actions_on_non_crash_failures(true)
        .map_err(map_scm_error)?;

    let status = service.query_status().map_err(map_scm_error)?;
    if status.current_state == ServiceState::Stopped {
        service.start(&[] as &[&str]).map_err(map_scm_error)?;
    }

    Ok(())
}

/// 停止并卸载 `FileButlerUsnSvc`（需要管理员权限；未安装时幂等返回 `Ok(())`）。
pub fn uninstall_service() -> Result<(), ServiceError> {
    let manager =
        ServiceManager::local_computer(None::<&str>, ServiceManagerAccess::CONNECT)
            .map_err(map_scm_error)?;

    let service = match manager.open_service(
        SERVICE_NAME,
        ServiceAccess::STOP | ServiceAccess::QUERY_STATUS | ServiceAccess::DELETE,
    ) {
        Ok(svc) => svc,
        Err(err) if is_service_not_found(&err) => return Ok(()),
        Err(err) => return Err(map_scm_error(err)),
    };

    let status = service.query_status().map_err(map_scm_error)?;
    if status.current_state != ServiceState::Stopped {
        let _ = service.stop();
        wait_until_stopped(&service, STOP_WAIT_TIMEOUT)?;
    }

    service.delete().map_err(map_scm_error)?;
    Ok(())
}

fn wait_until_stopped(service: &Service, timeout: Duration) -> Result<(), ServiceError> {
    let deadline = Instant::now() + timeout;
    loop {
        let status = service.query_status().map_err(map_scm_error)?;
        if status.current_state == ServiceState::Stopped {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return Err(ServiceError::StopTimeout(timeout));
        }
        std::thread::sleep(Duration::from_millis(200));
    }
}

define_windows_service!(ffi_service_main, windows_service_main);

/// 向 Windows SCM 注册并启动服务分发循环（仅由 SCM 拉起时调用）。
pub fn dispatch_service() -> Result<(), ServiceError> {
    service_dispatcher::start(SERVICE_NAME, ffi_service_main).map_err(map_scm_error)
}

fn windows_service_main(_arguments: Vec<OsString>) {
    if let Err(err) = run_service_lifecycle() {
        error!("{} exited with error: {err}", SERVICE_NAME);
    }
}

fn run_service_lifecycle() -> Result<(), ServiceError> {
    let (shutdown_tx, shutdown_rx) = watch::channel(false);

    let event_handler = move |control_event| -> ServiceControlHandlerResult {
        match control_event {
            ServiceControl::Stop | ServiceControl::Shutdown => {
                let _ = shutdown_tx.send(true);
                ServiceControlHandlerResult::NoError
            }
            ServiceControl::Interrogate => ServiceControlHandlerResult::NoError,
            _ => ServiceControlHandlerResult::NotImplemented,
        }
    };

    let status_handle =
        service_control_handler::register(SERVICE_NAME, event_handler).map_err(map_scm_error)?;

    // 1. 报告 StartPending
    status_handle
        .set_service_status(make_service_status(
            ServiceState::StartPending,
            ServiceControlAccept::empty(),
            ServiceExitCode::Win32(0),
            1,
            Duration::from_secs(5),
        ))
        .map_err(map_scm_error)?;

    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .thread_name("fb-usn-svc")
        .build()?;

    let run_result: io::Result<()> = runtime.block_on(async {
        let server = UsnPipeServer::bind(
            PipeServerConfig::service_default(),
            Arc::new(RealUsnDataSource),
        )?;

        // 2. 管道就绪后立即报告 Running（接受 Stop 与 Shutdown）
        let _ = status_handle.set_service_status(make_service_status(
            ServiceState::Running,
            ServiceControlAccept::STOP | ServiceControlAccept::SHUTDOWN,
            ServiceExitCode::Win32(0),
            0,
            Duration::default(),
        ));

        info!("{} listening on {}", SERVICE_NAME, server.pipe_name());
        let res = server.run(shutdown_rx).await;

        // 3. 报告 StopPending
        let _ = status_handle.set_service_status(make_service_status(
            ServiceState::StopPending,
            ServiceControlAccept::empty(),
            ServiceExitCode::Win32(0),
            1,
            Duration::from_secs(5),
        ));

        res
    });

    let exit_code = match &run_result {
        Ok(()) => ServiceExitCode::Win32(0),
        Err(err) => {
            let code = err.raw_os_error().unwrap_or(1) as u32;
            ServiceExitCode::Win32(code)
        }
    };

    // 4. 最终报告 Stopped
    let _ = status_handle.set_service_status(make_service_status(
        ServiceState::Stopped,
        ServiceControlAccept::empty(),
        exit_code,
        0,
        Duration::default(),
    ));

    run_result.map_err(ServiceError::Io)
}

/// 控制台调试模式（`--console-test`）：不经过 SCM，直接在前台运行只读 Named Pipe 服务端。
///
/// 按 Enter 或关闭 stdin (EOF) 后优雅停机。
pub fn run_console_test(pipe_name: String) -> Result<(), ServiceError> {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .thread_name("fb-usn-console")
        .build()?;

    let (shutdown_tx, shutdown_rx) = watch::channel(false);
    std::thread::spawn(move || {
        let mut buf = [0u8; 16];
        let _ = io::stdin().read(&mut buf);
        let _ = shutdown_tx.send(true);
    });

    runtime.block_on(async move {
        let config = PipeServerConfig::with_pipe_name(pipe_name);
        let server = UsnPipeServer::bind(config, Arc::new(RealUsnDataSource))?;
        println!(
            "{} console-test listening on {} (press Enter or close stdin to stop)",
            SERVICE_NAME,
            server.pipe_name()
        );
        server.run(shutdown_rx).await
    })?;

    Ok(())
}

/// 返回命令行用法说明文本。
pub fn usage_text() -> &'static str {
    concat!(
        "FileButlerUsnSvc — Strictly read-only NTFS MFT / USN Journal metadata service\n",
        "\n",
        "USAGE:\n",
        "  FileButlerUsnSvc --install                        Install & start service (requires UAC/admin)\n",
        "  FileButlerUsnSvc --uninstall                      Stop & remove service (requires UAC/admin)\n",
        "  FileButlerUsnSvc --status                         Query service status as JSON (no admin needed)\n",
        "  FileButlerUsnSvc --run-service                    Run under Windows SCM dispatcher\n",
        "  FileButlerUsnSvc --console-test [--pipe <name>]   Run read-only pipe server in console\n",
        "  FileButlerUsnSvc --help                           Show this message\n",
    )
}

fn make_service_status(
    current_state: ServiceState,
    controls_accepted: ServiceControlAccept,
    exit_code: ServiceExitCode,
    checkpoint: u32,
    wait_hint: Duration,
) -> ServiceStatus {
    ServiceStatus {
        service_type: ServiceType::OWN_PROCESS,
        current_state,
        controls_accepted,
        exit_code,
        checkpoint,
        wait_hint,
        process_id: None,
    }
}

fn map_scm_error(err: windows_service::Error) -> ServiceError {
    if let windows_service::Error::Winapi(ref io_err) = err {
        if io_err.raw_os_error() == Some(ERROR_ACCESS_DENIED.0 as i32) {
            return ServiceError::AccessDenied;
        }
    }
    ServiceError::Scm(err)
}

fn is_service_not_found(err: &windows_service::Error) -> bool {
    matches!(
        err,
        windows_service::Error::Winapi(io_err)
            if io_err.raw_os_error() == Some(ERROR_SERVICE_DOES_NOT_EXIST.0 as i32)
    )
}

fn is_service_already_exists(err: &windows_service::Error) -> bool {
    matches!(
        err,
        windows_service::Error::Winapi(io_err)
            if io_err.raw_os_error() == Some(WIN32_ERROR_SERVICE_EXISTS)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn query_service_status_runs_without_elevation_and_never_panics() {
        // 仅只读查询 SC_MANAGER_CONNECT | SERVICE_QUERY_STATUS，严禁修改 SCM
        let report = query_service_status().expect("query_service_status should not require admin");
        assert_eq!(report.service_name, SERVICE_NAME);
        if !report.installed {
            assert!(!report.running);
            assert_eq!(report.state, ServiceInstallState::NotInstalled);
            assert_eq!(report.process_id, None);
        }

        // 查询一个必定不存在的服务名应稳定返回 NotInstalled
        let missing =
            query_service_status_by_name("FileButlerNonExistentProbeSvc_9f8e7d6c").unwrap();
        assert!(!missing.installed);
        assert!(!missing.running);
        assert_eq!(missing.state, ServiceInstallState::NotInstalled);
    }

    #[test]
    fn parse_cli_args_covers_all_modes_and_validation() {
        assert_eq!(
            parse_cli_args([] as [&str; 0]).unwrap(),
            ServiceCommand::RunService
        );
        assert_eq!(parse_cli_args(["--install"]).unwrap(), ServiceCommand::Install);
        assert_eq!(
            parse_cli_args(["--uninstall"]).unwrap(),
            ServiceCommand::Uninstall
        );
        assert_eq!(parse_cli_args(["--status"]).unwrap(), ServiceCommand::Status);
        assert_eq!(
            parse_cli_args(["--run-service"]).unwrap(),
            ServiceCommand::RunService
        );
        assert_eq!(
            parse_cli_args(["--console-test"]).unwrap(),
            ServiceCommand::ConsoleTest {
                pipe_name: DEFAULT_PIPE_NAME.to_string(),
            }
        );
        assert_eq!(
            parse_cli_args(["--console-test", "--pipe", r"\\.\pipe\custom-test"]).unwrap(),
            ServiceCommand::ConsoleTest {
                pipe_name: r"\\.\pipe\custom-test".to_string(),
            }
        );
        assert_eq!(parse_cli_args(["--help"]).unwrap(), ServiceCommand::Help);

        assert!(parse_cli_args(["--unknown"]).is_err());
        assert!(parse_cli_args(["--install", "extra"]).is_err());
        assert!(parse_cli_args(["--console-test", "--pipe", "not-a-pipe"]).is_err());
    }

    #[test]
    fn service_info_failure_actions_and_elevation_commands_are_well_formed() {
        let exe = PathBuf::from(r"C:\Program Files\FileButler\FileButlerUsnSvc.exe");
        let info = build_service_info(exe.clone());
        assert_eq!(info.name, OsString::from(SERVICE_NAME));
        assert_eq!(info.service_type, ServiceType::OWN_PROCESS);
        assert_eq!(info.start_type, ServiceStartType::AutoStart);
        assert_eq!(info.launch_arguments, vec![OsString::from("--run-service")]);
        assert!(info.account_name.is_none());

        let actions = build_failure_actions();
        assert_eq!(
            actions.reset_period,
            ServiceFailureResetPeriod::After(Duration::from_secs(86_400))
        );
        let list = actions.actions.expect("restart actions");
        assert_eq!(list.len(), 3);
        assert!(list
            .iter()
            .all(|a| a.action_type == ServiceActionType::Restart));
        assert_eq!(list[0].delay, Duration::from_secs(5));
        assert_eq!(list[1].delay, Duration::from_secs(15));
        assert_eq!(list[2].delay, Duration::from_secs(60));

        let install_cmd = build_install_command(&exe);
        assert!(install_cmd.requires_elevation);
        assert_eq!(install_cmd.args, vec!["--install"]);

        let uninstall_cmd = build_uninstall_command(&exe);
        assert!(uninstall_cmd.requires_elevation);
        assert_eq!(uninstall_cmd.args, vec!["--uninstall"]);

        let status_cmd = build_status_command(&exe);
        assert!(!status_cmd.requires_elevation);
        assert_eq!(status_cmd.args, vec!["--status"]);

        let inno = build_inno_setup_entries(r"{app}\FileButlerUsnSvc.exe");
        assert!(inno.run_install.contains("--install"));
        assert!(inno.uninstall_remove.contains("--uninstall"));
    }
}
