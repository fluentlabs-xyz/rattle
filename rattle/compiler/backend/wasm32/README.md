# Native wasm32 backend

The main Rattle compiler selects this backend with `--target wasm32-unknown-unknown`
(or `--target wasm32`). Its host executable still requires x86-64 Linux with AVX2.
The ordinary parser, resolver and type checker produce packed MIR; `src/encode.rt`
serializes the supported subset to a versioned internal protocol. The Rust library
in `native/` generates, assembles and validates WebAssembly **in process**, linked
through the compiler's existing Rust ABI shim machinery. Compiling a program
requires neither Python nor the reference AnTT compiler.

From `rattle/`, after building the main compiler:

```sh
build/rattle build --unproved --target wasm32-unknown-unknown \
  --crate-name app --output build/app.wasm --wasm-wat build/app.wat \
  --wasm-intrinsics tests/wasm32/intrinsics.json --library-crates core \
  core=tests/wasm32/core.rt app=tests/wasm32/app.rt,core
node tests/wasm32/test_main.mjs build/app.wasm
# main() = 42; assertions also exercise SIMD, GC, scalar arithmetic and traps
python3 tests/wasm32/test_main.py --compiler build/rattle
```

Source crates must declare `#![targets("wasm32-unknown-unknown")]`. Dependencies
must also list that target; the edition's default remains x86-64. The small test
core declares compiler intrinsics; it does not port the upstream standard library.
The default compiler target and native build pipeline remain x86-64 Linux.

On this Mac, run the Linux compiler through Docker from `rattle/`:

```sh
docker run --rm --platform linux/amd64 \
  --mount type=bind,src="$PWD",dst=/work -w /work debian:bookworm-slim \
  build/rattle build --unproved --target wasm32 --crate-name app \
  --output build/app.wasm --wasm-intrinsics tests/wasm32/intrinsics.json \
  --library-crates core core=tests/wasm32/core.rt app=tests/wasm32/app.rt,core
node tests/wasm32/test_main.mjs build/app.wasm
```

This target currently supports scalar MIR through 64 bits, 32-bit pointers and
`usize`, branches, loops, calls, recursion, function pointers and scalar stack
storage. `#[intrinsic = "wasm:i64.rotl"]` and analogous declarations provide exact
Wasm opcodes. Declare them in a crate listed by `--library-crates`, as in the
test core. Inline function manifests (`--wasm-intrinsics`) provide GC,
exceptions, reference types and other operations without scalar MIR equivalents.
See the [intrinsic ABI and instruction profile](../../../tools/wasm32/README.md).
The backend rejects unsupported MIR and invalid Wasm before writing the binary.

Only unproved source `build` commands are supported. Constants requiring execution,
`const fn`, statics, aggregates, generic user functions, the standard library,
incremental builds, O3, native objects/interfaces and native image reuse are not
ported. The x86 interpreter cannot evaluate wasm32 constants, including anonymous
constant blocks. The target rejects these rather than baking in host-sized values.
Proof verdicts and the x86 backend correctness theorem do not cover this backend.

`native/Cargo.lock` pins the encoding/validation dependencies. Both Bazel and the
bootstrap image link the native library. To run its unit checks separately:

```sh
cargo test --manifest-path compiler/backend/wasm32/native/Cargo.toml --locked
cargo clippy --manifest-path compiler/backend/wasm32/native/Cargo.toml --all-targets --locked -- -D warnings
```

The full instruction suite uses the same native library with the reference frontend
as a test adapter, so it can run without bootstrapping the host compiler. The CLI
suite above separately checks the main frontend, target selection and Rust ABI link.
See [test tooling](../../../tools/wasm32/README.md#tests-and-coverage).
