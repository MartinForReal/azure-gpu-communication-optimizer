#!/bin/sh
# Build only the pinned Linux Hopper test. No downloads, cluster or GPU access.
set -eu
fail() { printf '%s\n' "$1" >&2; exit 1; }
peers=0
if [ "$#" -eq 3 ] && [ "$3" = --with-peers ]; then
    peers=1
elif [ "$#" -ne 2 ]; then
    fail "usage: sh $0 NCCL_TESTS_CHECKOUT NEW_OUTPUT_DIR [--with-peers]"
fi
[ "$(uname -sm)" = 'Linux x86_64' ] || fail 'Use a Linux x86-64 builder.'
src=$(realpath -e -- "$1")
out=$2
[ ! -e "$out" ] && [ ! -L "$out" ] || fail 'Use a new output directory.'
case "$(realpath -m -- "$out")/" in "$src"/*) fail 'Keep output outside the checkout.' ;; esac
: "${CUDA_HOME:?Set CUDA_HOME}" "${NCCL_HOME:?Set NCCL_HOME}" "${MPI_HOME:?Set MPI_HOME}"
MPI_INCLUDE=${MPI_INCLUDE:-$MPI_HOME/include}
# Upstream Make expands these values in compiler command lines.
for path in "$CUDA_HOME" "$NCCL_HOME" "$MPI_HOME" "$MPI_INCLUDE"; do
    case "$path" in *[!a-zA-Z0-9_./+-]*) fail 'Use make-safe toolchain paths.' ;; esac
    case "$path" in /*) ;; *) fail 'Use absolute toolchain paths.' ;; esac
done
[ -f "$MPI_INCLUDE/mpi.h" ] || fail 'Missing MPI headers.'
[ -x "$CUDA_HOME/bin/nvcc" ] && [ -x "$CUDA_HOME/bin/cuobjdump" ] || fail 'Missing CUDA build tools.'
grep -Eq '^#define NCCL_VERSION_CODE +23207$' "$NCCL_HOME/include/nccl.h" || fail 'Expected NCCL 2.32.7.'
[ -f "$NCCL_HOME/include/nccl_device.h" ] || fail 'Use the full NCCL development package.'

pin=826b3e67e00e479cba37196806a5e310bf1adb20
[ "$(git -C "$src" rev-parse --show-toplevel)" = "$src" ] || fail 'Use the checkout root.'
[ "$(git -C "$src" rev-parse HEAD)" = "$pin" ] || fail 'Wrong nccl-tests revision.'
# The operator's status.showUntrackedFiles must not hide local headers.
changes=$(git -C "$src" status --porcelain --ignored --untracked-files=all)
[ -z "$changes" ] || fail 'Use a fresh nccl-tests checkout without old build products.'

work=$(mktemp -d /tmp/agco-bench.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
# A separate build tree avoids reusing non-MPI or wrong-architecture objects.
set -- "$work/all_reduce_perf"
if [ "$peers" = 1 ]; then set -- "$@" "$work/alltoallv_perf"; fi
env -i PATH="$PATH" HOME="$work" LC_ALL=C make -s -C "$src/src" -j2 \
    MPI=1 MPI_HOME="$MPI_HOME" MPI_INCLUDE="$MPI_INCLUDE" CUDA_HOME="$CUDA_HOME" NCCL_HOME="$NCCL_HOME" \
    NVCC_GENCODE='-gencode=arch=compute_90,code=sm_90' BUILDDIR="$work" "$@"
stamp=$(sed -n 's/^#define NCCL_TESTS_GIT_VERSION "\([0-9a-f]*\)"$/\1/p' "$work/obj/include/nccl_tests_git_version.h")
case "$pin" in "$stamp"*) [ "${#stamp}" -ge 7 ] || fail 'Missing git stamp.' ;; *) fail 'Wrong git stamp.' ;; esac
for exe in "$@"; do
    readelf -d "$exe" > "$work/needed"
    for lib in libmpi libcudart; do
        grep -E "\(NEEDED\).*\[$lib\.so(\.[0-9]+)*\]$" "$work/needed" >/dev/null || fail "Missing dependency: $lib"
    done
    grep -Fq '[libnccl.so.2]' "$work/needed" || fail 'Missing dependency: libnccl.so.2'
    "$CUDA_HOME/bin/cuobjdump" --list-elf "$exe" > "$work/arch"
    grep -Fq '.sm_90.cubin' "$work/arch" || fail 'Missing Hopper device code.'
done
mkdir -m 700 -- "$out"
cp -- "$@" "$src/LICENSE.txt" "$out/"
(cd -- "$out" && sha256sum *_perf LICENSE.txt > SHA256SUMS)
printf 'Built pinned MPI benchmarks: nccl-tests %s, sm_90. Check runtime libraries separately.\n' "$stamp"
