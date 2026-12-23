#!/bin/sh
# Build a minimal staging context, not an agent, CUDA runtime or driver image.
set -eu
fail() { printf '%s\n' "$1" >&2; exit 1; }
[ "$#" = 1 ] || fail "usage: sh $0 NEW_OUTPUT_DIRECTORY"
[ "$(uname -sm)" = 'Linux x86_64' ] || fail 'Use a Linux x86-64 builder.'
: "${CUDA_HOME:?Point CUDA_HOME at the trusted CUDA toolkit.}"
out=$(realpath -m -- "$1")
[ ! -e "$1" ] && [ ! -L "$1" ] || fail 'Use a fresh directory.'
[ -f "$CUDA_HOME/include/cuda.h" ] && [ -f "$CUDA_HOME/lib64/stubs/libcuda.so" ] || fail 'Missing CUDA development files.'
work=$(mktemp -d /tmp/agco-build-access.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cd "$(dirname "$0")/.."
CGO_ENABLED=0 GOTOOLCHAIN=local GOPROXY=off go build -mod=readonly -trimpath -buildvcs=false \
    -ldflags='-s -w' -o "$work/agco-access" ./cmd/agco-access
set --
if ! gcc -std=gnu11 -I"$CUDA_HOME/include" -x c -fsyntax-only - 2>/dev/null <<'EOF'
#include <cuda.h>
#include <infiniband/verbs.h>
void check(void) {
    (void)&cuMemGetHandleForAddressRange;
    (void)CU_MEM_RANGE_HANDLE_TYPE_DMA_BUF_FD;
    (void)CU_DEVICE_ATTRIBUTE_DMA_BUF_SUPPORTED;
    (void)&ibv_reg_dmabuf_mr;
}
EOF
then
    echo 'No DMA-BUF development interface. Building for access and CUDA pointer tests only.' >&2
    set -- -DAGCO_NO_DMABUF
fi
gcc -std=gnu11 -O2 -Wall -Wextra -Werror -I"$CUDA_HOME/include" "$@" worker/probe.c \
    -L"$CUDA_HOME/lib64/stubs" -lcuda -libverbs -ldl -o "$work/agco-access-probe"
readelf -l "$work/agco-access" > "$work/controller"
if grep -Eq 'INTERP|DYNAMIC' "$work/controller"; then fail 'The controller must be static.'; fi
readelf -d "$work/agco-access-probe" > "$work/native"
for lib in libibverbs.so.1 libcuda.so.1; do
    grep -Fq "[$lib]" "$work/native" || fail "Unexpected native linkage: missing $lib"
done
if grep -Eq 'RPATH|RUNPATH' "$work/native"; then fail 'Use the worker runtime libraries, not build paths.'; fi
[ "$("$work/agco-access" --version)" = 'agco-access v1' ] || fail 'Unexpected checker build.'
mkdir -m 700 -- "$out"
cp -- "$work/agco-access" "$work/agco-access-probe" LICENSE "$out/"
(cd "$out" && sha256sum agco-access agco-access-probe LICENSE)
