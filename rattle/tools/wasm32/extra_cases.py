# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Independent arithmetic and memory expectations for optional Wasm proposals."""

import json

from conformance import parse


def fixture(name, declarations, probes):
    functions, assertions = [], []
    for label, body in probes:
        functions.append('(func (export "{}") (result i32) {})'.format(label, body))
        assertions.append(['assert_return', ['invoke', '"{}"'.format(label)], ['i32.const', '1']])
    module = parse("(module " + "\n".join(declarations + functions) + ")")[0]
    return {"name": name, "path": name, "module": module, "assertions": assertions}


def extras(tool_dir):
    opcodes = json.loads((tool_dir / "opcodes.json").read_text())["opcodes"]
    atomics = []
    for row in opcodes:
        if row["prefix"] != 0xfe:
            continue
        name = row["name"]
        setup = "(i64.store $atomic (i32.const 64) (i64.const 91))\n"
        if name == "atomic.fence":
            body = setup + "atomic.fence (i32.const 1)"
        elif name == "memory.atomic.notify":
            body = setup + "(i32.eq (memory.atomic.notify $atomic (i32.const 64) (i32.const 1)) (i32.const 0))"
        elif name.startswith("memory.atomic.wait"):
            width = "i64" if name.endswith("64") else "i32"
            # Mismatching expected value: neither timeout scheduling nor another thread is needed.
            body = setup + "(i32.eq ({} $atomic (i32.const 64) ({}.const 92) (i64.const 0)) (i32.const 1))".format(name, width)
        else:
            ty = name.split(".")[0]
            arguments = "(i32.const 64)"
            if ".store" in name or ".rmw" in name:
                arguments += " ({}.const {})".format(ty, 91 if "cmpxchg" in name else 7)
            if "cmpxchg" in name:
                arguments += " ({}.const 7)".format(ty)
            operation = "({} $atomic {})".format(name, arguments)
            size = row["memory_size"]
            load = ty + ".load" + (str(size * 8) + "_u" if size < int(ty[1:]) // 8 else "")
            read = "({} $atomic (i32.const 64))".format(load)
            if ".store" in name:
                body = setup + operation + "\n({}.eq {} ({}.const 7))".format(ty, read, ty)
            elif ".load" in name:
                body = setup + "({}.eq {} ({}.const 91))".format(ty, operation, ty)
            else:
                changed = 7
                if ".add" in name: changed = 98
                elif ".sub" in name: changed = 84
                elif ".and" in name: changed = 91 & 7
                elif ".or" in name: changed = 91 | 7
                elif ".xor" in name: changed = 91 ^ 7
                body = setup + "(i32.and ({}.eq {} ({}.const 91)) ({}.eq {} ({}.const {})))".format(ty, operation, ty, ty, read, ty, changed)
        atomics.append((name.replace(".", "_"), body))
    yield fixture("atomics", ["(memory $atomic 1 1 shared)"], atomics)

    probes = [
        ("any_convert_extern", "(ref.test (ref i31) (any.convert_extern (extern.convert_any (ref.i31 (i32.const 42)))))"),
        ("extern_convert_any", "(ref.is_null (extern.convert_any (ref.null any)))"),
    ]
    for kind in ("s", "u"):
        for width, lane_type, arguments, expected in (
            (32, "f32x4", "1.9 {}2.5 0 3", "1 {}2 0 3"),
            (64, "f64x2", "1.9 {}2.5", "1 {}2 0 0"),
        ):
            sign = "-" if kind == "s" else ""
            op = "i32x4.relaxed_trunc_f{}x{}_{}{}".format(width, 128 // width, kind, "_zero" if width == 64 else "")
            actual = "({} (v128.const {} {}))".format(op, lane_type, arguments.format(sign))
            body = "(i32.eq (i8x16.bitmask (i32x4.eq {} (v128.const i32x4 {}))) (i32.const 65535))".format(actual, expected.format(sign))
            probes.append((op.replace(".", "_"), body))
    yield fixture("reference-and-relaxed-conversions", [], probes)

    yield fixture("structured-control-and-growth", ["(memory $subject 1 2)"], [
        ("nop", "nop (i32.const 1)"),
        ("else", "(if (result i32) (i32.const 0) (then (i32.const 0)) (else (i32.const 1)))"),
        ("typed_select", "(select (result i32) (i32.const 0) (i32.const 1) (i32.const 0))"),
        ("memory_grow", "(i32.and (i32.eq (memory.grow $subject (i32.const 1)) (i32.const 1)) (i32.and (i32.eq (memory.size $subject) (i32.const 2)) (i32.eq (memory.grow $subject (i32.const 1)) (i32.const -1))))"),
    ])

    yield fixture("executed-tail-calls", [
        "(type $step (func (param i32) (result i32)))",
        "(func $next (type $step) (i32.add (local.get 0) (i32.const 1)))",
        "(table $calls 1 funcref)",
        "(elem (table $calls) (i32.const 0) func $next)",
        "(func $direct (type $step) (return_call $next (local.get 0)))",
        "(func $indirect (type $step) (return_call_indirect $calls (type $step) (local.get 0) (i32.const 0)))",
        "(func $reference (type $step) (return_call_ref $step (local.get 0) (ref.func $next)))",
        "(func $deep (type $step) (if (result i32) (i32.eqz (local.get 0)) (then (i32.const 42)) (else (return_call $deep (i32.sub (local.get 0) (i32.const 1))))))",
    ], [
        ("direct", "(i32.eq (call $direct (i32.const 41)) (i32.const 42))"),
        ("indirect", "(i32.eq (call $indirect (i32.const 41)) (i32.const 42))"),
        ("reference", "(i32.eq (call $reference (i32.const 41)) (i32.const 42))"),
        ("deep", "(i32.eq (call $deep (i32.const 100000)) (i32.const 42))"),
    ])

    yield fixture("memory64-multi-memory-and-multi-value", [
        "(memory $wide i64 1 2)", "(memory $other 1 1)",
    ], [
        ("memory64", "(i64.store $wide (i64.const 8) (i64.const 42)) (i64.eq (i64.load $wide (i64.const 8)) (i64.const 42))"),
        ("copy64", "(i64.store $wide (i64.const 8) (i64.const 42)) (memory.copy $wide $wide (i64.const 16) (i64.const 8) (i64.const 8)) (i64.eq (i64.load $wide (i64.const 16)) (i64.const 42))"),
        ("memory64_grow", "(i32.and (i64.eq (memory.grow $wide (i64.const 1)) (i64.const 1)) (i64.eq (memory.size $wide) (i64.const 2)))"),
        ("multi_memory", "(i32.store $wide (i64.const 0) (i32.const 41)) (i32.store $other (i32.const 0) (i32.const 42)) (i32.and (i32.eq (i32.load $wide (i64.const 0)) (i32.const 41)) (i32.eq (i32.load $other (i32.const 0)) (i32.const 42)))"),
        ("multi_value", "(local $a i32) (local $b i64) (block (result i32 i64) (i32.const 1) (i64.const 2)) (local.set $b) (local.set $a) (i32.and (local.get $a) (i64.eq (local.get $b) (i64.const 2)))"),
    ])

    gc_fixture = fixture("gc-values-and-segments", [
        "(type $s (struct (field (mut i32))))",
        "(type $a (array (mut i32)))",
        "(type $af (array (mut funcref)))",
        "(func $target (result i32) (i32.const 42))",
        '(data $d "\\2a\\00\\00\\00")',
        "(elem $e func $target)",
    ], [
        ("struct_new", "(i32.eq (struct.get $s 0 (struct.new $s (i32.const 42))) (i32.const 42))"),
        ("ref_eq", "(local $s (ref null $s)) (local.set $s (struct.new $s (i32.const 42))) (ref.eq (local.get $s) (local.get $s))"),
        ("array_new", "(i32.eq (array.get $a (array.new $a (i32.const 42) (i32.const 3)) (i32.const 2)) (i32.const 42))"),
        ("array_default", "(i32.eqz (array.get $a (array.new_default $a (i32.const 1)) (i32.const 0)))"),
        ("array_fixed", "(i32.eq (array.get $a (array.new_fixed $a 2 (i32.const 41) (i32.const 42)) (i32.const 1)) (i32.const 42))"),
        ("test_nullable", "(ref.test (ref null $s) (ref.null $s))"),
        ("test_nonnull", "(ref.test (ref $s) (struct.new $s (i32.const 42)))"),
        ("cast_nullable", "(ref.is_null (ref.cast (ref null $s) (ref.null any)))"),
        ("cast_nonnull", "(i32.eq (struct.get $s 0 (ref.cast (ref $s) (struct.new $s (i32.const 42)))) (i32.const 42))"),
        ("array_fill", "(local $a (ref null $a)) (local.set $a (array.new_default $a (i32.const 3))) (array.fill $a (local.get $a) (i32.const 0) (i32.const 42) (i32.const 3)) (i32.eq (array.get $a (local.get $a) (i32.const 2)) (i32.const 42))"),
        ("array_init_data", "(local $a (ref null $a)) (local.set $a (array.new_default $a (i32.const 1))) (array.init_data $a $d (local.get $a) (i32.const 0) (i32.const 0) (i32.const 1)) (i32.eq (array.get $a (local.get $a) (i32.const 0)) (i32.const 42))"),
        ("array_init_elem", "(local $a (ref null $af)) (local.set $a (array.new_default $af (i32.const 1))) (array.init_elem $af $e (local.get $a) (i32.const 0) (i32.const 0) (i32.const 1)) (i32.eqz (ref.is_null (array.get $af (local.get $a) (i32.const 0))))"),
    ])

    gc_fixture["engine"] = "node"
    yield gc_fixture

    wide = []
    for name, operands, low, high in (
        ("i64.add128", [-1, 0, 1, 0], 0, 1),
        ("i64.sub128", [0, 1, 1, 0], -1, 0),
        ("i64.mul_wide_u", [-1, -1], 1, -2),
        ("i64.mul_wide_s", [-(1 << 63), 2], 0, -1),
    ):
        arguments = " ".join("(i64.const {})".format(n) for n in operands)
        body = "(local $lo i64) (local $hi i64) ({} {}) (local.set $hi) (local.set $lo) (i32.and (i64.eq (local.get $lo) (i64.const {})) (i64.eq (local.get $hi) (i64.const {})))".format(name, arguments, low, high)
        wide.append((name.replace(".", "_"), body))
    yield fixture("wide-arithmetic", [], wide)
