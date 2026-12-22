// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
use crate::{Error, Result, array, at, function::Function, number, tag, text, types::Scalar};
use serde_json::Value;
use std::collections::BTreeMap;

pub(crate) struct Opcode {
    params: Vec<String>,
    results: Vec<String>,
    prefix: u64,
    memory: u64,
    immediates: usize,
}
pub(crate) struct Intrinsics {
    builtins: BTreeMap<String, Opcode>,
    functions: BTreeMap<String, Value>,
    pub declarations: Vec<String>,
    pub threads: bool,
}
fn strings(value: &Value) -> Result<Vec<String>> {
    array(value)?
        .iter()
        .map(|v| text(v).map(str::to_string))
        .collect()
}
fn identifier(name: &str) -> bool {
    !name.is_empty()
        && name
            .bytes()
            .enumerate()
            .all(|(i, b)| b == b'_' || b.is_ascii_alphabetic() || (i > 0 && b.is_ascii_digit()))
}
impl Intrinsics {
    pub fn new(manifest: &str) -> Result<Self> {
        let catalog: Value = serde_json::from_str(include_str!("../opcodes.json"))
            .map_err(|e| Error(e.to_string()))?;
        let mut builtins = BTreeMap::new();
        for row in array(&catalog["opcodes"])? {
            let name = text(&row["name"])?;
            if ![
                "i32.", "i64.", "f32.", "f64.", "v128.", "i8x16.", "i16x8.", "i32x4.", "i64x2.",
                "f32x4.", "f64x2.", "memory.", "atomic.",
            ]
            .iter()
            .any(|p| name.starts_with(p))
            {
                continue;
            }
            let params = strings(&row["params"])?;
            let results = strings(&row["results"])?;
            if results.len() > 1
                || !params
                    .iter()
                    .chain(&results)
                    .all(|s| matches!(s.as_str(), "i32" | "i64" | "f32" | "f64" | "v128"))
            {
                continue;
            }
            let prefix = number(&row["prefix"])?;
            if prefix == 0 && number(&row["opcode"])? >= 0xe0 {
                continue;
            }
            let immediates = if name == "i8x16.shuffle" {
                16
            } else if name == "v128.const" {
                4
            } else if matches!(name, "i64.const" | "f64.const") {
                2
            } else if name.contains("extract_lane")
                || name.contains("replace_lane")
                || name.ends_with("_lane")
                || name.ends_with(".const")
                || name == "memory.init"
            {
                1
            } else {
                0
            };
            builtins.insert(
                name.to_string(),
                Opcode {
                    params,
                    results,
                    prefix,
                    memory: number(&row["memory_size"])?,
                    immediates,
                },
            );
        }
        let mut this = Self {
            builtins,
            functions: BTreeMap::new(),
            declarations: Vec::new(),
            threads: false,
        };
        if !manifest.is_empty() {
            let manifest: Value = serde_json::from_str(manifest)
                .map_err(|e| Error(format!("invalid intrinsic manifest: {e}")))?;
            if manifest.get("version").and_then(Value::as_u64) != Some(1) {
                return Err(Error("Wasm intrinsic manifest must have version 1".into()));
            }
            if manifest.get("builtins") == Some(&Value::Bool(false)) {
                this.builtins.clear();
            }
            if let Some(features) = manifest.get("features") {
                this.threads = strings(features)?.iter().any(|s| s == "threads");
            }
            if let Some(declarations) = manifest.get("declarations") {
                this.declarations = strings(declarations)?;
            }
            if let Some(functions) = manifest.get("functions") {
                for function in array(functions)? {
                    let name = text(&function["name"])?;
                    if !identifier(name)
                        || this.functions.contains_key(name)
                        || this.builtins.keys().any(|s| s.replace('.', "_") == name)
                    {
                        return Err(Error(format!(
                            "invalid or duplicate Wasm intrinsic name {name}"
                        )));
                    }
                    text(&function["body"])?;
                    if let Some(params) = function.get("params") {
                        for ty in strings(params)? {
                            Scalar::named(&ty)?;
                        }
                    }
                    Scalar::named(
                        function
                            .get("result")
                            .and_then(Value::as_str)
                            .unwrap_or("unit"),
                    )?;
                    this.functions.insert(name.to_string(), function.clone());
                }
            }
        }
        Ok(this)
    }
    pub fn lower(
        &mut self,
        function: &Function,
        name: &str,
        generics: &[Value],
        operands: &[Value],
    ) -> Result<String> {
        let mut values = operands
            .iter()
            .map(|o| function.operand(o))
            .collect::<Result<Vec<_>>>()?;
        if let Some(name) = name.strip_prefix("custom:") {
            let entry = self
                .functions
                .get(name)
                .ok_or_else(|| Error(format!("unknown inline Wasm function {name}")))?;
            let count = entry
                .get("params")
                .map(array)
                .transpose()?
                .unwrap_or(&[])
                .len();
            if !generics.is_empty() || count != values.len() {
                return Err(Error("incorrect inline Wasm arguments".into()));
            }
            let expression = format!("(call $__rattle_wasm_{name} {})", values.join(" "));
            return Ok(
                if entry
                    .get("result")
                    .and_then(Value::as_str)
                    .unwrap_or("unit")
                    == "unit"
                {
                    format!("(block (result i32) {expression} (i32.const 0))")
                } else {
                    expression
                },
            );
        }
        let row = self
            .builtins
            .get(name)
            .ok_or_else(|| Error(format!("unknown Wasm opcode {name}")))?;
        let mut immediates = Vec::new();
        for arg in generics {
            if tag(arg)? != "known" {
                return Err(Error("Wasm instruction immediates must be constant".into()));
            }
            let term = function
                .terms
                .get(number(at(arg, 1)?)? as usize)
                .ok_or_else(|| Error("invalid generic term".into()))?;
            if tag(term)? != "const" {
                return Err(Error("Wasm instruction immediates must be constant".into()));
            }
            immediates.push(number(at(term, 1)?)?);
        }
        if immediates.len() != row.immediates {
            return Err(Error(format!("wrong number of immediates for {name}")));
        }
        let vector_output = row.results == ["v128"];
        let output = if vector_output {
            if values.is_empty() {
                return Err(Error("missing vector output pointer".into()));
            }
            Some(values.remove(0))
        } else {
            None
        };
        if values.len() != row.params.len() {
            return Err(Error(format!("wrong number of operands for {name}")));
        }
        let values = values
            .iter()
            .zip(&row.params)
            .map(|(value, ty)| {
                if ty == "v128" {
                    format!("(v128.load $__rattle_memory {value})")
                } else {
                    value.clone()
                }
            })
            .collect::<Vec<_>>();
        let mut immediate = String::new();
        if name == "v128.const" {
            if immediates.iter().any(|v| *v > u32::MAX as u64) {
                return Err(Error("v128.const words must fit u32".into()));
            }
            immediate = format!(
                "i32x4 {}",
                immediates
                    .iter()
                    .map(ToString::to_string)
                    .collect::<Vec<_>>()
                    .join(" ")
            );
        } else if name.ends_with(".const") {
            let width = if name.starts_with("i64") || name.starts_with("f64") {
                64
            } else {
                32
            };
            if immediates.iter().any(|v| *v > u32::MAX as u64) {
                return Err(Error("constant words must fit u32".into()));
            }
            let bits = immediates[0] | if width == 64 { immediates[1] << 32 } else { 0 };
            immediate = if name.starts_with('f') {
                float_literal(bits, width)
            } else {
                bits.to_string()
            };
        } else if name == "i8x16.shuffle" {
            if immediates.iter().any(|v| *v >= 32) {
                return Err(Error("shuffle indices must be below 32".into()));
            }
            immediate = immediates
                .iter()
                .map(ToString::to_string)
                .collect::<Vec<_>>()
                .join(" ");
        } else if row.immediates > 0 {
            if name.contains("extract_lane")
                || name.contains("replace_lane")
                || name.ends_with("_lane")
            {
                let bits = if name.starts_with("i8x") || name.contains("8_lane") {
                    8
                } else if name.starts_with("i16x") || name.contains("16_lane") {
                    16
                } else if name.starts_with("i32x")
                    || name.starts_with("f32x")
                    || name.contains("32_lane")
                {
                    32
                } else {
                    64
                };
                if immediates[0] >= 128 / bits {
                    return Err(Error("SIMD lane immediate out of range".into()));
                }
            }
            immediate = immediates
                .iter()
                .map(ToString::to_string)
                .collect::<Vec<_>>()
                .join(" ");
        }
        if row.prefix == 0xfe {
            self.threads = true;
        }
        if row.memory != 0 || (row.prefix == 0xfe && name != "atomic.fence") {
            immediate = format!("$__rattle_memory {immediate}");
        } else if name == "memory.copy" {
            immediate = "$__rattle_memory $__rattle_memory".into();
        } else if matches!(name, "memory.size" | "memory.grow" | "memory.fill") {
            immediate = "$__rattle_memory".into();
        } else if name == "memory.init" {
            immediate = format!("$__rattle_memory {immediate}");
        }
        let mut expression = format!("({name} {immediate} {})", values.join(" "));
        if let Some(out) = output {
            expression = format!("(v128.store $__rattle_memory {out} {expression})");
        }
        if vector_output || row.results.is_empty() {
            expression = format!("(block (result i32) {expression} (i32.const 0))");
        }
        Ok(expression)
    }
    pub fn emit_functions(&self) -> Result<String> {
        let mut output = String::new();
        for (name, entry) in &self.functions {
            let mut params = Vec::new();
            if let Some(list) = entry.get("params") {
                for (i, ty) in strings(list)?.iter().enumerate() {
                    params.push(format!("(param $a{i} {})", Scalar::named(ty)?.wasm()));
                }
            }
            let result = entry
                .get("result")
                .and_then(Value::as_str)
                .unwrap_or("unit");
            let result = if result == "unit" {
                String::new()
            } else {
                format!("(result {})", Scalar::named(result)?.wasm())
            };
            output.push_str(&format!(
                "(func $__rattle_wasm_{name} {} {result} {}\n{})\n",
                params.join(" "),
                entry.get("locals").and_then(Value::as_str).unwrap_or(""),
                text(&entry["body"])?
            ));
        }
        Ok(output)
    }
}
fn float_literal(bits: u64, width: u32) -> String {
    let fraction = if width == 32 { 23 } else { 52 };
    let exponent = if width == 32 { 8 } else { 11 };
    let sign = if bits >> (width - 1) != 0 { "-" } else { "" };
    let payload = bits & ((1u64 << fraction) - 1);
    if (bits >> fraction) & ((1u64 << exponent) - 1) == (1u64 << exponent) - 1 {
        if payload == 0 {
            format!("{sign}inf")
        } else {
            format!("{sign}nan:0x{payload:x}")
        }
    } else if width == 32 {
        f32::from_bits(bits as u32).to_string()
    } else {
        f64::from_bits(bits).to_string()
    }
}
