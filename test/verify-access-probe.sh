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
build -L"$CUDA_HOME/lib64/stubs" -lcuda -libverbs -o "$work/agco-access-probe"
build test/access-probe/devices.c -Wl,--wrap=realpath -o "$work/fixture"
# Fail before execution if a fortified libc symbol bypasses the sysfs stand-in.
nm -u "$work/fixture" >"$work/imports"
if grep -Eq 'realpath| (cu[A-Z]|ibv_)' "$work/imports"; then
    echo 'Fixture has unresolved device or sysfs calls' >&2
    exit 1
fi

grant='2 1 0001:ab:00.0 GPU-00112233-4455-6677-8899-aabbccddeeff 0002:bc:00.1 mlx5_7 1 0123456789abcdef'
printf 'agco-access-v1 ok\n' >"$work/ok"
checks=0
check() {
    scenario=$1 expected=$2 input=${3-"$grant\n"}
    shift 2
    if [ "$#" -gt 0 ]; then shift; fi
    status=0
    printf '%b' "$input" | SCENARIO=$scenario "$work/fixture" "$@" >"$work/out" 2>"$work/err" || status=$?
    if [ "$status" -ne "$expected" ] || [ -s "$work/err" ] ||
       { [ "$expected" = 0 ] && ! cmp -s "$work/ok" "$work/out"; } ||
       { [ "$expected" != 0 ] && [ -s "$work/out" ]; }; then
        echo "$scenario: expected $expected, got $status or unexpected output" >&2
        exit 1
    fi
    checks=$((checks + 1))
}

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

# Supply AGENT CHECKER [--mpi] to include the operator and worker commands.
if [ "$#" -gt 0 ]; then
    python3 -B test/verify-worker-access.py "$@" --driver-fixture "$work/fixture"
    python3 -B test/verify-pairing.py "$1" --driver-fixture "$work/fixture"
    python3 -B test/verify-pxn.py "$1" --driver-fixture "$work/fixture"
    python3 -B test/verify-pxn.py "$1" --driver-fixture "$work/fixture" --single-port
fi
