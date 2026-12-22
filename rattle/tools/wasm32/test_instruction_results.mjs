// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
// JS runner for features unavailable in an older Wasmtime, including exception handling.
import assert from "node:assert/strict";
import fs from "node:fs";

const bytes = fs.readFileSync(process.argv[2]);
const assertions = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
// The official try_table fixture imports the zero-argument tag and throw function
// from the preceding registered module. These preserve that module's tag identity.
const tag = new WebAssembly.Tag({ parameters: [] });
const imports = { test: { e0: tag, throw: () => { throw new WebAssembly.Exception(tag, []); } } };
const e = new WebAssembly.Instance(new WebAssembly.Module(bytes), imports).exports;
for (let index = 0; index < assertions.length; index++) {
  const test = assertions[index];
  if (test.kind !== "assert_return") {
    assert.throws(() => e.__rattle_probe(index), error =>
      error instanceof WebAssembly.RuntimeError || error instanceof RangeError ||
      (typeof WebAssembly.Exception === "function" && error instanceof WebAssembly.Exception));
    continue;
  }
  e.__rattle_probe(index);
  for (let slot = 0; slot < test.expected.length; slot++) {
    const expected = test.expected[slot];
    if (expected.type === "v128") {
      let bits = BigInt.asUintN(64, e[`__bits_${index}_${slot}_0`]()) |
        (BigInt.asUintN(64, e[`__bits_${index}_${slot}_1`]()) << 64n);
      for (const lane of expected.lanes) {
        const mask = (1n << BigInt(expected.width)) - 1n;
        const actual = bits & mask;
        bits >>= BigInt(expected.width);
        if (lane.nan) {
          const fraction = expected.width === 32 ? 23n : 52n;
          const exponent = expected.width === 32 ? 0xffn : 0x7ffn;
          assert.equal((actual >> fraction) & exponent, exponent);
          assert.notEqual(actual & (1n << (fraction - 1n)), 0n);
          if (lane.nan === "canonical") {
            assert.equal(actual & ((1n << fraction) - 1n), 1n << (fraction - 1n));
          }
        } else {
          assert.equal(actual, BigInt(lane.bits), `case ${index}, lane`);
        }
      }
      continue;
    }
    const actual = e[`__result_${index}_${slot}`].value;
    if (expected.type === "i64") assert.equal(actual, BigInt(expected.value));
    else if (expected.nan) assert.equal(Number.isNaN(actual), true);
    else if (expected.type === "null") assert.equal(actual, null);
    else if (expected.type === "function") assert.equal(typeof actual, "function");
    else if (expected.type === "reference") assert.notEqual(actual, null);
    else if (expected.infinity) assert.equal(actual, expected.infinity > 0 ? Infinity : -Infinity);
    else if (expected.negativeZero) assert.equal(Object.is(actual, -0), true);
    else assert.equal(actual, expected.value, `case ${index}, result ${slot}`);
  }
}
console.log(`Node: ${assertions.length} independent conformance scenarios passed`);
if (process.argv[4]) {
  const counts = Object.fromEntries(Object.entries(e).filter(([name]) => name.startsWith("__rattle_cov_")).map(([name, value]) => [name.slice("__rattle_cov_".length), Number(value.value)]));
  fs.writeFileSync(process.argv[4], JSON.stringify(counts));
}
