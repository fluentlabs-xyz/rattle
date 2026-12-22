#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Run every wasm32 validation layer and retain machine-readable reports and logs."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from coverage import markdown

TOOL = Path(__file__).resolve().parent
REPO = TOOL.parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--spec-root", type=Path)
    source.add_argument("--fetch", type=Path)
    parser.add_argument("--report-dir", type=Path, default=REPO / "rattle/build/wasm32/reports")
    args = parser.parse_args()
    args.report_dir.mkdir(parents=True, exist_ok=True)
    for name in ("summary.json", "opcode-coverage.json", "opcode-coverage.md", "spec-suite.json"):
        previous = args.report_dir / name
        if previous.is_file(): previous.unlink()
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    environment.setdefault("ANTT", str(REPO / "antt/target/release/antt"))
    environment.setdefault("WASM_ASSEMBLER", str(REPO / "rattle/build/wasm32/rattle-wasm-assemble"))
    local_runtime = REPO / "rattle/build/wasm32/wasmtime"
    if local_runtime.is_file(): environment.setdefault("WASMTIME", str(local_runtime))
    suites = [(name, []) for name in ("test_harness", "test_wasm32", "test_scalars", "test_bindings")]
    suites += [("test_instructions", ["--report", str(args.report_dir / "opcode-coverage.json")]),
               ("spec_suite", ["--spec-root" if args.spec_root else "--fetch", str(args.spec_root or args.fetch), "--report", str(args.report_dir / "spec-suite.json")])]
    results = []
    for name, options in suites:
        command = [sys.executable, str(TOOL / (name + ".py")), *options]
        print("Running " + name, flush=True)
        start = time.monotonic()
        with (args.report_dir / (name + ".log")).open("w") as log:
            status = subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT).returncode
        results.append({"suite": name, "command": command, "exit_code": status, "seconds": round(time.monotonic() - start, 2)})
        print("{} {} ({:.2f}s)".format("PASS" if status == 0 else "FAIL", name, results[-1]["seconds"]), flush=True)
        if status:
            print((args.report_dir / (name + ".log")).read_text()[-12000:], file=sys.stderr)
    versions = {}
    for name, executable in (("node", "node"), ("wasmtime", environment.get("WASMTIME", "wasmtime")), ("python", sys.executable)):
        versions[name] = subprocess.check_output([executable, "--version"], text=True).strip()
    report = {"frontend": "reference", "backend": "native" if environment.get("RATTLE_WASM32_NATIVE") else "reference-python", "passed": all(row["exit_code"] == 0 for row in results), "versions": versions, "suites": results}
    coverage_path = args.report_dir / "opcode-coverage.json"
    if coverage_path.exists():
        opcodes = json.loads(coverage_path.read_text())
        report["opcodes"] = {"total": opcodes["instruction_count"], "present": opcodes["coverage"]["present"], "executed": opcodes["coverage"]["executed"], "scenarios": opcodes["scenarios"]}
        (args.report_dir / "opcode-coverage.md").write_text(markdown(opcodes))
    spec_path = args.report_dir / "spec-suite.json"
    if spec_path.exists():
        spec = json.loads(spec_path.read_text())
        report["official_suite"] = {key: spec[key] for key in ("revision", "scripts", "passed", "backend_modules", "backend_invocations")}
        report["official_suite"]["engine_only_directives"] = sum(len(row["engine_only"]) for row in spec["results"])
    (args.report_dir / "summary.json").write_text(json.dumps(report, indent=2) + "\n")
    return int(not report["passed"])


if __name__ == "__main__":
    sys.exit(main())
