// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
use serde_json::{json, Value};
use std::collections::BTreeMap;
use wasmparser::{CompositeInnerType, ExternalKind, HeapType, Parser, Payload, TypeRef, ValType};

fn wat_type(ty: &ValType) -> Result<String, Box<dyn std::error::Error>> {
    if let ValType::Ref(reference) = ty {
        if let HeapType::Concrete(index) = reference.heap_type() {
            let index = index
                .as_module_index()
                .ok_or("non-module concrete type index")?;
            return Ok(format!(
                "(ref {}{index})",
                if reference.is_nullable() { "null " } else { "" }
            ));
        }
    }
    Ok(ty.to_string())
}

pub fn describe(bytes: &[u8]) -> Result<Value, Box<dyn std::error::Error>> {
    let mut types = Vec::new();
    let mut functions = Vec::new();
    let mut exports = BTreeMap::new();
    for payload in Parser::new(0).parse_all(bytes) {
        match payload? {
            Payload::TypeSection(section) => {
                for group in section {
                    for ty in group?.into_types() {
                        types.push(match ty.composite_type.inner {
                            CompositeInnerType::Func(ty) => Some(ty),
                            _ => None,
                        });
                    }
                }
            }
            Payload::ImportSection(section) => {
                for import in section.into_imports() {
                    if let TypeRef::Func(ty) = import?.ty {
                        functions.push(ty);
                    }
                }
            }
            Payload::FunctionSection(section) => {
                for ty in section {
                    functions.push(ty?);
                }
            }
            Payload::ExportSection(section) => {
                for export in section {
                    let export = export?;
                    if export.kind == ExternalKind::Func {
                        exports.insert(export.name, export.index);
                    }
                }
            }
            _ => {}
        }
    }
    let functions: Result<Vec<_>, Box<dyn std::error::Error>> = functions
        .into_iter()
        .map(|index| {
            let ty = types
                .get(index as usize)
                .and_then(Option::as_ref)
                .ok_or("invalid function type")?;
            Ok(json!([
                ty.params()
                    .iter()
                    .map(wat_type)
                    .collect::<Result<Vec<_>, _>>()?,
                ty.results()
                    .iter()
                    .map(wat_type)
                    .collect::<Result<Vec<_>, _>>()?
            ]))
        })
        .collect();
    Ok(json!({"functions": functions?, "exports": exports}))
}
