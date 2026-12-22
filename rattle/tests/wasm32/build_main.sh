#!/bin/bash
# Copyright 2026 Fluent Labs
# SPDX-License-Identifier: Apache-2.0

# Build a baseline main compiler for target integration tests, without the O3 reproducibility stages.
# Like bootstrap.sh, this needs Linux, the pinned Rust toolchain, GNU tools and about 32 GiB of memory.
# An optional existing compiler replaces the slow reference bootstrap. Generated stage folders change.
set -euo pipefail

wasm32_given=${1:+$(realpath "$1")}
wasm32_antt=${BOOTSTRAP_ANTT:-}
cd "$(dirname "$0")/../.."
source bootstrap/steps.sh

mkdir -p build/stage1
if [ "$wasm32_given" ]; then
  require_plain_files "$wasm32_given"
  mkdir -p build/wasm32
  wasm32_given_copy=$(mktemp "$PWD/build/wasm32/bootstrap-compiler.XXXXXX")
  trap 'rm -f -- "$wasm32_given_copy"' EXIT
  install -m 755 "$wasm32_given" "$wasm32_given_copy"
fi
rm -rf build/stage2
mkdir -p build/stage2
build_antt --config profile.release.lto=false --config profile.release.codegen-units=16
if [ "$wasm32_antt" ]; then export ANTT="$wasm32_antt"; fi
generate_sources
bootstrap/mounts/generate.sh
export ANTT_CACHE_DIR=$PWD/build/stage1/antt-cache

if [ "$wasm32_given" ]; then
  wasm32_compiler=$wasm32_given_copy
else
  # Reference checkpoints are valid only for the exact sources that created them.
  rm -rf build/stage1/bootstrap.work
  compile_with_antt build/stage1/bootstrap
  wasm32_compiler=$PWD/build/stage1/bootstrap
fi
compile_with_prover "$wasm32_compiler" build/stage2
build_image
link "$wasm32_compiler" build/stage2 rattle --image "$image"
install build/stage2/rattle build/rattle
printf '%s\n' 'Built build/rattle (baseline, unproved); run tests/wasm32/test_main.py next.'
