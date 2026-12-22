# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Semantics-preserving scalar MIR lowering. Raw Wasm intrinsics bypass Rattle checks."""

from wasm_types import SCALARS, const, normalize, extend64, convert_integer


class Numeric:
    def guarded(self, condition, expression, wasm):
        return "(block (result {}) {} {})".format(wasm, self.trap_if(condition), expression)

    def bounded(self, source, target, expression, mode="strict"):
        """Check/clamp a value before narrowing; never compare a u64 as a signed i64."""
        checks = []
        if target.minimum > source.minimum:
            checks.append(("lt", target.minimum))
        if target.maximum < source.maximum:
            checks.append(("gt", target.maximum))
        result = convert_integer(source, target, expression)
        for comparison, boundary in checks:
            condition = "({}.{}_{} {} {})".format(
                source.wasm, comparison, source.sign, expression, const(source, boundary)
            )
            if mode == "strict":
                result = self.guarded(condition, result, target.wasm)
            elif mode == "saturating":
                result = "(if (result {}) {} (then {}) (else {}))".format(
                    target.wasm, condition, const(target, boundary), result
                )
            else:
                self.fail("unsupported integer range mode: " + mode)
        return result

    def arithmetic(self, op, mode, ty, a, b):
        wasm = ty.wasm
        if mode == "wrapping":
            return normalize(ty, "({}.{} {} {})".format(wasm, op, a, b))
        if mode not in ("strict", "saturating"):
            self.fail("unsupported integer arithmetic mode: " + mode)
        if ty.bits <= 32:
            wide = SCALARS["i64" if ty.signed else "u64"]
            expression = "(i64.{} {} {})".format(op, extend64(ty, a), extend64(ty, b))
            if not ty.signed and op == "sub":
                underflow = "(i32.lt_u {} {})".format(a, b)
                result = self.bounded(wide, ty, expression, mode)
                if mode == "strict":
                    return self.guarded(underflow, result, wasm)
                return "(if (result i32) {} (then (i32.const 0)) (else {}))".format(
                    underflow, result
                )
            return self.bounded(wide, ty, expression, mode)
        result = "(i64.{} {} {})".format(op, a, b)
        if not ty.signed:
            if op == "add":
                overflow = "(i64.lt_u {} {})".format(result, a)
            elif op == "sub":
                overflow = "(i64.lt_u {} {})".format(a, b)
            else:
                overflow = (
                    "(if (result i32) (i64.ne {b} (i64.const 0)) "
                    "(then (i64.gt_u {a} (i64.div_u (i64.const -1) {b}))) "
                    "(else (i32.const 0)))"
                ).format(a=a, b=b)
            limit = const(ty, 0 if op == "sub" else ty.maximum)
        else:
            if op == "add":
                overflow = "(i64.lt_s (i64.and (i64.xor {a} {r}) (i64.xor {b} {r})) (i64.const 0))".format(a=a, b=b, r=result)
            elif op == "sub":
                overflow = "(i64.lt_s (i64.and (i64.xor {a} {b}) (i64.xor {a} {r})) (i64.const 0))".format(a=a, b=b, r=result)
            else:
                # Magnitudes are unsigned, so abs(MIN) is representable as 2^63.
                magnitude_a = "(select (i64.sub (i64.const 0) {a}) {a} (i64.lt_s {a} (i64.const 0)))".format(a=a)
                magnitude_b = "(select (i64.sub (i64.const 0) {b}) {b} (i64.lt_s {b} (i64.const 0)))".format(b=b)
                negative = "(i64.lt_s (i64.xor {} {}) (i64.const 0))".format(a, b)
                allowed = "(select (i64.const 9223372036854775808) (i64.const 9223372036854775807) {})".format(negative)
                overflow = (
                    "(if (result i32) (i64.ne {mb} (i64.const 0)) "
                    "(then (i64.gt_u {ma} (i64.div_u {allowed} {mb}))) "
                    "(else (i32.const 0)))"
                ).format(ma=magnitude_a, mb=magnitude_b, allowed=allowed)
            negative = "(i64.lt_s {} (i64.const 0))".format(
                "(i64.xor {} {})".format(a, b) if op == "mul" else a
            )
            limit = "(select {} {} {})".format(const(ty, ty.minimum), const(ty, ty.maximum), negative)
        if mode == "strict":
            return self.guarded(overflow, result, wasm)
        return "(select {} {} {})".format(limit, result, overflow)

    def integer_binary(self, operator, ty, left, right):
        op, *modes = operator
        mode = modes[0] if modes else "strict"
        a, b = self.operand(left), self.operand(right)
        wasm, sign = ty.wasm, ty.sign
        if op in ("add", "sub", "mul"):
            return self.arithmetic(op, mode, ty, a, b)
        if op in ("div", "rem"):
            result = "({}.{}_{} {} {})".format(wasm, op, sign, a, b)
            if ty.signed:
                corner = "(i32.and ({}.eq {} {}) ({}.eq {} ({}.const -1)))".format(
                    wasm, a, const(ty, ty.minimum), wasm, b, wasm
                )
                if mode == "strict":
                    result = self.guarded(corner, result, wasm)
                elif mode in ("saturating", "wrapping"):
                    limit = 0 if op == "rem" else ty.maximum if mode == "saturating" else ty.minimum
                    result = "(if (result {}) {} (then {}) (else {}))".format(
                        wasm, corner, const(ty, limit), result
                    )
            return normalize(ty, result)
        if op in ("eq", "ne", "lt", "le", "gt", "ge"):
            suffix = "" if op in ("eq", "ne") else "_" + sign
            return "({}.{}{} {} {})".format(wasm, op, suffix, a, b)
        if op in ("and", "or", "xor", "nand"):
            result = "({}.{} {} {})".format(wasm, "and" if op == "nand" else op, a, b)
            if op == "nand":
                result = "({}.xor {} ({}.const -1))".format(wasm, result, wasm)
            return normalize(ty, result)
        if op in ("min", "max"):
            return "(select {} {} ({}.{}_{} {} {}))".format(
                a, b, wasm, "lt" if op == "min" else "gt", sign, a, b
            )
        if op in ("shl", "shr", "rotl", "rotr"):
            amount = self.operand_type(right)
            count = convert_integer(amount, SCALARS["u64" if wasm == "i64" else "u32"], b)
            if op in ("rotl", "rotr") or mode == "wrapping":
                count = "({}.and {} ({}.const {}))".format(wasm, count, wasm, ty.bits - 1)
            result = "({}.{}{} {} {})".format(
                wasm, op, "_" + sign if op == "shr" else "", a, count
            )
            if op in ("rotl", "rotr") and ty.bits < 32:
                other = "(i32.sub (i32.const {}) {})".format(ty.bits, count)
                low = "(i32.and {} (i32.const {}))".format(a, (1 << ty.bits) - 1)
                lcount, rcount = (count, other) if op == "rotl" else (other, count)
                result = "(i32.or (i32.shl {a} {l}) (i32.shr_u {a} {r}))".format(a=low, l=lcount, r=rcount)
            result = normalize(ty, result)
            if op in ("shl", "shr") and mode == "strict":
                condition = "({}.ge_u {} {})".format(amount.wasm, b, const(amount, ty.bits))
                result = self.guarded(condition, result, wasm)
            return result
        if op == "three_way":
            return "(select (i32.const -1) ({}.gt_{} {} {}) ({}.lt_{} {} {}))".format(
                wasm, sign, a, b, wasm, sign, a, b
            )
        self.fail("unsupported integer binary operator: " + str(operator))

    def float_result(self, ty, expression, mode):
        if mode == "strict" and not ty.name.startswith("maybe_"):
            # MIR rvalues have no nested effects, so evaluating an expression for the check is safe.
            return self.guarded("({}.ne {} {})".format(ty.wasm, expression, expression), expression, ty.wasm)
        return expression

    def float_binary(self, operator, ty, left, right):
        op, *modes = operator
        mode = modes[0] if modes else "strict"
        a, b = self.operand(left), self.operand(right)
        wasm = ty.wasm
        if op in ("eq", "ne", "lt", "le", "gt", "ge"):
            return "({}.{} {} {})".format(wasm, op, a, b)
        if op in ("min", "max"):
            # Rattle's min/max ignore one NaN, and keep the FIRST argument on a tie.
            condition = "(i32.or ({w}.{cmp} {b} {a}) ({w}.ne {a} {a}))".format(
                w=wasm, cmp="lt" if op == "min" else "gt", a=a, b=b
            )
            expression = "(select {} {} {})".format(b, a, condition)
        else:
            instruction = {"minimum": "min", "maximum": "max", "copy_sign": "copysign"}.get(op, op)
            if instruction not in ("add", "sub", "mul", "div", "min", "max", "copysign"):
                self.fail("unsupported float binary operator: " + str(operator))
            expression = "({}.{} {} {})".format(wasm, instruction, a, b)
        return expression if op == "copy_sign" else self.float_result(ty, expression, mode)

    def unary(self, operator, ty, value):
        op, *modes = operator
        mode = modes[0] if modes else "strict"
        a, wasm = self.operand(value), ty.wasm
        if ty.floating:
            if op == "is_nan":
                return "({}.ne {} {})".format(wasm, a, a)
            if op == "canonical":
                return "(select ({}.const nan) {} ({}.ne {} {}))".format(wasm, a, wasm, a, a)
            instruction = {"toward_negative": "floor", "toward_positive": "ceil", "toward_zero": "trunc", "ties_even": "nearest"}.get(op, op)
            if instruction not in ("neg", "abs", "sqrt", "floor", "ceil", "trunc", "nearest"):
                self.fail("unsupported float unary operator: " + str(operator))
            expression = "({}.{} {})".format(wasm, instruction, a)
            return expression if instruction in ("neg", "abs") else self.float_result(ty, expression, mode)
        if op in ("not", "neg", "abs"):
            if op == "not":
                return normalize(ty, "({}.xor {} {})".format(wasm, a, const(ty, (1 << ty.bits) - 1)))
            negated = normalize(ty, "({}.sub ({}.const 0) {})".format(wasm, wasm, a))
            result = negated if op == "neg" else "(select {} {} ({}.lt_s {} ({}.const 0)))".format(negated, a, wasm, a, wasm)
            if not ty.signed and op == "abs":
                return a
            if mode == "strict":
                condition = "({}.eq {} {})".format(wasm, a, const(ty, ty.minimum)) if ty.signed else "({}.ne {} ({}.const 0))".format(wasm, a, wasm)
                result = self.guarded(condition, result, wasm)
            return result
        if op in ("clz", "ctz", "popcnt"):
            masked = "({}.and {} {})".format(wasm, a, const(ty, (1 << ty.bits) - 1))
            result = "({}.{} {})".format(wasm, op, masked)
            if ty.bits < 32:
                if op == "clz":
                    result = "(i32.sub {} (i32.const {}))".format(result, 32 - ty.bits)
                elif op == "ctz":
                    result = "(select (i32.const {}) {} (i32.eqz {}))".format(ty.bits, result, masked)
            return normalize(ty, result)
        if op in ("swap_bytes", "reverse_bits"):
            chunk = 8 if op == "swap_bytes" else 1
            result = "({}.const 0)".format(wasm)
            for offset in range(0, ty.bits, chunk):
                part = "({w}.and ({w}.shr_u {a} ({w}.const {n})) ({w}.const {mask}))".format(w=wasm, a=a, n=offset, mask=(1 << chunk) - 1)
                part = "({w}.shl {p} ({w}.const {n}))".format(w=wasm, p=part, n=ty.bits - chunk - offset)
                result = "({}.or {} {})".format(wasm, result, part)
            return normalize(ty, result)
        self.fail("unsupported unary operator: " + str(operator))

    def cast(self, kind, source, target, value, mode="strict"):
        a = self.operand(value)
        if kind == "bit_cast":
            if source.bits != target.bits:
                self.fail("bit_cast requires equal widths")
            if source.floating == target.floating:
                return normalize(target, a)
            return "({}.reinterpret_{} {})".format(target.wasm, source.wasm, a)
        if not source.floating and not target.floating:
            if kind == "truncating_cast":
                return convert_integer(source, target, a)
            return self.bounded(source, target, a, "saturating" if kind == "saturating_cast" else "strict")
        if source.floating and not target.floating:
            instruction = "trunc_sat" if kind == "saturating_cast" else "trunc"
            result = "({}.{}_{}_{} {})".format(target.wasm, instruction, source.wasm, target.sign, a)
            native = SCALARS[("i" if target.signed else "u") + str(64 if target.bits == 64 else 32)]
            result = self.bounded(native, target, result, "saturating" if kind == "saturating_cast" else "strict")
            if kind == "cast":
                fractional = "({}.ne ({}.trunc {}) {})".format(source.wasm, source.wasm, a, a)
                bits = "i" + str(source.bits)
                negative_zero = "({}.eq ({}.reinterpret_{} {}) ({}.const {}))".format(bits, bits, source.wasm, a, bits, 1 << (source.bits - 1))
                result = self.guarded("(i32.or {} {})".format(fractional, negative_zero), result, target.wasm)
            return result
        if not source.floating and target.floating:
            result = "({}.convert_{}_{} {})".format(target.wasm, source.wasm, source.sign, a)
            if kind == "cast":
                # Rattle's exact cast only admits the format's consecutive-integer range.
                bound = 1 << (24 if target.bits == 32 else 53)
                if source.maximum > bound:
                    result = self.guarded("({}.gt_{} {} {})".format(source.wasm, source.sign, a, const(source, bound)), result, target.wasm)
                if source.minimum < -bound:
                    result = self.guarded("({}.lt_s {} {})".format(source.wasm, a, const(source, -bound)), result, target.wasm)
            return result
        result = a if source.bits == target.bits else "({}.{}_{} {})".format(target.wasm, "promote" if target.bits == 64 else "demote", source.wasm, a)
        if kind == "cast":
            restored = result if source.bits == target.bits else "({}.{}_{} {})".format(source.wasm, "promote" if source.bits == 64 else "demote", target.wasm, result)
            result = self.guarded("({}.ne {} {})".format(source.wasm, a, restored), result, target.wasm)
        return self.float_result(target, result, mode)
