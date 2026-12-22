#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Exercise the normal Rattle CLI, frontend and linked native wasm32 backend."""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", default="build/rattle")
    parser.add_argument("--runner", default="", help="compiler command prefix, e.g. docker exec -w /work/rattle NAME")
    parser.add_argument("--workspace", type=Path, default=ROOT)
    args = parser.parse_args()
    root = args.workspace.resolve()
    tool = root / "tools/wasm32"
    outputs = root / "build/wasm32/main-tests"
    outputs.mkdir(parents=True, exist_ok=True)
    runner = shlex.split(args.runner)
    command = runner + [args.compiler]

    def invoke(arguments, success=True):
        process = subprocess.run(command + arguments, cwd=root, text=True, capture_output=True, timeout=900)
        assert (process.returncode == 0) == success, (process.returncode, process.stdout, process.stderr)
        return process

    with tempfile.TemporaryDirectory(dir=outputs) as temporary:
        work = Path(temporary)

        def relative(path):
            return str(path.relative_to(root))

        def compile(source, output, *, core="tests/wasm32/core.rt", manifest=None, wat=None, success=True):
            arguments = ["build", "--unproved", "--target", "wasm32-unknown-unknown",
                         "--crate-name", "app", "--output", relative(output), "--library-crates", "core",
                         "core=" + core, "app=" + source + ",core"]
            if manifest:
                arguments += ["--wasm-intrinsics", manifest]
            if wat:
                arguments += ["--wasm-wat", relative(wat)]
            return invoke(arguments, success)

        binary = work / "app.wasm"
        compile("tests/wasm32/app.rt", binary, manifest="tests/wasm32/intrinsics.json", wat=work / "app.wat")
        subprocess.run(["node", str(root / "tests/wasm32/test_main.mjs"), str(binary)], check=True)
        assert (work / "app.wat").read_text().startswith("(module")

        # Run independent scalar expectations through the real frontend and serializer.
        sys.path.insert(0, str(tool))
        import test_scalars
        source = work / "app.rt"
        scalar_source, cases = test_scalars.generate()
        source.write_text('#![targets("wasm32")]\n' + scalar_source + '\npub fn main() -> u8 { 42 }')
        compile(relative(source), work / "scalars.wasm")
        (work / "cases.json").write_text(json.dumps(cases))
        subprocess.run(["node", str(tool / "test_scalar_results.mjs"), str(work / "scalars.wasm"),
                        str(work / "cases.json")], check=True)

        # Every generated typed opcode declaration must survive the normal frontend.
        import test_bindings
        from intrinsics import Intrinsics
        from wasm32 import assemble
        bindings, checks, oracle = test_bindings.generate()
        core = work / "core.rt"
        core.write_text((root / "tests/wasm32/core.rt").read_text().split("pub mod wasm {")[0]
                        + Intrinsics(tool).core())
        source.write_text('#![targets("wasm32")]\n' + "\n".join(bindings) + '\npub fn main() -> u8 { 42 }')
        (work / "bindings.json").write_text(json.dumps(checks))
        manifest = work / "bindings-manifest.json"
        manifest.write_text(json.dumps({"version": 1, "declarations": ['(data "\\01\\02\\03\\04")']}))
        compile(relative(source), work / "bindings.wasm", core=relative(core), manifest=relative(manifest))
        (work / "oracle.wat").write_text('(module (memory (export "memory") 1 256 shared) '
                                        '(data "\\01\\02\\03\\04")\n' + "\n".join(oracle) + ")")
        assemble(work / "oracle.wat", work / "oracle.wasm", tool, os.environ.get("WASM_ASSEMBLER"))
        subprocess.run(["node", str(tool / "test_binding_results.mjs"), str(work / "bindings.wasm"),
                        str(work / "bindings.json"), str(work / "oracle.wasm")], check=True)

        # Target validation must reject a proof verdict before deleting any old output.
        previous = work / "previous.wasm"
        previous.write_bytes(b"previous")
        process = invoke(["verdict", "--target", "wasm32", "--crate-name", "app", "--output", relative(previous)], False)
        assert "wasm32" in process.stderr and previous.read_bytes() == b"previous", process.stderr

        # Native resource/optimization settings cannot silently change a Wasm build.
        for options in [["-O3"], ["--incremental"], ["--fuel", "1"],
                        ["--stack-size", "33554432"], ["--foreign-stack", "33554432"]]:
            process = invoke(["build", "--unproved", "--target", "wasm32", "--crate-name", "app",
                              "--output", relative(previous)] + options, False)
            assert "wasm32" in process.stderr and previous.read_bytes() == b"previous", process.stderr
        process = invoke(["build", "--unproved", "--target", "wasm32", "--crate-name", "app",
                          "--output", relative(previous), "--wasm-wat", relative(previous)], False)
        assert "both outputs" in process.stderr and previous.read_bytes() == b"previous", process.stderr

        # Check word literals against wasm32 bounds, including values accepted by the host frontend.
        for ty, value in [("isize", "2147483648"), ("isize", "-2147483649"), ("usize", "4294967296")]:
            source.write_text('#![targets("wasm32")]\npub fn bad_word() -> ' + ty + ' { '
                              + value + ty + ' }\npub fn main() -> u8 { 42 }')
            process = compile(relative(source), work / "wide-word.wasm", success=False)
            assert "wasm32" in process.stderr, process.stderr
            source.write_text('#![targets("wasm32")]\npub fn bad_pattern(value: ' + ty + ') -> u32 { match value { '
                              + value + ' => 1, _ => 0 } }\npub fn main() -> u8 { 42 }')
            process = compile(relative(source), work / "wide-pattern.wasm", success=False)
            assert "wasm32" in process.stderr and not (work / "wide-pattern.wasm").exists(), process.stderr

        # Invalid inline code must fail through the linked backend before producing bytes.
        source.write_text('#![targets("wasm32")]\npub fn main() -> u8 { 42 }')
        manifest.write_text(json.dumps({"version": 1, "functions": [
            {"name": "bad", "result": "u32", "body": "(f64.const 42)"}]}))
        process = compile(relative(source), work / "invalid.wasm", manifest=relative(manifest), success=False)
        assert "invalid" in process.stderr and not (work / "invalid.wasm").exists(), process.stderr

        # No host-sized compile-time result may leak into wasm32, including const blocks.
        for body in ["const N: usize = core::mem::size_of::<usize>(); pub fn main() -> u8 { N as u8 }",
                     "pub fn main() -> u8 { const { core::mem::size_of::<usize>() as u8 } }"]:
            source.write_text('#![targets("wasm32")]\n' + body)
            process = compile(relative(source), work / "constant.wasm", success=False)
            assert "target-aware evaluator" in process.stderr, process.stderr

        # The default x86 target still has 64-bit words and produces a Linux executable.
        x86 = work / "x86"
        invoke(["build", "--unproved", "--crate-name", "app", "--output", relative(x86),
                "--library-crates", "core", "core=tests/wasm32/core.rt", "app=tests/wasm32/x86.rt,core"])
        result = subprocess.run(runner + [relative(x86)], cwd=root)
        assert result.returncode == 8, result.returncode
    print("Main compiler target, scalar suite, typed bindings, word sizes and rejection tests passed")


if __name__ == "__main__":
    main()
