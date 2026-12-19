//! `FileButlerUsnSvc` 可执行文件入口。

use std::process::ExitCode;

use anyhow::Context;
use fb_usn_svc::service::{
    dispatch_service, install_service, parse_cli_args, query_service_status, run_console_test,
    uninstall_service, usage_text, ServiceCommand,
};

fn run(command: ServiceCommand) -> anyhow::Result<()> {
    match command {
        ServiceCommand::Install => {
            let exe = std::env::current_exe().context("failed to resolve current executable path")?;
            install_service(exe).context("failed to install FileButlerUsnSvc")?;
            println!("{} installed and started.", fb_usn_svc::SERVICE_NAME);
        }
        ServiceCommand::Uninstall => {
            uninstall_service().context("failed to uninstall FileButlerUsnSvc")?;
            println!("{} stopped and removed.", fb_usn_svc::SERVICE_NAME);
        }
        ServiceCommand::Status => {
            let report = query_service_status().context("failed to query service status")?;
            let json = serde_json::to_string_pretty(&report)
                .context("failed to serialize service status report")?;
            println!("{json}");
        }
        ServiceCommand::RunService => {
            dispatch_service().context("failed to start Windows service dispatcher")?;
        }
        ServiceCommand::ConsoleTest { pipe_name } => {
            run_console_test(pipe_name).context("console-test pipe server exited with error")?;
        }
        ServiceCommand::Help => {
            print!("{}", usage_text());
        }
    }
    Ok(())
}

fn main() -> ExitCode {
    let command = match parse_cli_args(std::env::args().skip(1)) {
        Ok(cmd) => cmd,
        Err(msg) => {
            eprintln!("error: {msg}\n\n{}", usage_text());
            return ExitCode::from(2);
        }
    };

    match run(command) {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("error: {err:#}");
            ExitCode::FAILURE
        }
    }
}
