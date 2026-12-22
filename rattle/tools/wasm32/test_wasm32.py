#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0

"""End-to-end tests: Rattle source -> reference MIR -> Wasm -> two real engines."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOL = Path(__file__).resolve().parent
ANTT = os.environ.get("ANTT", "antt")
WASMTIME = os.environ.get("WASMTIME", "wasmtime")


class Wasm32Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for executable in (ANTT, "node"):
            if not shutil.which(executable):
                raise RuntimeError(f"missing test prerequisite: {executable}")
        cls.temporary = tempfile.TemporaryDirectory(prefix="rattle-wasm32-tests-")
        cls.work = Path(cls.temporary.name)
        cls.app = cls.work / "app.wasm"
        result = cls.compile(TOOL / "examples/app.rt", cls.app)
        if result.returncode:
            cls.temporary.cleanup()
            raise RuntimeError(result.stdout + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    @staticmethod
    def compile(source, output, *extra):
        return subprocess.run(
            [sys.executable, str(TOOL / "wasm32.py"), "--unproved", "--antt", ANTT,
             str(source), "-o", str(output), *extra],
            text=True, capture_output=True,
        )

    def test_node(self):
        result = subprocess.run(
            ["node", str(TOOL / "test_app.mjs"), str(self.app)], text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout.strip())

    @unittest.skipUnless(shutil.which(WASMTIME), "wasmtime is not installed")
    def test_wasmtime(self):
        for name, arguments, expected in (
            ("main", [], "42"), ("word_bytes", [], "4"), ("fib", ["10"], "55"),
        ):
            with self.subTest(export=name):
                result = subprocess.run(
                    [WASMTIME, "run", "--invoke", name, str(self.app), *arguments],
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_preserves_inspectable_intermediates(self):
        self.assertTrue(self.app.with_suffix(".wat").read_text().startswith("(module"))
        self.assertIn('"function"', self.app.with_suffix(".mir.json").read_text())

    def test_rejects_unsupported_source(self):
        cases = (
            ("aggregate", "pub fn value(x: [u32; 2]) -> [u32; 2] { x }", "unsupported MIR type term"),
            ("wide", "pub fn value(x: u128) -> u128 { x }", "unsupported type"),
            ("constant", "const N: u32 = 1; pub fn main() -> u8 { 0 }", "functions only"),
            ("large_usize", "pub fn value() -> usize { 4294967296 }", "does not fit wasm32"),
            ("generic", "pub fn value<T>(x: T) -> T { x }", "generic function"),
            ("lane", "pub fn value(a: *const u8) -> u32 { core::wasm::i8x16_extract_lane_s::<16>(a) }", "SIMD lane immediate out of range"),
            ("invalid", "pub fn broken( -> u32 {", "ERROR:"),
        )
        for name, source, expected in cases:
            with self.subTest(case=name):
                path = self.work / f"{name}.rt"
                path.write_text(source)
                output = self.work / f"{name}.wasm"
                output.write_bytes(b"previous build")
                result = self.compile(path, output)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertEqual(output.read_bytes(), b"previous build")
                self.assertFalse(output.with_suffix(".wat").exists())

    def test_rejects_invalid_inline_wasm(self):
        source = self.work / "inline.rt"
        source.write_text("pub fn value() -> u32 { core::wasm::bad() }")
        for label, body in (
            ("type_mismatch", "(i32.add (i32.const 1) (f32.const 2))"),
            ("multi_select", "(select (result i32 i32) (i32.const 1) (i32.const 2) (i32.const 3) (i32.const 4) (i32.const 0))"),
        ):
            with self.subTest(case=label):
                manifest = self.work / (label + ".json")
                manifest.write_text(json.dumps({
                    "version": 1,
                    "functions": [{"name": "bad", "params": [], "result": "u32", "body": body}],
                }))
                output = self.work / (label + ".wasm")
                output.write_bytes(b"previous build")
                result = self.compile(source, output, "--intrinsics", str(manifest))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("error:", result.stderr)
                self.assertEqual(output.read_bytes(), b"previous build")
                self.assertFalse(output.with_suffix(".wat").exists())

    def test_requires_explicit_unproved_flag(self):
        result = subprocess.run(
            [sys.executable, str(TOOL / "wasm32.py"), str(TOOL / "examples/app.rt"),
             "-o", str(self.work / "unacknowledged.wasm")], text=True, capture_output=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--unproved", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
