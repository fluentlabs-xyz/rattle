#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Exercise native Rattle MIR lowering against independent integer/float expectations."""

import argparse
import itertools
import json
import math
import os
from pathlib import Path
import random
import subprocess
import struct
import sys
import tempfile

TOOL = Path(__file__).resolve().parent
REPO = TOOL.parents[2]


def generate():
    source, cases = [], []
    rng = random.Random(0x573332)
    for signed, width in itertools.product((False, True), (8, 16, 32, 64)):
        ty = ("i" if signed else "u") + str(width)
        minimum = -(1 << (width - 1)) if signed else 0
        maximum = (1 << (width - int(signed))) - 1
        samples = sorted({minimum, maximum, 0, 1, 2, -1 if signed else maximum - 1})
        samples += [rng.randint(minimum, maximum) for _ in range(5)]

        def argument(value, bits=width):
            return {"kind": "i64" if bits == 64 else "i32", "value": str(value) if bits == 64 else value}

        def add(function, args, expected=None, trap=False, result_width=width, result_signed=signed):
            cases.append({"function": function, "args": args, "kind": "integer", "width": result_width,
                          "signed": result_signed, "expected": str(expected), "trap": trap})

        def normalize(value):
            value %= 1 << width
            return value - (1 << width) if signed and value >= (1 << (width - 1)) else value

        for op, token in (("add", "+"), ("sub", "-"), ("mul", "*"), ("div", "/"), ("rem", "%"),
                          ("and", "&"), ("or", "|"), ("xor", "^"), ("lt", "<"), ("eq", "==")):
            name = ty + "_" + op
            comparison = op in ("lt", "eq")
            source.append("pub fn {}(a: {}, b: {}) -> {} {{ a {} b }}".format(name, ty, ty, "bool" if comparison else ty, token))
            for a, b in itertools.product(samples, repeat=2):
                trap = b == 0 and op in ("div", "rem") or signed and a == minimum and b == -1 and op in ("div", "rem")
                if trap:
                    result = 0
                elif op == "add": result = a + b
                elif op == "sub": result = a - b
                elif op == "mul": result = a * b
                elif op in ("div", "rem"):
                    quotient = abs(a) // abs(b) * (-1 if (a < 0) != (b < 0) else 1)
                    result = quotient if op == "div" else a - quotient * b
                elif op == "and": result = normalize(a & b)
                elif op == "or": result = normalize(a | b)
                elif op == "xor": result = normalize(a ^ b)
                elif op == "lt": result = int(a < b)
                else: result = int(a == b)
                trap |= not comparison and not minimum <= result <= maximum
                add(name, [argument(a), argument(b)], result, trap, 1 if comparison else width, False if comparison else signed)
        for op, token in (("shl", "<<"), ("shr", ">>")):
            name = ty + "_" + op
            source.append("pub fn {}(a: {}, b: u32) -> {} {{ a {} b }}".format(name, ty, ty, token))
            for a, b in itertools.product(samples, (0, 1, width - 1, width, width + 1, 0xffffffff)):
                result = normalize(a << b) if op == "shl" and b < width else a >> b if b < width else 0
                add(name, [argument(a), argument(b, 32)], result, b >= width)
        for op in ("count_ones", "leading_zeros", "trailing_zeros", "reverse_bits", "swap_bytes"):
            name = ty + "_" + op
            source.append("pub fn {}(a: {}) -> {} {{ core::intrinsics::{}(a) }}".format(name, ty, ty, op))
            for a in samples:
                unsigned = a % (1 << width)
                if op == "count_ones": result = bin(unsigned).count("1")
                elif op == "leading_zeros": result = width - unsigned.bit_length()
                elif op == "trailing_zeros": result = width if not unsigned else (unsigned & -unsigned).bit_length() - 1
                elif op == "reverse_bits": result = normalize(int(format(unsigned, "0{}b".format(width))[::-1], 2))
                else: result = normalize(int.from_bytes(unsigned.to_bytes(width // 8, "little"), "big"))
                add(name, [argument(a)], result)
        for op in ("saturating_add", "saturating_sub", "saturating_mul", "wrapping_add", "wrapping_sub", "wrapping_mul", "rotate_left", "rotate_right"):
            name = ty + "_" + op
            source.append("pub fn {}(a: {}, b: {}) -> {} {{ core::intrinsics::{}(a, b) }}".format(name, ty, "u32" if op.startswith("rotate") else ty, ty, op))
            pairs = itertools.product(samples[:6], (0, 1, width - 1, width, width + 1, 0xffffffff)) if op.startswith("rotate") else itertools.product(samples[:6], repeat=2)
            for a, b in pairs:
                if op.startswith("rotate"):
                    count = b % width
                    unsigned = a % (1 << width)
                    result = ((unsigned << count) | (unsigned >> ((width - count) % width))) if op.endswith("left") else ((unsigned >> count) | (unsigned << ((width - count) % width)))
                    result = normalize(result)
                else:
                    result = a + b if op.endswith("add") else a - b if op.endswith("sub") else a * b
                    result = normalize(result) if op.startswith("wrapping") else min(maximum, max(minimum, result))
                add(name, [argument(a), argument(b, 32 if op.startswith("rotate") else width)], result)

    def floating(value):
        return "nan" if math.isnan(value) else "inf" if value == math.inf else "-inf" if value == -math.inf else "-0" if value == 0 and math.copysign(1, value) < 0 else value

    for ty in ("f32", "f64"):
        for op, token in (("add", "+"), ("sub", "-"), ("mul", "*"), ("div", "/")):
            name = ty + "_" + op
            source.append("pub fn {}(a: {}, b: {}) -> {} {{ a {} b }}".format(name, ty, ty, ty, token))
            for a, b in itertools.product((0.0, -0.0, 1.5, -2.5, math.inf, -math.inf, math.nan), repeat=2):
                if op == "add": result = a + b
                elif op == "sub": result = a - b
                elif op == "mul": result = a * b
                elif b == 0: result = math.nan if a == 0 or math.isnan(a) else math.copysign(math.inf, math.copysign(1, a) * math.copysign(1, b))
                else: result = a / b
                if ty == "f32" and math.isfinite(result):
                    result = struct.unpack("<f", struct.pack("<f", result))[0]
                cases.append({"function": name, "args": [{"kind": "float", "value": floating(a)}, {"kind": "float", "value": floating(b)}],
                              "kind": "float", "expected": floating(result), "trap": math.isnan(result)})
        for op in ("abs", "sqrt", "floor", "ceil", "trunc", "round_ties_even"):
            name = ty + "_" + op
            source.append("pub fn {}(a: {}) -> {} {{ core::intrinsics::{}(a) }}".format(name, ty, ty, op))
            for a in (-2.5, -1.5, -0.0, 0.0, 1.5, 2.5, 4.0, math.nan):
                if math.isnan(a): result = math.nan
                elif op == "abs": result = abs(a)
                elif op == "sqrt": result = math.sqrt(a) if a >= 0 else math.nan
                elif op == "floor": result = float(math.floor(a))
                elif op == "ceil": result = float(math.ceil(a))
                elif op == "trunc": result = float(math.trunc(a))
                else: result = float(round(a))
                if result == 0 and op != "abs": result = math.copysign(0.0, a)
                if ty == "f32" and math.isfinite(result):
                    result = struct.unpack("<f", struct.pack("<f", result))[0]
                cases.append({"function": name, "args": [{"kind": "float", "value": floating(a)}], "kind": "float", "expected": floating(result), "trap": math.isnan(result) and op != "abs"})
    for source_ty, target_ty in (("i64", "u64"), ("u64", "i64"), ("i64", "i32"), ("u64", "u32"), ("i32", "u8"), ("u32", "i8"), ("u32", "i64"), ("i32", "u64"), ("i8", "u16"), ("u16", "i8")):
        sw, tw = int(source_ty[1:]), int(target_ty[1:])
        ss, ts = source_ty.startswith("i"), target_ty.startswith("i")
        smin, smax = (-(1 << (sw - 1)) if ss else 0), (1 << (sw - int(ss))) - 1
        tmin, tmax = (-(1 << (tw - 1)) if ts else 0), (1 << (tw - int(ts))) - 1
        values = {smin, smax, 0, 1}
        values.update(n for n in (tmin - 1, tmin, tmin + 1, tmax - 1, tmax, tmax + 1) if smin <= n <= smax)
        for mode in ("exact", "truncating", "saturating"):
            name = "cast_{}_{}_{}".format(source_ty, target_ty, mode)
            expression = "a as " + target_ty if mode == "exact" else "core::intrinsics::{}_cast::<{}, {}>(a)".format(mode, source_ty, target_ty)
            source.append("pub fn {}(a: {}) -> {} {{ {} }}".format(name, source_ty, target_ty, expression))
            for value in values:
                converted = min(tmax, max(tmin, value)) if mode == "saturating" else value % (1 << tw)
                if ts and converted >= 1 << (tw - 1): converted -= 1 << tw
                cases.append({"function": name, "args": [{"kind": "i64" if sw == 64 else "i32", "value": str(value) if sw == 64 else value}],
                              "kind": "integer", "width": tw, "signed": ts, "expected": str(converted), "trap": mode == "exact" and not tmin <= value <= tmax})
    source.append("pub fn alignment64(a: i64) -> usize { let value = a; ((&value as *const i64) as usize) % 8usize }")
    cases.append({"function": "alignment64", "args": [{"kind": "i64", "value": "42"}], "kind": "integer", "width": 32, "signed": False, "expected": "0"})
    source += ["fn bump(a: u32) -> u32 { a + 1 }", "pub fn indirect(a: u32) -> u32 { let f: fn(u32) -> u32 = bump; f(a) }"]
    cases.append({"function": "indirect", "args": [{"kind": "i32", "value": 41}], "kind": "integer", "width": 32, "signed": False, "expected": "42"})
    for ty, width in [("i8", 8), ("i16", 16), ("i32", 32), ("i64", 64), ("isize", 32)]:
        low, high = -(1 << (width - 1)), (1 << (width - 1)) - 1
        name = "match_" + ty
        source.append("pub fn {}(a: {}) -> u32 {{ match a {{ {} => 11, -1 => 22, {} => 33, _ => 44 }} }}".format(name, ty, low, high))
        for value, expected in [(low, 11), (-1, 22), (high, 33), (0, 44)]:
            cases.append({"function": name, "args": [{"kind": "i64" if width == 64 else "i32", "value": str(value) if width == 64 else value}],
                          "kind": "integer", "width": 32, "signed": False, "expected": str(expected)})
    for name, value in [("negative_word", -1), ("minimum_word", -(1 << 31)), ("maximum_word", (1 << 31) - 1)]:
        source.append("pub fn {}() -> isize {{ {}isize }}".format(name, value))
        cases.append({"function": name, "args": [], "kind": "integer", "width": 32, "signed": True, "expected": str(value)})
    return "\n".join(source), cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--antt", default=os.environ.get("ANTT", str(REPO / "antt/target/release/antt")))
    args = parser.parse_args()
    source, cases = generate()
    with tempfile.TemporaryDirectory(prefix="rattle-wasm-scalars-") as temporary:
        work = Path(temporary)
        (work / "app.rt").write_text(source)
        (work / "cases.json").write_text(json.dumps(cases))
        subprocess.run([sys.executable, str(TOOL / "wasm32.py"), "--unproved", "--antt", args.antt, str(work / "app.rt"), "-o", str(work / "app.wasm")], check=True)
        subprocess.run(["node", str(TOOL / "test_scalar_results.mjs"), str(work / "app.wasm"), str(work / "cases.json")], check=True)


if __name__ == "__main__":
    main()
