// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
//! Native wasm32 backend linked into the main Rattle compiler.
//! The input is a versioned, lossless subset of the compiler's typed MIR.
#![forbid(unsafe_code)]
mod function;
mod intrinsics;
mod numeric;
mod types;

use function::Function;
use intrinsics::Intrinsics;
use serde_json::Value;
use std::{collections::BTreeMap, fmt};

#[derive(Debug)]
pub struct Error(pub String);
impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for Error {}
pub type Result<T> = std::result::Result<T, Error>;
pub(crate) fn array(value: &Value) -> Result<&[Value]> {
    value
        .as_array()
        .map(Vec::as_slice)
        .ok_or_else(|| Error("malformed MIR: expected array".into()))
}
pub(crate) fn text(value: &Value) -> Result<&str> {
    value
        .as_str()
        .ok_or_else(|| Error("malformed MIR: expected string".into()))
}
pub(crate) fn number(value: &Value) -> Result<u64> {
    value
        .as_u64()
        .ok_or_else(|| Error("malformed MIR: expected unsigned integer".into()))
}
pub(crate) fn at(value: &Value, index: usize) -> Result<&Value> {
    value
        .get(index)
        .ok_or_else(|| Error(format!("malformed MIR: missing field {index}")))
}
pub(crate) fn tag(value: &Value) -> Result<&str> {
    text(at(value, 0)?)
}
pub(crate) fn quote(text: &str) -> String {
    format!(
        "\"{}\"",
        text.bytes()
            .map(|b| format!("\\{b:02x}"))
            .collect::<String>()
    )
}
pub(crate) fn trap(condition: &str) -> String {
    format!("(if {condition} (then unreachable))")
}
pub(crate) fn guarded(condition: &str, expression: &str, wasm: &str) -> String {
    format!("(block (result {wasm}) {} {expression})", trap(condition))
}

/// Opaque result for Rattle's generated Rust ABI shims. No exception or Rust allocation crosses it.
pub struct Output {
    bytes: Vec<u8>,
    wat: String,
    error: String,
}
impl Output {
    pub fn bytes(&self) -> &[u8] {
        &self.bytes
    }
    pub fn wat(&self) -> &str {
        &self.wat
    }
    pub fn error(&self) -> &str {
        &self.error
    }
    pub fn succeeded(&self) -> bool {
        self.error.is_empty()
    }
}

pub fn compile(mir: &str, manifest: &str) -> Output {
    match compile_result(mir, manifest) {
        Ok((bytes, wat)) => Output {
            bytes,
            wat,
            error: String::new(),
        },
        Err(error) => Output {
            bytes: Vec::new(),
            wat: String::new(),
            error: error.to_string(),
        },
    }
}

pub fn compile_result(mir: &str, manifest: &str) -> Result<(Vec<u8>, String)> {
    let input: Value =
        serde_json::from_str(mir).map_err(|e| Error(format!("invalid MIR JSON: {e}")))?;
    let mut intrinsics = Intrinsics::new(manifest)?;
    let functions_value = if input.is_object() {
        if input.get("version").and_then(Value::as_u64) != Some(1) {
            return Err(Error("unsupported wasm32 MIR protocol version".into()));
        }
        input
            .get("functions")
            .ok_or_else(|| Error("missing functions".into()))?
    } else {
        &input
    };
    let mut functions = array(functions_value)?
        .iter()
        .map(Function::new)
        .collect::<Result<Vec<_>>>()?;
    if let Some(krate) = input.get("crate").and_then(Value::as_str) {
        let prefix = format!("{krate}::");
        for f in &mut functions {
            if let Some(name) = f.name.strip_prefix(&prefix) {
                f.name = name.to_string();
            }
        }
    }
    if let Some(main) = input.get("main") {
        let main = number(main)?;
        let entry = functions
            .iter_mut()
            .find(|f| f.id == main)
            .ok_or_else(|| Error("no main function".into()))?;
        if !entry.params.is_empty() {
            return Err(Error("wasm32 main must have no parameters".into()));
        }
        entry.name = "main".into();
    }
    functions.sort_by_key(|function| function.id);
    if functions.is_empty() {
        return Err(Error("source defines no functions".into()));
    }
    let mut context = Context {
        functions: BTreeMap::new(),
        indices: BTreeMap::new(),
        call_types: BTreeMap::new(),
    };
    for (index, function) in functions.iter().enumerate() {
        if context
            .functions
            .insert(function.id, function.params.len())
            .is_some()
        {
            return Err(Error("duplicate function id".into()));
        }
        context.indices.insert(function.id, index + 1);
    }
    let bodies = functions
        .iter_mut()
        .map(|f| f.emit(&mut context, &mut intrinsics))
        .collect::<Result<Vec<_>>>()?
        .join("\n");
    let types = context
        .call_types
        .iter()
        .map(|((params, result), name)| {
            format!(
                "(type {name} (func {} (result {result})))",
                params
                    .iter()
                    .map(|p| format!("(param {p})"))
                    .collect::<Vec<_>>()
                    .join(" ")
            )
        })
        .collect::<Vec<_>>()
        .join("\n");
    let table = format!(
        "(table $__rattle_functions {} funcref) (elem (table $__rattle_functions) (i32.const 1) func {})",
        functions.len() + 1,
        functions
            .iter()
            .map(|f| format!("$__rattle_f{}", f.id))
            .collect::<Vec<_>>()
            .join(" ")
    );
    let memory_export = if intrinsics.declarations.is_empty() {
        "memory"
    } else {
        "__rattle_memory"
    };
    let shared = if intrinsics.threads { " shared" } else { "" };
    let wat = format!(
        "(module\n{}\n(memory $__rattle_memory (export \"{memory_export}\") 1 256{shared})\n(global $__rattle_sp (mut i32) (i32.const 65536))\n{types}\n{table}\n{}\n{bodies}\n)",
        intrinsics.declarations.join("\n"),
        intrinsics.emit_functions()?
    );
    let bytes = wat::parse_str(&wat).map_err(|e| Error(format!("invalid generated Wasm: {e}")))?;
    wasmparser::Validator::new_with_features(wasmparser::WasmFeatures::all())
        .validate_all(&bytes)
        .map_err(|e| Error(format!("invalid generated Wasm: {e}")))?;
    Ok((bytes, wat))
}

pub(crate) struct Context {
    functions: BTreeMap<u64, usize>,
    indices: BTreeMap<u64, usize>,
    call_types: BTreeMap<(Vec<String>, String), String>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    fn main_function(body: Value) -> Value {
        json!([
            "function",
            7,
            [109, 97, 105, 110],
            0,
            [],
            [],
            ["u32"],
            [],
            body
        ])
    }
    fn returns(n: u64) -> Value {
        json!(["body", [["return", ["constant", ["u32"], n]]]])
    }
    #[test]
    fn main_compiler_protocol_and_output_abi() {
        let source =
            json!({"version":1,"crate":"app","main":7,"functions":[main_function(returns(42))]})
                .to_string();
        let output = compile(&source, "");
        assert!(output.succeeded(), "{}", output.error());
        assert!(output.bytes().starts_with(b"\0asm"));
        assert!(output.wat().contains("(i32.const 42)"));
        assert!(output.error().is_empty());
    }
    #[test]
    fn rejects_bad_protocol_and_missing_entry() {
        for source in [
            json!({"version":2,"functions":[]}),
            json!({"version":1,"main":8,"functions":[main_function(returns(42))]}),
        ] {
            let output = compile(&source.to_string(), "");
            assert!(!output.succeeded());
            assert!(output.bytes().is_empty());
            assert!(!output.error().is_empty());
        }
    }
    #[test]
    fn long_flat_functions_do_not_exceed_json_recursion_limit() {
        let mut statements = vec![json!(["label", 0]); 1000];
        statements.push(json!(["return", ["constant", ["u32"], 42]]));
        let source = json!([main_function(json!(["body", statements]))]).to_string();
        assert!(compile(&source, "").succeeded());
    }
    #[test]
    fn malformed_mir_returns_errors_without_panicking() {
        let cases = [
            Value::Null,
            json!(7),
            json!({}),
            json!([]),
            json!([[]]),
            json!([["function"]]),
            json!([main_function(json!([
                "body",
                [["assign", 999, ["operand", ["constant", ["u32"], 1]]]]
            ]))]),
        ];
        for case in cases {
            let result = std::panic::catch_unwind(|| compile(&case.to_string(), ""));
            assert!(result.is_ok(), "panic on {case}");
            assert!(!result.unwrap().succeeded());
        }
    }
    #[test]
    fn rejects_inconsistent_inline_wasm_before_returning_binary() {
        let source = json!([main_function(returns(42))]).to_string();
        let manifest=json!({"version":1,"functions":[{"name":"bad","result":"u32","body":"(f64.const 42)"}]}).to_string();
        let output = compile(&source, &manifest);
        assert!(!output.succeeded());
        assert!(output.bytes().is_empty());
    }
}
