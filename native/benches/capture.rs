//! Cost of capture: the CPU the process uses per second of capture at 30 fps, and the time from
//! the capture loop taking a picture to the scaled picture, thumbnail and change score reaching
//! the sink. Runs on Windows from `native/` with `cargo bench --bench capture`; an optional
//! argument sets the seconds measured per case (default 10). Full-motion cases play a test
//! pattern with `ffplay` from `PATH` and are left out when it is missing; ffplay takes the
//! screen while they run.

#[cfg(windows)]
mod capture_bench;

fn main() -> std::process::ExitCode {
    #[cfg(windows)]
    {
        capture_bench::main()
    }
    #[cfg(not(windows))]
    {
        println!("the capture bench runs on Windows only");
        std::process::ExitCode::SUCCESS
    }
}
