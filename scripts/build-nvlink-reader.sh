#!/bin/sh
# Optional Linux diagnostic. Never stage the link-time stub in a worker.
set -eu
fail() { printf '%s\n' "$1" >&2; exit 1; }
[ "$#" = 1 ] || fail "usage: sh $0 NEW_OUTPUT_DIRECTORY"
[ "$(uname -sm)" = 'Linux x86_64' ] || fail 'Use a Linux x86-64 builder.'
: "${CUDA_HOME:?Point CUDA_HOME at the trusted NVML development files.}"
out=$(realpath -m -- "$1")
[ ! -e "$1" ] && [ ! -L "$1" ] || fail 'Use a fresh directory.'
[ -f "$CUDA_HOME/include/nvml.h" ] && [ -f "$CUDA_HOME/lib64/stubs/libnvidia-ml.so" ] ||
    fail 'Missing NVML development files.'
work=$(mktemp -d /tmp/agco-nvlink-reader.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cd "$(dirname "$0")/.."
gcc -std=gnu11 -O2 -Wall -Wextra -Werror -I"$CUDA_HOME/include" worker/nvlink.c \
    -L"$CUDA_HOME/lib64/stubs" -lnvidia-ml -o "$work/agco-nvlink"
readelf -d "$work/agco-nvlink" > "$work/headers"
grep -Fq '[libnvidia-ml.so.1]' "$work/headers" || fail 'Unexpected NVML linkage.'
if grep -Eq 'RPATH|RUNPATH' "$work/headers"; then fail 'Use the worker driver library.'; fi
mkdir -m 700 -- "$out"
cp -- "$work/agco-nvlink" LICENSE "$out/"
(cd "$out" && sha256sum agco-nvlink LICENSE)
