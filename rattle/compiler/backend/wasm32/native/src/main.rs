// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
//! Test driver for the native library. Production calls the same library through Rust ABI shims.
use std::{env, fs, process::ExitCode};
fn run() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args.len() != 3 && args.len() != 4 {
        return Err("usage: rattle-wasm32 MIR.json OUTPUT.wasm OUTPUT.wat [MANIFEST.json]".into());
    }
    let manifest = if args.len() == 4 {
        fs::read_to_string(&args[3])?
    } else {
        String::new()
    };
    let (binary, wat) = rattle_wasm32::compile_result(&fs::read_to_string(&args[0])?, &manifest)?;
    fs::write(&args[1], binary)?;
    fs::write(&args[2], wat)?;
    Ok(())
}
fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("error: {error}");
            ExitCode::FAILURE
        }
    }
}
