// Copyright 2026 Anthropic PBC
// SPDX-License-Identifier: Apache-2.0

//! Gathers what the compiler calls. Stage 1 writes the shim and import files that this names.

#![no_main]

mod allocator;
mod memory;

#[path = "antt.shims"]
mod shims;

#[path = "wasm32.shims"]
mod wasm32_shims;

// This object has `main`, and a table of the shims.
#[link(name = "rattle.imports", kind = "static", modifiers = "+verbatim")]
unsafe extern "C" {}

#[global_allocator]
static ALLOCATOR: allocator::Allocator = allocator::Allocator;
