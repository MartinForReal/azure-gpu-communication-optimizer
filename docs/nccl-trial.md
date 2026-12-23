# Run a controlled GPU-to-NIC trial

**Start with two GPUs on one worker. Then use one GPU on each of two workers.**
The first run tests GPU communication without a network requirement. The second
exercises the local GPU-to-NIC path on both ends of a network connection. Only
then add GPUs and rails. You can start without a switch map.

To measure **local GPU choice** without switching network endpoints, use
the separate [four-run pairing test](pairing-trial.md). To test a send
through a second ranked GPU, use the [two-run PXN test](pxn-trial.md).
Both require the native probe. Neither changes the node agent.

If the application sends directly between corresponding ranks, [compare
peer matrices](peer-matrix.md). AllReduce does not isolate those exchanges.

```text
One worker           GPU 0 ------- GPU 1              control, no IB claim
Two workers          GPU -> NIC === IB === NIC -> GPU  check both endpoints
Multiple rails       GPU -> NIC ==== 0 ==== NIC -> GPU compare one change
                     GPU -> NIC ==== 1 ==== NIC -> GPU at a time

Operator       check all ranks -> run all ranks -> inspect each run -> pair A/B
Evidence       grant + XML       logs + counters   paths + #wrong     size deltas
Decision       separate clock: submit -> wait -> retry if needed -> correct result
```

This is a **source-only community benchmark**, not an AKS feature or a change
to the installed agent. `run` starts a real collective and consumes capacity.
It does not allocate devices, schedule Pods or contact Kubernetes. Use a private,
isolated allocation approved for the test. The operator owns launch and cleanup.

## Rehearse before reserving GPUs

On Linux, from this checkout with Python 3.10+ and a [fresh build](../README.md#build-and-inspect):

```sh
python3 -B test/verify-trial.py bin/agent
python3 -B test/verify-placement.py bin/agent
# Optional: non-root, local Open MPI with mpicc and two slots
python3 -B test/verify-trial.py bin/agent --mpi
```

The rehearsal uses synthetic PCI data, logs and results. `--mpi` also runs a
real two-process **CPU** Allreduce on localhost. A CPU result must fail NCCL
inspection. When GCC and x86-64 glibc are available, the test also links a
temporary CPU executable and checks missing and resolved test dependencies.
Neither command needs a cluster, GPU, RDMA device or live inventory.
For source-level decisions rather than synthetic log handling, see the
[optional native CPU model](../VALIDATION.md#native-nccl-path-model).

### Build and check the real benchmark before allocating GPUs

Use a trusted Linux x86-64 build environment, not the installed AGCO agent
image. The [optional builder](../scripts/build-trial-benchmark.sh) compiles
MPI `all_reduce_perf` for H100/H200 (`sm_90`) by default. `--with-peers`
also builds `alltoallv_perf` for the separate peer test. It does not fetch
packages or install a driver. The operator supplies a clean Git checkout of
[nccl-tests 2.22.0](https://github.com/NVIDIA/nccl-tests/tree/826b3e67e00e479cba37196806a5e310bf1adb20),
Git, GNU Make, G++, `readelf`, CUDA Toolkit with `nvcc` and `cuobjdump`, Open MPI
and the matching **full** NCCL 2.32.7 development and runtime packages.
A single `nccl.h` is insufficient. See [tested versions](../VALIDATION.md#native-benchmark-startup).

```sh
# Example Linux layout; use the actual absolute install roots, without spaces.
export CUDA_HOME=/usr/local/cuda
export NCCL_HOME=/usr
export MPI_HOME=/usr/lib/x86_64-linux-gnu/openmpi
# Set MPI_INCLUDE separately if mpi.h is not in $MPI_HOME/include.
sh scripts/build-trial-benchmark.sh "$NCCL_TESTS_ROOT" "$PWD/bin/benchmark"
(cd bin/benchmark && sha256sum -c SHA256SUMS)
```

Use a new output directory outside the source checkout of nccl-tests.
The builder refuses existing output, untracked files and ignored build products.
Copy `all_reduce_perf`, `LICENSE.txt` and `SHA256SUMS` together. The executable
is dynamically linked: supply compatible CUDA, Open MPI and NCCL shared libraries
in the worker image. Verify checksums there. Keep the command name
`all_reduce_perf`; the wrapper preserves that entry name even through a symlink.

On a **CPU-only** Linux test host, run as a non-root user with Open MPI and two
local slots. Use the same runtime libraries as the planned worker. If necessary,
set `LD_LIBRARY_PATH` to the trusted library directories first.

```sh
python3 -B test/verify-trial.py bin/agent --benchmark "$PWD/bin/benchmark/all_reduce_perf"
```

This separate test launches two local processes through the wrapper with GPUs
hidden. It expects one rank-zero banner with the pinned Git revision and both
NCCL codes `23207`, a controlled device-enumeration failure on both ranks and
an **incomplete** inspection. Only the pinned device-enumeration exits (`2` for
the expected CUDA error or `5` for zero visible devices) match. A serial
build, missing libraries or a crash cannot substitute for this check. A pass proves only startup on that
test host. It does not qualify a GPU driver, live image, network or collective.
Do not run this negative control inside an existing MPI allocation.

## Prepare an existing worker pool

- Use one, then two matching `Standard_ND96isr_H100_v5` or
  `Standard_ND96isr_H200_v5` Linux VMs. Confirm distinct hosts, exclusive full
  GPUs and, for IB runs, [dedicated adapters](operations.md#dedicated-ib-on-multi-nic-nodes),
  peer connectivity and fabric authorization.
  No MIG, time slicing, fused adapters, port renaming or external **NCCL
  network plugins**. This restriction does not exclude [NVIDIA Network
  Operator](operations.md#who-supplies-infiniband-on-aks) managing the node's IB driver.
- Pin the same image and driver on both workers. Use Open MPI, Python 3.10+,
  [NCCL 2.32.7-1](https://github.com/NVIDIA/nccl/tree/351f33fd087e0c4d0cfb99f1c61dc13da7996c28)
  and [the checked MPI benchmark](#build-and-check-the-real-benchmark-before-allocating-gpus).
  Its [version header](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/Makefile)
  must identify the pinned commit, not `unknown` or a dirty build. Other log
  formats need separate qualification. If starting from the Azure MPIJob,
  [adapt the build, launcher and result retention](aks-infiniband-pilot.md#reuse-the-upstream-control).
- Provide `scripts/`, `chart/profiles.json`, `profiles/ndv5-topo.xml` and
  `bin/agent` at `/opt/agco` in each worker. Verify the binary and test image
  independently. The wrapper runs the supplied executables, not a shell string.
  The agent needs the guest PCI sysfs and NVIDIA GPU UUIDs. Verify read access
  to IB GID 0 and TX/RX counters for network tests. Synchronize clocks across workers. Keep the normal device
  permissions. Do not mount the NRI socket or grant cluster access.
- Use one MPI process per GPU. On each worker all ranks must see the **same**
  ordered list of granted GPUs. Match the hostfile slots, actual grants and
  local rank count. Keep CPU affinity, network settings and load fixed. Do not
  set `NCCL_TESTS_*`, a debug file or conflicting debug settings. The cross-NIC
  experiment rejects `NCCL_GRAPH_FILE`, `NCCL_GRAPH_DUMP_FILE` and `NCCL_TOPO_DUMP_FILE`
  in the environment or NCCL configuration. Imported graphs can skip search;
  collect dumps separately to avoid overwrites or a second XML load. The wrapper
  sets `NCCL_DEBUG=INFO` and `NCCL_DEBUG_SUBSYS=INIT,NET,GRAPH,ENV` for the child.

### Keep identity and captures private

Give each worker an independent, trusted, read-only `/run/trial/id/` directory
with three small text files (one opaque ID per file):

- `workload`: one attempt ID common to all ranks. Change it on every attempt.
- `instance`: the current machine incarnation, not the node name or ordinal.
- `podUID`: this worker's live `metadata.uid` from the
  [Downward API](https://kubernetes.io/docs/concepts/workloads/pods/downward-api/).

Alternatively omit `--identity-dir` and provide `AGCO_TRIAL_WORKLOAD`,
`AGCO_TRIAL_INSTANCE` and `AGCO_TRIAL_POD_UID` **in each rank's environment**.
SSH may not preserve the worker Pod environment. Conflicting values fail.
Never forward one worker's identity or HCA selection to all ranks via `-x`.

Provide a separate writable private directory on **each worker** for each
attempt. Retain it before worker cleanup. For a replicated MPIJob, see the
[two-worker handoff](aks-infiniband-pilot.md#prepare-two-replicated-workers).
Do not combine both workers' rank
folders under one path. Never publish raw output, plans, PCI reports, process
environments or logs. The wrapper captures text, not `-J` JSON, which
[can include the environment](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/util.cu#L280-L356).

## 1. Establish the baseline

On the trusted **launcher**, use Bash. Point `hosts` at the existing approved
[Open MPI hostfile](https://github.com/open-mpi/ompi/blob/f84a10564b516962c89f956a4b5b98ddd711e30a/docs/man-openmpi/man1/mpirun.1.rst#L170-L458).
For a one-worker run it must contain only that worker. Edit the SKU and paths
as needed. `out` must be fresh on each worker; the example uses the same name
on **separate** filesystems. First run `check` across the whole group. Do not
start the benchmark if any check fails. This example starts with automatic
discovery: no explicit XML or native fallback file. Use only an operator-trusted
benchmark and library search path.

```bash
set -euo pipefail
umask 077
hosts=/etc/mpi/hostfile
nodes=1
per=2
out=/private/trial/local-01
sku=Standard_ND96isr_H100_v5
mpi_env=()
arm=(baseline --sku "$sku" --expect-xml absent)

trial() {
  mpirun --hostfile "$hosts" -np "$((nodes * per))" --map-by "ppr:${per}:node" \
    --bind-to none --wdir / --timeout 120 "${mpi_env[@]}" \
    python3 -B /opt/agco/scripts/nccl-trial.py \
    "$1" "${arm[@]}" --check-libs --check-ports --identity-dir /run/trial/id --output "$out" \
    --agent /opt/agco/bin/agent --binary /opt/nccl_tests/build/all_reduce_perf
}
trial check
trial run
```

`check` verifies this rank's layout, target, inputs and guest snapshot. A
missing capture mount can leave a read-only parent. `capture_not_writable`
means the nearest existing parent is not a usable directory. This check
does not write, reserve space, join peers or test the transport. `run`
repeats the checks and starts:

```text
all_reduce_perf -b 16M -e 1G -f 4 -g 1 -t 1 -w 5 -n 20 -c 1 -d float -o sum
```

The process checks both buffer modes at 16, 64, 256 and 1,024 MiB. Local rank
zero takes the before/after snapshots using `--pci-map`. Each `rank-N/` has
private stdout, stderr, an NCCL log and an exit record. Preserve the bytes:
per-file digests detect accidental file swaps. The inspector checks overlapping
rank lifetimes and joins each reported host, process, GPU and connector peer
before it shows a result. No overwrite. A failed
rank, an MPI timeout or a missing record is not a successful sample.

Repeat with `nodes=2`, `per=1` and the two-worker hostfile. Then try `per=2`
or `per=8` on matching allocations. Refresh identity files and `out` each time.
With **no rail inventory**, use `baseline` twice: A without any XML and B with
the pinned reference XML, using [one delivery method](aks-infiniband-pilot.md).
Keep both HCA settings identical. Verify the actual paths that NCCL opened.
An A/B difference here measures topology configuration, not injection overhead.

### Check the environment that reaches each rank

**The worker container and a remote MPI rank can have different environments.**
In a [two-worker SSH rehearsal](../VALIDATION.md#two-worker-ssh-rehearsal),
all four ranks lost the worker's XML setting. The same benchmark also failed
to load its libraries without the worker's search path. Test through `mpirun`,
not just an interactive container shell.

- `--check-libs` asks the Linux x86-64 [glibc loader](https://man7.org/linux/man-pages/man8/ld.so.8.html)
  to list dependencies without running the benchmark's main function. It
  looks for MPI, the CUDA runtime and `libnccl.so.2`. On
  `benchmark_libraries_unavailable`, check the worker image and the search
  path seen by each rank. Prefer installed paths. Do not copy arbitrary
  launcher paths to workers. This does not check GPU access, the kernel
  driver, the worker's verbs provider or exact library versions.
- `--check-ports` checks the ports that replay will measure. Use it on both
  `check` and `run`. A two-worker baseline or fixed-port test checks every
  visible native IB port. Other plans check the granted ports. A one-worker
  control needs no IB port. `no_ib_ports` or `unverified_ib_port` means to
  check visibility, identity, link state and rate. `ib_counters_unavailable`
  means the rank cannot read both byte counters. Zero is readable; missing
  is not. An ungranted PXN control port can be down without a rate. It must
  still have a stable identity and readable counters, and stay down and idle.
  Passing the check cannot establish a grant or prove traffic.
  If **both files** are absent on every monitored port but identities are visible, see
  [measure on the two VMs](host-counters.md). The ordinary diagnostic
  command without either option still works.
- `--expect-xml` is optional and for `baseline` only. `unexpected_xml_input`
  means the source or digest does not match. Use one method per attempt. Do
  not import graphs or write topology or graph dumps in these runs. Retain
  the same loader, CPU affinity and device settings across guarded attempts.
  Logged `NCCL_CROSS_NIC` settings must agree across ranks and arms. It is
  the requested policy, not the winning graph, that must stay fixed.

Set `nodes=2`, `per=1` and use a new output directory and attempt for each
of the [pilot arms](aks-infiniband-pilot.md#first-run-two-matching-ndv5-nodes).
Choose **one** configuration before `trial check` and `trial run`:

```bash
# A: discovery. No NCCL_TOPO_FILE and no native file.
mpi_env=()
arm=(baseline --sku "$sku" --expect-xml absent)

# B: explicit. Mount the pinned reference at the same path on both
# workers, with no native file. Export only the common path.
mpi_env=(-x NCCL_TOPO_FILE=/opt/nvidia-topology/topo.xml)
arm=(baseline --sku "$sku" --expect-xml explicit)

# C: native. Only /var/run/nvidia-topologyd/virtualTopology.xml.
mpi_env=()
arm=(baseline --sku "$sku" --expect-xml native)
```

For B and C, the wrapper checks the pinned reference bytes before launch.
`inspect` joins the expected `xmlInput` with the per-rank NCCL
[explicit setting](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/topo.cc#L2005-L2013)
and [file-open message](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/xml.cc#L417-L431).
Use immutable inputs. Opening a path does not prove how NCCL used it or
who mounted it. Check the worker mount and topology dump separately.

## 2. Test one network change

Skip this step without trusted rail and leaf evidence. Start with the same
reference XML in both arms. Prepare a fresh [two-worker input](rail-comparison.md#input-contract)
for **each** attempt. Include [current grants and peer Pod UIDs](rail-comparison.md#select-a-worker-by-identity)
and [native NCCL attestations](rail-comparison.md#compare-rail-identity-without-changing-ports)
for every mode. The launcher accepts only 2.32.7. Inspect the normal JSON report
first. Require `match` on all required leaves. Then require a valid plan for
every worker in the arm. Never edit a plan to make it pass.

```text
Question             Planner flag         A                    B
Exclude extra HCAs?  --suggest-hcas       prune-control        prune-candidate
Name common rails?   --suggest-rail-ids   rail-control         rail-candidate
Restrict crossing?   --compare-cross-nic  cross-control        cross-candidate
```

**Choose the test that can change a decision.** If every granted port is already
local, skip pruning. If the control already gives each NIC a separate rail,
assigning new numbers may make no difference. For symmetric wiring, try the
[cross-NIC comparison](rail-comparison.md#compare-cross-nic-policy) separately.
It holds the exact untagged port set fixed and changes the search policy from
`2` to `0`. It requires `grant.nccl.crossNic=2`, `grant.nccl.crossNicUnset=true`
on both workers and the same verified PCI-to-rail layout. Do not set the
variable yourself. The wrapper sets it only for the child in those two modes.

On the **operator** side select one plan per live target, using independent
identity values and the same immutable cohort input. Every granted port on **both** workers
must be active, including extra grants. This example selects the
rail candidate. Use `control` for A. For the crossing test, substitute
`--compare-cross-nic` and use `cross-control` or `cross-candidate` in `arm`.
Keep the output in a fresh private directory.

```bash
umask 077
AGCO_TRIAL_WORKLOAD="$attempt" AGCO_TRIAL_INSTANCE="$instance" AGCO_TRIAL_POD_UID="$uid" \
  python3 -B scripts/compare-rails.py --suggest-rail-ids --worker-plan candidate \
  < "$cohort" > "$private/plan.json"
```

Distribute **only** the matching file to each worker as `/run/trial/plan.json`.
Discard all files if any selection fails, a peer changes or time runs out. The
plan lasts at most three minutes from the earliest current observation, possibly
less. Refresh before launch. The worker checks the local grant identities, active
ports, arm, XML digest, config and deadline; the operator must still verify
isolation, peer set, authorization, allocation and loaded library. Files and
hashes check consistency, not authenticity. There is no cross-worker lock.

Use `arm=(rail-candidate --plan /run/trial/plan.json)` with the launcher above.
Set the appropriate arm, rank count and a fresh `out` for every run. Only this
benchmark child can receive the planned `NCCL_IB_HCA`. The pruning control
leaves it unset; the rail control and candidate use the same ports. A conflicting
override stops the trial. **Rollback:** stop the trial and use the prior launch
without the wrapper. No service restart or cluster rollback is needed.

## 3. Inspect the evidence offline

On a private analysis host keep the original one-directory-per-worker layout:

```bash
python3 -B scripts/nccl-trial.py inspect local/worker0
python3 -B scripts/nccl-trial.py inspect A/worker0 A/worker1
python3 -B scripts/nccl-trial.py inspect B/worker0 B/worker1
python3 -B scripts/nccl-trial.py pair --control A/worker0 A/worker1 --candidate B/worker0 B/worker1
```

To compare the **same reference bytes** using the explicit path (B) and
the native fallback (C), use the guarded runs above and a different command:

```bash
python3 -B scripts/nccl-trial.py pair --delivery \
  --control B/worker0 B/worker1 --candidate C/worker0 C/worker1
```

`experiment: xml-delivery` compares collective performance, **not** the time
to inject a file. `pair` without `--delivery` still requires absent → reference
for XML. Older unguarded captures cannot prove the delivery method; do not
add `xmlInput` after the run. Never combine guarded and unguarded attempts.

```text
Example diagnostic (synthetic)
rank 0   GPU slot 8  -> send slot 7    nonlocal_port
                     <- receive slot 8 expected reference pair
                          |
                 Check rank-local NET device ID -> port -> TX/RX change
```

`slot` is the NDv5 reference group (1–8), **not** the CUDA index, HCA suffix,
physical bridge or switch. `railIndex` is zero-based in the operator's requested
order. A baseline cannot identify a physical rail. `crossRail: null` means
unknown. A discovered RoCE port is not an IB connector. `roce` counts only
selected RoCE endpoints. A socket fallback can have complete logs and still
fail the IB check. Compare the [per-rank device list](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/net_ib/init.cc#L638-L678)
with [send and receive connectors](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/net.cc#L314-L399).
Counts are connector **endpoints**, except `crossRail`, which counts paired
directed edges. `gdr` means GDRDMA setup, not proof of bytes bypassing the CPU.
[Peer capabilities can still change the path](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/net.cc#L450-L461).
Port bytes include other users and control traffic. Use isolated windows and
independent transport evidence. Never attribute a collective to a single counter.

Check `workers[].localTransport` separately. A correct one-worker benchmark
can return `observed` without identifying the local transport. `p2p` and `shm`
count [peer-to-peer](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/p2p.cc#L410-L454)
and [shared-memory](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/shm.cc#L87-L150)
send setup records, not transfers. `indirect` is a subset of P2P. SHM logs
omit the connection index, so repeated records are not unique connectors.
`directions` lists the distinct sender and receiver rank pairs seen. A missing
or inconsistent observation is `unknown` with null counts. One rank alone
needs no local connector. P2P can use PCIe or NVLink. An indirect local GPU
connection is not itself a NET send proxy.

- **0 / `observed`:** the supported evidence checks passed. A one-worker control
  is not an IB test. A two-worker baseline does not certify the allocation.
- **1 / `diagnostic_only`:** inspect `reasons` for a missing channel direction,
  proxy, fallback, nonlocal port, rail mismatch, idle/reset counter, noise, stale
  grant or incorrect result. `incomplete` means the evidence cannot be joined:
  check files, formats, identities and build pins. Preserve failed attempts.
- **2:** invalid invocation. Use `--help`. Offline reports omit raw identities;
  review even aggregate results before sharing.

### Can I compare these runs?

`inspect` can explain a partial observation. `pair` needs two controlled runs.
Keep the same machines, rank-local devices, executable and recorded NCCL/CUDA
settings. Check the driver, actual load and queue policy independently.

- Run A then B or B then A, never concurrently. Use different attempts and
  communicators. From first rank start through last exit, neither run may
  overlap the other or extend into the future. Synchronize clocks first.
- For network tests, each compared port must report the same valid link rate
  and mode before and after both runs. If present, the
  [Linux link mode](https://github.com/torvalds/linux/blob/v6.18/drivers/infiniband/core/sysfs.c#L292-L350)
  must explain the rate: `4X NDR` gives `400 Gb/sec`, not `200 Gb/sec`.
  A change from 400 to 200 Gb/sec, or
  missing rates in both captures, withholds the comparison (`link_changed`).
  A one-worker GPU control does not need IB.
- **XML:** keep the same effective HCA filters and discovered native IB port
  sets. All visible IB ports, including those discovered by NCCL but not
  selected, need both snapshots. No rail map is required.
- **Pruning, rail IDs or cross-NIC:** keep the same authority, fabric,
  generation and leaf assignments. Verify sends **and** receives on every
  required rail on both workers. An absent direction withholds timing rows
  (`incomplete_rail_traffic`), even if the other rails carried traffic.
- **Pruning:** the unfiltered ranks on each worker must agree on a set of
  granted IB ports that includes every required port. The candidate must
  discover exactly the planned subset. At least one worker must lose an
  eligible port (`no_observed_hca_reduction` otherwise). An extra grant alone
  is not evidence of pruning. You can still inspect a complete control even
  if the filter had no effect. A smaller list need not change the ports used.
  `hca_set_mismatch` flags an inconsistent or unexpected discovery list.

A placement change is a separate test. Percent changes use
`(B/A - 1) × 100` on **out-of-place** time and
bus bandwidth at each size. Negative time change is faster. `rankPortsChanged`
compares observed local port sets per direction, not physical routes. A known
bad path in A can still show diagnostic deltas with exit 1. Incorrect results,
missing evidence or a problematic B do not produce a clean pair.

### Did NCCL actually change the path?

- `railTraffic` joins the sending and receiving ranks to the same operator
  rail index and the corresponding port TX and RX byte deltas. Read one row
  per direction per rail. Two channels on one port do **not** multiply its
  byte count. For example, rows `0 → 1` on indexes `0` and `1` are consistent
  with two aligned rails carrying traffic during the capture. They do not
  prove simultaneity, link saturation, a particular switch path or which rank
  owned each byte. Use synchronized time-series samples for overlap. The
  field is `null` for an unmapped baseline, a local test, a diagnostic-only
  capture or missing coverage in either direction on any required rail.
  `incomplete` errors omit the field. A [PXN relay](https://developer.nvidia.com/blog/doubling-all2all-performance-with-nvidia-collective-communication-library-2-12/)
  can be useful; it just isn't evidence of a direct GPU-to-NIC pair.
  See [relaySetups](pxn-trial.md#1-read-existing-evidence-first) for the
  sender, proxy and receiver join. Use `ports[].relaySend` for resolved
  send proxies; the ordinary `send` and `sendSlots` fields stay direct.
- For `inspect`, worker indexes follow the input directories. For `pair`,
  `railTraffic.control` and `railTraffic.candidate` both number the worker
  with MPI rank zero as worker 0, even if directory order differs. If either
  arm has no summary, the paired field is `null`.
- `workers[].railGroupCount` counts local NCCL groups for the tested ports,
  not physical switches. `railGroupingChanged` compares which ports NCCL groups
  together, not the ID numbers. These fields are `null` for missing or
  conflicting graph evidence, baseline or pruning runs. The cross-NIC comparison
  also requires a matching policy log per rank and unchanged groups across arms.
  A positive graph import, fallback or incompatible winner disqualifies this
  search. Policy `2` can still choose a non-crossing graph. An explicit NET
  record contradicting a planned rail ID cannot produce a clean comparison.
- `connectorDelta` matches directed edges by channel, connection, sender and
  receiver. `added`/`removed` include channel renumbering. Of the `common` edges,
  `portChanges` and `gdrChanges` count changes at either endpoint. A port can
  change on a channel without changing the set of ports used by the rank.
  `null` means no comparable complete direct IB edges, not zero changes.
- When only the names changed and the connectors stayed identical, stop the
  tag experiment. A change in connector setup is a reason to measure, not proof
  that the workload transferred more data or completed sooner.

**Do not select a default from one pair.** Repeat randomized blocks at equal load.
Test placement across equivalent node pairs separately, holding local pairing
fixed. Use [the queue-inclusive replay](performance-replay.md) with the original
submission times, verification, failures and retries. The wrapper cannot observe
queue time. Never substitute the `timeUs` column for end-to-end elapsed time.

## Compare six worker pairs

**Change the peer, not the local path.** Use the [four-worker design](rail-comparison.md#compare-worker-placement)
to compare two matching pairs and four pairs on disjoint leaves. This is a
separate offline replay. It does not loosen the matching-leaf requirement of
`--worker-plan` or the fixed-worker requirement of `pair`.

```text
private-block/                 One retained Pod per machine
  run-1/                       One two-worker attempt
    cohort.json                Original private operator request for all four
    left/rank-*/               First worker's baseline captures
    right/rank-*/              Second worker's baseline captures
  run-2/ ... run-6/            Remaining pairs in actual time order
```

1. Independently verify and authorize all four workers. Use synchronized
   clocks. After the previous run finishes and before **each** new run,
   refresh all four guest observations and grants, including the resting pair.
   An independent operator map can span runs while its generation and validity
   hold. Use a unique workload attempt in the request, all four
   grants and all ranks. Retain the same machines, Pods, required rails,
   inventory generation, wiring, ordered PCI grants and link modes. Bind
   `gpuPCI` to local rank order. Keep inventory on the operator side.
2. Run only one approved pair at a time, in randomized order. Use the
   two-worker [baseline](#1-establish-the-baseline) with reference XML on both
   workers, all and only the paired HCAs exposed to NCCL, **no** HCA filter,
   tags or graph import. Keep the same XML input method in all six runs.
   Use the same attested NCCL 2.32.7 settings. Set
   `grant.nccl.crossNicUnset` to true only for the untouched default (2);
   otherwise require a matching explicit 0 or 2 in the logs. The setup digest
   must match on every rank, including the benchmark binary, configuration
   files and recorded NCCL/CUDA settings. Different `CUDA_VISIBLE_DEVICES`
   strings can therefore prevent comparison. Never widen device access to
   make inputs match.
3. Preserve six consecutive attempts as above. Do not remove slow or failed
   attempts. With a failed or missing run, record the failure and start a new
   block rather than substituting another run. The operator must independently
   check provenance, driver versions, CPU binding, isolation and equal load.

```sh
python3 -B scripts/nccl-trial.py placement /private/private-block
```

The replay checks every attempt's evidence at first start through last finish,
not at replay time. It binds grants to rank identities, before/after GPU and
port identity, active rates, unfiltered HCA enumeration, graph groups, directed
IB/GDR connectors, counters and correct results. Each rank's worker snapshot
can be limited to that Pod's grant; every visible IB port needs both samples.
Each required rail needs traffic evidence
in both directions. An incomplete block returns exit 1 and no partial timings.
Use `inspect` on the affected pair for transport diagnostics, not rail identity.

Exit 0 reports `runs` in time order and `rows` by message size. Worker indexes
refer to the **first** cohort, even if later requests or directories are
reversed. Each anchor has one `same` and two `different` peers. A negative
`sameVsDifferentPct` means the same-leaf pair had a lower out-of-place time:
`100 × (same / different - 1)`. These are **pair** times; every run appears in
two anchors. They are not six independent measurements of a placement effect.
Repeat with reversed rank roles, interleaved blocks and independent quartets.
Use [queue-inclusive replay](performance-replay.md) for scheduling decisions.
