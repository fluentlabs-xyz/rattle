#!/usr/bin/env python3
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0
"""Pinned official WebAssembly scripts executed through the Rattle backend without sampling."""

import argparse
import concurrent.futures
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

from conformance import nullable, parse, render
from coverage import wasmtime_command
from intrinsics import Intrinsics
from wasm32 import assemble, emit_module, frontend

TOOL = Path(__file__).resolve().parent
REPO = TOOL.parents[2]
REVISION = "7296ef2a49f97948933a429d754ef3beb4a132ac"
ARCHIVE_SHA256 = "b7704d504409424d4e73153bc9fcf6253f0a7230f7a2a63bf5b22ce0e54cb05d"
URL = "https://codeload.github.com/WebAssembly/spec/tar.gz/" + REVISION


def command(args, timeout=120):
    p = subprocess.run(list(map(str, args)), text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(p.stdout + p.stderr)
    return p.stdout


def fetch(destination):
    """Fetch only the locked revision, verify bytes, extract regular core-test files."""
    with tempfile.TemporaryDirectory(prefix="rattle-spec-download-") as temporary:
        archive = Path(temporary) / "spec.tar.gz"
        with urllib.request.urlopen(URL, timeout=120) as response:
            archive.write_bytes(response.read())
        if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
            raise ValueError("official suite archive checksum mismatch")
        destination.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as source:
            prefix = "spec-" + REVISION + "/test/core/"
            for member in source:
                if member.isfile() and member.name.startswith(prefix):
                    relative = Path(member.name[len(prefix):])
                    if relative.is_absolute() or ".." in relative.parts:
                        raise ValueError("unsafe suite archive member")
                    path = destination / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(source.extractfile(member).read())
        (destination / ".rattle-suite-revision").write_text(REVISION + "\n")
    return destination


def quoted(token):
    """Decode WAT bytes for export/identifier equality, independently of escape spelling."""
    text = token[1:-1]
    result = bytearray()
    i = 0
    while i < len(text):
        if text[i] != "\\":
            result.extend(text[i].encode("utf-8"))
            i += 1
        elif text.startswith("\\u{", i):
            end = text.index("}", i + 3)
            result.extend(chr(int(text[i + 3:end].replace("_", ""), 16)).encode("utf-8"))
            i = end + 1
        elif text[i + 1] in 'nt r\\\"\''.replace(" ", ""):
            result.extend({"n": b"\n", "t": b"\t", "r": b"\r", "\\": b"\\", '"': b'"', "'": b"'"}[text[i + 1]])
            i += 2
        else:
            result.append(int(text[i + 1:i + 3], 16))
            i += 3
    return bytes(result)


def without_annotations(node):
    if not isinstance(node, list): return node
    return [without_annotations(child) for child in node
            if not (isinstance(child, list) and child and isinstance(child[0], str) and child[0].startswith("@"))]


def stored_read(name, ty):
    read = "(global.get {})".format(name)
    if isinstance(ty, list) and ty[0] == "ref" and ty[1] != "null":
        return "(ref.as_non_null {})".format(read)
    return read


def wrap_module(module, actions, signatures):
    functions, exports = signatures
    declarations = [render(field) for field in module[1:] if isinstance(field, list)]
    dispatch = []
    for case, action in enumerate(actions):
        offset = 2 if action[1].startswith("$") else 1
        export = action[offset]
        function_id = exports[quoted(export)]
        params, results = functions[function_id]
        argument_names, result_names = [], []
        for kind, types, names in (("arg", params, argument_names), ("result", results, result_names)):
            for slot, ty in enumerate(types):
                name = "$__spec_{}_{}_{}".format(kind, case, slot)
                storage, initial = nullable(ty)
                declarations.append("(global {} (mut {}) {})".format(name, render(storage), render(initial)))
                names.append(name)
        call = "(call {} {})".format(function_id, " ".join(stored_read(name, ty) for name, ty in zip(argument_names, params)))
        stores = " ".join("(global.set {})".format(name) for name in reversed(result_names))
        dispatch.append("(if (i32.eq (local.get $a0) (i32.const {})) (then {} {} (return (i32.const 0))))".format(case, call, stores))
        wrapper_name = '"__rattle_spec_case_{}"'.format(case)
        parameters = " ".join("(param $p{} {})".format(i, render(ty)) for i, ty in enumerate(params))
        result_types = "" if not results else "(result {})".format(" ".join(map(render, results)))
        save = " ".join("(global.set {} (local.get $p{}))".format(name, i) for i, name in enumerate(argument_names))
        reads = " ".join(stored_read(name, ty) for name, ty in zip(result_names, results))
        declarations.append("(func (export {}) {} {} {} (drop (call $export___rattle_probe (i32.const {}))) {})".format(wrapper_name, parameters, result_types, save, case, reads))
        # Preserve every upstream argument and expected result, including host refs and v128.
        action[offset] = wrapper_name
    return {"version": 1, "builtins": False, "declarations": declarations,
            "functions": [{"name": "dispatch", "params": ["u32"], "result": "u32", "body": "\n".join(dispatch) + "\nunreachable"}]}, len(functions)


def transform(commands, mir, folder, assembler):
    current, named, modules = None, {}, []
    engine_only = []
    for index, node in enumerate(commands):
        if not isinstance(node, list) or not node: continue
        if node[0] == "module":
            name = node[1] if len(node) > 1 and isinstance(node[1], str) and node[1].startswith("$") else None
            other = [v for v in node[1:] if isinstance(v, str) and v != name]
            if other:
                current = None
                if name: named[name] = None
                engine_only.append({"directive": index, "kind": "module", "reason": "quoted/binary/module-definition syntax"})
                continue
            current = {"index": index, "node": node, "name": name, "actions": []}
            modules.append(current)
            if name: named[name] = current
        else:
            action = node[1] if node[0].startswith("assert_") and len(node) > 1 and isinstance(node[1], list) else node
            if action and action[0] == "invoke":
                target = named.get(action[1]) if action[1].startswith("$") else current
                if target is not None: target["actions"].append(action)
                else: engine_only.append({"directive": index, "kind": "invoke", "reason": "binary or non-instantiated module"})
            elif node[0] in ("assert_invalid", "assert_malformed", "assert_unlinkable", "assert_trap") and action and action[0] == "module":
                engine_only.append({"directive": index, "kind": node[0], "reason": "parser/validator/instantiation assertion"})
    opcode_counts = {}
    invocations = 0
    for number, item in enumerate(modules):
        wat = folder / (str(number) + ".wat")
        binary = wat.with_suffix(".wasm")
        wat.write_text(render(item["node"]))
        metadata = json.loads(command([assembler, "--describe", wat]))
        functions = [([parse(ty)[0] for ty in params], [parse(ty)[0] for ty in results]) for params, results in metadata["functions"]]
        exports = {name.encode("utf-8"): index for name, index in metadata["exports"].items()}
        manifest, original_functions = wrap_module(item["node"], item["actions"], (functions, exports))
        wat.write_text(emit_module(mir, Intrinsics(TOOL, manifest)))
        assemble(wat, binary, TOOL, assembler)
        counts = json.loads(command([assembler, "--inspect", binary, "--functions", original_functions]))
        for op, count in counts.items(): opcode_counts[op] = opcode_counts.get(op, 0) + count
        encoded = "".join("\\{:02x}".format(byte) for byte in binary.read_bytes())
        commands[item["index"]] = ["module", *([item["name"]] if item["name"] else []), "binary", '"' + encoded + '"']
        invocations += len(item["actions"])
    return {"modules": len(modules), "invocations": invocations, "instructions": sorted(opcode_counts), "engine_only": engine_only}


def run_file(index, path, root, work, mir, assembler):
    folder = work / str(index)
    folder.mkdir()
    name = str(path.relative_to(root))
    # Run unchanged upstream first. Diagnostics wording varies; rejection itself remains mandatory.
    command(wasmtime_command(path, ignore_messages=True))
    commands = without_annotations(parse(path.read_text()))
    rewritten = copy.deepcopy(commands)
    info = transform(rewritten, mir, folder, assembler)
    output = folder / "script.wast"
    output.write_text("\n".join(map(render, rewritten)))
    command(wasmtime_command(output, ignore_messages=True))
    return dict(info, name=name, directives=len(commands))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec-root", type=Path, help="test/core directory from the locked revision")
    parser.add_argument("--fetch", type=Path, help="download the checksum-verified suite into this directory")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--filter", default="*.wast", help="glob relative to test/core (default: every script)")
    parser.add_argument("--antt", default=os.environ.get("ANTT", str(REPO / "antt/target/release/antt")))
    parser.add_argument("--assembler", default=os.environ.get("WASM_ASSEMBLER", str(REPO / "rattle/build/wasm32/rattle-wasm-assemble")))
    args = parser.parse_args()
    if args.jobs < 1: parser.error("--jobs must be positive")
    root = fetch(args.fetch) if args.fetch else args.spec_root
    if not root or not root.is_dir(): parser.error("provide --spec-root or --fetch")
    marker = root / ".rattle-suite-revision"
    if marker.is_file():
        if marker.read_text().strip() != REVISION: parser.error("suite revision mismatch")
    else:
        revision = command(["git", "-C", root, "rev-parse", "HEAD"]).strip()
        if revision != REVISION: parser.error("suite checkout must match " + REVISION)
    for executable in (args.antt, args.assembler, os.environ.get("WASMTIME", "wasmtime")):
        if not shutil.which(executable): parser.error("missing prerequisite: " + executable)
    lock = json.loads((TOOL / "suite.lock.json").read_text())
    actual = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() for path in root.rglob("*.wast")}
    if actual != lock["files"]: parser.error("suite files differ from the locked upstream hashes")
    paths = sorted(root / name for name in actual if Path(name).match(args.filter))
    if not paths: parser.error("no test scripts matched")
    results, failures = [], []
    with tempfile.TemporaryDirectory(prefix="rattle-full-spec-") as temporary:
        work = Path(temporary)
        source = work / "probe.rt"
        source.write_text("pub fn __rattle_probe(case: u32) -> u32 { core::wasm::dispatch(case) }")
        manifest = {"version": 1, "builtins": False, "functions": [{"name": "dispatch", "params": ["u32"], "result": "u32", "body": "unreachable"}]}
        # All modules use exactly this Rattle source and signature; check its frontend once.
        mir = frontend(source, args.antt, TOOL, Intrinsics(TOOL, manifest))
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(run_file, i, path, root, work, mir, args.assembler): path for i, path in enumerate(paths)}
            for future in concurrent.futures.as_completed(futures):
                name = str(futures[future].relative_to(root))
                try:
                    results.append(future.result())
                    print("PASS " + name, flush=True)
                except Exception as error:
                    failures.append({"name": name, "error": str(error)})
                    print("FAIL {}: {}".format(name, error), file=sys.stderr, flush=True)
    report = {"revision": REVISION, "archive_sha256": ARCHIVE_SHA256,
              "engine": command([os.environ.get("WASMTIME", "wasmtime"), "--version"]).strip(),
              "scripts": len(paths), "passed": len(results), "failures": failures,
              "backend_modules": sum(row["modules"] for row in results),
              "verified_source_files": len(actual),
              "backend_invocations": sum(row["invocations"] for row in results),
              "results": sorted(results, key=lambda x: x["name"])}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    print("{passed}/{scripts} scripts; {backend_modules} backend modules; {backend_invocations} backend invocations; {failures} failures".format(**dict(report, failures=len(failures))))
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
