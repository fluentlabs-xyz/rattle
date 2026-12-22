# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Scalar layouts and Wasm value types for the wasm32 target."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Scalar:
    name: str
    bits: int
    signed: bool = False
    floating: bool = False

    @property
    def wasm(self):
        if self.floating:
            return "f" + str(self.bits)
        return "i64" if self.bits == 64 else "i32"

    @property
    def minimum(self):
        return -(1 << (self.bits - 1)) if self.signed else 0

    @property
    def maximum(self):
        return (1 << (self.bits - int(self.signed))) - 1 if self.bits else 0

    @property
    def size(self):
        return (self.bits + 7) // 8

    @property
    def alignment(self):
        return max(1, self.size)

    @property
    def sign(self):
        return "s" if self.signed else "u"


SCALARS = {name: Scalar(name, bits, signed) for name, bits, signed in (
    ("unit", 0, False), ("never", 0, False), ("bool", 1, False),
    ("u8", 8, False), ("u16", 16, False), ("u32", 32, False), ("u64", 64, False),
    ("i8", 8, True), ("i16", 16, True), ("i32", 32, True), ("i64", 64, True),
    ("usize", 32, False), ("isize", 32, True),
    ("raw_pointer", 32, False), ("non_null", 32, False),
)}
SCALARS.update({name: Scalar(name, bits, floating=True) for name, bits in (
    ("f32", 32), ("f64", 64), ("maybe_f32", 32), ("maybe_f64", 64),
)})


def const(ty, value):
    return "({}.const {})".format(ty.wasm, value)


def normalize(ty, expression):
    if ty.floating or ty.bits in (32, 64):
        return expression
    if ty.signed:
        return "(i32.extend{}_s {})".format(ty.bits, expression)
    return "(i32.and {} (i32.const {}))".format(expression, ty.maximum)


def extend64(ty, expression):
    if ty.wasm == "i64":
        return expression
    return "(i64.extend_i32_{} {})".format(ty.sign, expression)


def convert_integer(source, target, expression):
    if source.wasm != target.wasm:
        if target.wasm == "i64":
            expression = extend64(source, expression)
        else:
            expression = "(i32.wrap_i64 {})".format(expression)
    return normalize(target, expression)


def memory_instruction(ty, store=False):
    if ty.floating:
        return ty.wasm + (".store" if store else ".load")
    size = ty.size * 8
    if size >= int(ty.wasm[1:]):
        return ty.wasm + (".store" if store else ".load")
    size = max(8, size)
    return ty.wasm + (".store" + str(size) if store else ".load{}_{}".format(size, ty.sign))
