#!/bin/sh
# Optional CPU check of the pinned nccl-tests host matrix implementation.
set -eu
[ "$#" = 1 ] || { echo "usage: sh $0 NCCL_TESTS_CHECKOUT" >&2; exit 2; }
src=$(realpath -e "$1")
[ "$(git -C "$src" rev-parse --show-toplevel)" = "$src" ]
[ "$(git -C "$src" rev-parse HEAD)" = 826b3e67e00e479cba37196806a5e310bf1adb20 ]
changes=$(git -C "$src" status --porcelain --ignored --untracked-files=all)
[ -z "$changes" ] || { echo 'Use a clean, pinned nccl-tests checkout.' >&2; exit 1; }
: "${NCCL_HOME:?}" "${CUDA_HOME:?}" "${MPI_HOME:?}"
MPI_INCLUDE=${MPI_INCLUDE:-$MPI_HOME/include}
work=$(mktemp -d /tmp/agco-peer.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
cd "$(dirname "$0")/.."
# Upstream common.h contains CUDA kernel syntax even for this host-only test.
"$CUDA_HOME/bin/nvcc" -x cu -O2 -std=c++17 -gencode=arch=compute_90,code=sm_90 \
    -DNCCL_OS_LINUX -DNCCL_DEVICE_PERMIT_EXPERIMENTAL_CODE=1 \
    -DMPI_SUPPORT -DOMPI_SKIP_MPICXX -I"$MPI_INCLUDE" -I"$src/src" -I"$src/os" \
    -I"$NCCL_HOME/include" -Xcompiler -ffunction-sections,-fdata-sections \
    -c test/peer-dispatch.cc -o "$work/dispatch.o"
g++ -Wl,--gc-sections "$work/dispatch.o" -L"$MPI_HOME/lib" -L"$MPI_HOME/lib64" -lmpi \
    -L"$CUDA_HOME/lib64" -lcudart -o "$work/dispatch"
nm -D -u "$work/dispatch" > "$work/imports"
if grep -E ' (nccl|cuda|cu[A-Z])' "$work/imports"; then exit 1; fi
export NCCL_TESTS_ALLTOALLV_MATRIX_FILE=$work/matrix
export CUDA_VISIBLE_DEVICES=-1
unset NCCL_TESTS_ALLTOALLV_MATRIX_SCALE NCCL_TESTS_ALLTOALLV_PRINT_SUMMARY
check() {
    world=${#2}
    python3 -B scripts/nccl-trial.py matrix "$1" --world "$world" > "$work/matrix"
    mpirun --host localhost:"$world" --oversubscribe --bind-to none -np "$world" --timeout 45 \
        -x NCCL_TESTS_ALLTOALLV_MATRIX_FILE -x CUDA_VISIBLE_DEVICES "$work/dispatch" "$2"
    echo "PASS: upstream host dispatch, $world CPU MPI ranks, $1, 16 MiB per rank; no GPU result"
}
check local 10
check matched 2301
check rotated 3210
check matched 45670123
check rotated 56743012
check matched 89abcdef01234567
check rotated 9abcdef870123456
