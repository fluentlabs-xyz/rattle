#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Compile and execute a frozen per-instruction conformance corpus through Rattle."""

import argparse
import concurrent.futures
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

from conformance import parse, render, wrap, module_info
from coverage import reporter, printed_counts, summary, wasmtime_command
from extra_cases import extras

TOOL = Path(__file__).resolve().parent
REPO = TOOL.parents[2]


def command(args, timeout=120):
    result = subprocess.run(list(map(str, args)), text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("{}\n{}{}".format(" ".join(map(str, args)), result.stdout, result.stderr))
    return result.stdout


def integer(text):
    text = text.replace("_", "")
    return int(text, 16 if "0x" in text.lower() else 10)


def float_value(text, width):
    text = text.replace("_", "")
    if "nan" in text:
        return {"nan": "canonical" if text.endswith("canonical") else "arithmetic"}
    if "inf" in text:
        return {"infinity": -1 if text.startswith("-") else 1}
    value = float.fromhex(text) if "0x" in text.lower() else float(text)
    if width == 32:
        value = struct.unpack("<f", struct.pack("<f", value))[0]
    if value == 0 and math.copysign(1, value) < 0:
        return {"negativeZero": True}
    return {"value": value}


def expected(expression):
    kind, *args = expression
    if kind in ("i32.const", "i64.const"):
        bits = 32 if kind.startswith("i32") else 64
        value = integer(args[0]) % (1 << bits)
        if value >= 1 << (bits - 1):
            value -= 1 << bits
        return {"type": "i" + str(bits), "value": str(value) if bits == 64 else value}
    if kind in ("f32.const", "f64.const"):
        return dict(type=kind[:3], **float_value(args[0], int(kind[1:3])))
    if kind == "v128.const":
        shape, *values = args
        width = int(shape[1:].split("x")[0])
        lanes = []
        for value in values:
            if shape.startswith("i"):
                lanes.append({"bits": str(integer(value) % (1 << width))})
            else:
                number = float_value(value, width)
                if "nan" in number:
                    lanes.append(number)
                else:
                    value = -0.0 if number.get("negativeZero") else math.copysign(math.inf, number["infinity"]) if "infinity" in number else number["value"]
                    lanes.append({"bits": str(int.from_bytes(struct.pack("<f" if width == 32 else "<d", value), "little"))})
        return {"type": "v128", "width": width, "lanes": lanes}
    if kind == "ref.null":
        return {"type": "null"}
    if kind == "ref.func":
        return {"type": "function"}
    if kind.startswith("ref."):
        return {"type": "reference"}
    raise ValueError("unsupported Node expectation: " + render(expression))


def execute(index, entry, work, antt, assembler):
    folder = work / str(index)
    folder.mkdir()
    module = parse(entry["module"])[0] if isinstance(entry["module"], str) else entry["module"]
    assertions = [parse(case)[0] if isinstance(case, str) else case for case in entry["assertions"]]
    manifest, source, rewritten = wrap(module, assertions)
    (folder / "intrinsics.json").write_text(json.dumps(manifest))
    (folder / "app.rt").write_text(source)
    command([sys.executable, TOOL / "wasm32.py", "--unproved", "--antt", antt,
             "--assembler", assembler, "--intrinsics", folder / "intrinsics.json",
             folder / "app.rt", "-o", folder / "app.wasm"])
    original_functions = len(module_info(module)[0])
    counts = json.loads(command([assembler, "--inspect", folder / "app.wasm", "--functions", original_functions]))
    engine = entry.get("engine", "node" if any(op in counts for op in ("TryTable", "Throw", "ThrowRef")) else "wasmtime")
    if engine == "node":
        expectations = [{"kind": case[0], "expected": [expected(value) for value in case[2:]] if case[0] == "assert_return" else []} for case in assertions]
        (folder / "expected.json").write_text(json.dumps(expectations))
        command(["node", TOOL / "test_instruction_results.mjs", folder / "app.wasm", folder / "expected.json"])
    else:
        binary = "".join("\\{:02x}".format(byte) for byte in (folder / "app.wasm").read_bytes())
        (folder / "app.wast").write_text('(module binary "' + binary + '")\n' + "\n".join(map(render, rewritten)))
        command(wasmtime_command(folder / "app.wast"))
    command([assembler, "--instrument", folder / "app.wasm", "--functions", original_functions, "-o", folder / "instrumented.wasm"])
    if engine == "node":
        command(["node", TOOL / "test_instruction_results.mjs", folder / "instrumented.wasm", folder / "expected.json", folder / "coverage.json"])
        executed = json.loads((folder / "coverage.json").read_text())
    else:
        binary = "".join("\\{:02x}".format(byte) for byte in (folder / "instrumented.wasm").read_bytes())
        (folder / "instrumented.wast").write_text('(module binary "' + binary + '")\n' + "\n".join(map(render, rewritten)) + reporter(sorted(counts)))
        executed = printed_counts(command(wasmtime_command(folder / "instrumented.wast")), sorted(counts))
    return {"name": entry["name"], "engine": engine, "cases": len(assertions), "instructions": sorted(counts), "executed": executed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--antt", default=os.environ.get("ANTT", str(REPO / "antt/target/release/antt")))
    parser.add_argument("--assembler", default=os.environ.get("WASM_ASSEMBLER", str(REPO / "rattle/build/wasm32/rattle-wasm-assemble")))
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    for executable in (args.antt, args.assembler, "node", os.environ.get("WASMTIME", "wasmtime")):
        if not shutil.which(executable):
            parser.error("missing test prerequisite: " + executable)
    profile = json.loads((TOOL / "instruction_profile.json").read_text())
    corpus = json.loads((TOOL / "instruction_cases.json").read_text())
    entries = corpus["entries"] + list(extras(TOOL))
    results, failures = [], []
    with tempfile.TemporaryDirectory(prefix="rattle-wasm-instructions-") as temporary:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(execute, i, entry, Path(temporary), args.antt, args.assembler): entry for i, entry in enumerate(entries)}
            for future in concurrent.futures.as_completed(futures):
                entry = futures[future]
                try:
                    results.append(future.result())
                except Exception as error:
                    failures.append({"name": entry["name"], "error": str(error)})
                    print("FAIL {}: {}".format(entry["name"], error), file=sys.stderr)
    covered = set().union(*(set(result["instructions"]) for result in results))
    missing = [row for row in profile["instructions"] if row["variant"] not in covered]
    report = {"profile": profile["profile"], "spec_revision": corpus["revision"],
              "instruction_count": len(profile["instructions"]), "covered": len(profile["instructions"]) - len(missing),
              "scenarios": sum(result["cases"] for result in results), "modules": sorted(results, key=lambda x: x["name"]),
              "missing": missing, "failures": failures}
    report["coverage"] = summary(profile, results)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    print("{covered}/{instruction_count} instructions; {scenarios} scenarios; {failures} failing modules".format(**dict(report, failures=len(failures))))
    print("{executed}/{total} opcodes executed in original fixture functions".format(total=len(profile["instructions"]), **report["coverage"]))
    if missing:
        print("Missing: " + ", ".join(row["variant"] for row in missing), file=sys.stderr)
    if report["coverage"]["missing_execution"]:
        print("Not executed: " + ", ".join(row["variant"] for row in report["coverage"]["missing_execution"]), file=sys.stderr)
    return int(bool(failures or missing or report["coverage"]["missing_execution"]))


if __name__ == "__main__":
    sys.exit(main())
