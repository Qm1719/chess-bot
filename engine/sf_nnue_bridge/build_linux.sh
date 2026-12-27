#!/usr/bin/env bash
set -eu
# pipefail is bash-specific and may be disabled in some environments.
set -o pipefail 2>/dev/null || true

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "${here}/../.." && pwd)"   # Chess2/submission v5
sf="${root}/engine/stockfish/src"
out="${BRIDGE_OUT:-${here}/sf_nnue_bridge.so}"
build_dir="${here}/.build"

echo "Building Stockfish NNUE bridge (.so)"
echo "  stockfish src: ${sf}"
echo "  out: ${out}"
echo "  (on a phone this can take 15–45 min — one line per .cpp below)"

# Stockfish embeds default nets via INCBIN. The build will fail if these files
# don't exist, even if we never use the embedded nets at runtime.
defaultBig="${root}/nn-c288c895ea92.nnue"
defaultSml="${root}/nn-37f18f62d772.nnue"
for p in "${defaultBig}" "${defaultSml}"; do
  if [[ ! -f "${p}" ]]; then
    echo "Creating placeholder: ${p}"
    : > "${p}"
  fi
done

src=(
  "${here}/sf_nnue_bridge.cpp"
  "${sf}/benchmark.cpp"
  "${sf}/bitboard.cpp"
  "${sf}/engine.cpp"
  "${sf}/evaluate.cpp"
  "${sf}/memory.cpp"
  "${sf}/misc.cpp"
  "${sf}/movegen.cpp"
  "${sf}/movepick.cpp"
  "${sf}/position.cpp"
  "${sf}/score.cpp"
  "${sf}/search.cpp"
  "${sf}/thread.cpp"
  "${sf}/timeman.cpp"
  "${sf}/tt.cpp"
  "${sf}/tune.cpp"
  "${sf}/uci.cpp"
  "${sf}/ucioption.cpp"
  "${sf}/syzygy/tbprobe.cpp"
  "${sf}/nnue/network.cpp"
  "${sf}/nnue/nnue_accumulator.cpp"
  "${sf}/nnue/nnue_misc.cpp"
  "${sf}/nnue/features/full_threats.cpp"
  "${sf}/nnue/features/half_ka_v2_hm.cpp"
)

arch="$(uname -m)"
simd_flags=()
case "${arch}" in
  aarch64|arm64|armv8*)
    simd_flags=(-DUSE_NEON=8 -DUSE_POPCNT)
    echo "  arch: ${arch} (ARM NEON)"
    ;;
  armv7*|arm*)
    simd_flags=(-DUSE_NEON=7 -DUSE_POPCNT -mfpu=neon)
    echo "  arch: ${arch} (ARM NEON v7)"
    ;;
  x86_64|amd64)
    # Same feature flags as Stockfish's own Makefile, chosen from this CPU.
    cpu=" $(grep -m1 '^flags' /proc/cpuinfo 2>/dev/null) "
    simd_flags=(-DIS_64BIT -DUSE_SSE2 -msse2)
    label="SSE2"
    if [[ "${cpu}" == *" avx2 "* && "${cpu}" == *" bmi1 "* && "${cpu}" == *" popcnt "* ]]; then
      simd_flags+=(-msse3 -DUSE_SSSE3 -mssse3 -DUSE_SSE41 -msse4.1 -DUSE_POPCNT -mpopcnt -DUSE_AVX2 -mavx2 -mbmi)
      label="AVX2"
      if [[ "${cpu}" == *" bmi2 "* ]]; then
        simd_flags+=(-DUSE_PEXT -mbmi2)
      fi
      if [[ "${cpu}" == *" avx_vnni "* ]]; then
        simd_flags+=(-DUSE_VNNI -DUSE_AVXVNNI -mavxvnni)
        label="AVX-VNNI"
      fi
    fi
    echo "  arch: ${arch} (x86 ${label})"
    ;;
  *)
    echo "  arch: ${arch} (no SIMD — scalar fallback)"
    ;;
esac

rm -rf "${build_dir}"
mkdir -p "${build_dir}"

common_flags=(
  -fPIC -O3 -std=c++17 -DNDEBUG
  "${simd_flags[@]}"
  -I "${sf}" -I "${sf}/incbin"
  -Wno-unused-parameter
)

# INCBIN resolves nn-*.nnue relative to compiler cwd (submission v5 root).
pushd "${root}" >/dev/null

n=${#src[@]}
i=0
jobs_max="${BUILD_JOBS:-$(( ($(nproc 2>/dev/null || echo 2) + 1) / 2 ))}"
pids=()
for f in "${src[@]}"; do
  i=$((i + 1))
  base="$(basename "${f}" .cpp)"
  obj="${build_dir}/${base}.o"
  echo "[${i}/${n}] compile ${base}.cpp ..."
  while (( $(jobs -rp | wc -l) >= jobs_max )); do sleep 0.1; done
  g++ -c "${common_flags[@]}" -o "${obj}" "${f}" &
  pids+=("$!")
done
for pid in "${pids[@]}"; do wait "${pid}"; done

echo "link ${out} ..."
g++ -shared -o "${out}" "${build_dir}"/*.o
popd >/dev/null

rm -rf "${build_dir}"
echo "Done: ${out}"
