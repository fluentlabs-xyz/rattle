#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Regressions for suite parsing, signature resolution and truthful opcode coverage."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from conformance import nullable, parse, render
from coverage import summary
from spec_suite import quoted, without_annotations

TOOL = Path(__file__).resolve().parent
ASSEMBLER = os.environ.get("WASM_ASSEMBLER", str(TOOL.parents[1] / "build/wasm32/rattle-wasm-assemble"))


class HarnessTests(unittest.TestCase):
    def test_adjacent_comments_and_quoted_identifiers(self):
        text = '(module;; line\n(func $"hello world" (; outer (; nested ;) ;) (nop)))'
        self.assertEqual(parse(text), [["module", ["func", '$"hello world"', ["nop"]]]])
        self.assertEqual(parse(render(parse(text)[0])), parse(text))

    def test_literal_names_compare_by_bytes(self):
        self.assertEqual(quoted('"A\\42"'), quoted('"\\u{41}B"'))
        self.assertEqual(quoted('"\u202e"'), quoted('"\\e2\\80\\ae"'))
        self.assertIn('\\e2\\80\\ae', render('"\u202e"'))

    def test_annotations_and_bottom_references(self):
        self.assertEqual(without_annotations(parse('(module (@a (x)) (func (@b) nop))')), [["module", ["func", "nop"]]])
        self.assertEqual(nullable("nullref"), ("nullref", ["ref.null", "none"]))
        self.assertEqual(nullable("nullfuncref"), ("nullfuncref", ["ref.null", "nofunc"]))

    def test_static_presence_cannot_pass_execution_gate(self):
        profile = {"instructions": [{"variant": "Nop", "feature": "mvp"}, {"variant": "F64Sqrt", "feature": "mvp"}]}
        result = summary(profile, [{"name": "dead code", "instructions": ["Nop", "F64Sqrt"], "executed": {"Nop": 1, "F64Sqrt": 0}}])
        self.assertEqual(result["present"], 2)
        self.assertEqual(result["executed"], 1)
        self.assertEqual(result["missing_execution"][0]["variant"], "F64Sqrt")

    def test_binary_signatures_include_implicit_types(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "types.wat"
            path.write_text('(module (func (result f64) (f64.const 0)) (func (param i32)) (type $t (func (param i32))) (func (export "implicit") (type 1) (f64.const 0)))')
            info = json.loads(subprocess.check_output([ASSEMBLER, "--describe", str(path)], text=True))
            self.assertEqual(info["functions"][2], [[], ["f64"]])
            self.assertEqual(info["exports"]["implicit"], 2)
            path.write_text('(module (type $a (array i32)) (func (export "reference") (result (ref $a)) (array.new $a (i32.const 42) (i32.const 1))))')
            info = json.loads(subprocess.check_output([ASSEMBLER, "--describe", str(path)], text=True))
            self.assertEqual(info["functions"][0], [[], ["(ref 0)"]])

    def test_counters_exclude_dead_code_and_generated_helpers(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            wat, wasm, instrumented = (work / name for name in ("app.wat", "app.wasm", "instrumented.wasm"))
            wat.write_text('''(module
              (global (mut i32) (i32.const 0))
              (func (export "branch") (param i32) (result i32)
                (if (result i32) (local.get 0) (then (i32.const 1)) (else (i32.const 2))))
              (func (export "trap") (result i32) (i32.div_s (i32.const 1) (i32.const 0)))
              (func (result f64) (f64.sqrt (f64.const 4)))
              (func (export "helper") (result i64) (i64.mul (i64.const 3) (i64.const 4))))''')
            subprocess.run([ASSEMBLER, str(wat), "-o", str(wasm)], check=True)
            subprocess.run([ASSEMBLER, "--instrument", str(wasm), "--functions", "3", "-o", str(instrumented)], check=True)
            script = '''const fs = require('node:fs'), a = require('node:assert/strict');
              const e = new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(process.argv[1]))).exports;
              a.equal(e.branch(0), 2); a.equal(e.__rattle_cov_Else.value, 1n);
              a.equal(e.branch(1), 1); a.equal(e.__rattle_cov_Else.value, 1n);
              a.throws(() => e.trap(), WebAssembly.RuntimeError);
              a.equal(e.__rattle_cov_I32DivS.value, 1n);
              a.equal(e.__rattle_cov_F64Sqrt.value, 0n);
              a.equal(e.helper(), 12n); a.equal(e.__rattle_cov_I64Mul, undefined);
              a.equal(e.__rattle_cov_I64Add, undefined);'''
            subprocess.run(["node", "-e", script, str(instrumented)], check=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
