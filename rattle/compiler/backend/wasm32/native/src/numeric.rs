// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
use crate::{Error, Result, guarded, tag};
use crate::{function::Function, types::Scalar};
use serde_json::Value;

impl Function {
    fn bounded(
        &self,
        source: Scalar,
        target: Scalar,
        expression: &str,
        mode: &str,
    ) -> Result<String> {
        let mut checks = Vec::new();
        if target.min() > source.min() {
            checks.push(("lt", target.min()));
        }
        if target.max() < source.max() {
            checks.push(("gt", target.max()));
        }
        let mut result = source.convert(target, expression);
        for (cmp, limit) in checks {
            let condition = format!(
                "({}.{cmp}_{} {expression} {})",
                source.wasm(),
                source.sign(),
                source.constant(limit)
            );
            result = match mode {
                "strict" => guarded(&condition, &result, target.wasm()),
                "saturating" => format!(
                    "(if (result {}) {condition} (then {}) (else {result}))",
                    target.wasm(),
                    target.constant(limit)
                ),
                _ => return Err(Error("invalid arithmetic mode".into())),
            };
        }
        Ok(result)
    }
    fn arithmetic(&self, op: &str, mode: &str, t: Scalar, a: &str, b: &str) -> Result<String> {
        let w = t.wasm();
        if mode == "wrapping" {
            return Ok(t.normalize(&format!("({w}.{op} {a} {b})")));
        }
        if !matches!(mode, "strict" | "saturating") {
            return Err(Error("unsupported arithmetic mode".into()));
        }
        if t.bits <= 32 {
            let wide = Scalar::named(if t.signed { "i64" } else { "u64" })?;
            let expression = format!("(i64.{op} {} {})", t.extend(a), t.extend(b));
            let result = self.bounded(wide, t, &expression, mode)?;
            if !t.signed && op == "sub" {
                let underflow = format!("(i32.lt_u {a} {b})");
                return Ok(if mode == "strict" {
                    guarded(&underflow, &result, w)
                } else {
                    format!("(if (result i32) {underflow} (then (i32.const 0)) (else {result}))")
                });
            }
            return Ok(result);
        }
        let r = format!("(i64.{op} {a} {b})");
        let (overflow, limit) = if !t.signed {
            let overflow = match op {
                "add" => format!("(i64.lt_u {r} {a})"),
                "sub" => format!("(i64.lt_u {a} {b})"),
                _ => format!(
                    "(if (result i32) (i64.ne {b} (i64.const 0)) (then (i64.gt_u {a} (i64.div_u (i64.const -1) {b}))) (else (i32.const 0)))"
                ),
            };
            (overflow, t.constant(if op == "sub" { 0 } else { t.max() }))
        } else {
            let overflow = match op {
                "add" => format!(
                    "(i64.lt_s (i64.and (i64.xor {a} {r}) (i64.xor {b} {r})) (i64.const 0))"
                ),
                "sub" => format!(
                    "(i64.lt_s (i64.and (i64.xor {a} {b}) (i64.xor {a} {r})) (i64.const 0))"
                ),
                _ => {
                    let ma = format!(
                        "(select (i64.sub (i64.const 0) {a}) {a} (i64.lt_s {a} (i64.const 0)))"
                    );
                    let mb = format!(
                        "(select (i64.sub (i64.const 0) {b}) {b} (i64.lt_s {b} (i64.const 0)))"
                    );
                    let allowed = format!(
                        "(select (i64.const 9223372036854775808) (i64.const 9223372036854775807) (i64.lt_s (i64.xor {a} {b}) (i64.const 0)))"
                    );
                    format!(
                        "(if (result i32) (i64.ne {mb} (i64.const 0)) (then (i64.gt_u {ma} (i64.div_u {allowed} {mb}))) (else (i32.const 0)))"
                    )
                }
            };
            let sign = if op == "mul" {
                format!("(i64.xor {a} {b})")
            } else {
                a.into()
            };
            let limit = format!(
                "(select {} {} (i64.lt_s {sign} (i64.const 0)))",
                t.constant(t.min()),
                t.constant(t.max())
            );
            (overflow, limit)
        };
        Ok(if mode == "strict" {
            guarded(&overflow, &r, w)
        } else {
            format!("(select {limit} {r} {overflow})")
        })
    }
    pub fn binary(
        &self,
        operator: &Value,
        t: Scalar,
        left: &Value,
        right: &Value,
    ) -> Result<String> {
        let op = tag(operator)?;
        let mode = operator.get(1).and_then(Value::as_str).unwrap_or("strict");
        let a = self.operand(left)?;
        let b = self.operand(right)?;
        let w = t.wasm();
        let sign = t.sign();
        if t.float {
            if matches!(op, "eq" | "ne" | "lt" | "le" | "gt" | "ge") {
                return Ok(format!("({w}.{op} {a} {b})"));
            }
            let expression = if matches!(op, "min" | "max") {
                let cmp = if op == "min" { "lt" } else { "gt" };
                format!("(select {b} {a} (i32.or ({w}.{cmp} {b} {a}) ({w}.ne {a} {a})))")
            } else {
                let instruction = match op {
                    "minimum" => "min",
                    "maximum" => "max",
                    "copy_sign" => "copysign",
                    other => other,
                };
                if !matches!(
                    instruction,
                    "add" | "sub" | "mul" | "div" | "min" | "max" | "copysign"
                ) {
                    return Err(Error(format!("unsupported float operation {op}")));
                }
                format!("({w}.{instruction} {a} {b})")
            };
            return Ok(if op == "copy_sign" {
                expression
            } else {
                self.float_result(t, &expression, mode)
            });
        }
        let r = match op {
            "add" | "sub" | "mul" => return self.arithmetic(op, mode, t, &a, &b),
            "div" | "rem" => {
                let mut expression = format!("({w}.{op}_{sign} {a} {b})");
                if t.signed {
                    let corner = format!(
                        "(i32.and ({w}.eq {a} {}) ({w}.eq {b} ({w}.const -1)))",
                        t.constant(t.min())
                    );
                    expression = if mode == "strict" {
                        guarded(&corner, &expression, w)
                    } else if matches!(mode, "saturating" | "wrapping") {
                        let limit = if op == "rem" {
                            0
                        } else if mode == "saturating" {
                            t.max()
                        } else {
                            t.min()
                        };
                        format!(
                            "(if (result {w}) {corner} (then {}) (else {expression}))",
                            t.constant(limit)
                        )
                    } else {
                        expression
                    };
                }
                t.normalize(&expression)
            }
            "eq" | "ne" | "lt" | "le" | "gt" | "ge" => format!(
                "({w}.{op}{} {a} {b})",
                if matches!(op, "eq" | "ne") {
                    String::new()
                } else {
                    format!("_{sign}")
                }
            ),
            "and" | "or" | "xor" | "nand" => {
                let expression = format!("({w}.{} {a} {b})", if op == "nand" { "and" } else { op });
                t.normalize(&if op == "nand" {
                    format!("({w}.xor {expression} ({w}.const -1))")
                } else {
                    expression
                })
            }
            "min" | "max" => format!(
                "(select {a} {b} ({w}.{}_{sign} {a} {b}))",
                if op == "min" { "lt" } else { "gt" }
            ),
            "shl" | "shr" | "rotl" | "rotr" => {
                let amount = self.operand_type(right)?;
                let count_ty = Scalar::named(if w == "i64" { "u64" } else { "u32" })?;
                let mut count = amount.convert(count_ty, &b);
                if matches!(op, "rotl" | "rotr") || mode == "wrapping" {
                    count = format!("({w}.and {count} ({w}.const {}))", t.bits - 1);
                }
                let mut expression = format!(
                    "({w}.{op}{} {a} {count})",
                    if op == "shr" {
                        format!("_{sign}")
                    } else {
                        String::new()
                    }
                );
                if matches!(op, "rotl" | "rotr") && t.bits < 32 {
                    let other = format!("(i32.sub (i32.const {}) {count})", t.bits);
                    let low = format!("(i32.and {a} (i32.const {}))", (1u64 << t.bits) - 1);
                    let (l, r) = if op == "rotl" {
                        (&count, &other)
                    } else {
                        (&other, &count)
                    };
                    expression = format!("(i32.or (i32.shl {low} {l}) (i32.shr_u {low} {r}))");
                }
                expression = t.normalize(&expression);
                if matches!(op, "shl" | "shr") && mode == "strict" {
                    expression = guarded(
                        &format!(
                            "({}.ge_u {b} {})",
                            amount.wasm(),
                            amount.constant(t.bits as i128)
                        ),
                        &expression,
                        w,
                    );
                }
                expression
            }
            "three_way" => {
                format!("(select (i32.const -1) ({w}.gt_{sign} {a} {b}) ({w}.lt_{sign} {a} {b}))")
            }
            _ => return Err(Error(format!("unsupported integer operation {op}"))),
        };
        Ok(r)
    }
    fn float_result(&self, t: Scalar, expression: &str, mode: &str) -> String {
        if mode == "strict" && !t.maybe_nan {
            guarded(
                &format!("({}.ne {expression} {expression})", t.wasm()),
                expression,
                t.wasm(),
            )
        } else {
            expression.into()
        }
    }
    pub fn unary(&self, operator: &Value, t: Scalar, value: &Value) -> Result<String> {
        let op = tag(operator)?;
        let mode = operator.get(1).and_then(Value::as_str).unwrap_or("strict");
        let a = self.operand(value)?;
        let w = t.wasm();
        if t.float {
            if op == "is_nan" {
                return Ok(format!("({w}.ne {a} {a})"));
            }
            if op == "canonical" {
                return Ok(format!("(select ({w}.const nan) {a} ({w}.ne {a} {a}))"));
            }
            if !matches!(
                op,
                "neg" | "abs" | "sqrt" | "floor" | "ceil" | "trunc" | "nearest"
            ) {
                return Err(Error(format!("unsupported float unary {op}")));
            }
            let expression = format!("({w}.{op} {a})");
            return Ok(if matches!(op, "neg" | "abs") {
                expression
            } else {
                self.float_result(t, &expression, mode)
            });
        }
        match op {
            "not" => Ok(t.normalize(&format!(
                "({w}.xor {a} {})",
                t.constant((1i128 << t.bits) - 1)
            ))),
            "neg" | "abs" => {
                if !t.signed && op == "abs" {
                    return Ok(a);
                }
                let negated = t.normalize(&format!("({w}.sub ({w}.const 0) {a})"));
                let expression = if op == "neg" {
                    negated
                } else {
                    format!("(select {negated} {a} ({w}.lt_s {a} ({w}.const 0)))")
                };
                let condition = if t.signed {
                    format!("({w}.eq {a} {})", t.constant(t.min()))
                } else {
                    format!("({w}.ne {a} ({w}.const 0))")
                };
                Ok(if mode == "strict" {
                    guarded(&condition, &expression, w)
                } else {
                    expression
                })
            }
            "clz" | "ctz" | "popcnt" => {
                let masked = format!("({w}.and {a} {})", t.constant((1i128 << t.bits) - 1));
                let mut expression = format!("({w}.{op} {masked})");
                if t.bits < 32 {
                    if op == "clz" {
                        expression = format!("(i32.sub {expression} (i32.const {}))", 32 - t.bits);
                    }
                    if op == "ctz" {
                        expression = format!(
                            "(select (i32.const {}) {expression} (i32.eqz {masked}))",
                            t.bits
                        );
                    }
                }
                Ok(t.normalize(&expression))
            }
            "swap_bytes" | "reverse_bits" => {
                let chunk = if op == "swap_bytes" { 8 } else { 1 };
                let mut result = format!("({w}.const 0)");
                for offset in (0..t.bits).step_by(chunk as usize) {
                    let part = format!(
                        "({w}.and ({w}.shr_u {a} ({w}.const {offset})) ({w}.const {}))",
                        (1u32 << chunk) - 1
                    );
                    result = format!(
                        "({w}.or {result} ({w}.shl {part} ({w}.const {})))",
                        t.bits - chunk - offset
                    );
                }
                Ok(t.normalize(&result))
            }
            _ => Err(Error(format!("unsupported integer unary {op}"))),
        }
    }
    pub fn cast(
        &self,
        kind: &str,
        source: Scalar,
        target: Scalar,
        value: &Value,
        mode: &str,
    ) -> Result<String> {
        let a = self.operand(value)?;
        if kind == "bit_cast" {
            if source.bits != target.bits {
                return Err(Error("bit_cast requires equal widths".into()));
            }
            return Ok(if source.float == target.float {
                target.normalize(&a)
            } else {
                format!("({}.reinterpret_{} {a})", target.wasm(), source.wasm())
            });
        }
        let range = if kind == "saturating_cast" {
            "saturating"
        } else {
            "strict"
        };
        if !source.float && !target.float {
            return if kind == "truncating_cast" {
                Ok(source.convert(target, &a))
            } else {
                self.bounded(source, target, &a, range)
            };
        }
        if source.float && !target.float {
            let instruction = if kind == "saturating_cast" {
                "trunc_sat"
            } else {
                "trunc"
            };
            let expression = format!(
                "({}.{instruction}_{}_{} {a})",
                target.wasm(),
                source.wasm(),
                target.sign()
            );
            let native = Scalar::named(&format!(
                "{}{}",
                if target.signed { "i" } else { "u" },
                if target.bits == 64 { 64 } else { 32 }
            ))?;
            let mut result = self.bounded(native, target, &expression, range)?;
            if kind == "cast" {
                let w = source.wasm();
                let bits = source.bits;
                result = guarded(
                    &format!(
                        "(i32.or ({w}.ne ({w}.trunc {a}) {a}) (i{bits}.eq (i{bits}.reinterpret_{w} {a}) (i{bits}.const {})))",
                        1u64 << (bits - 1)
                    ),
                    &result,
                    target.wasm(),
                );
            }
            return Ok(result);
        }
        if !source.float && target.float {
            let mut result = format!(
                "({}.convert_{}_{} {a})",
                target.wasm(),
                source.wasm(),
                source.sign()
            );
            if kind == "cast" {
                let bound = 1i128 << if target.bits == 32 { 24 } else { 53 };
                if source.max() > bound {
                    result = guarded(
                        &format!(
                            "({}.gt_{} {a} {})",
                            source.wasm(),
                            source.sign(),
                            source.constant(bound)
                        ),
                        &result,
                        target.wasm(),
                    );
                }
                if source.min() < -bound {
                    result = guarded(
                        &format!("({}.lt_s {a} {})", source.wasm(), source.constant(-bound)),
                        &result,
                        target.wasm(),
                    );
                }
            }
            return Ok(result);
        }
        let mut result = if source.bits == target.bits {
            a.clone()
        } else {
            format!(
                "({}.{}_{} {a})",
                target.wasm(),
                if target.bits == 64 {
                    "promote"
                } else {
                    "demote"
                },
                source.wasm()
            )
        };
        if kind == "cast" {
            let restored = if source.bits == target.bits {
                result.clone()
            } else {
                format!(
                    "({}.{}_{} {result})",
                    source.wasm(),
                    if source.bits == 64 {
                        "promote"
                    } else {
                        "demote"
                    },
                    target.wasm()
                )
            };
            result = guarded(
                &format!("({}.ne {a} {restored})", source.wasm()),
                &result,
                target.wasm(),
            );
        }
        Ok(self.float_result(target, &result, mode))
    }
}
