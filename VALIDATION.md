# Validation

**Test allocation separately from runtime routing.** The scheduler test runs
without AGCO. The H200 results below measure XML delivery, not DRA scheduling.

## Local diagnostics

After the [Linux build](README.md#build-and-inspect), run
`python3 test/verify-diagnostics.py bin/agent`. The test compares the two
pairing examples and the dedicated eight-NIC request with the embedded
profile. Synthetic sysfs tests distinguish a wrong allocation from a wrong
observed port, check unavailable ports and counter
overflow, reject malformed input and check the retired CLI flags.

Run `python3 test/verify-reporting.py bin/agent` for synthetic same-NUMA
pairs, stale or mismatched rail inputs, cached IB metrics and NFD publication
and cleanup. A separate offline NFD v0.20.1 worker (`-oneshot -no-publish`)
read six generated labels and ignored an expired file. This did not test
NFD master reconciliation, physical rails or production host mounts.

Use `python3 -B test/verify-leaf-group.py bin/agent` for the additional
[opt-in leaf hint](docs/node-discovery.md#optional-leaf-group-for-peer-pods).
It compares two synthetic hosts with different local wiring and the same
required first switches. Eight distinct leaves and one fully shared leaf
produce different groups. Replacing one distinct leaf with another new leaf
changes the group. A partly shared layout, a down port, or missing, expired
or ambiguous evidence must not publish a group.
`--export PATH` saves a short-lived synthetic feature file for a standalone
NFD reader. In a separate offline NFD v0.20.1 run, the local source saw
seven labels including the leaf group, and none from the expired control.
Refreshing the same reporter after a simulated GPU replacement withdrew
the three operator hints but kept four local labels. Refreshing the trusted
inventory restored the group. Reading a file does not prove the cluster
adopted it.

Run [the peer preference test](docs/peer-placement.md#reproduce-the-scheduling-check)
to check the consumer separately. The default Kubernetes v1.37.0 scheduler
in a disposable three-node kind cluster preferred a peer's leaf group when
eligible. A changed peer label changed the choice. The preference did not
override host separation or fabric eligibility. Absent labels, other attempts
and other namespaces supplied no locality bonus. A pending Pod bound when
a host became available. This used synthetic node labels, not GPU hardware.

Run the [multi-worker replay](docs/rail-comparison.md#offline-replay) for the
cross-node join and grant filters. The [four-worker example](docs/rail-comparison.md#compare-worker-placement)
prints a positive fixture only. The ordinary `test/verify-reporting.py bin/agent`
run checks all six comparisons, reordered input, swaps on granted and ungranted
ports, unequal rates, incomplete or shared leaves and stale or changed grants. Run
`python3 -B -m unittest discover -s test -p 'test_sharp_leaves.py'` for the
[SHARP adapter](docs/sharp-leaves.md), including a successful conversion that
the independent comparison rejects as stale. The [paired performance screen](docs/performance-replay.md)
uses separate workload timings. Neither synthetic run qualifies real hardware.

### NCCL trial rehearsal

Run `python3 -B test/verify-trial.py bin/agent` on Linux. It calls the actual
planner, worker wrapper and report commands with simulated rank processes and
PCI reports from the synthetic agent fixture. It exercises one-worker controls,
XML A/B, swapped IB wiring, explicit rail IDs, pruning and wrong-path diagnostics.
`--mpi` adds a real localhost two-rank CPU Allreduce with Open MPI and verifies
that it cannot count as NCCL evidence. The rehearsal checks concurrent rank
lifetimes, process identity, both endpoint ordinals and file digests. It does
**not** load CUDA or NCCL. The [directed rail check](docs/nccl-trial.md#did-nccl-actually-change-the-path)
uses distinct per-port deltas, opposite local adapter order, repeated channels
and a missing reverse direction. An incomplete direction, overlapping or
future run, changed or missing rate and no observed reduction in the pruning
test all withhold A/B timing rows. An XML comparison without a switch map
and a genuine one-worker reduction in a two-worker job still pass. These
checks verify joins, not concurrent transfers.
Use [the trial runbook](docs/nccl-trial.md) for the remaining hardware gate.

The [port preflight](docs/nccl-trial.md#check-the-environment-that-reaches-each-rank)
uses the real PCI reader on a synthetic Linux tree. Removing one RX counter
left eight active ports and the ordinary diagnostic `check` still passed.
`--check-ports` blocked both `check` and `run` before creating any capture.
A readable zero passed. No IB device was needed for the one-worker control.

`python3 -B test/verify-host-counters.py bin/agent` exercises the separate
[operator sampling path](docs/host-counters.md). Two synthetic full PCI trees
feed the Linux reader. Simulated worker views contain two pairs each and no
IB counters. A guarded AllReduce and a peer comparison passed with complete
operator samples. A discontinuity between individually valid intervals,
wrong target, changed endpoint, hidden activity, mixed sources, missing
volume or overlapping collection windows withheld timings. This did not
reproduce a real Linux RDMA namespace or transfer GPU data.

These additional offline checks use the same synthetic host inventory:

- `python3 -B test/verify-pod-groups.py bin/agent` compares [multiple Pods per
  node](docs/pod-groups.md). It distinguishes per-Pod from aggregate rail
  counts, catches swapped grants and reversed rank order, and withholds
  conflicting or stale evidence. This does not test device permissions.
- `python3 -B test/verify-placement.py bin/agent` runs the [six-pair rehearsal](docs/nccl-trial.md#compare-six-worker-pairs)
  through the baseline rank wrapper. It checks both directions on two rails,
  restricted worker views, historical expiry, altered controls, failed results
  and repeated attempts. These simulated ranks do not measure GPU performance.
- `python3 -B test/verify-pairing.py bin/agent` runs the [four-run crossover](docs/pairing-trial.md).
  It deliberately swaps HCA order on the second worker. It verifies the
  benchmark child's exact GPU ordinal, unchanged visibility and fixed port,
  and checks both endpoint logs and isolated counters. Two otherwise valid
  plans from different rails must not pass the common launch check. A changed
  CPU mask or loader setting changes the setup digest. The [native probe
  rehearsal](#worker-access) repeats this with synthetic driver calls.
- `python3 -B test/verify-pxn.py bin/agent` exercises [send relays](docs/pxn-trial.md)
  across two workers with opposite IB enumeration, including a mismatched
  proxy index and a slower default. Repeat with `--single-port` to expose just
  one granted HCA per worker. Use `--example` for the synthetic input shape
  only. Check local P2P and SHM records independently of NET paths.

### Native benchmark startup

[Build and check the benchmark](docs/nccl-trial.md#build-and-check-the-real-benchmark-before-allocating-gpus)
separately from the synthetic CI tests. A local, non-root Linux x86-64 build
used Ubuntu 24.04, GCC 13.3, CUDA 12.9, Open MPI 4.1.6 and matching NCCL
2.32.7 development/runtime packages. The pinned MPI executable contained
`sm_90` device code and loaded `libmpi.so.40`, `libcudart.so.12` and
`libnccl.so.2`. Two ranks reached NVIDIA's [device-report boundary](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/util.cu#L728-L792)
without a GPU driver. The version banner matched the [test pin](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/Makefile#L86-L92);
CUDA enumeration failed, so AGCO correctly withheld a result. A separate
non-MPI build failed the startup check. No NCCL collective ran.

In these builds CUDA 12.9 headers conflicted with the math declarations on a
glibc 2.41 builder. The Ubuntu builder used glibc 2.39. A source-only header
copy also lacked a required GPUNetIO header; use the full development package.
These are observed build constraints, not a platform support matrix.

### Peer matrix and CPU dispatch

The [peer test](docs/peer-matrix.md) keeps one NCCL communicator. It changes
destinations, **not** the launcher's rank-to-GPU assignment. The following
checks establish three different things:

1. **Wrapper and analysis.** CI runs `python3 -B test/verify-peer-matrix.py bin/agent`.
   The synthetic worker verifies the exact CLI, complete matrix, executable
   digest, unset overrides and no preflight writes. A paired capture with
   changed bytes, a replaced Pod, wrong child PID, interleaved rank blocks,
   overlapping samples, a missing direction, ring-only setup, insufficient
   port volume, an error count or a failed rank cannot yield a comparison.
   Extra ring setup cannot substitute for or erase valid peer directions.
   In a two-channel fixture, removing both endpoints of one channel used to
   leave a valid-looking direction. Now that incomplete direction, unknown
   channel counts and noncontiguous channel sets withhold comparison.
   For [peer rail verification](docs/peer-matrix.md#4-did-the-selected-ports-belong-to-the-same-rail),
   the same synthetic four-rank setup yielded zero unequal endpoint pairs
   with aligned wiring and four with the second worker's rail mapping swapped.
   This held for both a direct and a relayed exchange. It exercises evidence
   handling, not physical rewiring. Unknown leaves did not invent a match.
   Missing ports, stale grants or inconsistent rank order withheld timings.
   This uses synthetic device and log records, not driver calls.
2. **Real binary, no GPU.** Use the [benchmark builder](docs/nccl-trial.md#build-and-check-the-real-benchmark-before-allocating-gpus)
   with `--with-peers`. The optional local startup check on a CPU host
   uses the same two-rank negative control as AllReduce. Both MPI binaries
   built with Hopper code, printed the pinned banner and stopped at device
   enumeration with CUDA hidden. Neither was credited as a completed run.
3. **Upstream dispatch, CPU payload.** The [test adapter](test/peer-dispatch.cc)
   compiles the pinned [alltoallv host implementation](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/alltoallv.cu#L479-L521)
   directly. It checks matrix parsing, counts and the actual grouped send and
   receive calls. Test functions record the arguments instead of linking
   NCCL. Local MPI then transfers and verifies every byte of the selected
   16 MiB payload. Two processes exercised the local pattern; 4, 8 and 16
   processes each exercised both matched and rotated patterns on one machine.
   No GPU transport, cross-host route or performance result was measured.

For checks 2 and 3 use the same trusted CUDA, NCCL and Open MPI build paths
and runtime search paths as the builder. Run as a non-root user with an
Open MPI launcher on an isolated Linux CPU host. The dispatch test uses
up to 16 localhost processes and requires `nvcc`, `g++`, `nm`, CUDA runtime
registration and MPI. It does not install packages or load a GPU driver
to transfer data.

```sh
python3 -B test/verify-peer-matrix.py bin/agent --benchmark "$PWD/bin/peer-benchmark/alltoallv_perf"
sh test/run-peer-dispatch.sh "$NCCL_TESTS_ROOT"
```

### Two-worker SSH rehearsal

**Check the remote rank's environment before spending a GPU window.** A
separate local rehearsal used one launcher and two isolated worker containers
on a private Docker network. Ubuntu 24.04, Open MPI 4.1.6, OpenSSH on port
2222, non-root processes, synthetic device inventory. No published ports,
cluster credentials, GPU or RDMA devices. This was not an AKS deployment.

```text
Worker container with explicit XML setting
    → launch by SSH, no export      → 4/4 ranks saw no XML
    → export the shared path        → 4/4 ranks matched the reference
    → no export, native file only   → both baseline ranks found the file
```

The [access check](docs/worker-access.md#open-mpi-one-launch-across-the-workers)
and both registration methods ran on two ranks per worker with synthetic
drivers. Swapped per-worker files stopped the launcher with `wrong_target`.
The original benchmark preflight accepted a read-only capture target and a
worker missing CUDA and NCCL library search paths. The latter exited 127 at
launch. With the [new checks](docs/nccl-trial.md#check-the-environment-that-reaches-each-rank),
both `check` and `run` withheld these cases before creating captures. Restoring
the worker library paths let the pinned benchmark reach the expected no-GPU
failure on each worker, not an NCCL result.

Using a CPU MPI program in place of the GPU benchmark, the rank wrapper
completed a 4 MiB Allreduce per rank with one and two ranks per worker.
Every element matched. Separate worker captures were collected over SSH
before cleanup and the recorded digests matched. `inspect` correctly rejected
the CPU output. The explicit vs native `pair --delivery` tests use **synthetic**
NCCL logs. A separate Windows replay accepted Linux-generated synthetic A/B
captures with an absolute Linux XML path and reversed worker directory order.
No injection, GPU traffic or speedup was measured by this exercise.

### Native NCCL path model

**A local path can change even when vNUMA stays the same. Relabeling distinct
rails alone need not change a ring.** This optional CPU regression uses pinned
[NCCL 2.32.7-1 source](https://github.com/NVIDIA/nccl/tree/351f33fd087e0c4d0cfb99f1c61dc13da7996c28).
It is separate from the simulated log tests in CI. It does not measure speed.

```text
Same endpoints, same two CPU groups       Nearest NET choices per GPU
NDv5 reference  GPU -- bridge -- IB       1 PIX     direct eligible
Flat control    GPU -- CPU ---- 4 IB      4 PHB     direct ineligible
```

The [fixture](test/verify-nccl-model.py) attaches synthetic GPU and network
records to a copy of the reference XML. The flat control removes only the
intermediate bridges. It is a counterexample, not a claim about all Azure
guests. All eight reference pairs were unique, including when two NIC device
numbers were swapped. With the NIC capability off on one slot, seven kept
their unique PIX path. These are [NCCL path and GDR decisions](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/paths.cc#L734-L877),
not proof that a VM supports GPUDirect RDMA.

In a separate **fixed-port** case, one local GPU participated and only one
NET was eligible. For each of the eight ports, the harness tried each of
the four GPUs in the same XML CPU group. With the reference GPU, NCCL
reported PIX and GDR eligibility for send and receive in **8/8** cases. With
the other GPUs, it reported PHB and neither direction eligible in **24/24**
cases. There was no other local GPU rank for an NVLink relay. This checks
the local path model on one side of a two-worker job, **not** transport
initialization, actual DMA, switch placement or elapsed time.

With **two local GPU ranks and one eligible NET**, the same model ran the
[host ring search](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L1245-L1468)
and [graph NET selection](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L1576-L1594).
The synthetic ranks were 11 and 4, GPU device indexes 6 and 2, and NET index
23. With synthetic NVSwitch connectivity, NCCL chose the paired GPU as ring
entry and the other GPU as exit on both channels. Swapping the eligible NIC
reversed these roles. The exit used the paired GPU as its send proxy with
GDR eligibility. Setting `NCCL_PXN_DISABLE=1` kept the ring order and ports
but changed the send proxy to self and removed send GDR eligibility at the
exit. In the default case the modeled nonpaired GPU-to-NET path was PXN,
but the reverse NET-to-GPU path stayed PHB. Removing the NVLinks also
removed the relay, and could change ring order. These observations precede
remote graph exchange; they do not prove final channel use or bandwidth.

The [host harness](test/nccl-model.cc) assumes working GPU peer access. The
ring case adds synthetic NVSwitch links and calls NCCL's [local ring search](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L1245-L1468)
for one host of a multi-host job. With eight distinct effective rail IDs on
one plane, assigning a different permutation of distinct IDs changed **none**
of the eight local rank/NET sequences under either policy. For this fixture,
`NCCL_CROSS_NIC=2` chose different start and end NICs on 8/8 local channels;
`0` did so on 0/8. As a sensitivity check, assigning all eight ports one
synthetic rail ID instead changed the strict search to 8/8 different endpoint
NICs: the constraint is rail equality, not NIC equality. This is **not** a
recommended assignment or a claim about a real fabric. None of these ratios
are inter-host crossing counts: the
[connect stage](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/connect.cc)
can exchange rings. The test does not run that stage, device discovery, real
peer checks, transport setup or any collective. Compare [both ends on real
workers](docs/nccl-trial.md#did-nccl-actually-change-the-path) before tuning.

From this checkout on Linux, supply a trusted, clean NVIDIA/NCCL checkout,
CUDA 12.8 headers (including CRT, CCCL and NVML), GNU Make, G++ with C++17
and Python 3.10+. Check the source pin yourself before running the build:

```sh
set -eu
test "$(git -C "$NCCL_ROOT" rev-parse HEAD)" = 351f33fd087e0c4d0cfb99f1c61dc13da7996c28
test -z "$(git -C "$NCCL_ROOT" status --porcelain)"
sh test/run-nccl-model.sh "$NCCL_ROOT" "$CUDA_HOME/include"
```

The [optional builder](test/run-nccl-model.sh) compiles selected host-side
translation units in a temporary directory. It does not fetch a dependency,
link a GPU runtime or load your NCCL configuration. Use only the synthetic
input generator. Do not feed it guest captures or reuse its mock NVML table in
a worker. The hardware kit does not depend on this test.

#### Peer rank order

**The model can select the same NIC through a different GPU.** The native
CPU model above also calls NCCL 2.32.7's [point-to-point selection](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L1576-L1648)
with no collective graph. It follows the [send and receive arguments](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/net.cc#L309-L371)
on channel zero. The fixture supplies a synthetic peer NVML device index for
each of eight matching rank positions. It keeps all eight local GPU–NIC
pairs and the NVSwitch fixed. Local NET device numbers run in reverse order.

| Local rank assignment | `NCCL_CROSS_NIC` | PXN | Peer GPU selected as proxy | NET outside peer slot | Send GDR eligible |
|---|---|---|---:|---:|---:|
| Matching positions | 2 | Default | 0/8 | 0/8 | 8/8 |
| Last two swapped | 2 | Default | 2/8 | 0/8 | 8/8 |
| Last two swapped | 2 | Disabled | 0/8 | 2/8 | 8/8 |
| Matching positions | 2 | Disabled | 0/8 | 0/8 | 8/8 |
| Last two swapped | 0 | Disabled | 0/8 | 0/8 | 6/8 |
| Matching positions | 0 | Disabled | 0/8 | 0/8 | 8/8 |

The peer's slot means the local reference pair at the peer's modeled NVML
index, **not a verified physical rail**. The receive choice stayed local.
NCCL maps the peer index to a [local topology device](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/topo.h#L286-L298),
not to the launcher's CUDA ordinal. With PXN disabled, `CROSS_NIC=0`
still selected the peer-index NET. For the two swapped ranks that NET
was no longer local to the sender, and [send GDR eligibility](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/paths.cc#L494-L556)
was lost. Different wiring or partial grants
can break that correspondence. This test has no remote transport, real
GPU, packet or timing result. It does not recommend disabling PXN or
assume that a collective communicates between equal local ranks.

### Late InfiniBand driver

`go test -race -run '^TestLateIBDriver$' .` advances the normal inventory
refresh loop in virtual time against synthetic NDv5 PCI devices. After NRI
synchronization, `/readyz` stayed at 200 and new GPU containers got an XML
proposal even before the IB driver exposed a port or a verbs device. The
opt-in NIXL hint appeared after both matched, disappeared after detachment
and returned only for the new device after renumbering. These observations
are **after refresh**, not guarantees during a reload. The test calls the
NRI callbacks directly. It does not install a driver or start a real worker.
See [AKS driver ownership](docs/operations.md#who-supplies-infiniband-on-aks).

## Worker access

Test [the opt-in checker](docs/worker-access.md) in three steps. Use a fresh
Linux `bin/agent` build, Go, Python 3.10+ and a non-root account. [CI](.github/workflows/ci.yml)
includes the first two checks without MPI. The third is a local rehearsal.

```sh
CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o bin/agco-access ./cmd/agco-access
python3 -B test/verify-worker-access.py bin/agent bin/agco-access
```

1. **Assignment and invocation.** The command above exports one Pod's
   expected pairs from a synthetic split allocation. It checks target, expiry,
   visibility, rank order, bounded replies and error reporting with a substitute
   probe. Exercise both rank environment and `--identity-dir`. Missing files,
   stale identities and conflicts fail before device checks. The v1 file
   cannot opt a rank into registration. A v2 file, launcher method and
   method-specific reply must agree. No CUDA or InfiniBand (IB) libraries
   are required for this first check.
2. **Native probe.** [Build the payload](docs/worker-access.md#1-build-and-stage-the-tools),
   then run `sh test/verify-access-probe.sh bin/agent bin/access-payload/agco-access --mpi`
   from this checkout. This links the real probe against the development
   libraries but runs a test build with simulated CUDA, verbs and sysfs calls.
   It checks identity and cleanup failures, then exercises the operator,
   checker and native probe together. An unresolvable NIC endpoint is
   `unknown`; a different observed PCI address is a `mismatch`. `--mpi`
   adds two real local Open MPI processes with simulated devices, first with
   inherited identity and then with only the three files. It also runs both
   [registration methods](docs/memory-registration.md) on both ranks. Omit
   `--mpi` if Open MPI is not installed.
   For [rank order](docs/worker-access.md#which-cuda-ordinal-matches-each-rank),
   a reversed two-GPU fixture first fails the normal access check. The two
   MPI processes agree on `[1,0]`; after the test launcher reorders the same
   devices, both report `[0,1]` and pass the independent access check. The native three-GPU
   cycle yields `[2,0,1]`, not its inverse. A denied adapter can still yield a
   GPU order but cannot pass the ordinary check.
3. **Delivery.** Build the staging image as in step 2. With local Docker,
   kind, kubectl and the [pinned kind and Ubuntu images](test/verify-worker-delivery.py)
   already cached, run `python3 -B test/verify-worker-delivery.py agco-access-stager:trial`.
   The test creates and removes a disposable CPU-only cluster with a private
   kubeconfig. A non-root init staged both files. A different non-root user ran
   `--version` on a read-only mount. An unmodified control container had no
   tools. Three other workers must start **before** private input is available.
   Each test launcher waits for a synthetic assignment bound to its actual
   Pod UID, then runs `--grant`. Check three outcomes: the native probe with
   confirmed missing libraries must report `unknown` / `probe_unavailable`;
   two test-only responders distinguish ordinary access from a requested
   DMA-BUF registration. They use projected Pod UIDs alongside two synthetic
   identity files, separately from the later grants. The responders are
   not included in the build or worker image.

The native Linux rehearsal also tests optional symbol resolution with the
real loader and simulated providers. The access check does not require the
DMA-BUF symbol. A different verbs symbol version or missing CUDA export
withholds DMA-BUF, without falling back. The fixture exercises a 64 KiB
region inside an unaligned allocation above 4 GiB, verifies the requested
access mask, and rejects denied imports, wrong endpoints, missing capabilities,
failed cleanup and policies that could mask errors. CUDA 12.8 and 12.9
development builds on Ubuntu 24.04 with rdma-core 50 used only `IBVERBS_1.1`
as a mandatory verbs ABI. The highest required glibc symbol version stayed
at `GLIBC_2.34`. Removing the DMA-BUF declaration in a local build selected
the compatibility mode. These checks do not test every older worker image.

These checks used local Open MPI and simulated torchrun rank variables, not
a live torchrun job. See the separate [SSH rehearsal](#two-worker-ssh-rehearsal).
They did not exercise
device allocation, real GPU memory registration, peer connectivity, NCCL
or performance. Repeat in the actual worker image
with real grants. Verify the application's own rank bindings and [measure
traffic separately](docs/nccl-trial.md#did-nccl-actually-change-the-path).

## NVLink counter rehearsal

With the NVML development header and stub in `CUDA_HOME`, run
`sh test/verify-nvlink-reader.sh bin/agent` from the checkout on Linux.
This links the optional native reader, but executes only a test build with
synthetic NVML responses. The process test covers complete GPU identity,
aggregate scope, partial failures, timestamps, zero and missing data. It
repeats the four-rank PXN comparison and rejects stale, reset and wrong-rank
samples. No NVML stub goes into a worker. Actual counter access on AKS is
unverified. See the [opt-in procedure](docs/pxn-trial.md#optional-nvlink-payload-counters).

## Scheduler validation

Run `python3 test/verify-dra.py` with Python 3.10+, Docker, kind and kubectl.
The [harness](test/verify-dra.py) creates and deletes two disposable clusters
in sequence using private kubeconfigs. It installs neither AGCO nor real device
drivers. It checks the API server and scheduler flags for each run.

**Multi-NIC allocation.** The local Kubernetes v1.37.0 test starts with a
count-only control in a separate synthetic pool. It requires seven ordinary
results and one with a `shareID`. No real device plugin supplies these devices.
The [NDv5 network request](examples/ndv5-dedicated-ib.json) instead produced:

```text
7 eligible PCI functions + shareable, alias and invalid candidates → Pending
Next inventory generation supplies all 8 → same Pod allocated all 8
Another Pod asks for 1                   → Pending
Separate run, 2 Pods asking for 4 each   → disjoint sets covering all 8
```

The invalid alternatives included Ethernet, a non-RDMA device and an
out-of-profile address. The test checks driver, pool and device IDs, resolves
each to its PCI address and compares sets, not order. DRA device sharing is
separate from the classic RDMA Shared Device Plugin. Neither that plugin nor the SR-IOV
plugin ran here. These are synthetic network allocations, not evidence of
GPU locality, exclusive physical uplinks, working IB or a performance change.

With `DRADerivedAttributes` off and on, the [direct example](examples/pcie-root.json)
requires a valid shared PCIe root and native IB attributes. The gate-off test
also exercises each request separately: a valid but unequal sibling can be
allocated alone, but missing, empty, integer and placeholder roots cannot.
The NIC controls reject non-RDMA, Ethernet and missing encapsulation. This
does not test whether a guest's PCIe root describes physical locality.

On kind (Kubernetes v1.37.0 node image, `DRADerivedAttributes` enabled), the
real controller created claims from the [native templates](docs/dra-scheduling.md).
The scheduler saw synthetic GPU and RDMA devices with distinct guest PCI roots.
For group 05, the test kept the same two candidate devices in all four trials:

```text
Guest PCI root equality        -> Pending: pci0009:00 differs from pci0105:00
Claim annotation only          -> Pending despite annotation reaching the claim
Override + guest root selector -> Pending: selector still saw pci0105:00
Override without that selector -> GPU 05 + NIC 05; both roots unchanged in slices
```

The [override](docs/dra-scheduling.md#override-a-misleading-pci-root-constraint)
changes only the constraint's view. The normal templates then ran separately:

```text
Exact 04         -> GPU 04 + NIC 04
Exact 04 again   -> Pending, even with pair 01 free
Derived          -> GPU 01 + NIC 01
Derived again    -> Pending, only GPU 02 and RDMA NIC 03 free
```

A non-RDMA candidate at NIC address 02 did not satisfy the request.
The test checks claim status, binding and unschedulable conditions. It stops
before device preparation. It does not establish AKS support, actual driver
schemas, container start, connectivity or speed. For a live trial, inspect
[each stage](docs/operations.md#where-did-the-worker-stop).

## Hardware validation (NDv5 H200, 2026-12-15)

[Kevin Cho (@chokevin)](https://github.com/chokevin) tested `v0.1.0-alpha.4`
and contributed [PR #1](https://github.com/MartinForReal/azure-gpu-communication-optimizer/pull/1).
See [the NDv5 H200 hardware validation report](docs/hardware-validation-ndv5-h200.md)
for live 2 × `Standard_ND96isr_H200_v5` results (single-pod mount/control check,
Manual `ConfigMap` vs AGCO `NCCL_TOPO_DUMP_FILE` equivalence, 5× interleaved
AllReduce repeats with `-c 1`, and override/sidecar/subset/restricted-HCA/1-GPU
edge cases).

## UCX selection

On clean Linux with `libucp.so.0`, run `python3 -B test/verify-ucx-binding.py bin/agent`.
This calls `--plan` using synthetic sysfs and passes the resulting settings
to UCX's native configuration reader in isolated processes. Ubuntu UCX
1.16.0 returned these values locally:

| Supplied setting | Null prefix | `NIXL` prefix |
| --- | --- | --- |
| Neither | `all` | `all` |
| Scoped only | `all` | Scoped port |
| Process-wide only | Global port | Global port |
| Both, different (test only) | Global port | Scoped port |

AGCO never supplies both. The test checks the parser and loaded library
identity, not which [prefix a NIXL build requests](docs/user-guide.md#nixl-or-vllm-experimental).
It creates no UCX endpoint and transfers no KV data. Verify the loaded
backend, selected data port, correctness and latency on the target workers.

In a disposable CPU-only kind 1.36.4 cluster, a Helm upgrade with
`--reuse-values` from the previous chart (no `allowUCX` key) kept direct
UCX off. Enabling and then disabling it added and removed the agent flag.
No DaemonSet agent was scheduled on the CPU node. The separate CDI check
below verifies the resulting process settings with a local test agent.

## Containerd CDI ordering

`test/verify-chart.sh` creates a **disposable** kind cluster and checks the
packaged chart through default installation, admission enablement, a switch to
`auto` with admission disabled, rollback to `opt-in` and uninstall. On a CPU
node the DaemonSet must schedule zero agents. To avoid kubelet garbage-collecting
direct CRI sandboxes, the harness stops kubelet **only on that temporary kind
node, after the Kubernetes checks**. Its exit trap removes the cluster.
Never run the fixture against a shared node.

`test/verify-cdi.py` then runs the built agent against containerd on the
temporary node. It checks default versus auto `--plan`, NRI readiness and
the final OCI spec from `crictl create` and `inspect`. The fixtures supply
synthetic PCI inventory and CDI device declarations, not host GPU devices.
The harness rejects collisions with real paths or kernel device numbers;
an unrelated adapter such as a runner's `uverbs0` does not invalidate a test.

| Container | Auto mode expectation |
| --- | --- |
| Unmarked GPU + NIC, or GPU alone | One read-only XML mount, no NIC hints |
| GPU + NIC and explicit NIXL request, inference enabled | XML and `NIXL_UCX_NET_DEVICES=mlx5_7:1` |
| GPU + NIC and current `ucx` request, inference and direct UCX enabled | XML and `UCX_NET_DEVICES=mlx5_7:1` |
| `ucx` without assigned verbs, legacy-only request or existing empty UCX setting | XML only; preserve any user setting |
| Explicit opt-out, excluded namespace, CPU only or NIC only | No adjustment |
| Existing `NCCL_TOPO_FILE` | Preserve user setting, no AGCO mount |

The test containers are never started. This checks that CDI devices are
visible to NRI on the tested runtime, not a live DRA allocation, actual bind
mount, NCCL consumption, GPU traffic or AKS compatibility.

## Original local validation, 2026-12-14

No AKS deployment, GPU benchmark, hardware qualification or registry push.
All CUDA and InfiniBand inventory inputs below were synthetic.

## Repeatable checks

Run `./test/verify-optional-admission.ps1` in PowerShell with Helm installed
to check agent-only and opt-in rendering without a cluster. This checks the
resource kinds and version guard, not API server evaluation of the policy.

1. Run `go test -race -shuffle=on -count=10 -cover ./...` and `go vet ./...`
   on Linux. Alternatively use the Docker builder stage:

   ```sh
   docker build --target build -t agco-build:validation .
   docker run --network none --rm agco-build:validation go test -race -shuffle=on -count=10 -cover ./...
   docker run --network none --rm agco-build:validation go vet ./...
   docker build -t azure-gpu-topology:local-validated .
   docker run --rm --read-only --network none --cap-drop ALL azure-gpu-topology:local-validated --profile --sku Standard_ND96isr_H100_v5
   ```

   Passed: 10 shuffled race-enabled repetitions, 69.7% statement coverage,
   vet and the final Linux/amd64 image built and read all four SKU profiles.
   WSL also ran the suite and repeated the NRI transport case 40 times.
   This test uses the **real NRI v0.12.5 runtime adaptation and stub** with a
   private Unix socket and synthetic CreateContainer requests. It checks
   registration, delayed synchronization, proposed read-only mount and NIC
   hint, opt-out, and stop. It does not execute an OCI mount in a real GPU Pod.
   IMDS tests use a loopback server, including errors and redirects.

2. Exercise the actual admission policy in a disposable CPU-only kind cluster.
   Use a fresh name and kubeconfig, never an existing cluster. Example (pwsh):

   ```powershell
   $cfg = Join-Path ([IO.Path]::GetTempPath()) ('agco-' + [guid]::NewGuid() + '.yaml')
   $name = 'agco-' + [guid]::NewGuid().ToString('N').Substring(0,8)
   $node = 'kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed'
   kind create cluster --name $name --image $node --kubeconfig $cfg --wait 120s
   if ($LASTEXITCODE) { throw 'kind creation failed' }
   try {
       helm install agco ./chart --kubeconfig $cfg -n agco-system --create-namespace --set admission.enabled=true --set image=azure-gpu-topology:local-validated
       kubectl --kubeconfig $cfg create ns training
       kubectl --kubeconfig $cfg label ns training agco-system gpu-topology.aks.azure.com/injection=enabled
       # Give the admission controller time to observe the new policy and binding.
       Start-Sleep -Seconds 5
       ./test/verify-kind.ps1 -Kubeconfig $cfg
   } finally {
       kind delete cluster --name $name --kubeconfig $cfg
   }
   ```

   Passed on kind v0.33.0 / Kubernetes 1.36.4 / containerd 2.3.4:
   10 server-side admission dry runs and zero agents scheduled on the CPU node.
   The chart also passed lint with admission off/on, and a single-SKU explicit
   mode render passed server-side dry run. No device allocation was simulated
   on the node. The local cluster was removed.

## Regressions caught locally

- The API server rejected a quantity expression accepted by Helm lint. The
  policy now uses `isGreaterThan(quantity('0'))`.
- Do not reuse an existing snapshot with writable permission bits.
- Conflicting declarations of the same verbs path must not select a NIC.
- A configured NRI connection alone does not signal synchronization. Readiness
  waits for the synchronization callback and a valid node snapshot.

## Earlier offline checks

Scope: local Linux/amd64 executable run in WSL and Helm rendering, not an
AKS or GPU qualification report. No training data or internal manifests used.

## Build and configuration

- Go 1.27.4: `go mod verify`, Linux/amd64 build with `CGO_ENABLED=0` and
  `-mod=readonly`, and `go vet ./...` succeeded.
- Helm v4.3.2: lint and template with an explicit image value, with and
  without admission enabled. The 1.36 rendering includes a policy and binding.
  A single H100 SKU override narrowed node affinity. A CPU SKU was rejected.
- The standalone `--profile` command returned eight GPU and eight HCA addresses
  on each of NDv4 and NDv5. Only NDv5 returned eight unambiguous pairs.
  An unsupported VM SKU returned a nonzero exit status.

## Offline NRI request replay

On a synthetic NDv5 sysfs tree and simulated NVIDIA proc inventory, device
minor 3 mapped to GPU `0008:00:00.0`, paired with HCA `0104:00:00.0`. The HCA
was named `mlx5_7`, active port 1, uverbs6 (231:6). Different ordinals were
intentional. The replay used `--plan --inference` and the admission default
label, with the indicated inference annotation. These are proposed adjustments,
not actual mounts.

| Input | Observed result |
| --- | --- |
| `nixl`, GPU and matching verbs | Read-only XML and `NIXL_UCX_NET_DEVICES=mlx5_7:1` |
| `vllm`, same allocation | XML, GPU-to-HCA BDF pair and worker selection variable |
| `nixl`, GPU only | XML only, no NIC restriction |
| No GPU device | No adjustment |
| Explicit Pod opt-out with default label | No adjustment |
| Existing `NCCL_TOPO_FILE` | No adjustment |

## Required before rollout

Verify AKS containerd registration and device visibility at CreateContainer time, inspect effective
mounts and NCCL topology dumps, and exercise the two-node benchmark matrix in
the spec. Validate Pod annotations survive each workload controller's templates.
Repeat during agent and driver upgrades. In particular, a missing NIC hint must
not be mistaken for evidence that UCX selected a local port.
