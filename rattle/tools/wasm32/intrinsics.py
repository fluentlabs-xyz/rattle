# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Typed opcode intrinsics and inline Wasm functions for operations without a MIR analogue."""

import json
from pathlib import Path
import re
import struct

from wasm_types import SCALARS

WASM_TO_RATTLE = {"i32": "u32", "i64": "u64", "f32": "f32", "f64": "f64"}


def identifier(name):
    return name.replace(".", "_")


def float_literal(bits, width):
    exponent = 8 if width == 32 else 11
    fraction = width - exponent - 1
    sign = "-" if bits >> (width - 1) else ""
    payload = bits & ((1 << fraction) - 1)
    if (bits >> fraction) & ((1 << exponent) - 1) == (1 << exponent) - 1:
        return sign + ("nan:0x{:x}".format(payload) if payload else "inf")
    value = struct.unpack("<f" if width == 32 else "<d", bits.to_bytes(width // 8, "little"))[0]
    return value.hex()


class Intrinsics:
    def __init__(self, tool_dir, manifest=None):
        self.manifest = manifest
        self.builtins = {}
        self.functions = {}
        self.declarations = []
        self.features = set()
        rows = json.loads((tool_dir / "opcodes.json").read_text())["opcodes"]
        allowed_types = {"i32", "i64", "f32", "f64", "v128"}
        for row in rows:
            name = row["name"]
            if not name.startswith(("i32.", "i64.", "f32.", "f64.", "v128.", "i8x16.", "i16x8.", "i32x4.", "i64x2.", "f32x4.", "f64x2.", "memory.", "atomic.")):
                continue
            if len(row["results"]) > 1:
                continue
            if not set(row["params"] + row["results"]) <= allowed_types:
                continue
            if row["prefix"] == 0 and row["opcode"] >= 0xe0:
                continue
            row = dict(row)
            row["immediates"] = 16 if name == "i8x16.shuffle" else 4 if name == "v128.const" else 2 if name in ("i64.const", "f64.const") else 1 if "extract_lane" in name or "replace_lane" in name or name.endswith("_lane") or name.endswith(".const") or name == "memory.init" else 0
            self.builtins[name] = row
        if manifest is not None:
            if not isinstance(manifest, dict) or manifest.get("version") != 1:
                raise ValueError("Wasm intrinsic manifest must have version 1")
            if manifest.get("builtins") is False:
                self.builtins = {}
            self.features.update(manifest.get("features", []))
            self.declarations = manifest.get("declarations", [])
            if not all(isinstance(item, str) for item in self.declarations):
                raise ValueError("Wasm declarations must be WAT strings")
            for entry in manifest.get("functions", []):
                name = entry["name"]
                if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
                    raise ValueError("invalid Wasm intrinsic name: " + name)
                if name in self.functions or name in {identifier(op) for op in self.builtins}:
                    raise ValueError("duplicate Wasm intrinsic name: " + name)
                if not isinstance(entry.get("body"), str):
                    raise ValueError("Wasm intrinsic body must be WAT text")
                for ty in entry.get("params", []) + [entry.get("result", "unit")]:
                    if ty not in SCALARS:
                        raise ValueError("unsupported intrinsic ABI type: " + ty)
                self.functions[name] = entry

    def core(self):
        lines = ["\npub mod wasm {"]
        for name, row in self.builtins.items():
            params = (["*mut u8"] if "v128" in row["results"] else [])
            params += ["*const u8" if ty == "v128" else WASM_TO_RATTLE[ty] for ty in row["params"]]
            result = "()" if not row["results"] or row["results"] == ["v128"] else WASM_TO_RATTLE[row["results"][0]]
            # Constants are instruction immediates, not run-time generic dictionaries.
            generics = "<" + ", ".join("const I{}: usize".format(i) for i in range(row["immediates"])) + ">" if row["immediates"] else ""
            arguments = ", ".join("a{}: {}".format(i, ty) for i, ty in enumerate(params))
            lines += ['    #[intrinsic = "wasm:{}"]'.format(name), "    pub fn {}{}({}) -> {};".format(identifier(name), generics, arguments, result)]
        for name, entry in self.functions.items():
            args = ", ".join("a{}: {}".format(i, ty) for i, ty in enumerate(entry.get("params", [])))
            result = entry.get("result", "unit")
            lines += ['    #[intrinsic = "wasm:custom:{}"]'.format(name), "    pub fn {}({}) -> {};".format(name, args, "()" if result == "unit" else result)]
        return "\n".join(lines + ["}", ""])

    def lower(self, function, name, generic_args, operands, destination):
        values = [function.operand(operand) for operand in operands]
        if name.startswith("custom:"):
            name = name[7:]
            if name not in self.functions:
                function.fail("unknown inline Wasm function: " + name)
            entry = self.functions[name]
            if generic_args or len(values) != len(entry.get("params", [])):
                function.fail("incorrect inline Wasm arguments: " + name)
            call = "(call $__rattle_wasm_{} {})".format(name, " ".join(values))
            if entry.get("result", "unit") == "unit":
                call = "(block (result i32) {} (i32.const 0))".format(call)
            return call
        if name not in self.builtins:
            function.fail("unknown Wasm opcode: " + name)
        row = self.builtins[name]
        immediates = []
        for arg in generic_args:
            if arg[0] != "known" or function.terms[arg[1]][0] != "const":
                function.fail("Wasm instruction immediates must be constant integers")
            immediates.append(function.terms[arg[1]][1])
        if len(immediates) != row["immediates"]:
            function.fail("wrong number of Wasm instruction immediates: " + name)
        output = values.pop(0) if row["results"] == ["v128"] else None
        if len(values) != len(row["params"]):
            function.fail("wrong number of Wasm instruction operands: " + name)
        values = ["(v128.load $__rattle_memory {})".format(value) if ty == "v128" else value for ty, value in zip(row["params"], values)]
        immediate = ""
        if name == "v128.const":
            if any(value > 0xffffffff for value in immediates):
                function.fail("v128.const words must fit u32")
            immediate = "i32x4 " + " ".join(map(str, immediates))
        elif name.endswith(".const"):
            width = int(name[1:3])
            bits = immediates[0]
            if width == 64:
                if any(value > 0xffffffff for value in immediates):
                    function.fail("64-bit constant words must fit u32")
                bits |= immediates[1] << 32
            if not 0 <= bits < (1 << width):
                function.fail("Wasm constant immediate out of range")
            immediate = float_literal(bits, width) if name.startswith("f") else str(bits)
        elif name == "i8x16.shuffle":
            if any(value >= 32 for value in immediates):
                function.fail("shuffle indices must be below 32")
            immediate = " ".join(map(str, immediates))
        elif row["immediates"]:
            if "extract_lane" in name or "replace_lane" in name or name.endswith("_lane"):
                match = re.search(r"(8|16|32|64)x", name)
                lanes = 128 // int(match.group(1)) if match else 128 // int(re.search(r"(8|16|32|64)_lane", name).group(1))
                if immediates[0] >= lanes:
                    function.fail("SIMD lane immediate out of range")
            immediate = " ".join(map(str, immediates))
        if row["prefix"] == 0xfe:
            self.features.add("threads")
        if row["memory_size"] or (row["prefix"] == 0xfe and name != "atomic.fence"):
            immediate = "$__rattle_memory " + immediate
        elif name == "memory.copy":
            immediate = "$__rattle_memory $__rattle_memory"
        elif name in ("memory.size", "memory.grow", "memory.fill"):
            immediate = "$__rattle_memory"
        elif name == "memory.init":
            immediate = "$__rattle_memory " + immediate
        expression = "({} {} {})".format(name, immediate, " ".join(values))
        if output is not None:
            expression = "(v128.store $__rattle_memory {} {})".format(output, expression)
        if output is not None or not row["results"]:
            expression = "(block (result i32) {} (i32.const 0))".format(expression)
        return expression

    def emit_functions(self):
        functions = []
        for name, entry in self.functions.items():
            params = " ".join("(param $a{} {})".format(i, SCALARS[ty].wasm) for i, ty in enumerate(entry.get("params", [])))
            result = entry.get("result", "unit")
            result = "" if result == "unit" else "(result {})".format(SCALARS[result].wasm)
            functions.append("(func $__rattle_wasm_{} {} {} {}\n{})".format(name, params, result, entry.get("locals", ""), entry["body"]))
        return "\n".join(functions)
