#!/bin/sh
# Optional Linux CPU test. Supply a trusted clean NVIDIA/nccl v2.32.7-1 tree
# (351f33fd087e0c4d0cfb99f1c61dc13da7996c28) and CUDA 12.8 headers.
set -eu
if [ "$#" -ne 2 ] || [ ! -f "$1/src/nccl.h.in" ] || [ ! -f "$2/cuda.h" ]; then
    echo "usage: sh $0 NCCL_ROOT CUDA_INCLUDE" >&2
    exit 2
fi
here=$(dirname "$0")
src=$1/src
# NCCL's make rule uses the build path unquoted, relative to its own source.
base=$(realpath -e "${TMPDIR:-/tmp}")
case "$base" in *[!a-zA-Z0-9_./-]*) echo 'Use a make-safe TMPDIR' >&2; exit 2 ;; esac
build=$(mktemp -d "$base/agco-nccl.XXXXXXXX")
trap 'rm -rf -- "$build"' EXIT
export TMPDIR="$build"

make -s -C "$src" CUDA_VERSION=12.8 BUILDDIR="$build" "$build/include/nccl.h"
g++ -O1 -std=c++17 -DNCCL_OS_LINUX=1 -DNCCL_GIN_PROXY_ENABLE=1 \
    -DDOCA_GPUNETIO_USE_CUDA_WRAPPER -DDOCA_VERBS_USE_NET_WRAPPER \
    -I"$src" -I"$src/include" -I"$src/include/plugin" -I"$build/include" -I"$2" \
    -ffunction-sections -fdata-sections -Wl,--gc-sections \
    "$here/nccl-model.cc" "$src/os/linux.cc" "$src/graph/paths.cc" \
    "$src/graph/topo.cc" "$src/graph/xml.cc" "$src/graph/search.cc" \
    "$src/misc/utils.cc" "$src/misc/param.cc" -o "$build/model"
python3 -B "$here/verify-nccl-model.py" "$build/model"
