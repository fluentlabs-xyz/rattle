#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Reference test adapter and comparison backend for Rattle's wasm32 target."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from intrinsics import Intrinsics
from numeric import Numeric
from wasm_types import SCALARS, const, memory_instruction


class Unsupported(ValueError):
    pass


def run(command, **kwargs):
    result = subprocess.run(command, text=True, capture_output=True, **kwargs)
    if result.returncode:
        raise Unsupported(
            f"command failed ({result.returncode}): {' '.join(map(str, command))}\n"
            f"{result.stdout}{result.stderr}"
        )
    return result


def frontend(source, antt, tool_dir, intrinsics=None):
    reference = tool_dir.parents[1] / "reference"
    project = json.loads((reference / "antt-project.json").read_text())
    project["mounts"] = {
        name: str((reference / path).resolve())
        for name, path in project["mounts"].items()
    }
    project["mounts"].update(
        RattleReference=str(reference), RattleWasm32=str(tool_dir)
    )
    project["name"] = "Wasm32App"
    # Source is bytes, not interpolated AnTT: quotes and comments cannot escape its literal.
    def literal(path):
        data = ", ".join(str(byte) for byte in path.read_bytes())
        return f"[ {data} ]" if data else "[]"

    data = literal(source)
    core_bytes = (tool_dir / "core.rt").read_bytes()
    if intrinsics:
        core_bytes += intrinsics.core().encode("utf-8")
    core = "[ " + ", ".join(str(byte) for byte in core_bytes) + " ]"
    with tempfile.TemporaryDirectory(prefix="rattle-wasm32-") as temporary:
        work = Path(temporary)
        (work / "src").mkdir()
        (work / "antt-project.json").write_text(json.dumps(project, indent=2) + "\n")
        entry = work / "src/Lib.antt"
        entry.write_text(
            "from Prim.Native.String use String\n"
            "from RattleReference.Prelude use [], ◌∷◌\n"
            "from RattleWasm32 use export\n"
            f"abbrev pub value : String\nvalue = export {core} {data}\n"
        )
        # A prototype build checks its adapter and imports afresh, without trusted caches.
        options = ["--no-cache", "--step-limit", "10000000000", "--memory-limit", "8GiB"]
        command = [antt, "nf", "--whole", *options, str(entry), "value"]
        result = subprocess.run(command, text=True, capture_output=True)
        if result.returncode:
            diagnostics = run([antt, "check", *options, str(entry)])
            raise Unsupported(result.stderr + diagnostics.stdout + diagnostics.stderr)
        try:
            exported = json.loads(result.stdout)
            if exported.startswith("ERROR: "):
                raise Unsupported(exported)
            mir = json.loads(exported)
            # The reference frontend, like the main frontend, stores signed word literals
            # as 64-bit two's complement. Translate only values valid for the target.
            pending = [mir]
            while pending:
                node = pending.pop()
                if len(node) == 3 and node[0] == "constant" and node[1] == ["isize"]:
                    value = node[2]
                    if value >= 1 << 63:
                        value -= 1 << 64
                    if not -(1 << 31) <= value < 1 << 31:
                        raise Unsupported("wasm32: isize literal is outside the 32-bit range")
                    node[2] = value % (1 << 32)
                pending.extend(child for child in node if isinstance(child, list))
            return mir
        except json.JSONDecodeError as error:
            raise Unsupported(f"invalid reference MIR export: {result.stdout[:300]}") from error


class Function(Numeric):
    def __init__(self, data):
        if data[0] != "function":
            raise Unsupported("expected a MIR function")
        _, self.id, name, generic_count, self.terms, self.params, self.result, variables, self.body = data
        self.name = "".join(chr(byte) for byte in name)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", self.name):
            raise Unsupported(f"unsupported function name: {self.name!r}")
        if generic_count:
            raise Unsupported(f"generic function {self.name!r} is not supported")
        self.locals = self.params + variables
        self.label_count = 0
        self.slots = {}
        self.frame_size = 0
        self.find_storage(self.body)

    def find_storage(self, node):
        if not isinstance(node, list) or not node:
            return
        if node[0] == "with_storage":
            _, index, ty, _ = node
            scalar = self.type(ty, scratch=True)
            size = max(1, scalar.size)
            if index in self.slots:
                raise Unsupported(f"duplicate storage local in {self.name}: {index}")
            self.frame_size = (self.frame_size + scalar.alignment - 1) & -scalar.alignment
            self.slots[index] = self.frame_size
            self.frame_size += size
        for child in node:
            if isinstance(child, list):
                self.find_storage(child)

    def resolve(self, ty):
        visited = set()
        while ty[0] == "generic":
            index = ty[1]
            if index in visited or not 0 <= index < len(self.terms):
                raise Unsupported("invalid MIR type term")
            visited.add(index)
            term = self.terms[index]
            if term[0] != "type":
                raise Unsupported(f"unsupported MIR type term: {term}")
            ty = term[1]
        return ty[0]

    def fail(self, message):
        raise Unsupported(message + " in " + self.name)

    def type(self, ty, *, scratch=False):
        name = self.resolve(ty)
        if name not in SCALARS or (not scratch and name in ("never",)):
            self.fail("unsupported type: " + name)
        return SCALARS[name]

    def bits(self, ty, *, scratch=False):
        return self.type(ty, scratch=scratch).bits

    def operand_type(self, node):
        return self.type(self.locals[node[1]] if node[0] == "copy" else node[1], scratch=True)

    def local(self, index):
        if not 0 <= index < len(self.locals):
            raise Unsupported(f"invalid local {index} in {self.name}")
        return f"$v{index}"

    def operand(self, node):
        if node[0] == "copy":
            return f"(local.get {self.local(node[1])})"
        if node[0] == "constant":
            _, ty, value = node
            scalar = self.type(ty, scratch=True)
            if not 0 <= value < (1 << max(1, scalar.bits)):
                self.fail(f"constant {value} does not fit wasm32 type {ty}")
            if not scalar.floating and not scalar.signed and value > scalar.maximum:
                self.fail(f"constant {value} does not fit wasm32 type {ty}")
            if scalar.floating:
                return f"({scalar.wasm}.reinterpret_i{scalar.bits} (i{scalar.bits}.const {value}))"
            if scalar.signed and value >= (1 << (scalar.bits - 1)):
                value -= 1 << scalar.bits
            return const(scalar, value)
        self.fail(f"unsupported operand: {node}")

    @staticmethod
    def trap_if(condition):
        return f"(if {condition} (then unreachable))"

    def rvalue(self, node):
        kind, *args = node
        if kind == "operand":
            return self.operand(args[0])
        if kind == "binary":
            operator, ty, left, right = args
            scalar = self.type(ty, scratch=True)
            return (self.float_binary if scalar.floating else self.integer_binary)(operator, scalar, left, right)
        if kind == "unary":
            operator, ty, value = args
            return self.unary(operator, self.type(ty), value)
        if kind == "not":
            return self.unary(["not"], self.type(args[0]), args[1])
        if kind in ("cast", "truncating_cast", "saturating_cast", "bit_cast", "rounding_cast"):
            source, target, value, *mode = args
            return self.cast(kind, self.type(source), self.type(target), value, mode[0] if mode else "strict")
        if kind in ("size_of", "align_of"):
            ty = self.type(args[0], scratch=True)
            return f"(i32.const {ty.size if kind == 'size_of' else ty.alignment})"
        if kind == "const_value":
            term = self.terms[args[0]]
            if term[0] == "const" and 0 <= term[1] <= 0xFFFFFFFF:
                return f"(i32.const {term[1]})"
        if kind in ("load", "address_of"):
            address, scalar = self.place(args[0])
            if kind == "address_of":
                return address
            if not scalar.bits:
                return "(i32.const 0)"
            return f"({memory_instruction(scalar)} $__rattle_memory {address})"
        if kind == "function_pointer":
            if args[0] not in self.function_indices:
                self.fail("function pointer needs a compiled function")
            return f"(i32.const {self.function_indices[args[0]]})"
        if kind == "select":
            condition, yes, no = args
            return f"(select {self.operand(yes)} {self.operand(no)} {self.operand(condition)})"
        if kind == "black_box":
            return self.operand(args[0])
        if kind == "pointer":
            return self.operand(args[0])
        self.fail(f"unsupported MIR rvalue: {node}")

    def place(self, node):
        if node[0] == "unaligned":
            return self.place(node[1])
        if node[0] == "further":
            address, scalar = self.place(node[1])
            return f"(i32.add {address} (i32.mul {self.operand(node[2])} (i32.const {scalar.size})))", scalar
        if node[0] != "deref":
            self.fail(f"unsupported memory place: {node}")
        return self.operand(node[1]), self.type(node[2], scratch=True)

    def cases(self, node, operand, labels, functions):
        if node[0] == "otherwise":
            return self.emit_body(node[1], labels, functions)
        if node[0] != "arm":
            raise Unsupported(f"unsupported switch arm: {node}")
        _, keys, body, rest = node
        wasm, expression = operand
        tests = [f"({wasm}.eq {expression} ({wasm}.const {key}))" for key in keys]
        condition = "(i32.const 0)"
        for test in tests:
            condition = f"(i32.or {condition} {test})"
        return (
            f"(if {condition} (then {self.emit_body(body, labels, functions)}) "
            f"(else {self.cases(rest, operand, labels, functions)}))"
        )

    def emit_body(self, body, labels, functions):
        output = []
        while body[0] == "seq":
            statement, body = body[1:]
            kind, *args = statement
            if kind == "assign":
                index, value = args
                output.append(f"(local.set {self.local(index)} {self.rvalue(value)})")
            elif kind == "store":
                address, scalar = self.place(args[0])
                value = self.operand(args[1])
                if scalar.bits:
                    output.append(f"({memory_instruction(scalar, store=True)} $__rattle_memory {address} {value})")
            elif kind == "with_storage":
                index, _, inner = args
                output.append(
                    f"(local.set {self.local(index)} "
                    f"(i32.add (local.get $frame) (i32.const {self.slots[index]})))"
                )
                output.append(self.emit_body(inner, labels, functions))
            elif kind == "call":
                destination, callee, operands, *metadata = args
                intrinsic = "".join(map(chr, metadata[2])) if len(metadata) >= 3 else ""
                if intrinsic.startswith("wasm:"):
                    expression = self.intrinsics.lower(self, intrinsic[5:], metadata[0], operands, destination)
                else:
                    if callee not in functions:
                        self.fail(f"unresolved call to {callee}")
                    called = functions[callee]
                    if len(operands) != len(called.params) or (metadata and metadata[0]):
                        self.fail(f"incorrect direct call to {called.name}")
                    parameters = " ".join(map(self.operand, operands))
                    expression = f"(call $__rattle_f{callee} {parameters})"
                output.append(f"(local.set {self.local(destination)} {expression})")
            elif kind == "indirect":
                destination, pointer, operands = args
                params = tuple(self.operand_type(o).wasm for o in operands)
                signature = (params, self.type(self.locals[destination], scratch=True).wasm)
                if signature not in self.call_types:
                    self.call_types[signature] = f"$__rattle_indirect{len(self.call_types)}"
                parameters = " ".join(map(self.operand, operands))
                expression = f"(call_indirect $__rattle_functions (type {self.call_types[signature]}) {parameters} {self.operand(pointer)})"
                output.append(f"(local.set {self.local(destination)} {expression})")
            elif kind == "cond":
                value, yes, no = args
                output.append(
                    f"(if {self.operand(value)} "
                    f"(then {self.emit_body(yes, labels, functions)}) "
                    f"(else {self.emit_body(no, labels, functions)}))"
                )
            elif kind == "switch":
                output.append(self.cases(args[1], (self.operand_type(args[0]).wasm, self.operand(args[0])), labels, functions))
            elif kind in ("block", "loop"):
                label = f"$b{self.label_count}"
                self.label_count += 1
                inner = self.emit_body(args[0], [label] + labels, functions)
                repeat = f"(br {label})" if kind == "loop" else ""
                output.append(f"({kind} {label} {inner} {repeat})")
            elif kind == "exit":
                if not 0 <= args[0] < len(labels):
                    raise Unsupported("MIR branch leaves the function")
                output.append(f"(br {labels[args[0]]})")
            elif kind == "return":
                output.append(
                    f"(global.set $__rattle_sp (i32.add (local.get $frame) (i32.const {self.frame_size})))"
                )
                output.append(f"(return {self.operand(args[0])})")
            elif kind == "unreachable":
                output.append("unreachable")
            elif kind != "label":
                raise Unsupported(f"unsupported MIR statement in {self.name}: {statement}")
        if body != ["skip"]:
            raise Unsupported(f"unsupported MIR body: {body}")
        return "\n".join(output)

    def emit(self, functions):
        for ty in self.params + [self.result]:
            self.bits(ty)
        for ty in self.locals:
            self.bits(ty, scratch=True)
        params = " ".join(f"(param $v{i} {self.type(ty).wasm})" for i, ty in enumerate(self.params))
        locals_ = " ".join(
            f"(local $v{i} {self.type(self.locals[i], scratch=True).wasm})" for i in range(len(self.params), len(self.locals))
        )
        guards = []
        for i, ty in enumerate(self.params):
            scalar = self.type(ty)
            if scalar.floating or scalar.bits in (32, 64):
                continue
            guards.append(self.trap_if(f"(i32.gt_{scalar.sign} (local.get $v{i}) (i32.const {scalar.maximum}))"))
            if scalar.signed:
                guards.append(self.trap_if(f"(i32.lt_s (local.get $v{i}) (i32.const {scalar.minimum}))"))
        guards = "\n".join(guards)
        result_type = self.type(self.result).wasm
        self.frame_size = (self.frame_size + 15) & ~15
        if self.frame_size > 65536 - 16:
            raise Unsupported(f"stack frame too large in {self.name}")
        reserve = (
            self.trap_if(f"(i32.lt_u (global.get $__rattle_sp) (i32.const {self.frame_size + 16}))")
            + f"\n(local.set $frame (i32.sub (global.get $__rattle_sp) (i32.const {self.frame_size})))"
            + "\n(global.set $__rattle_sp (local.get $frame))"
        )
        arguments = " ".join(f"(local.get $v{i})" for i in range(len(self.params)))
        wrapper = (
            f'(func $export_{self.name} (export "{self.name}") {params} (result {result_type})\n'
            f"(global.set $__rattle_sp (i32.const 65536))\n(call $__rattle_f{self.id} {arguments}))"
        )
        # Unit has the internal representation i32.const 0. Every internal function returns i32.
        return (
            f"(func $__rattle_f{self.id} {params} (result {result_type})\n"
            f"{locals_} (local $wide i64) (local $frame i32)\n{guards}\n{reserve}\n"
            f"{self.emit_body(self.body, [], functions)}\nunreachable)\n{wrapper}"
        )


def emit_module(mir, intrinsics=None):
    # Test adapter: exercise the exact native library linked into the main compiler.
    # The production Rattle CLI calls it through Rust ABI shims and never invokes Python.
    native = os.environ.get("RATTLE_WASM32_NATIVE")
    if native:
        with tempfile.TemporaryDirectory(prefix="rattle-native-wasm32-") as temporary:
            work = Path(temporary)
            (work / "mir.json").write_text(json.dumps(mir))
            args = [native, str(work / "mir.json"), str(work / "app.wasm"), str(work / "app.wat")]
            if intrinsics and intrinsics.manifest is not None:
                (work / "manifest.json").write_text(json.dumps(intrinsics.manifest))
                args.append(str(work / "manifest.json"))
            run(args)
            return (work / "app.wat").read_text()
    functions = {}
    names = set()
    for data in mir:
        function = Function(data)
        if function.id in functions or function.name in names:
            raise Unsupported(f"duplicate function: {function.name}")
        functions[function.id] = function
        names.add(function.name)
    if not functions:
        raise Unsupported("the source defines no functions")
    if intrinsics is None:
        intrinsics = Intrinsics(Path(__file__).resolve().parent)
    indices = {id: i + 1 for i, id in enumerate(functions)}
    call_types = {}
    for function in functions.values():
        function.intrinsics = intrinsics
        function.function_indices = indices
        function.call_types = call_types
    bodies = "\n".join(f.emit(functions) for f in functions.values())
    types = "\n".join(
        f"(type {name} (func {' '.join('(param '+p+')' for p in parameters)} (result {result})))"
        for (parameters, result), name in call_types.items()
    )
    shared = " shared" if "threads" in intrinsics.features else ""
    memory_export = "__rattle_memory" if intrinsics.declarations else "memory"
    table = f"(table $__rattle_functions {len(functions)+1} funcref)\n(elem (table $__rattle_functions) (i32.const 1) func {' '.join('$__rattle_f'+str(id) for id in functions)})"
    return (
        f'(module\n' + "\n".join(intrinsics.declarations) + f'\n(memory $__rattle_memory (export "{memory_export}") 1 256{shared})\n'
        '(global $__rattle_sp (mut i32) (i32.const 65536))\n'
        + types + "\n" + table + "\n"
        + intrinsics.emit_functions() + "\n" + bodies + "\n)\n"
    )


def assemble(wat, output, tool_dir, assembler=None, wat2wasm="wat2wasm"):
    native = tool_dir.parents[1] / "build/wasm32/rattle-wasm-assemble"
    if assembler:
        run([assembler, str(wat), "-o", str(output)])
    elif native.is_file():
        run([str(native), str(wat), "-o", str(output)])
    elif shutil.which("wasm-tools"):
        run(["wasm-tools", "parse", str(wat), "-o", str(output)])
        run(["wasm-tools", "validate", "--features", "all", str(output)])
    else:
        run([wat2wasm, "--enable-all", str(wat), "-o", str(output)])



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="a single Rattle .rt source file")
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--antt", default=os.environ.get("ANTT", "antt"))
    parser.add_argument("--wat2wasm", default="wat2wasm")
    parser.add_argument("--assembler", default=os.environ.get("WASM_ASSEMBLER"))
    parser.add_argument("--intrinsics", type=Path, help="version 1 inline Wasm function manifest")
    parser.add_argument("--unproved", action="store_true", required=True,
                        help="acknowledge that this prototype checks no program proofs")
    args = parser.parse_args()
    try:
        for executable in (args.antt,):
            if not shutil.which(executable):
                raise Unsupported(f"executable not found: {executable}")
        tool_dir = Path(__file__).resolve().parent
        manifest = json.loads(args.intrinsics.read_text()) if args.intrinsics else None
        intrinsics = Intrinsics(tool_dir, manifest)
        mir = frontend(args.source, args.antt, tool_dir, intrinsics)
        wat = emit_module(mir, intrinsics)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        # Assemble before replacing any existing output; failures do not leave partial artifacts.
        with tempfile.TemporaryDirectory(prefix="rattle-wasm32-output-") as temporary:
            work = Path(temporary)
            (work / "app.wat").write_text(wat)
            assemble(work / "app.wat", work / "app.wasm", tool_dir, args.assembler, args.wat2wasm)
            args.output.with_suffix(".wat").write_text(wat)
            args.output.with_suffix(".mir.json").write_text(json.dumps(mir, indent=2) + "\n")
            args.output.write_bytes((work / "app.wasm").read_bytes())
        print(f"Compiled {args.source} -> {args.output} ({args.output.stat().st_size} bytes)")
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
