// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0
import assert from "node:assert/strict";
import fs from "node:fs";

const e = new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(process.argv[2]))).exports;
const tests = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const reference = new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(process.argv[4]))).exports;
for (const test of tests) {
 for (const seed of [1, 17]) {
  const memory = new Uint8Array(e.__rattle_memory.buffer);
  memory.fill(0, 0, 4096);
  for (let offset = 640; offset < 1024; offset += 64) {
    for (let i = 0; i < 16; i++) memory[offset + i] = (i + 1) * seed + offset / 64;
  }
  new Uint8Array(reference.memory.buffer).set(memory.subarray(0, 4096));
  const args = test.args.map(arg => arg.type === "i64" ? BigInt(arg.value) : arg.value);
  const expected = reference[test.function](...args);
  const actual = e[test.function](...args);
  assert.equal(Object.is(actual, expected), true, `${test.function}: ${actual} vs ${expected}`);
  assert.deepEqual(new Uint8Array(e.__rattle_memory.buffer, 0, 4096), new Uint8Array(reference.memory.buffer, 0, 4096), test.function);
  assert.equal(e.__rattle_memory.buffer.byteLength, reference.memory.buffer.byteLength, test.function);
 }
}
console.log(`Node: all ${tests.length} typed bindings passed ${tests.length * 2} differential return/memory checks`);
