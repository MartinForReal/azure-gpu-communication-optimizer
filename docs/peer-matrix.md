# Does the choice of peer change the GPU–NIC path?

**Keep the GPUs, adapters and workers fixed. Change only who exchanges
data.** Try this when corresponding ranks on two workers communicate, for
example at a pipeline stage boundary. A rank is one process using one GPU.
This test measures sensitivity to the peer pattern. It does not reorder
GPUs, set a NIC policy or prove that the application will run faster.

```text
One worker                   Two workers, one communicator
                             Matched            Rotated
GPU 0 ←→ GPU 1               A0 ←→ B0           A0 ←→ B1
                             A1 ←→ B1           A1 ←→ B0
```

Every arrow represents 16 MiB in **each direction** per exchange. Start with
`local`, then alternate `rotated` (control) and `matched` (candidate). A
matching local rank is not a switch, physical rail or GPU assignment.

## 1. Confirm the pairs

Use an isolated, authorized pair of matching NDv5 H100 or H200 workers.
Keep the same two Pods for both network arms. Use one full GPU per MPI
process and [dedicated IB devices](operations.md#dedicated-ib-on-multi-nic-nodes).
Check access, GPU order and the real rank map first. The tool cannot reserve
devices or tell whether the pool owner granted exclusive access.

| Pattern | Hosts | GPUs per host | Bidirectional peers |
| --- | ---: | --- | --- |
| `local` | 1 | 2, 4 or 8 | First half of the ranks to the second half |
| `matched` | 2 | 2, 4 or 8 | A rank *i* to B rank *i* |
| `rotated` | 2 | 2, 4 or 8 | A rank *i* to B rank *(i + 1) modulo GPUs per host* |

Use contiguous global rank blocks, one per host, starting at zero. Preview
the matrix on a workstation without a cluster. Rows are senders; columns
are receivers. `--world` counts all processes, not GPUs per host.

```sh
python3 -B scripts/nccl-trial.py matrix matched --world 4
```

```text
0 0 16777216 0
0 0 0 16777216
16777216 0 0 0
0 16777216 0 0
```

The [pinned upstream matrix test](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/alltoallv.cu#L479-L521)
groups one send and one receive for each rank here. In contrast,
[sendrecv_perf](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/sendrecv.cu#L89-L103)
uses neighbors in a ring. Do not split the communicator into independent
pairs: that removes the other local GPU ranks that can act as [send
proxies](pxn-trial.md).

## 2. Run from the launcher, without rebuilding the worker image

On a trusted builder, follow the [toolchain requirements](nccl-trial.md#build-and-check-the-real-benchmark-before-allocating-gpus).
Use the optional third argument to build **both** pinned executables:

```sh
sh scripts/build-trial-benchmark.sh "$NCCL_TESTS_ROOT" "$PWD/bin/peer-benchmark" --with-peers
(cd bin/peer-benchmark && sha256sum -c SHA256SUMS)
```

Stage the approved `alltoallv_perf` and its notices, AGCO binary, `scripts/`,
`chart/profiles.json` and `profiles/ndv5-topo.xml` on read-only mounts. The
worker must permit execution and already have Python 3.10+, compatible MPI,
CUDA, NCCL 2.32.7 and verbs libraries. Do not change permissions or bind
arbitrary host libraries to make a test pass. The node agent does not launch
the benchmark. Retain the reviewed `SHA256SUMS` on the launcher. Supply
one approved executable digest for all ranks, not a digest calculated by
each worker. Regenerate and review the manifest if you strip local debug
information before staging a binary.

Use [independent worker identity files](nccl-trial.md#keep-identity-and-captures-private).
Set a fresh common workload attempt ID for **each** run. Keep the instance
and Pod identities fixed. Give each rank a fresh location on a private
writable volume. Hold the effective XML source fixed. The example assumes
the native XML is already present; for manual delivery use `explicit` and
forward the path as in the [rank checks](nccl-trial.md#check-the-environment-that-reaches-each-rank).
Do not mix in a PXN, GDR, HCA or cross-NIC override.

```bash
set -euo pipefail
umask 077
hosts=/etc/mpi/hostfile       # only the two approved workers
pattern=rotated              # change to matched for the other arm
nodes=2                      # for local: one-host file, nodes=1, pattern=local
per=2
out=/private/trial/rotated-01 # separate storage per worker; change each attempt
sku=Standard_ND96isr_H100_v5
sha=$(awk '$2 == "alltoallv_perf" {print $1}' /private/approved/SHA256SUMS)
[[ "$sha" =~ ^[0-9a-f]{64}$ ]]
trial() {
  mpirun --hostfile "$hosts" -np "$((nodes * per))" --map-by "ppr:${per}:node" \
    --bind-to none --wdir / --timeout 120 \
    python3 -B /opt/agco/scripts/nccl-trial.py "$1" baseline --sku "$sku" \
    --peer-pattern "$pattern" --peer-sha256 "$sha" --expect-xml native --check-libs --check-ports \
    --identity-dir /run/trial/id --output "$out" --agent /opt/agco/bin/agent \
    --binary /opt/agco/bin/benchmark/alltoallv_perf
}
trial check
trial run
```

`check` verifies the executable on each rank. It does not create files,
start the benchmark or coordinate peers.
If the worker can see IB identities but no counters, use the separate
[operator procedure](host-counters.md) for both arms or stop.
Only `run` writes an identical `peers.txt` in each private rank directory,
sets `NCCL_TESTS_ALLTOALLV_MATRIX_FILE` for the child and launches the test.
Keep the launcher's timeout. Stop the whole attempt on any rank failure.

## 3. Compare the right evidence

Retain the two worker directories separately before cleanup. On the operator
side, inspect each run first. `local` takes one directory, not two.

```sh
python3 -B scripts/nccl-trial.py inspect /private/rotated/A /private/rotated/B
python3 -B scripts/nccl-trial.py inspect /private/matched/A /private/matched/B
python3 -B scripts/nccl-trial.py pair --peers \
  --control /private/rotated/A /private/rotated/B \
  --candidate /private/matched/A /private/matched/B
```

- Check `peerRanks` against the planned destinations. Retain the complete
  `INIT` log on every rank. NCCL declares its [channel counts](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/init.cc#L1968-L1969)
  during initialization. Each direction needs the full [set of peer setup
  channels](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/enqueue/enqueue.cc#L2796-L2828),
  not just one surviving send and receive. Compare `peerChannels` across
  the arms. A missing declaration or a different count withholds the pair.
  These are setup records, not per-channel traffic measurements.
- Inspect local setup, `relaySetups`, both ends of each network direction, and both workers' port
  deltas. `peerVolume` sums each used port once per direction. Two ranks per
  host need at least 2 × 20 × 16 MiB = **640 MiB each way per host** for the
  timed out-of-place exchange alone. `insufficient_peer_volume` withholds the
  comparison. A connector is setup evidence. Counters include warmups and
  checks; enough bytes do not establish job ownership or a switch route.
- Read `timeChangePct` as the change from rotated to matched. Negative is
  shorter. The wrapper requests the maximum of the ranks' average times
  (`-a 3`), five warmups, 20 iterations and a separate correctness pass.
  [Matrix mode](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/alltoallv.cu#L398-L476)
  prints `count=0` even when bytes move. Use the checked out-of-place time,
  not the unsupported in-place column or the dense `busbw` formula.
- Require separate counter sampling windows, not just separate child runs.
  If either run is incomplete or diagnostic only, do not use a time delta.
  Check changed inputs, missing directions, non-IB paths and zero bytes on
  a selected direction.
  A resolved local proxy is a valid outcome for this peer test only. Read
  `controlFindings` and `candidateFindings`: a nonlocal NIC or a missing
  GDR flag on an observed connector can explain slower transfers. With worker
  counters alone, traffic on other ports is reported but not counted toward
  the floor. With operator samples or grants it withholds the comparison.
  Repeat under isolated load before drawing conclusions from a timing.
- Repeat interleaved trials under the same load. If peer selection matters,
  test the [rank order](worker-access.md#which-cuda-ordinal-matches-each-rank)
  in the real job separately. Hold the application's peer relationships fixed.
  Keep a change only after comparing correctness and elapsed job time including
  retries. Omit the optional test and remove its trial mounts to roll back.

## 4. Did the selected ports belong to the same rail?

**Optional, operator only.** A rank number tells you who exchanged data.
It does not identify the adapter that sent it. A GPU may send through a
local proxy. Neither the nearest adapter nor its name establishes a rail.

```text
Example           Origin       Local relay       Send         Receive
Rotated 0 → 3     GPU 0   →    GPU 1        →    port Y   →   port Z
Paired rail         0            1                 1            1
```

Here rank 0's own pair belongs to rail 0. The **selected** endpoints both
belong to rail 1. Read the setup in both directions, then check the counters.

For each arm keep the [two-worker operator input](rail-comparison.md#input-contract)
and [current grants](rail-comparison.md#run-an-opt-in-nic-filter-trial) private.
This comparison uses those existing records. It does not require a planner,
a network filter, another claim or an operator file in a Pod.

- Use two retained Pods and grant exactly one dedicated, locally paired IB
  port per full GPU for this test. Order `gpuPCI` and `gpuUUIDs` by the
  actual local rank. Include each grant's `authority`, `generation`, `fabric`,
  `podUID`, `peerInstances` and `peerPodUIDs`. Check the loaded NCCL build
  and [IB settings](rail-comparison.md#compare-rail-identity-without-changing-ports).
  Require 2.32.7, `crossNic: 2`, `crossNicUnset: true` and `pxnUnset: true`
  in `grant.nccl`. Keep the worker and operator adapter names identical.
- Supply independent PCI, port number and GUID evidence for every required
  rail, even if the port stays idle. If the first switch is unknown, omit
  `leaf` for that port in both arms. The rail comparison can still proceed
  with `leafStatus: unknown`. A supplied `leaf` must be a valid ID, not
  `null` or a placeholder such as `"unknown"`.
- Refresh guest inventories and assignments after the earlier attempt and
  before each new run. Hold the inventory generation, devices, rail layout
  and any observed leaves fixed. Each authorization must cover the full
  sample window, including [operator samples](host-counters.md) when used.

```sh
python3 -B scripts/nccl-trial.py pair --peers \
  --control /private/rotated/A /private/rotated/B \
  --candidate /private/matched/A /private/matched/B \
  --peer-cohorts /private/rotated/cohort.json /private/matched/cohort.json
```

Use control, candidate order even if you ran the candidate first. If you
chose host sampling, also pass `--host-counters` with both sample directories.
On a complete comparison, read `peerRails`:

- `rankRailIndexes` gives the reference-paired rail for each global rank.
  Each rail index refers to the zero-based position in `requiredRails`.
- `directions` groups setup channels by sender, receiver, optional proxy,
  both endpoint rails and both GPU-direct flags. `crossRailSetups` counts
  setups with different endpoint rails **including** resolved proxies. This
  is distinct from the direct-only `crossRail` metric. Different rails are
  a finding, not a reason to drop an otherwise valid time.
- `ports` gives `txBytes` and `rxBytes` once per granted port. Worker 0
  contains global rank 0, regardless of directory order. `idle: true` means
  no direct send, proxy send or receive selected that port **and** both
  measured deltas were zero. Missing or reset counters never count as idle.
- `leafStatus` compares the two workers on corresponding rails. It does not
  trace a packet or prove that all ports transferred simultaneously.

The full grant must remain visible, but complete reciprocal setups can use
fewer ports. For example, two ranks can share one port if it covers at least
640 MiB each way and the other port stays idle. Missing directions, traffic
on any unselected port, or an invalid assignment withhold joined timings.
This does not relax the rail requirements for placement or AllReduce.

For `status: incomplete`, check `reasons`. `unverified_peer_rails` means
the rail evidence was insufficient, for example a missing port record.
`ineligible_peer_rails` means a required link was down or a worker was
outside the requested fabric. `invalid_peer_leaf` flags a malformed supplied
leaf ID. None returns timing rows. Use `inspect` for independent observations.
Without `--peer-cohorts`, `pair --peers` does not claim verified assignments
or physical rail identity.
