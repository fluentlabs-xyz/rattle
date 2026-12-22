// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
import assert from "node:assert/strict";
import fs from "node:fs";

const e = new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(process.argv[2]))).exports;
const cases = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const value = arg => arg.kind === "i64" ? BigInt(arg.value) : arg.value === "nan" ? NaN :
  arg.value === "inf" ? Infinity : arg.value === "-inf" ? -Infinity : arg.value === "-0" ? -0 : arg.value;
for (const test of cases) {
  const invoke = () => e[test.function](...test.args.map(value));
  if (test.trap) {
    assert.throws(invoke, WebAssembly.RuntimeError, test.function);
    continue;
  }
  const actual = invoke();
  if (test.kind === "integer") {
    const normalize = test.signed ? BigInt.asIntN : BigInt.asUintN;
    assert.equal(normalize(test.width, BigInt(actual)), BigInt(test.expected), test.function);
  } else {
    const expected = value({kind: "float", value: test.expected});
    assert.equal(Object.is(actual, expected), true, `${test.function}: ${actual} vs ${expected}`);
  }
}
console.log(`Node: ${cases.length} source-level scalar and boundary cases passed`);
