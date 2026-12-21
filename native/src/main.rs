//! `freerund`, the freerun daemon. It prints its version for `--version` and rejects any other
//! command line.

use std::process::ExitCode;

/// Exit code for a command line the daemon does not accept.
const USAGE_EXIT_CODE: u8 = 2;

fn main() -> ExitCode {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    match arguments.as_slice() {
        [flag] if flag == "--version" => {
            println!("freerund {}", env!("CARGO_PKG_VERSION"));
            ExitCode::SUCCESS
        }
        _ => {
            eprintln!("usage: freerund --version");
            ExitCode::from(USAGE_EXIT_CODE)
        }
    }
}
