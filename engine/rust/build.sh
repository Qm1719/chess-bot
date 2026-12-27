#!/usr/bin/env bash
# Build everything the bot needs, tuned for this computer (Linux / WSL):
#   1. NNUE bridge   -> engine/sf_nnue_bridge/sf_nnue_bridge.so
#   2. Rust engine   -> engine/rust/bin/chess-bot-rust
#   3. Stockfish     -> engine/stockfish/stockfish-native   (from engine/stockfish/src)
# Intermediate files go to rustchess/, which can be deleted at any time.
# Usage: bash engine/rust/build.sh [bridge] [engine] [stockfish]   (default: all)
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
work="${root}/rustchess"
mkdir -p "${work}" "${root}/engine/rust/bin"
want="${*:-bridge engine stockfish}"
jobs="$(( ($(nproc) + 1) / 2 ))"

# Replace a file in one step, so a running bot never sees half a file.
put() { cp "$1" "$2.new" && chmod +x "$2.new" && mv -f "$2.new" "$2"; }

if [[ " ${want} " == *" bridge "* ]]; then
  BRIDGE_OUT="${work}/sf_nnue_bridge.so" bash "${root}/engine/sf_nnue_bridge/build_linux.sh"
  put "${work}/sf_nnue_bridge.so" "${root}/engine/sf_nnue_bridge/sf_nnue_bridge.so"
fi
if [[ " ${want} " == *" engine "* ]]; then
  export CARGO_TARGET_DIR="${work}"
  cargo build --release --locked --manifest-path "${root}/engine/rust/Cargo.toml"
  put "${work}/release/chess-bot-rust" "${root}/engine/rust/bin/chess-bot-rust"
fi
if [[ " ${want} " == *" stockfish "* ]]; then
  sf="${work}/stockfish-build"
  mkdir -p "${sf}"
  cp -r "${root}/engine/stockfish/src" "${root}/engine/stockfish/scripts" "${sf}/"
  cp "${root}"/data/nnue/nn-*.nnue "${sf}/src/"
  find "${sf}" -name '*Zone.Identifier' -delete
  sed -i 's/\r$//' "${sf}/src/Makefile" "${sf}"/scripts/*
  arch="$(cd "${sf}/src" && bash ../scripts/get_native_properties.sh 2>/dev/null | awk '{print $1}')"
  echo "Building Stockfish for ${arch:-x86-64-avx2}"
  make -C "${sf}/src" -j"${jobs}" build ARCH="${arch:-x86-64-avx2}" COMP=gcc > "${sf}/build.log" 2>&1 \
    || { tail -20 "${sf}/build.log"; exit 1; }
  put "${sf}/src/stockfish" "${root}/engine/stockfish/stockfish-native"
fi
echo "Build finished."
