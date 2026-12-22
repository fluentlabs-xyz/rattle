// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
use crate::{Context, Error, Result, array, at, number, quote, tag, trap};
use crate::{intrinsics::Intrinsics, types::Scalar};
use serde_json::Value;
use std::collections::BTreeMap;

pub(crate) struct Function {
    pub id: u64,
    pub name: String,
    pub terms: Vec<Value>,
    pub params: Vec<Value>,
    pub result: Value,
    pub locals: Vec<Value>,
    body: Value,
    slots: BTreeMap<u64, u32>,
    frame: u32,
    labels: u32,
}
impl Function {
    pub fn new(node: &Value) -> Result<Self> {
        if tag(node)? != "function" {
            return Err(Error("expected MIR function".into()));
        }
        if number(at(node, 3)?)? != 0 {
            return Err(Error(
                "generic function needs monomorphization before wasm32 codegen".into(),
            ));
        }
        let bytes = array(at(node, 2)?)?
            .iter()
            .map(|b| {
                u8::try_from(number(b)?).map_err(|_| Error("invalid function name byte".into()))
            })
            .collect::<Result<Vec<_>>>()?;
        let name = String::from_utf8(bytes).map_err(|_| Error("invalid function name".into()))?;
        let params = array(at(node, 5)?)?.to_vec();
        let mut locals = params.clone();
        locals.extend_from_slice(array(at(node, 7)?)?);
        let mut f = Self {
            id: number(at(node, 1)?)?,
            name,
            terms: array(at(node, 4)?)?.to_vec(),
            params,
            result: at(node, 6)?.clone(),
            locals,
            body: at(node, 8)?.clone(),
            slots: BTreeMap::new(),
            frame: 0,
            labels: 0,
        };
        f.storage(at(node, 8)?)?;
        Ok(f)
    }
    pub fn ty(&self, node: &Value) -> Result<Scalar> {
        let mut node = node;
        let mut remaining = self.terms.len() + 1;
        while tag(node)? == "generic" {
            if remaining == 0 {
                return Err(Error("cyclic MIR type term".into()));
            }
            remaining -= 1;
            let index = number(at(node, 1)?)? as usize;
            let term = self
                .terms
                .get(index)
                .ok_or_else(|| Error("invalid MIR term".into()))?;
            if tag(term)? != "type" {
                return Err(Error(format!("unsupported MIR type term in {}", self.name)));
            }
            node = at(term, 1)?;
        }
        Scalar::named(tag(node)?)
    }
    fn storage(&mut self, node: &Value) -> Result<()> {
        let Some(nodes) = node.as_array() else {
            return Ok(());
        };
        if nodes.first().and_then(Value::as_str) == Some("with_storage") {
            let index = number(at(node, 1)?)?;
            let ty = self.ty(at(node, 2)?)?;
            self.frame = self
                .frame
                .checked_add(ty.alignment() - 1)
                .ok_or_else(|| Error("frame overflow".into()))?
                & !(ty.alignment() - 1);
            if self.slots.insert(index, self.frame).is_some() {
                return Err(Error("duplicate storage local".into()));
            }
            self.frame = self
                .frame
                .checked_add(ty.size().max(1))
                .ok_or_else(|| Error("frame overflow".into()))?;
        }
        for child in nodes {
            if child.is_array() {
                self.storage(child)?;
            }
        }
        Ok(())
    }
    pub fn operand_type(&self, node: &Value) -> Result<Scalar> {
        if tag(node)? == "copy" {
            self.local_type(number(at(node, 1)?)?)
        } else {
            self.ty(at(node, 1)?)
        }
    }
    fn local_type(&self, index: u64) -> Result<Scalar> {
        self.ty(self
            .locals
            .get(index as usize)
            .ok_or_else(|| Error("invalid local index".into()))?)
    }
    fn local(&self, index: u64) -> Result<String> {
        self.local_type(index)?;
        Ok(format!("$v{index}"))
    }
    pub fn operand(&self, node: &Value) -> Result<String> {
        match tag(node)? {
            "copy" => Ok(format!(
                "(local.get {})",
                self.local(number(at(node, 1)?)?)?
            )),
            "constant" => {
                let ty = self.ty(at(node, 1)?)?;
                let bits = number(at(node, 2)?)? as u128;
                if bits >= (1u128 << ty.bits.max(1))
                    || (!ty.signed && !ty.float && bits > ty.max() as u128)
                {
                    return Err(Error(format!(
                        "constant does not fit wasm32 type in {}",
                        self.name
                    )));
                }
                if ty.float {
                    return Ok(format!(
                        "({}.reinterpret_i{} (i{}.const {bits}))",
                        ty.wasm(),
                        ty.bits,
                        ty.bits
                    ));
                }
                let value = if ty.signed && bits >= 1u128 << (ty.bits - 1) {
                    bits as i128 - (1i128 << ty.bits)
                } else {
                    bits as i128
                };
                Ok(ty.constant(value))
            }
            other => Err(Error(format!("unsupported operand {other}"))),
        }
    }
    fn place(&self, node: &Value) -> Result<(String, Scalar)> {
        match tag(node)? {
            "unaligned" => self.place(at(node, 1)?),
            "further" => {
                let (address, ty) = self.place(at(node, 1)?)?;
                Ok((
                    format!(
                        "(i32.add {address} (i32.mul {} (i32.const {})))",
                        self.operand(at(node, 2)?)?,
                        ty.size()
                    ),
                    ty,
                ))
            }
            "deref" => Ok((self.operand(at(node, 1)?)?, self.ty(at(node, 2)?)?)),
            other => Err(Error(format!("unsupported wasm32 memory place {other}"))),
        }
    }
    fn rvalue(&self, node: &Value, context: &Context) -> Result<String> {
        let arg = |i| at(node, i);
        match tag(node)? {
            "operand" | "black_box" | "pointer" => self.operand(arg(1)?),
            "binary" => self.binary(arg(1)?, self.ty(arg(2)?)?, arg(3)?, arg(4)?),
            "unary" => self.unary(arg(1)?, self.ty(arg(2)?)?, arg(3)?),
            "cast" | "truncating_cast" | "saturating_cast" | "bit_cast" | "rounding_cast" => self
                .cast(
                    tag(node)?,
                    self.ty(arg(1)?)?,
                    self.ty(arg(2)?)?,
                    arg(3)?,
                    node.get(4).and_then(Value::as_str).unwrap_or("strict"),
                ),
            "size_of" | "align_of" => {
                let ty = self.ty(arg(1)?)?;
                Ok(format!(
                    "(i32.const {})",
                    if tag(node)? == "size_of" {
                        ty.size()
                    } else {
                        ty.alignment()
                    }
                ))
            }
            "const_value" => {
                let term = self
                    .terms
                    .get(number(arg(1)?)? as usize)
                    .ok_or_else(|| Error("invalid constant term".into()))?;
                if tag(term)? != "const" {
                    return Err(Error("not a constant term".into()));
                }
                let n = number(at(term, 1)?)?;
                if n > u32::MAX as u64 {
                    return Err(Error("usize constant does not fit wasm32".into()));
                }
                Ok(format!("(i32.const {n})"))
            }
            "load" | "address_of" => {
                let (address, ty) = self.place(arg(1)?)?;
                Ok(if tag(node)? == "address_of" {
                    address
                } else if ty.bits == 0 {
                    "(i32.const 0)".into()
                } else {
                    format!("({} $__rattle_memory {address})", ty.memory(false))
                })
            }
            "function_pointer" => {
                let id = number(arg(1)?)?;
                let index = context
                    .indices
                    .get(&id)
                    .ok_or_else(|| Error("unresolved function pointer".into()))?;
                Ok(format!("(i32.const {index})"))
            }
            "select" => Ok(format!(
                "(select {} {} {})",
                self.operand(arg(2)?)?,
                self.operand(arg(3)?)?,
                self.operand(arg(1)?)?
            )),
            other => Err(Error(format!(
                "unsupported MIR rvalue {other} in {}",
                self.name
            ))),
        }
    }
    fn cases(
        &mut self,
        node: &Value,
        operand: &str,
        wasm: &str,
        labels: &[String],
        context: &mut Context,
        intrinsics: &mut Intrinsics,
    ) -> Result<String> {
        if tag(node)? == "otherwise" {
            return self.body(at(node, 1)?, labels, context, intrinsics);
        }
        if tag(node)? != "arm" {
            return Err(Error("invalid switch arm".into()));
        }
        let mut condition = "(i32.const 0)".to_string();
        for key in array(at(node, 1)?)? {
            condition = format!(
                "(i32.or {condition} ({wasm}.eq {operand} ({wasm}.const {})))",
                number(key)?
            );
        }
        Ok(format!(
            "(if {condition} (then {}) (else {}))",
            self.body(at(node, 2)?, labels, context, intrinsics)?,
            self.cases(at(node, 3)?, operand, wasm, labels, context, intrinsics)?
        ))
    }
    fn body(
        &mut self,
        mut body: &Value,
        labels: &[String],
        context: &mut Context,
        intrinsics: &mut Intrinsics,
    ) -> Result<String> {
        let mut output = String::new();
        let mut statements = Vec::new();
        if tag(body)? == "body" {
            statements.extend(array(at(body, 1)?)?.iter());
        } else {
            while tag(body)? == "seq" {
                statements.push(at(body, 1)?);
                body = at(body, 2)?;
            }
            if tag(body)? != "skip" {
                return Err(Error("invalid MIR body".into()));
            }
        }
        for statement in statements {
            let a = |i| at(statement, i);
            let expression = match tag(statement)? {
                "assign" => format!(
                    "(local.set {} {})",
                    self.local(number(a(1)?)?)?,
                    self.rvalue(a(2)?, context)?
                ),
                "store" => {
                    let (address, ty) = self.place(a(1)?)?;
                    if ty.bits == 0 {
                        String::new()
                    } else {
                        format!(
                            "({} $__rattle_memory {address} {})",
                            ty.memory(true),
                            self.operand(a(2)?)?
                        )
                    }
                }
                "with_storage" => {
                    let index = number(a(1)?)?;
                    let offset = *self
                        .slots
                        .get(&index)
                        .ok_or_else(|| Error("missing stack slot".into()))?;
                    format!(
                        "(local.set {} (i32.add (local.get $frame) (i32.const {offset})))\n{}",
                        self.local(index)?,
                        self.body(a(3)?, labels, context, intrinsics)?
                    )
                }
                "call" => {
                    let destination = number(a(1)?)?;
                    let callee = number(a(2)?)?;
                    let operands = array(a(3)?)?;
                    let intrinsic = statement
                        .get(6)
                        .map(|v| {
                            array(v).and_then(|bytes| {
                                bytes
                                    .iter()
                                    .map(|v| number(v).map(|b| b as u8 as char))
                                    .collect::<Result<String>>()
                            })
                        })
                        .transpose()?
                        .unwrap_or_default();
                    let call = if let Some(name) = intrinsic.strip_prefix("wasm:") {
                        intrinsics.lower(self, name, array(a(4)?)?, operands)?
                    } else {
                        if context.functions.get(&callee) != Some(&operands.len())
                            || statement
                                .get(4)
                                .is_some_and(|v| v.as_array().is_none_or(|a| !a.is_empty()))
                        {
                            return Err(Error(format!(
                                "unresolved or generic call {callee} in {}",
                                self.name
                            )));
                        }
                        format!(
                            "(call $__rattle_f{callee} {})",
                            operands
                                .iter()
                                .map(|o| self.operand(o))
                                .collect::<Result<Vec<_>>>()?
                                .join(" ")
                        )
                    };
                    format!("(local.set {} {call})", self.local(destination)?)
                }
                "indirect" => {
                    let destination = number(a(1)?)?;
                    let operands = array(a(3)?)?;
                    let params = operands
                        .iter()
                        .map(|o| self.operand_type(o).map(|t| t.wasm().to_string()))
                        .collect::<Result<Vec<_>>>()?;
                    let signature = (params, self.local_type(destination)?.wasm().to_string());
                    let index = context.call_types.len();
                    let ty = context
                        .call_types
                        .entry(signature)
                        .or_insert_with(|| format!("$__rattle_indirect{index}"));
                    format!(
                        "(local.set {} (call_indirect $__rattle_functions (type {ty}) {} {}))",
                        self.local(destination)?,
                        operands
                            .iter()
                            .map(|o| self.operand(o))
                            .collect::<Result<Vec<_>>>()?
                            .join(" "),
                        self.operand(a(2)?)?
                    )
                }
                "cond" => format!(
                    "(if {} (then {}) (else {}))",
                    self.operand(a(1)?)?,
                    self.body(a(2)?, labels, context, intrinsics)?,
                    self.body(a(3)?, labels, context, intrinsics)?
                ),
                "switch" => {
                    let operand = self.operand(a(1)?)?;
                    let wasm = self.operand_type(a(1)?)?.wasm();
                    self.cases(a(2)?, &operand, wasm, labels, context, intrinsics)?
                }
                kind @ ("block" | "loop") => {
                    let label = format!("$b{}", self.labels);
                    self.labels += 1;
                    let mut nested = vec![label.clone()];
                    nested.extend_from_slice(labels);
                    let inner = self.body(a(1)?, &nested, context, intrinsics)?;
                    format!(
                        "({kind} {label} {inner} {})",
                        if kind == "loop" {
                            format!("(br {label})")
                        } else {
                            String::new()
                        }
                    )
                }
                "exit" => {
                    let label = labels
                        .get(number(a(1)?)? as usize)
                        .ok_or_else(|| Error("branch leaves function".into()))?;
                    format!("(br {label})")
                }
                "return" => format!(
                    "(global.set $__rattle_sp (i32.add (local.get $frame) (i32.const {}))) (return {})",
                    self.frame,
                    self.operand(a(1)?)?
                ),
                "unreachable" => "unreachable".into(),
                "label" => String::new(),
                other => {
                    return Err(Error(format!(
                        "unsupported MIR statement {other} in {}",
                        self.name
                    )));
                }
            };
            output.push_str(&expression);
            output.push('\n');
        }
        Ok(output)
    }
    pub fn emit(&mut self, context: &mut Context, intrinsics: &mut Intrinsics) -> Result<String> {
        self.frame = self
            .frame
            .checked_add(15)
            .ok_or_else(|| Error("frame overflow".into()))?
            & !15;
        if self.frame > 65520 {
            return Err(Error("wasm32 stack frame too large".into()));
        }
        let params = self
            .params
            .iter()
            .enumerate()
            .map(|(i, ty)| self.ty(ty).map(|t| format!("(param $v{i} {})", t.wasm())))
            .collect::<Result<Vec<_>>>()?
            .join(" ");
        let locals = self
            .locals
            .iter()
            .enumerate()
            .skip(self.params.len())
            .map(|(i, ty)| self.ty(ty).map(|t| format!("(local $v{i} {})", t.wasm())))
            .collect::<Result<Vec<_>>>()?
            .join(" ");
        let mut guards = String::new();
        for (i, p) in self.params.iter().enumerate() {
            let t = self.ty(p)?;
            if !t.float && !matches!(t.bits, 32 | 64) {
                guards += &trap(&format!(
                    "(i32.gt_{} (local.get $v{i}) (i32.const {}))",
                    t.sign(),
                    t.max()
                ));
                if t.signed {
                    guards += &trap(&format!(
                        "(i32.lt_s (local.get $v{i}) (i32.const {}))",
                        t.min()
                    ));
                }
            }
        }
        let reserve = format!(
            "{} (local.set $frame (i32.sub (global.get $__rattle_sp) (i32.const {}))) (global.set $__rattle_sp (local.get $frame))",
            trap(&format!(
                "(i32.lt_u (global.get $__rattle_sp) (i32.const {}))",
                self.frame + 16
            )),
            self.frame
        );
        let result = self.ty(&self.result)?.wasm();
        let body = self.body.clone();
        let emitted = self.body(&body, &[], context, intrinsics)?;
        let args = (0..self.params.len())
            .map(|i| format!("(local.get $v{i})"))
            .collect::<Vec<_>>()
            .join(" ");
        Ok(format!(
            "(func $__rattle_f{} {params} (result {result}) {locals} (local $wide i64) (local $frame i32) {guards} {reserve}\n{emitted}\nunreachable)\n(func $export_{} (export {}) {params} (result {result}) (global.set $__rattle_sp (i32.const 65536)) (call $__rattle_f{} {args}))",
            self.id,
            self.name,
            quote(&self.name),
            self.id
        ))
    }
}
