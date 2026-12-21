//! `freerund`, the freerun daemon.
//!
//! - `freerund --version` prints the version.
//! - `freerund serve --runtime-dir <dir> [--idle-s <seconds>]` runs the daemon for the runtime
//!   folder `dir` until it has had no client for the idle time (10 minutes by default) or a
//!   client asks it to exit. It exits with 3 when another daemon already holds the folder.

use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;

use freerund::server::{self, DEFAULT_IDLE};

/// Exit code for a command line the daemon does not accept.
const USAGE_EXIT_CODE: u8 = 2;
/// Exit code for a daemon that could not run.
const FAILURE_EXIT_CODE: u8 = 1;
/// Longest idle time `--idle-s` accepts, in seconds (one day).
const MAX_IDLE_S: f64 = 86_400.0;
const USAGE: &str =
    "usage: freerund --version | freerund serve --runtime-dir <dir> [--idle-s <seconds>]";

/// The arguments of `serve`.
struct ServeArguments {
    runtime_dir: PathBuf,
    idle: Duration,
}

fn parse_serve(arguments: &[String]) -> Option<ServeArguments> {
    let mut runtime_dir = None;
    let mut idle = DEFAULT_IDLE;
    let mut rest = arguments.iter();
    while let Some(flag) = rest.next() {
        let value = rest.next()?;
        match flag.as_str() {
            "--runtime-dir" if !value.is_empty() => runtime_dir = Some(PathBuf::from(value)),
            "--idle-s" => {
                let seconds: f64 = value.parse().ok()?;
                if !(seconds > 0.0 && seconds <= MAX_IDLE_S) {
                    return None;
                }
                idle = Duration::from_secs_f64(seconds);
            }
            _ => return None,
        }
    }
    Some(ServeArguments {
        runtime_dir: runtime_dir?,
        idle,
    })
}

fn main() -> ExitCode {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    match arguments.split_first() {
        Some((command, [])) if command == "--version" => {
            println!("freerund {}", env!("CARGO_PKG_VERSION"));
            ExitCode::SUCCESS
        }
        Some((command, rest)) if command == "serve" => match parse_serve(rest) {
            Some(serve) => match server::serve(&serve.runtime_dir, serve.idle) {
                Ok(code) => code,
                Err(error) => {
                    eprintln!("freerund serve: {error}");
                    ExitCode::from(FAILURE_EXIT_CODE)
                }
            },
            None => {
                eprintln!("{USAGE}");
                ExitCode::from(USAGE_EXIT_CODE)
            }
        },
        _ => {
            eprintln!("{USAGE}");
            ExitCode::from(USAGE_EXIT_CODE)
        }
    }
}
