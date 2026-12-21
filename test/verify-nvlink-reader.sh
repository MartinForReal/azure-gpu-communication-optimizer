#!/bin/sh
# CPU only. Link the production binary, but execute only the fixture build.
set -eu
CUDA_HOME=${CUDA_HOME:-/opt/cuda}
cd "$(dirname "$0")/.."
work=$(mktemp -d /tmp/agco-nvlink.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
CUDA_HOME="$CUDA_HOME" sh scripts/build-nvlink-reader.sh "$work/tools"
if CUDA_HOME="$CUDA_HOME" sh scripts/build-nvlink-reader.sh "$work/tools" 2>/dev/null; then
    echo 'NVLink build overwrote an existing output directory' >&2
    exit 1
fi
gcc -std=gnu11 -O2 -Wall -Wextra -Werror -I"$CUDA_HOME/include" worker/nvlink.c \
    test/access-probe/nvml.c -o "$work/fixture"
nm -u "$work/fixture" >"$work/imports"
if grep -Eq ' nvml' "$work/imports"; then
    echo 'Fixture has unresolved NVML calls' >&2
    exit 1
fi

uuid=GPU-00112233-4455-6677-8899-aabbccddeeff
grant="$uuid 0001:ab:00.0"
fixture_dir=$work/trial
checks=0
check() {
    scenario=$1 expected=$2 input=${3-"$grant\n"}
    shift 2
    if [ "$#" -gt 0 ]; then shift; fi
    status=0
    printf '%b' "$input" | NVLINK_FIXTURE=$scenario NVLINK_FIXTURE_DIR=$fixture_dir \
        "$work/fixture" "$@" >"$work/out" 2>"$work/err" || status=$?
    if [ -s "$work/err" ] || [ "$status" -eq 99 ]; then
        echo "$scenario: unexpected diagnostics or fixture contract violation" >&2
        exit 1
    fi
    if [ "$expected" = failure ]; then
        if [ "$status" -eq 0 ] || [ "$status" -ge 126 ] || [ -s "$work/out" ]; then
            echo "$scenario: expected a silent failure, got $status or unexpected output" >&2
            exit 1
        fi
    else
        if [ "$status" -ne 0 ] || ! IFS=' ' read -r _ _ _ tx_time rx_time <"$work/out"; then
            echo "$scenario: expected a snapshot, got $status or missing output" >&2
            exit 1
        fi
        printf 'agco-nvlink-v1 %s %s %s\n' "$expected" "$tx_time" "$rx_time" >"$work/ok"
        if ! cmp -s "$work/ok" "$work/out" ||
           ! grep -Eq '^agco-nvlink-v1 [0-9]+ [0-9]+ [1-9][0-9]* [1-9][0-9]*$' "$work/out"; then
            echo "$scenario: malformed snapshot or unexpected values" >&2
            exit 1
        fi
    fi
    checks=$((checks + 1))
}

check matching '200 100'
check plain-domain '200 100'
check zeros '0 0'
check large-values '18446744073709551614 100'
check bad-input failure "$grant\n" extra
check bad-input failure ''
check bad-input failure "$grant"
check bad-input failure "$grant\r\n"
check bad-input failure "$grant\n$grant\n"
check bad-input failure "$grant\nx"
check bad-input failure "$grant\000\n"
check bad-input failure "$uuid  0001:ab:00.0\n"
check bad-input failure "$uuid\t0001:ab:00.0\n"
check bad-input failure "$uuid 00000001:ab:00.0\n"
check bad-input failure "$uuid 0001:AB:00.0\n"
check bad-input failure "$uuid 0001:ab:20.0\n"
check bad-input failure "$uuid 0001:ab:00.8\n"
check bad-input failure 'GPU-00112233 0001:ab:00.0\n'
check bad-input failure 'GPU-00112233-4455-6677-8899-AABBCCDDEEFF 0001:ab:00.0\n'
check bad-input failure 'GPU-00112233-4455-6677-8899_aabbccddeeff 0001:ab:00.0\n'
check bad-input failure 'GPU-00000000-0000-0000-0000-000000000000 0001:ab:00.0\n'
check bad-input failure "MIG-${uuid#GPU-} 0001:ab:00.0\n"
check unknown-uuid failure 'GPU-00112233-4455-6677-8899-aabbccddeefe 0001:ab:00.0\n'
check wrong-bdf failure "$uuid 0001:ab:01.0\n"
for fault in init null-handle uuid-mismatch uuid-case uuid-trailing uuid-unreadable \
    domain-mismatch function-mismatch pci-unterminated pci-unreadable query-unreadable \
    missing-field field-denied changed-field per-link type-uint type-double sentinel \
    stale future zero-time negative-latency shutdown; do
    check "$fault" failure
done

mkdir "$fixture_dir"
for host in 1 2; do
    check trial '200 100' "GPU-0000000$host-0000-4000-8000-000000000008 000c:00:00.0\n"
    check trial '200 100' "GPU-0000000$host-0000-4000-8000-000000000007 000b:00:00.0\n"
done
touch "$fixture_dir/completed"
for host in 1 2; do
    check trial '230 140' "GPU-0000000$host-0000-4000-8000-000000000008 000c:00:00.0\n"
    check trial '230 140' "GPU-0000000$host-0000-4000-8000-000000000007 000b:00:00.0\n"
done
check trial failure 'GPU-00000001-0000-4000-8000-000000000007 000c:00:00.0\n'
echo "PASS: $checks synthetic NVLink reader cases (no hardware)"

if [ "$#" -gt 0 ]; then
    python3 -B test/verify-pxn.py "$1" --nvlink-fixture "$work/fixture"
fi
