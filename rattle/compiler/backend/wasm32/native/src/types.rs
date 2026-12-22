// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
use crate::{Error, Result};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Scalar {
    pub bits: u32,
    pub signed: bool,
    pub float: bool,
    pub maybe_nan: bool,
}
impl Scalar {
    pub fn named(name: &str) -> Result<Self> {
        let (bits, signed, float, maybe_nan) = match name {
            "unit" | "never" => (0, false, false, false),
            "bool" => (1, false, false, false),
            "u8" => (8, false, false, false),
            "i8" => (8, true, false, false),
            "u16" => (16, false, false, false),
            "i16" => (16, true, false, false),
            "u32" | "usize" | "raw_pointer" | "non_null" => (32, false, false, false),
            "i32" | "isize" => (32, true, false, false),
            "u64" => (64, false, false, false),
            "i64" => (64, true, false, false),
            "f32" => (32, false, true, false),
            "f64" => (64, false, true, false),
            "maybe_f32" => (32, false, true, true),
            "maybe_f64" => (64, false, true, true),
            _ => return Err(Error(format!("unsupported type: {name}"))),
        };
        Ok(Self {
            bits,
            signed,
            float,
            maybe_nan,
        })
    }
    pub fn wasm(self) -> &'static str {
        match (self.float, self.bits) {
            (true, 32) => "f32",
            (true, _) => "f64",
            (false, 64) => "i64",
            _ => "i32",
        }
    }
    pub fn sign(self) -> &'static str {
        if self.signed { "s" } else { "u" }
    }
    pub fn min(self) -> i128 {
        if self.signed {
            -(1i128 << (self.bits - 1))
        } else {
            0
        }
    }
    pub fn max(self) -> i128 {
        if self.bits == 0 {
            0
        } else {
            (1i128 << (self.bits - u32::from(self.signed))) - 1
        }
    }
    pub fn size(self) -> u32 {
        self.bits.div_ceil(8)
    }
    pub fn alignment(self) -> u32 {
        self.size().max(1)
    }
    pub fn constant(self, n: i128) -> String {
        format!("({}.const {n})", self.wasm())
    }
    pub fn normalize(self, expression: &str) -> String {
        if self.float || matches!(self.bits, 32 | 64) {
            expression.into()
        } else if self.signed {
            format!("(i32.extend{}_s {expression})", self.bits)
        } else {
            format!("(i32.and {expression} (i32.const {}))", self.max())
        }
    }
    pub fn extend(self, expression: &str) -> String {
        if self.wasm() == "i64" {
            expression.into()
        } else {
            format!("(i64.extend_i32_{} {expression})", self.sign())
        }
    }
    pub fn convert(self, target: Scalar, expression: &str) -> String {
        let value = if self.wasm() == target.wasm() {
            expression.into()
        } else if target.wasm() == "i64" {
            self.extend(expression)
        } else {
            format!("(i32.wrap_i64 {expression})")
        };
        target.normalize(&value)
    }
    pub fn memory(self, store: bool) -> String {
        let op = if store { "store" } else { "load" };
        let size = self.size().max(1) * 8;
        if self.float || size >= if self.wasm() == "i64" { 64 } else { 32 } {
            format!("{}.{op}", self.wasm())
        } else if store {
            format!("{}.{op}{size}", self.wasm())
        } else {
            format!("{}.{op}{size}_{}", self.wasm(), self.sign())
        }
    }
}
