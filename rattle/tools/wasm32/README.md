# Wasm32 conformance and reference tooling

The [experimental wasm32 backend](../../compiler/backend/wasm32/README.md) is
linked into the main compiler. This directory provides its conformance suite and the
original reference frontend/code generator used as a comparison tool. The tested instruction profile is **WebAssembly Core 3.0, threads and wide
arithmetic**, with 568 valid binary instruction variants. Experimental proposals outside
that profile are not part of the coverage claim.

There are three ways to express operations:

1. Ordinary Rattle scalar code lowers through MIR: signed/unsigned integers through 64 bits,
   `usize`/`isize`, `f32`/`f64`, arithmetic, casts, stack storage, branches, loops, recursion,
   direct calls and function pointers. Pointers and `usize` remain 32-bit.
2. `core::wasm::*` exposes typed, exact Wasm opcode intrinsics for scalar numerics, SIMD,
   memory operations and atomics. These have Wasm semantics, including wrapping arithmetic
   and IEEE NaNs, and bypass Rattle's stricter arithmetic rules.
3. Inline Wasm function manifests expose the full instruction profile, including operations
   without a Rattle MIR equivalent: GC objects and references, typed tables, exceptions, tail
   calls, multi-value control flow, memory64 and multi-memory. Their function bodies and
   module declarations are WAT, assembled and type validated by pinned `wat`/`wasmparser`.

The third route is explicit inline assembly. Full opcode availability does **not** mean all
Rattle language/library features are ported or that all opcodes have direct MIR equivalents.
Use `build/rattle build --unproved --target wasm32-unknown-unknown` for normal compilation;
see the backend link above for complete commands. Python commands below exercise the
reference frontend for tests. Neither program contracts nor backend correctness are proved
for this target. The reference frontend
[does not check contracts, borrows or moves](../../reference/README.md#what-it-doesnt-check).

## Build the reference test adapter

Prerequisites: Rust/Cargo, Python 3.7+, Node.js 25.6.1 and Wasmtime 52.0.0 (the pinned CI versions). Full conformance
tests require both engines because their supported features differ. From the repository root:

```sh
cargo build --manifest-path antt/Cargo.toml --release -p antt --locked \
  --config profile.release.lto=false --config profile.release.codegen-units=16
export ANTT="$PWD/antt/target/release/antt"

cargo build --manifest-path rattle/tools/wasm32/assembler/Cargo.toml --release --locked \
  --target-dir rattle/build/wasm32/assembler
export WASM_ASSEMBLER="$PWD/rattle/build/wasm32/assembler/release/rattle-wasm-assemble"
cargo build --manifest-path rattle/compiler/backend/wasm32/native/Cargo.toml --release --locked \
  --target-dir rattle/build/wasm32/native
export RATTLE_WASM32_NATIVE="$PWD/rattle/build/wasm32/native/release/rattle-wasm32"

python3 rattle/tools/wasm32/wasm32.py --unproved \
  rattle/tools/wasm32/examples/app.rt -o rattle/build/wasm32/app.wasm
node rattle/tools/wasm32/test_app.mjs rattle/build/wasm32/app.wasm
wasmtime run --invoke main rattle/build/wasm32/app.wasm
# 42

python3 rattle/tools/wasm32/wasm32.py --unproved \
  --intrinsics rattle/tools/wasm32/examples/instructions.json \
  rattle/tools/wasm32/examples/instructions.rt -o rattle/build/wasm32/instructions.wasm
wasmtime run --invoke gc_answer rattle/build/wasm32/instructions.wasm
# 42
```

If a local Cargo wrapper prevents a build, prefix its command with `env RUSTC_WRAPPER=`.
`--antt PATH` and `--assembler PATH` override the environment. The compiler also detects
`rattle/build/wasm32/rattle-wasm-assemble`, and can fall back to installed `wasm-tools` or WABT
for features those versions support. The pinned assembler is required for the full profile.
It validates modules before writing output; there is no unchecked-assembly option.

Each binary has `.wat` and `.mir.json` siblings for inspection. Keep generated outputs in
`rattle/build/`, which Git ignores.

## Intrinsic ABI

Opcode names replace dots with underscores: `core::wasm::i32_add`, `f64_sqrt`,
`i32_atomic_rmw_add`, `memory_grow`, and so on. Wasm `i32`/`i64` stack operands use Rattle
`u32`/`u64` bit patterns; floating operands use `f32`/`f64`. Comparison results are `u32`.
SIMD values use pointers to 16-byte buffers. A vector result adds an output pointer first:

```rattle
pub fn add_vectors(output: *mut u8, a: *const u8, b: *const u8) {
    core::wasm::i8x16_add(output, a, b)
}

pub fn lane(a: *const u8) -> u32 {
    core::wasm::i8x16_extract_lane_s::<3>(a)
}
```

Lane/shuffle indices and constant words are const generic arguments, checked by the backend.
`i64_const` and `f64_const` take low/high 32-bit words. `v128_const` takes four 32-bit words;
`i8x16_shuffle` takes sixteen lane indices. Memory instructions target the primary memory;
a `memory_init` data segment comes from a manifest declaration. Atomics automatically make
that primary memory shared.

The small [core](core.rt) also declares existing Rattle arithmetic, rounding, bit manipulation,
conversion and size/alignment intrinsics. Plain Rattle arithmetic preserves MIR semantics:
strict overflow, division faults and invalid casts trap. Signed `MIN % -1` traps in Rattle,
while raw Wasm `rem_s` returns zero. Native float `min`/`max` preserve the first-operand tie
rule; exact Wasm `min`/`max` are available through `core::wasm`.

## Inline Wasm functions

[The example manifest](examples/instructions.json) declares a GC struct and a function that
constructs and reads it. Its name becomes `core::wasm::gc_answer()` in Rattle.
A version 1 manifest accepts:

- `declarations`: WAT module fields, including types, tags, tables, globals, data/element
  segments and additional memories.
- `functions`: entries with `name`, scalar Rattle `params`, scalar `result` (default `unit`),
  optional WAT `locals`, and a WAT `body`. Parameters are `$a0`, `$a1`, etc.
- `features: ["threads"]`: makes the primary memory shared for inline functions that need it.
- `builtins: false`: omits generated opcode declarations when only custom functions are needed.

GC, SIMD, reference and multi-value operations may be internal to an inline function even
when its Rattle-facing signature is scalar. Inline code is compiled source, not a proof.
The `$__rattle_*` namespace is reserved. The backend preserves the declarations' existing
function/type/memory/table/segment indices and names its own resources explicitly. With
manifest declarations, its own memory is exported as `__rattle_memory`, leaving the
original declaration exports available.

The host ABI uses Wasm scalar value types, with `()` represented by `i32.const 0`.
JavaScript uses `BigInt` for `i64`; reinterpret unsigned `i32` results with `>>> 0` and
unsigned `i64` results with `BigInt.asUintN(64, result)`. Small integer and boolean arguments
are range checked. Export wrappers reset the stack between host calls, including after a
trap. The stack is a fixed 64 KiB region; primary memory can grow to 256 pages. There is no
heap allocator.

## Tests and coverage

With `RATTLE_WASM32_NATIVE` set, every generated module goes through the native library
linked into the main compiler. Unset it to compare the original Python code generator.
The reference frontend is a test adapter and does not replace the main-CLI smoke suite
(`python3 rattle/tests/wasm32/test_main.py --compiler build/rattle` from the repository root).
Run every validation layer with one command. `ANTT` and `WASM_ASSEMBLER` use the paths
set above; `WASMTIME` can select an installed Wasmtime binary. The complete runner also detects
`rattle/build/wasm32/wasmtime` before falling back to `PATH`.

```sh
python3 rattle/tools/wasm32/test_all.py --fetch rattle/build/wasm32/spec-tests
# For an existing pinned WebAssembly/spec checkout:
python3 rattle/tools/wasm32/test_all.py --spec-root /path/to/spec/test/core
```

The official suite is pinned to revision `7296ef2a49f97948933a429d754ef3beb4a132ac`.
The download archive and every one of its 260 `.wast` files are SHA-256 checked against
[suite.lock.json](suite.lock.json). No test scripts or assertion cases are sampled.
Generated suites, binaries, logs and reports stay in the ignored `rattle/build/wasm32/` directory.

The runner saves a summary, per-suite logs, `opcode-coverage.json`/`.md`, and `spec-suite.json` under
`rattle/build/wasm32/reports/`. A failure in any layer makes the command fail. The
[CI workflow](../../../.github/workflows/wasm32.yml) runs the same command with pinned engines
and uploads those reports, including on failure.

The layers can also run separately:

```sh
python3 rattle/tools/wasm32/test_harness.py
python3 rattle/tools/wasm32/test_wasm32.py
python3 rattle/tools/wasm32/test_scalars.py
python3 rattle/tools/wasm32/test_bindings.py
python3 rattle/tools/wasm32/test_instructions.py --report rattle/build/wasm32/opcode-coverage.json
python3 rattle/tools/wasm32/spec_suite.py --spec-root /path/to/spec/test/core \
  --report rattle/build/wasm32/spec-suite.json
```

`spec_suite.py` first executes every unchanged upstream script. It then compiles each ordinary
text module through the backend, preserving the original declarations, type/function indices,
imports, exports, registrations and state. Every supported `invoke` assertion calls a generated
wrapper, then a real Rattle function, then its inline Wasm dispatcher, before executing the
original function. Host references, vectors and multi-value results retain their original types.
The wrapper signatures come from decoded binaries, including implicitly generated Wasm types.
Expected values and traps are retained from upstream. Wasmtime's `--ignore-error-messages`
ignores diagnostic wording differences while still requiring invalid modules to be rejected.

Binary/quoted modules and parser, validator and instantiation assertions execute unchanged as
engine tests. Their directive indices and reasons are listed separately in the report; they
are not counted as Rattle backend invocations. This tests instruction access through inline
Wasm and the linker, rather than claiming the entire Wasm suite is Rattle source code.

`test_instructions.py` retains the smaller [official conformance corpus](instruction_cases.json)
and [proposal cases](extra_cases.py) for per-opcode measurement. It executes each module both
normally and with counters inserted into **only its original fixture functions**. The report
separates static opcode presence from dynamically reached opcodes, with per-feature totals,
execution counts and the fixtures exercising each opcode. Generated dispatchers, Rattle
wrappers, result getters and counter instructions are excluded from coverage. Dead functions
cannot make the execution gate pass. Every one of the 568 profile variants must be present
and reached in a passing module; otherwise the test fails. Counters run immediately before
operations (including trapping operations); `else` counts entry to the false branch and `end`
counts fallthrough to a closing delimiter. This measures opcode reachability, not exhaustive
branch or operand coverage.

`test_scalars.py` checks ordinary Rattle source against independent mathematical expectations,
including arithmetic, shifts, casts, rounding, overflow, alignment, indirect calls and traps.
`test_bindings.py` compares all 491 typed opcode bindings against standalone Wasm reference
functions, checking results, signed zero/NaNs, memory effects and growth with two input patterns.
`test_harness.py` verifies that dead code and generated helpers cannot inflate coverage and
regresses suite-adapter bugs. `test_wasm32.py` covers the original app, trap recovery, invalid
immediates and invalid inline instruction rejection without overwriting an earlier build.

Atomics check returned values and memory effects; wait tests use a mismatch to avoid timing
dependencies. Wide arithmetic tests carries, borrows and signed/unsigned high halves. Extra
cases cover memory64, multi-memory, multi-value, nullable casts, typed select, all three tail-call
variants and 100,000 tail-recursive steps. An invalid multi-result `select` encoding is excluded
from the valid inventory and has a rejection regression. This remains an opcode conformance
claim for the declared profile, not a proof of backend correctness or full Rattle library support.

## Remaining language/runtime work

Upstream `core`/`std`, heap allocation, user-defined aggregate layout, generic functions,
source constant/static items, native `i128`/`u128`, fused multiply-add, and native Rattle GC
or exception types are not ported. Unsupported MIR is rejected, including in unused functions.
The reference retains x86-specific constant-evaluation paths; this tool does not claim general
target portability for it. The adapter and imports are checked with `--no-cache`, which checks
AnTT typing, not application contracts or compiler correctness.

Fluentbase/rWasm execution, contract ABI wrappers, host bindings and gas accounting remain
separate work. Engine support for a proposal is not evidence that rWasm accepts it.
