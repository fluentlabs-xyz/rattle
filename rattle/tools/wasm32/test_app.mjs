// Copyright 2026 Fluent Labs
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const bytes = readFileSync(process.argv[2]);
assert.equal(WebAssembly.validate(bytes), true);
const module = new WebAssembly.Module(bytes);
assert.deepEqual(WebAssembly.Module.imports(module), []);
const e = new WebAssembly.Instance(module).exports;
assert.equal(e.memory.buffer.byteLength, 65536);
assert.equal(e.main(), 42);
assert.equal(e.word_bytes(), 4);
assert.equal(e.add(20, 22), 42);
assert.equal(e.add(0xffffffff, 0) >>> 0, 0xffffffff);
assert.equal(e.subtract(100, 58), 42);
assert.equal(e.multiply(6, 7), 42);
assert.equal(e.multiply(65535, 65535) >>> 0, 4294836225);
assert.equal(e.wrapping_add(0xffffffff, 2), 1);
assert.equal(e.next_word(41), 42);
assert.equal(e.choose(1, 7, 9), 7);
assert.equal(e.choose(0, 7, 9), 9);
assert.equal(e.classify(0), 7);
assert.equal(e.classify(1), 9);
assert.equal(e.classify(2), 9);
assert.equal(e.classify(3), 11);
assert.equal(e.nested(0), 0);
assert.equal(e.nested(10), 30);
assert.equal(e.divide(85, 2), 42);
assert.equal(e.divide(0xffffffff, 1) >>> 0, 0xffffffff);
assert.equal(e.echo16(65535), 65535);
assert.equal(e.invert(0), 1);
assert.equal(e.invert(1), 0);
assert.equal(e.countdown(100), 100);

// Repeated calls exercise stack restoration through branches, loops and nested calls.
for (let n = 0; n <= 100; n++) {
  assert.equal(e.triangular(n), n * (n + 1) / 2);
}
let a = 0, b = 1;
for (let n = 0; n <= 20; n++) {
  assert.equal(e.fib(n), a);
  [a, b] = [b, a + b];
}
for (let n = 0; n < 256; n++) {
  assert.equal(e.narrow(n), n);
}

const traps = [
  () => e.add(0xffffffff, 1),
  () => e.subtract(0, 1),
  () => e.multiply(0x10000, 0x10000),
  () => e.next_word(0xffffffff),
  () => e.divide(1, 0),
  () => e.narrow(256),
  () => e.echo16(65536),
  () => e.choose(2, 7, 9),
];
for (const invoke of traps) {
  assert.throws(invoke, WebAssembly.RuntimeError);
  assert.equal(e.main(), 42, "exports must recover their stack after a previous trap");
}
// Node versions differ in the JS error used for engine-native Wasm stack exhaustion.
assert.throws(() => e.countdown(100000), error =>
  error instanceof WebAssembly.RuntimeError || error instanceof RangeError);
assert.equal(e.main(), 42, "exports must also recover after engine stack exhaustion");
console.log("Node: arithmetic, 32-bit usize, stack memory, calls, branches, loops, traps and recovery passed");
