//! Cost of capture and recording: the CPU the process uses per second at 30 fps; the time from
//! the capture loop taking a picture to the scaled picture, thumbnail and change score reaching
//! the sink; and, when recording, to its access unit entering the hot tier. Runs on Windows
//! from `native/` with `cargo bench --bench capture`; an optional argument sets the seconds
//! measured per case (default 10). Full-motion cases play a test pattern with `ffplay` from
//! `PATH` and are left out when it is missing; ffplay takes the screen while they run. With the
//! argument `audio` (`cargo bench --bench capture -- audio`), it measures the CPU of capturing
//! `app`, `system` and `mic` audio at once instead.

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
