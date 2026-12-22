#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Compile and execute every generated typed opcode binding from actual Rattle source."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from intrinsics import Intrinsics, WASM_TO_RATTLE, identifier
from wasm32 import assemble

TOOL = Path(__file__).resolve().parent
REPO = TOOL.parents[2]


def generate():
    source, tests, oracle = [], [], []
    intrinsics = Intrinsics(TOOL)
    for name, row in intrinsics.builtins.items():
        vector_result = row["results"] == ["v128"]
        types = (["*mut u8"] if vector_result else []) + ["*const u8" if ty == "v128" else WASM_TO_RATTLE[ty] for ty in row["params"]]
        result = "()" if not row["results"] or vector_result else WASM_TO_RATTLE[row["results"][0]]
        parameters = ", ".join("a{}: {}".format(i, ty) for i, ty in enumerate(types))
        arguments = ", ".join("a{}".format(i) for i in range(len(types)))
        immediates = "::<" + ", ".join(str(i) if name == "i8x16.shuffle" else "0" for i in range(row["immediates"])) + ">" if row["immediates"] else ""
        function = "binding_" + identifier(name)
        source.append("pub fn {}({}) -> {} {{ core::wasm::{}{}({}) }}".format(function, parameters, result, identifier(name), immediates, arguments))
        # A standalone Wasm reference bypasses Rattle MIR, Intrinsics.lower and
        # its buffer adapter. Compare return bits and host-visible memory effects.
        wasm_params = (["i32"] if vector_result else []) + ["i32" if ty == "v128" else ty for ty in row["params"]]
        operands = []
        for i, ty in enumerate(row["params"], int(vector_result)):
            value = "(local.get {})".format(i)
            operands.append("(v128.load {})".format(value) if ty == "v128" else value)
        immediate = "i32x4 0 0 0 0" if name == "v128.const" else " ".join(map(str, range(16))) if name == "i8x16.shuffle" else "0" if row["immediates"] else ""
        expression = "({} {} {})".format(name, immediate, " ".join(operands))
        if vector_result:
            expression = "(v128.store (local.get 0) {})".format(expression)
        if vector_result or not row["results"]:
            expression += " (i32.const 0)"
        wasm_result = "i32" if vector_result or not row["results"] else row["results"][0]
        oracle.append('(func (export "{}") {} (result {}) {})'.format(function, " ".join("(param {})".format(ty) for ty in wasm_params), wasm_result, expression))
        values = []
        if vector_result:
            values.append({"type": "i32", "value": 2048})
        for i, ty in enumerate(row["params"]):
            memory = row["memory_size"] or row["prefix"] == 0xfe or name in ("memory.copy", "memory.fill", "memory.init")
            value = 640 + 64 * i if ty == "v128" else 512 if memory and i == 0 else 1
            if name == "memory.init" and i in (1, 2):
                value = 0 if i == 1 else 1
            if name == "memory.copy" and i == 1:
                value = 544
            values.append({"type": "i32" if ty == "v128" else ty, "value": value})
        tests.append({"function": function, "args": values})
    return source, tests, oracle


def main():
    source, tests, oracle = generate()
    with tempfile.TemporaryDirectory(prefix="rattle-wasm-bindings-") as temporary:
        work = Path(temporary)
        (work / "app.rt").write_text("\n".join(source))
        (work / "tests.json").write_text(json.dumps(tests))
        # A passive segment supplies the immediate selected by memory.init.
        manifest = {"version": 1, "declarations": ['(data "\\01\\02\\03\\04")']}
        (work / "intrinsics.json").write_text(json.dumps(manifest))
        (work / "oracle.wat").write_text('(module (memory (export "memory") 1 256 shared) (data "\\01\\02\\03\\04")\n' + "\n".join(oracle) + ')')
        assemble(work / "oracle.wat", work / "oracle.wasm", TOOL, os.environ.get("WASM_ASSEMBLER"))
        antt = os.environ.get("ANTT", str(REPO / "antt/target/release/antt"))
        subprocess.run([sys.executable, str(TOOL / "wasm32.py"), "--unproved", "--antt", antt,
                        "--intrinsics", str(work / "intrinsics.json"), str(work / "app.rt"), "-o", str(work / "app.wasm")], check=True)
        subprocess.run(["node", str(TOOL / "test_binding_results.mjs"), str(work / "app.wasm"), str(work / "tests.json"), str(work / "oracle.wasm")], check=True)


if __name__ == "__main__":
    main()
