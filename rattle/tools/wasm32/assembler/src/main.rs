// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0

use std::{collections::BTreeMap, env, fs, process::ExitCode};
use wasmparser::{Parser, Payload, Validator, WasmFeatures};
mod coverage;
mod metadata;

fn execute() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args.len() == 2 && args[0] == "--describe" {
        let bytes = wat::parse_file(&args[1])?;
        Validator::new_with_features(WasmFeatures::all()).validate_all(&bytes)?;
        println!("{}", metadata::describe(&bytes)?);
        return Ok(());
    }
    if args.len() == 6 && args[0] == "--instrument" && args[2] == "--functions" && args[4] == "-o" {
        let bytes = fs::read(&args[1])?;
        fs::write(&args[5], coverage::instrument(&bytes, args[3].parse()?)?)?;
        return Ok(());
    }
    if args.len() == 4 && args[0] == "--inspect" && args[2] == "--functions" {
        let bytes = fs::read(&args[1])?;
        Validator::new_with_features(WasmFeatures::all()).validate_all(&bytes)?;
        let counts = coverage::inventory(&bytes, args[3].parse()?)?;
        println!(
            "{{{}}}",
            counts
                .iter()
                .map(|(name, count)| format!("\"{name}\":{count}"))
                .collect::<Vec<_>>()
                .join(",")
        );
        return Ok(());
    }
    if args.len() == 2 && args[0] == "--inspect" {
        let bytes = fs::read(&args[1])?;
        Validator::new_with_features(WasmFeatures::all()).validate_all(&bytes)?;
        let mut counts = BTreeMap::<String, usize>::new();
        for payload in Parser::new(0).parse_all(&bytes) {
            if let Payload::CodeSectionEntry(body) = payload? {
                let mut reader = body.get_operators_reader()?;
                while !reader.eof() {
                    let operator = format!("{:?}", reader.read()?);
                    let name = operator.split_whitespace().next().unwrap().to_string();
                    *counts.entry(name).or_default() += 1;
                }
            }
        }
        let fields: Vec<_> = counts
            .iter()
            .map(|(name, count)| format!("\"{name}\":{count}"))
            .collect();
        println!("{{{}}}", fields.join(","));
        return Ok(());
    }
    if args.len() != 3 || args[1] != "-o" {
        return Err(
            "usage: rattle-wasm-assemble INPUT.wat -o OUTPUT.wasm | --inspect INPUT.wasm".into(),
        );
    }
    let bytes = wat::parse_file(&args[0])?;
    Validator::new_with_features(WasmFeatures::all()).validate_all(&bytes)?;
    fs::write(&args[2], bytes)?;
    Ok(())
}

fn main() -> ExitCode {
    match execute() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
