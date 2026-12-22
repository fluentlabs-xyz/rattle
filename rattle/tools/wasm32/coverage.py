# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Execution counters confined to original fixture functions, excluding generated helpers."""

import functools
import os
import re
import subprocess


@functools.lru_cache(maxsize=None)
def wasmtime_options(executable):
    help_text = subprocess.run([executable, "wast", "-W", "help"], capture_output=True, text=True, check=True).stdout
    options = ["-W", "all-proposals=y"]
    # Current aarch64 builds advertise stack switching without compiler support.
    if "stack-switching" in help_text:
        options += ["-W", "stack-switching=n"]
    return options


def wasmtime_command(script, ignore_messages=False):
    executable = os.environ.get("WASMTIME", "wasmtime")
    return [executable, "wast", *wasmtime_options(executable), *(["--ignore-error-messages"] if ignore_messages else []), str(script)]


def reporter(opcodes, registration="__rattle_under_test"):
    fields = ['(import "spectest" "print_i64" (func $print (param i64)))']
    for i, opcode in enumerate(opcodes):
        fields.append('(import "{}" "__rattle_cov_{}" (global $c{} (mut i64)))'.format(registration, opcode, i))
    fields.append('(func (export "report") ' + " ".join('(call $print (global.get $c{}))'.format(i) for i in range(len(opcodes))) + ')')
    return '\n(register "{}")\n(module {})\n(invoke "report")\n'.format(registration, "\n".join(fields))


def printed_counts(stdout, opcodes):
    values = re.findall(r"^(-?\d+): i64$", stdout, re.MULTILINE)
    if len(values) < len(opcodes):
        raise ValueError("missing execution counters in Wasmtime output")
    return dict(zip(opcodes, map(int, values[-len(opcodes):]))) if opcodes else {}


def summary(profile, modules):
    inventory = {row["variant"]: row for row in profile["instructions"]}
    static, dynamic = set(), set()
    details = []
    for variant, row in inventory.items():
        present = [m["name"] for m in modules if variant in m["instructions"]]
        reached = [m["name"] for m in modules if m.get("executed", {}).get(variant, 0) > 0]
        executions = sum(m.get("executed", {}).get(variant, 0) for m in modules)
        if present: static.add(variant)
        if reached: dynamic.add(variant)
        details.append(dict(row, present_in=present, executed_in=reached, executions=executions))
    features = {}
    for variant, row in inventory.items():
        group = features.setdefault(row["feature"], {"total": 0, "present": 0, "executed": 0})
        group["total"] += 1
        group["present"] += variant in static
        group["executed"] += variant in dynamic
    return {"present": len(static), "executed": len(dynamic), "features": features,
            "opcodes": details, "missing_execution": [inventory[v] for v in inventory if v not in dynamic]}


def markdown(report):
    coverage = report["coverage"]
    lines = ["# Wasm opcode coverage", "", report["profile"], "",
             "{} / {} opcodes reached across {} passing scenarios. {} failing modules.".format(coverage["executed"], report["instruction_count"], report["scenarios"], len(report["failures"])), "",
             "| Feature | Present | Executed | Total |", "| --- | ---: | ---: | ---: |"]
    for feature, counts in sorted(coverage["features"].items()):
        lines.append("| {} | {} | {} | {} |".format(feature, counts["present"], counts["executed"], counts["total"]))
    lines += ["", "Counters cover original fixture functions. Generated helpers and counter instructions are excluded.",
              "Reachability includes operations that trap; it does not imply exhaustive operand or branch coverage.", ""]
    return "\n".join(lines)
