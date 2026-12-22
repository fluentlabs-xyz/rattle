// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0

use std::{collections::BTreeMap, convert::Infallible};
use wasm_encoder::{
    reencode::{self, Reencode},
    *,
};
use wasmparser::{Parser, Payload, TypeRef, Validator, WasmFeatures};

pub fn name(operator: &wasmparser::Operator<'_>) -> String {
    format!("{operator:?}")
        .split_whitespace()
        .next()
        .unwrap()
        .to_string()
}

pub fn inventory(
    bytes: &[u8],
    limit: u32,
) -> Result<BTreeMap<String, usize>, wasmparser::BinaryReaderError> {
    let mut function = 0;
    let mut counts = BTreeMap::new();
    for payload in Parser::new(0).parse_all(bytes) {
        match payload? {
            Payload::ImportSection(section) => {
                for import in section.into_imports() {
                    if matches!(import?.ty, TypeRef::Func(_)) {
                        function += 1;
                    }
                }
            }
            Payload::CodeSectionEntry(body) => {
                if function < limit {
                    let mut reader = body.get_operators_reader()?;
                    while !reader.eof() {
                        *counts.entry(name(&reader.read()?)).or_default() += 1;
                    }
                }
                function += 1;
            }
            _ => {}
        }
    }
    Ok(counts)
}

struct Coverage {
    counters: BTreeMap<String, u32>,
    function: u32,
    limit: u32,
}

impl Coverage {
    fn increment(&self, function: &mut Function, opcode: &str) {
        let index = self.counters[opcode];
        function.instruction(&Instruction::GlobalGet(index));
        function.instruction(&Instruction::I64Const(1));
        function.instruction(&Instruction::I64Add);
        function.instruction(&Instruction::GlobalSet(index));
    }
}

impl Reencode for Coverage {
    type Error = Infallible;

    fn parse_global_section(
        &mut self,
        globals: &mut GlobalSection,
        section: wasmparser::GlobalSectionReader<'_>,
    ) -> Result<(), reencode::Error<Self::Error>> {
        reencode::utils::parse_global_section(self, globals, section)?;
        for _ in &self.counters {
            globals.global(
                GlobalType {
                    val_type: ValType::I64,
                    mutable: true,
                    shared: false,
                },
                &ConstExpr::i64_const(0),
            );
        }
        Ok(())
    }

    fn parse_export_section(
        &mut self,
        exports: &mut ExportSection,
        section: wasmparser::ExportSectionReader<'_>,
    ) -> Result<(), reencode::Error<Self::Error>> {
        reencode::utils::parse_export_section(self, exports, section)?;
        for (opcode, index) in &self.counters {
            exports.export(
                &format!("__rattle_cov_{opcode}"),
                ExportKind::Global,
                *index,
            );
        }
        Ok(())
    }

    fn parse_function_body(
        &mut self,
        code: &mut CodeSection,
        body: wasmparser::FunctionBody<'_>,
    ) -> Result<(), reencode::Error<Self::Error>> {
        if self.function < self.limit {
            let mut function = self.new_function_with_parsed_locals(&body)?;
            let mut reader = body.get_operators_reader()?;
            while !reader.eof() {
                let operator = reader.read()?;
                let opcode = name(&operator);
                // Else is reached on entry to the false branch, not on exit from the true branch.
                let after = matches!(operator, wasmparser::Operator::Else);
                if !after {
                    self.increment(&mut function, &opcode);
                }
                function.instruction(&self.instruction(operator)?);
                if after {
                    self.increment(&mut function, &opcode);
                }
            }
            code.function(&function);
        } else {
            reencode::utils::parse_function_body(self, code, body)?;
        }
        self.function += 1;
        Ok(())
    }
}

pub fn instrument(bytes: &[u8], limit: u32) -> Result<Vec<u8>, Box<dyn std::error::Error>> {
    Validator::new_with_features(WasmFeatures::all()).validate_all(bytes)?;
    let mut imported_functions = 0;
    let mut globals = 0;
    let mut has_globals = false;
    let mut has_exports = false;
    for payload in Parser::new(0).parse_all(bytes) {
        match payload? {
            Payload::ImportSection(section) => {
                for import in section.into_imports() {
                    match import?.ty {
                        TypeRef::Func(_) => imported_functions += 1,
                        TypeRef::Global(_) => globals += 1,
                        _ => {}
                    }
                }
            }
            Payload::GlobalSection(section) => {
                globals += section.count();
                has_globals = true;
            }
            Payload::ExportSection(_) => has_exports = true,
            _ => {}
        }
    }
    if !has_globals || !has_exports {
        return Err("coverage requires a backend module with global/export sections".into());
    }
    let counters = inventory(bytes, limit)?
        .into_keys()
        .enumerate()
        .map(|(i, name)| (name, globals + i as u32))
        .collect();
    let mut coverage = Coverage {
        counters,
        function: imported_functions,
        limit,
    };
    let mut module = Module::new();
    coverage.parse_core_module(&mut module, Parser::new(0), bytes)?;
    let result = module.finish();
    Validator::new_with_features(WasmFeatures::all()).validate_all(&result)?;
    Ok(result)
}
