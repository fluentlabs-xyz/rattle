# Main compiler wasm32 tests

Build the main Rattle compiler, then run from `rattle/`. For a quicker baseline build,
`bash tests/wasm32/build_main.sh [existing-compiler]` runs the first two bootstrap
stages; it updates the generated stage folders and writes `build/rattle`. The usual
`bootstrap.sh` additionally checks optimized self-hosting reproducibility.

Run the CLI tests:

```sh
python3 tests/wasm32/test_main.py --compiler build/rattle
```

This invokes the normal CLI, frontend and linked native Wasm backend. It executes
a small app, all 13,265 independently expected scalar cases and every one of the
491 generated typed bindings (982 differential checks) with Node.js. The tests
also check 32-bit pointer layouts, SIMD and GC intrinsics, trap recovery, rejection
of host constant evaluation (including anonymous constant blocks), rejection of
proof verdicts before deleting outputs, and the unchanged x86 default's 64-bit
layout. The core is deliberately minimal; it declares intrinsics and does not
port Rattle's standard library.

Node.js 25.6.1 and the pinned test assembler are required. Set `WASM_ASSEMBLER`
to `build/wasm32/assembler/release/rattle-wasm-assemble`, or put the assembler at
`build/wasm32/rattle-wasm-assemble`. Build it with Cargo using the manifest in
`tools/wasm32/assembler/`.

For an x86-64 Linux Docker compiler with a host-visible bind mount:

```sh
WASM_ASSEMBLER=/absolute/host/path/to/rattle-wasm-assemble \
python3 tests/wasm32/test_main.py \
  --compiler /work/rattle/build/stage2/rattle \
  --runner 'docker exec -w /work/rattle rattle-main-bootstrap' \
  --workspace /absolute/host/path/to/mounted/rattle
```

The compiler and source paths passed through the runner use paths inside the
container; Node and the Python harness run on the host. Temporary source files
are placed under the workspace's ignored `build/wasm32/main-tests/` directory.

The much larger [conformance suite](../../tools/wasm32/README.md#tests-and-coverage)
runs independently with the reference frontend as a test adapter to the same
native Rust library. Its opcode coverage measures the declared Wasm profile,
separately from these main-compiler integration tests.

The `wasm32 conformance` workflow runs native backend coverage on pushes and pull
requests. Its manual `main_compiler` input also enables the slow compiler bootstrap
and this CLI suite, with swap for the reference compiler's memory requirements.
