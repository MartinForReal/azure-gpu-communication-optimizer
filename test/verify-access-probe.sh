#!/bin/sh
# CPU only. Link the production binary, but execute only the fixture build.
set -eu
CUDA_HOME=${CUDA_HOME:-/opt/cuda}
cd "$(dirname "$0")/.."
work=$(mktemp -d /tmp/agco-access.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
build() {
    gcc -std=gnu11 -O2 -Wall -Wextra -Werror -I"$CUDA_HOME/include" worker/probe.c "$@"
}
build -L"$CUDA_HOME/lib64/stubs" -lcuda -libverbs -ldl -o "$work/agco-access-probe"
nm -D -u "$work/agco-access-probe" >"$work/linked"
newest=$(sed -n 's/.*@GLIBC_\([0-9.]*\)$/\1/p' "$work/linked" | sort -V | tail -1)
if [ -z "$newest" ] || ! printf '%s\n' "$newest" 2.34 | sort -V -C; then
    echo 'The access probe now requires a newer glibc than 2.34' >&2
    exit 1
fi
if grep -Eq 'cuMemGetHandleForAddressRange|ibv_reg_dmabuf_mr|ibv_reg_mr_iova|ibv_create_qp|ibv_post_' "$work/linked"; then
    echo 'unexpected mandatory registration or peer transport dependency' >&2
    exit 1
fi
# Exercise the real loader, including the optional versioned verbs symbol.
# Only this test executable exports synthetic providers. No driver stubs at runtime.
provider() {
    printf '%s\n' "$1" >"$work/versions"
    build test/access-probe/devices.c -Wl,--wrap=realpath -Wl,--export-dynamic,--version-script="$work/versions" \
        -ldl -o "$work/fixture"
    nm -u "$work/fixture" >"$work/imports"
    if grep -Eq 'realpath| (cu[A-Z]|ibv_)' "$work/imports"; then
        echo 'Fixture has unresolved device or sysfs calls' >&2
        exit 1
    fi
}

grant='2 1 0001:ab:00.0 GPU-00112233-4455-6677-8899-aabbccddeeff 0002:bc:00.1 mlx5_7 1 0123456789abcdef'
printf 'agco-access-v1 ok\n' >"$work/ok"
printf 'agco-mr-v1 cuda-pointer ok\n' >"$work/cuda-pointer"
printf 'agco-mr-v1 dmabuf ok\n' >"$work/dmabuf"
printf 'agco-order-v1 201\n' >"$work/order"
checks=0
check() {
    scenario=$1 expected=$2 input=${3-"$grant\n"}
    shift 2
    if [ "$#" -gt 0 ]; then shift; fi
    status=0 method=ok
    if [ "${1-}" = --cuda-order ]; then method=order; fi
    if [ "${1-}" = --registration ] && [ "$#" -eq 2 ]; then method=$2; fi
    printf '%b' "$input" | SCENARIO=$scenario EXPECT_METHOD=$method "$work/fixture" "$@" >"$work/out" 2>"$work/err" || status=$?
    if [ "$status" -ne "$expected" ] || [ -s "$work/err" ] ||
       { [ "$expected" = 0 ] && ! cmp -s "$work/$method" "$work/out"; } ||
       { [ "$expected" != 0 ] && [ -s "$work/out" ]; }; then
        echo "$scenario: expected $expected, got $status or unexpected output" >&2
        exit 1
    fi
    checks=$((checks + 1))
}

# A build without DMA-BUF declarations must still support v1 and the
# ordinary pointer method. Hide the optional declarations, not any device.
mkdir -p "$work/old/infiniband"
cat >"$work/old/infiniband/verbs.h" <<'EOF'
#define ibv_reg_dmabuf_mr test_missing_dmabuf
#include_next <infiniband/verbs.h>
#undef ibv_reg_dmabuf_mr
EOF
build -DAGCO_NO_DMABUF -I"$work/old" test/access-probe/devices.c -Wl,--wrap=realpath -o "$work/fixture"
check matching 0
check pointer 0 "$grant\n" --registration cuda-pointer
check no-headers 28 "$grant\n" --registration dmabuf
provider 'IBVERBS_1.11 { global: ibv_reg_dmabuf_mr; };'
check no-verbs-version 28 "$grant\n" --registration dmabuf
check matching 0
check pointer 0 "$grant\n" --registration cuda-pointer
provider 'NO_DMABUF { local: cuMemGetHandleForAddressRange; ibv_reg_dmabuf_mr; };'
check neither-symbol 28 "$grant\n" --registration dmabuf
check matching 0
check pointer 0 "$grant\n" --registration cuda-pointer
provider 'IBVERBS_1.12 { global: ibv_reg_dmabuf_mr; local: cuMemGetHandleForAddressRange; };'
check no-export-symbol 28 "$grant\n" --registration dmabuf
check matching 0
echo "PASS: $checks optional symbol controls with the native loader"
checks=0
provider 'IBVERBS_1.12 { global: ibv_reg_dmabuf_mr; };'
check missing-newline 10 "$grant"
check extra-argument 10 "$grant\n" extra
check empty 10 ''
check second-line 10 "$grant\n$grant\n"
check trailing 10 "$grant\nx\n"
check embedded-nul 10 "$grant\000x\n"
check double-space 10 "2  ${grant#* }\n"
check tab 10 "2\t${grant#* }\n"
check crlf 10 "$grant\r\n"
check bad-count 10 "9 ${grant#* }\n"
check bad-ordinal 10 "2 2 ${grant#2 1 }\n"
check bad-pci 10 "2 1 0001:ab:00.8 ${grant#*00.0 }\n"
check short-uuid 10 "${grant% GPU-*} GPU-00112233 ${grant#*eeff }\n"
check mig 10 "${grant% GPU-*} MIG-${grant#*GPU-}\n"
check zero-uuid 10 "${grant% GPU-*} GPU-00000000-0000-0000-0000-000000000000 ${grant#*eeff }\n"
check odd-uuid 10 "${grant% GPU-*} GPU-00112233-4455-6677-8899-aabbccddeef ${grant#*eeff }\n"
check bad-hex-uuid 10 "${grant% GPU-*} GPU-00112233-4455-6677-8899-aabbccddeegf ${grant#*eeff }\n"
check mixed-uuid 0 "${grant% GPU-*} GPU-00112233-4455-6677-8899-AabBCCddeEfF ${grant#*eeff }\n"
check path 10 "${grant% mlx*} ../mlx5_7 1 0123456789abcdef\n"
check long-name 10 "${grant% mlx*} abcdefghijklmnop 1 0123456789abcdef\n"
check bad-port 10 "${grant% 1 *} 257 0123456789abcdef\n"
check zero-guid 10 "${grant% *} 0000000000000000\n"
check uppercase-guid 10 "${grant% *} 0123456789ABCDEF\n"

check matching 0
check single 0 "1 0 ${grant#2 1 }\n"
check all 0 "8 7 ${grant#2 1 }\n"
check padded-domain 0
check noisy 0
check count-mismatch 12
for fault in init count get uuid pci zero-uuid-reply invalid-bus; do check "$fault" 11; done
check uuid-mismatch 13
check other-grant 13 "${grant% GPU-*} GPU-00112233-4455-6677-8899-aabbccddeefe ${grant#*eeff }\n"
check function 13
check domain 13 "2 1 0002:ab:00.0 ${grant#*00.0 }\n"
for fault in retain push current other-device alloc fill sync copy corrupt; do check "$fault" 14; done
for fault in free pop other-context release; do check "$fault" 22; done

check list 15
for fault in empty-list missing duplicate; do check "$fault" 16; done
check other-name 16 "${grant% mlx*} mlx5_8 1 0123456789abcdef\n"
check list-denied 17
check open-denied 17
check open 18
check unknown-open 18
for fault in unreadable not-pci; do check "$fault" 21; done
for fault in wrong-nic bridge; do check "$fault" 24; done
check other-nic 24 "${grant% 0002:*} 0002:bc:00.0 mlx5_7 1 0123456789abcdef\n"
check close 22
check device-denied 17
check port-denied 17
for fault in device no-port port gid-query missing-state missing-layer; do check "$fault" 18; done
check down 19
check ethernet 19
for fault in no-gids zero-gid zero-half prefix; do check "$fault" 23; done
check guid 20
check other-guid 20 "${grant% *} 0123456789abcdee\n"
echo "PASS: $checks synthetic access probe cases (no hardware)"
checks=0
# Each row is a grant position, not the observed CUDA ordinal. The fixture
# exposes devices in order B,C,A, so an A,B,C launch needs ordinals 2,0,1.
(
    export WORKER_FIXTURE=1 CUDA_VISIBLE_DEVICES=6,5,7
    a='3 0 000c:00:00.0 GPU-00000001-0000-4000-8000-000000000008 0108:00:00.0 mlx5_ib7 1 000000000000006c'
    b='3 1 000b:00:00.0 GPU-00000001-0000-4000-8000-000000000007 0107:00:00.0 mlx5_ib6 1 000000000000006b'
    c='3 2 000a:00:00.0 GPU-00000001-0000-4000-8000-000000000006 0106:00:00.0 mlx5_ib5 1 000000000000006a'
    check cycle 0 "$a\n$b\n$c\n" --cuda-order
    check cycle 10 "$a\n$b\n" --cuda-order
    check cycle 10 "$a\n$c\n$b\n" --cuda-order
    check cycle 10 "$a\n$b\n$c\n$c\n" --cuda-order
    check cycle 13 "$a\n$b\n3 2 000a:00:00.1 ${c#*00.0 }\n" --cuda-order
    echo "PASS: $checks rank-order cases including a three-GPU permutation and a changed PCI function"
)
check pointer 0 "$grant\n" --registration cuda-pointer
check export 0 "$grant\n" --registration dmabuf
RDMAV_ALLOW_DISASSOC_DESTROY=1 check masked-cleanup 30 "$grant\n" --registration dmabuf
MLX4_DEVICE_FATAL_CLEANUP=1 check legacy-cleanup 30 "$grant\n" --registration cuda-pointer
RDMAV_ALLOW_DISASSOC_DESTROY=1 check matching 0
check invalid 10 "$grant\n" --registration auto
check missing-method 10 "$grant\n" --registration
for method in dmabuf cuda-pointer; do
    check uuid-mismatch 13 "$grant\n" --registration "$method"
    check wrong-nic 24 "$grant\n" --registration "$method"
    check down 19 "$grant\n" --registration "$method"
    check guid 20 "$grant\n" --registration "$method"
    for fault in alloc copy corrupt overflow; do check "$fault" 14 "$grant\n" --registration "$method"; done
    check pd 25 "$grant\n" --registration "$method"
    check pd-denied 17 "$grant\n" --registration "$method"
    check mr-denied 17 "$grant\n" --registration "$method"
    for fault in mr mr-unknown; do check "$fault" 26 "$grant\n" --registration "$method"; done
    for fault in deregister dealloc-pd free release close; do check "$fault" 22 "$grant\n" --registration "$method"; done
done
check sync-memops 27 "$grant\n" --registration cuda-pointer
for fault in old-driver driver-query no-dmabuf attr-query; do
    check "$fault" 28 "$grant\n" --registration dmabuf
done
for fault in export-failed export-empty; do check "$fault" 29 "$grant\n" --registration dmabuf; done
check fd-close 22 "$grant\n" --registration dmabuf
echo "PASS: $checks synthetic GPU registration cases (no hardware)"

# Supply AGENT CHECKER [--mpi] to include the operator and worker commands.
if [ "$#" -gt 0 ]; then
    python3 -B test/verify-worker-access.py "$@" --driver-fixture "$work/fixture"
    python3 -B test/verify-pairing.py "$1" --driver-fixture "$work/fixture"
    python3 -B test/verify-pxn.py "$1" --driver-fixture "$work/fixture"
    python3 -B test/verify-pxn.py "$1" --driver-fixture "$work/fixture" --single-port
fi
