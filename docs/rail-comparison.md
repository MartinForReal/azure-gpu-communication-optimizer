# Improve GPU-to-NIC communication on AKS

**Goal: reduce time to a correct result, not just increase the number of active NICs.**
Start with homogeneous NDv5 NVIDIA workers. Compare the node-local path and the
inter-node fabric separately before changing a job.

```text
Within each worker                     Across the worker group
GPU -> PCIe -> granted HCA port   ->   rail -> leaf -> ... -> remote port
 |                  |                    |       |
reference pair   allocated port        rail ID   operator evidence
```

**Try it:** [offline example](#offline-replay) | [real inputs](#input-contract) |
[worker placement](#compare-worker-placement) | [SHARP snapshot](sharp-leaves.md) |
[rail identity](#compare-rail-identity-without-changing-ports) |
[cross-NIC policy](#compare-cross-nic-policy) |
[run and inspect the benchmark](nccl-trial.md) |
[performance screen](performance-replay.md). These are source tools, not
services or features of an installed release.

## Plan and ownership

1. **Measure a baseline.** Record rank placement, device grants, loaded XML,
   message sizes, transport logs and isolated counter intervals. Check GPU-only
   communication separately from GPU-to-NIC transfer. A same-NUMA grant is not a
   unique PCIe pair. A switch match is not GPU-direct evidence.
2. **Diagnose offline.** Use the existing [guest inventory](node-discovery.md)
   and [path checks](diagnostics.md), plus fresh operator evidence. Compare all
   workers on exactly the requested rails. Flag mismatches and unverified paths.
   AGCO owns the comparison; drivers retain device ownership.
3. **Trial one change.** First compare local vs nonlocal allocations on the same
   nodes. Then hold local pairing fixed and compare matched vs different leaves
   on multiple equivalent node pairs. Use only grants already authorized by the
   operator. Keep capacity and fabric eligibility separate from preferences.
4. **Decide on measured results.** Compare submit-to-correct-result time under
   equal load, including queue delay, startup, retries and failures. Report
   median, p95 and uncertainty. Retain the baseline if performance does not
   improve or correctness, tail latency or eligibility regresses. No automatic
   tuning or scheduling changes.

## Offline replay

From this checkout on Linux with Python 3.10+ and a [fresh agent build](../README.md#build-and-inspect):

```sh
python3 -B test/verify-reporting.py bin/agent --example | python3 -B scripts/compare-rails.py --suggest-hcas
python3 -B test/verify-reporting.py bin/agent
python3 -B -m unittest discover -s test -p 'test_*.py'
```

The example creates a temporary synthetic sysfs tree, runs the real agent's
`--pci-map` and adds simulated workers, grants and operator data. It never
reads your devices. The comparison reads stdin, emits JSON, and changes no
configuration. The example should return `match` and a `candidate` with
`=mlx5_ib7:1,mlx5_ib6:1` on the first worker and `=mlx5_ib6:1,mlx5_ib7:1`
on the second because the fixture swaps two rail connections. The extra authorized but nonlocal
adapter is deliberately excluded. Rerun the generator for fresh timestamps.

| Case | Expected evidence |
| --- | --- |
| A=(X,Y), B=(X,Y); report order differs | `match` on rails 0 and 1 |
| Add C=(X,Z) | `different` at index 1; `match` if only rail 0 is requested |
| D=(X,missing), mixed generations or expired inventory | `unknown`, never a trial filter |
| Required link down or outside the specified fabric | `ineligible` with otherwise valid evidence |
| Complete match but one worker lacks a local grant | `match` with `trial.status=withheld` |
| Missing or reset counter | Unusable interval, not a zero measurement |

## Input contract

Use `--example` to see the full schema. Protect real files and restrict outputs to
the operator. Supply one UTF-8 JSON object (maximum 16 MiB, unique keys).
The caller must establish source trust, grant ownership, device health, node
identity, and authorized reachability independently. Matching IDs and digests
check consistency, not authenticity. Use synchronized clocks.

- `authority`, `generation`, `fabric`: the expected inventory owner, snapshot
  ID and eligible IB fabric. Use opaque tokens, not hostnames. IDs start with
  an ASCII letter or digit, then letters, digits, dots, hyphens or underscores
  (128 characters total). `unknown`, `none` and `null` are placeholders.
- `requiredRails`: one to eight distinct operator rail IDs in the desired
  comparison order. Never shrink the set to ports visible on every host.
- `workers`: at least two distinct machine incarnations of the same NDv5 SKU.
  Each has `instance`, `observedAt` and `pciMap`. Record the actual capture time,
  not the time of assembly. `pciMap` is the unmodified output of
  [the live rail inventory command](node-discovery.md#optional-trusted-rail-inventory-ndv5).
  It must match the pinned profile and provide eight distinct native IB ports and eight unique GPU UUIDs across the worker
  (no reuse on another worker).
  The rank's granted subset may be smaller than the host inventory.
- `workers[].evidence`: an independently maintained operator record with the
  same `instance`, `authority`, `generation`, `fabric`, and its own `observedAt`,
  `expiresAt` and `ports`. Each port has `pci`, `number` (1), `guid`, `rail` and
  `leaf` as observed for that endpoint. Include every required rail. Use the
  [canonical PCI, GUID and rail formats](node-discovery.md#optional-trusted-rail-inventory-ndv5).
  Never derive leaf membership from HCA names, layout hashes or NUMA. Compare
  ID values only within one fabric and generation.
- Use RFC 3339 timestamps with `T` and `Z` or an explicit time offset. Input windows must be current and no longer
  than 24 hours. A report expires at the earliest input expiry or three minutes
  from the first current guest capture. Regenerate after device or node changes.
- Optional `workers[].before`: the earlier `instance`, `observedAt` and `pciMap`
  from the same machine. Its rail mapping must still be valid at the later
  capture. An isolated run is necessary for attribution. `traffic` follows worker
  order; each entry gives `intervalSeconds` and per-rail TX/RX byte deltas in
  request order. `null` means unavailable. Divide by the interval for bytes/s;
  the agent already converted the Linux IB counter units. A reset that recovers
  above the initial value between samples cannot be detected here.

Exit 0 means a report, **not** a match. Inspect `status`, `reason` when present,
`differentRailIndexes` (zero-based) and `expiresAt`. A fresh guest inventory
with matching scope and identities can establish `ineligible` / `required_port_down`
even when the separate switch observation has expired or its port list is
malformed. In that case `evidence` reports `unknown` and a second reason.
A stale guest capture cannot establish a down port. With active ports, expired
leaf data gives `unknown` and a malformed port list exits 2 without echoing
the input. This exception for a down link is for the ordinary diagnostic
report only. A malformed list still exits 2 for split-Pod and fixed-port
planning commands. None of these cases supplies a filter. Keep the fabric
gate separate.

## Compare worker placement

For an opt-in scheduling preference, see [peer placement](peer-placement.md).
That hint compares the complete inventory. The experiment below checks a
specific set of rails, grants and workers, not a node label.

**Does sharing the first switch on each rail help this job?** Test the same
four eligible NDv5 workers in six separate two-worker runs. Do not compare
just the fastest and slowest pair: one slow machine can skew that result.

```text
Worker index      0     1     2     3
Rail 0 leaf       A     C     A     C
Rail 1 leaf       B     D     B     D

Same leaves       (0,2) (1,3)
Different leaves  (0,1) (0,3) (1,2) (2,3)
```

Rehearse without a cluster using the real inventory command on synthetic devices:

```sh
python3 -B test/verify-reporting.py bin/agent --placement-example |
  python3 -B scripts/compare-rails.py --placement-pairs
```

The whole group reports `status: different`. Only `placement.status: candidate`
returns `same` and `different` arrays of zero-based input indexes. They describe
this snapshot only. Regenerate after any change or expiry. This is not a
four-worker benchmark, launch plan, scheduler policy or prediction of hop count.

For real inputs, use the [private comparison request](#input-contract) and
the [grant checks](#run-an-opt-in-nic-filter-trial) below. If you have an approved
[SHARP snapshot](sharp-leaves.md), you can fill missing leaf IDs before comparing.
Do not invent rail numbers from interface names. Require:

- Exactly four distinct workers and at least two required rails. Within each
  worker, the required rails use distinct leaves. Two pairs match on **every**
  requested rail. The two groups share **no** leaves. A shared-switch fabric
  or partial overlap is not this experiment.
- The same ordered GPU and NIC PCI grants, local adapter mapping, PCI-to-rail
  layout and [attested NCCL settings](#compare-rail-identity-without-changing-ports).
  On each required rail, all four reports must show the same adapter name and
  positive link `rate` in `Gb/sec` (including the link mode when present).
  Grant only the paired NICs. Hold workload, XML, rank order, message sizes and
  competing load fixed independently; the tool cannot verify them at launch.
- For this mode each `grant` must also attest the same `authority`, `fabric`
  and `generation` as this request. Include the worker's `podUID` and all
  three `peerPodUIDs` in `peerInstances` order.
  Recheck authority, capacity and reachability for each real run. A missing
  mapping or stale grant must not turn into a placement preference.

When `placement.status` is `withheld`, check its reason and the top-level
status. Do not launch from this output. The existing worker plans still require
matching leaves; do not use them or the fixed-placement `pair` command for this
contrast. The operator runs each pair separately, interleaves repeats and checks
correctness, actual endpoints and isolated port deltas. Compare each worker's
same-leaf result against its two other peers. Report failures, time including
queue and retries, and variation across repeats. A difference in this small
sample is a reason to investigate, not evidence for a scheduling default.
Use the [six-pair replay](nccl-trial.md#compare-six-worker-pairs) to check
the completed block. For multiple Pods on one node, use the separate
[peer-role check](pod-groups.md) before measuring any traffic.

## Run an opt-in NIC filter trial

Only for a symmetric, exclusive GPU job, set `workload` to the current job
attempt identity and supply each worker's independent `grant` record. See
`--example` for a full synthetic input. The grant must include:

- `workload` and `instance` matching the request and worker, plus `observedAt`
  and `expiresAt` for the live allocation. A candidate also expires at the
  earliest grant expiry or three minutes after the earliest grant observation.
- `gpuPCI` and `nicPCI` lists of granted canonical guest PCI addresses. Supply
  `gpuUUIDs` and `nicGUIDs` in the same order as their respective lists. Verify
  each using the current allocation, not the requested claim or host inventory.
- `peerInstances`: the exact list of other machine incarnations checked for
  reachability by this worker, excluding itself, without duplicates. Recheck
  every peer if the cohort changes, even within one workload attempt.
- `authorized`, `reachable` and `capacityVerified` set to true only after
  independently confirming fabric authorization, peer connectivity and the
  necessary exclusive capacity for the job. For a [multi-NIC node](operations.md#dedicated-ib-on-multi-nic-nodes),
  a shared plugin slot or a process-level HCA filter cannot justify
  `capacityVerified`. Confirm `hostNamesVerified` (same
  HCA names inside the worker) and `hcaFilterUnset` (no HCA override in either
  environment or NCCL config). The tool checks attestations, not live state.
  Leave them unset when uncertain. Recheck immediately before launch.

Run `python3 -B scripts/compare-rails.py --suggest-hcas --require-reduction < private-input.json`.
Only `trial.status=candidate` provides `trial.workers[].hcaFilter`, in input
worker order. Otherwise inspect the withholding reason and use the baseline.
No candidate is emitted by default. The existing `--suggest-hcas` mode alone
still lists eligible local ports even if that does not narrow the grant.
For a pruning trial, add `--require-reduction`. `no_active_hca_excluded` means that no
worker would lose an active granted IB port. Listing the same ports in another
order is not a placement change. Even when the grant narrows, the default path
might already be local. A candidate limits eligible adapters; it is
**not** rank binding, a rail assignment in NCCL, or proof of GPU-direct transfer.

1. **A:** record the unmodified workload, including existing topology XML.
2. **B:** before NCCL initialization, set each worker's `NCCL_IB_HCA` to its own
   exact candidate value only for that run. Preserve the leading `=`. Avoid a
   launcher-wide setting if worker names differ. Do not change `NCCL_CROSS_NIC`
   at the same time. [NCCL selection syntax](https://docs.nvidia.com/deeplearning/nccl/archives/nccl_2327/user-guide/docs/env.html#nccl-ib-hca).
3. Verify the [actual allocated and selected path](diagnostics.md) and compare
   isolated counters. A narrower list can reduce usable bandwidth. If the
   default already selects the same paths, stop; do not claim a gain.
4. **Rollback:** remove the trial-only value and restart only the trial workers
   with their original settings. Repeat with matched, randomized blocks and
   [screen the full elapsed times](performance-replay.md).

## Compare rail identity without changing ports

For a full-node job the local filter can be a no-op. To test inter-node rail
alignment independently, use the separate `--suggest-rail-ids` mode. It keeps
the selected HCA set identical in both arms. It does not change the worker,
queue, driver, network or NCCL environment.

```sh
python3 -B test/verify-reporting.py bin/agent --example | python3 -B scripts/compare-rails.py --suggest-rail-ids
```

```text
Synthetic wiring         controlHcaFilter (A)         hcaFilter (B)
worker 1: r0=7, r1=6     =mlx5_ib7:1,mlx5_ib6:1       =mlx5_ib7:1:0,mlx5_ib6:1:1
worker 2: r0=6, r1=7     =mlx5_ib6:1,mlx5_ib7:1       =mlx5_ib6:1:0,mlx5_ib7:1:1
```

Use the same [input contract](#input-contract), grants and exact peer checks
as above. Rail identity, cross-NIC and placement comparisons require each
worker's `grant.nccl` object. The synthetic example supplies these declarations:

```json
{"version":"2.32.7","net":"built-in-ib","crossNic":2,"unmerged":true,"singlePlaneVerified":true,
 "loadedBuildVerified":true,"xmlTagsAbsent":true}
```

Check the library and transport actually loaded in every worker. Require two
or more verified rails on one plane, no merged NICs, identical versions and
identical effective `NCCL_CROSS_NIC` (0 or 2). This trial only accepts the
reviewed native IB sources for [2.32.3](https://github.com/NVIDIA/nccl/blob/12df1a11afad322be5a204a2db890161cbf8131d/src/transport/net_ib/init.cc#L585-L586),
[2.32.6](https://github.com/NVIDIA/nccl/blob/ad2d192c1f279aefcaf340f67e07880b65a1116b/src/transport/net_ib/init.cc#L591-L592)
and [2.32.7](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/net_ib/init.cc#L591-L592).
The earlier H200 report used 2.30.4, **not** this path. Set `loadedBuildVerified`
only after checking the loaded binary against the reviewed build provenance.
An image tag or version string is insufficient. Check the effective input XML
for every worker in both arms. Require no preassigned `rail` or `plane` on the
selected network devices before setting `xmlTagsAbsent`: [conflicting values can
fail initialization](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/topo.cc#L1788-L1796).
For an external plugin, unverified build or unknown XML, withhold the trial.
The CLI checks these declarations; it cannot inspect a remote process.

1. A and B both set the exact worker-specific `NCCL_IB_HCA` before launch.
   A leaves rail IDs undefined. B assigns the same small integer to the same
   verified rail across all workers: its index in `requiredRails`. The [native
   parser](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/misc/utils.cc#L189-L243)
   reads these as `adapter:port:rail`. Plane remains unspecified. IDs are local
   to this trial, not switch names or device ordinals.
2. Keep `NCCL_CROSS_NIC` and all other settings fixed. The [Azure MPIJob launcher](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/scenarios/k8s/templates/mpi-job.yaml#L40-L60)
   does not explicitly forward `NCCL_IB_HCA` to worker ranks.
   In a trial copy, [select the value for each worker](#select-a-worker-by-identity)
   and use a worker-local launcher when filters differ. Only pass
   `-x NCCL_IB_HCA` from the MPI launcher when all workers need the same value.
   Replace the sample's `-c 0` with `-c 1` for numerical validation in both arms.
3. Check the effective configuration, per-channel device choices, GPU-direct
   status, isolated traffic and correctness. Stop if NCCL ignores the setting
   or selects the same routes. Treat placement and cross-NIC policy as separate
   experiments. Undo both trial values after the run. Report end-to-end timing
   with the [paired screen](performance-replay.md); a parsed tag is not a gain.

## Compare cross-NIC policy

**Giving every port a different number does not necessarily change the graph.**
NCCL can [generate a local rail per distinct device key](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/topo.cc#L413-L463).
The native IB key uses the system image GUID, not AGCO's GID-derived port ID.
[Local selection](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/topo.cc#L2304-L2385)
groups equal rail IDs by first occurrence. Renumbering already-distinct groups
need not change this. It does not give NCCL an inter-worker switch map.
Inspect [the graph input](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/topo.cc#L1818-L1827)
separately from connector setup: a shared group becoming two distinct groups
can affect the search, while swapping two unique numbers may not.

```text
One local segment of a ring, not a measured link between hosts
Policy 2   NET A -> GPU ... GPU -> NET B   crossing can be selected
Policy 0   NET A -> GPU ... GPU -> NET A   if every rail has one NET
```

[Search starts with a non-crossing preference](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L1260-L1268).
The default `2` can [retry eligible graphs with crossing](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L1407-L1415).
`0` [requires equal local start and return rails](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L670-L690).
Neither setting guarantees an end-to-end route. Restricting search can cost
bandwidth. See the [native CPU model and limitations](../VALIDATION.md#native-nccl-path-model).

Try this **only on two matching workers** with at least two rails and identical
validated `railProfile` values across the entire NDv5 inventory. A leaf match
alone is insufficient. Use the same runtime checks as the rail-ID trial plus
`grant.nccl.crossNicUnset=true` after confirming the policy is unset in every
worker and configuration file. The effective starting value must be `2`.

```sh
python3 -B test/verify-reporting.py bin/agent --example --aligned |
  AGCO_TRIAL_WORKLOAD=job-a AGCO_TRIAL_INSTANCE=worker-2 AGCO_TRIAL_POD_UID=pod-worker-2 \
  python3 -B scripts/compare-rails.py --compare-cross-nic --worker-plan candidate
```

The synthetic candidate has `crossNic: 0`; `control` has `crossNic: 2` and
both use `=mlx5_ib7:1,mlx5_ib6:1`. Without `--aligned`, the example swaps two
rails and the planner withholds the file. The command only emits a private
worker plan. Follow [the trial runbook](nccl-trial.md#2-test-one-network-change)
to launch it and check the effective settings and directed connectors.

## Select a worker by identity

[Open MPI ranking](https://docs.open-mpi.org/en/v5.0.10/man-openmpi/man1/mpirun.1.html#mapping-ranking-and-binding-oh-my)
can change independently of placement. A launcher-wide `-x NCCL_IB_HCA` cannot
represent different filters within the same application context. Select by the
actual workload attempt, machine incarnation **and** worker Pod UID. Use the same
value for all ranks on that worker, not one value per rank.

To reproduce the second worker from the synthetic example, from the repo root:

```sh
python3 -B test/verify-reporting.py bin/agent --example |
  AGCO_TRIAL_WORKLOAD=job-a AGCO_TRIAL_INSTANCE=worker-2 AGCO_TRIAL_POD_UID=pod-worker-2 \
  python3 -B scripts/compare-rails.py --suggest-rail-ids --worker-filter candidate
```

Expect `=mlx5_ib6:1:0,mlx5_ib7:1:1`, even if the worker array is reversed.
`--worker-filter control` returns `=mlx5_ib6:1,mlx5_ib7:1` for the same worker.
For the pruning experiment, use `--suggest-hcas --worker-filter candidate`;
that path always requires a reduction. Its control is the unmodified launch,
not an empty HCA value.

For a real trial, run the selector **on the trusted operator side**:

1. Add the live `metadata.uid` of each worker Pod as its own `grant.podUID`.
   Each grant also needs `peerPodUIDs` in the same order as `peerInstances`,
   from its actual peer check. Refresh every grant after a Pod replacement,
   even when the machine did not change. Get the target UID independently from the current allocation. Use the
   [Downward API](https://kubernetes.io/docs/concepts/workloads/pods/downward-api/#information-available-via-fieldref)
   for Pod identity and `spec.nodeName` for the placement join. A node name is
   not a machine incarnation. Resolve the latter against the current inventory.
2. Supply the three `AGCO_TRIAL_*` values from that trusted target, not a
   position in the input file. Keep the full input, including peers, private.
   Request exactly one arm per invocation. On success, stdout is one **value**
   with a leading `=`. It is not a command. Keep the normal JSON report and
   its expiry from the same immutable input; the value alone has no lifetime.
3. Validate every target before launching any rank. Only deliver the selected
   value to its intended worker via the existing private trial launcher. Check
   the Pod UID again, the effective config, grant, visible names, active ports
   and deadline immediately before starting that process. Set the trial value
   only in its environment. The selector checks declarations, not live state.
4. Exit 1 with empty stdout means withheld (including an already set
   `NCCL_IB_HCA` in the selector environment). Exit 2 means an invalid invocation
   or input. Stop the arm on any failure. Refresh the entire set after any
   replacement; never keep a partial plan. Without `--worker-filter`, the JSON
   interface and input schema stay unchanged.

To carry the selection into a controlled two-worker benchmark, see
[short-lived worker plans](nccl-trial.md#2-test-one-network-change).
`--worker-plan` and `--worker-filter` are separate, mutually exclusive outputs.
The plan is private JSON, not an environment string. It requires the benchmark's
narrower build pin and runtime attestations even for pruning. All earlier
advisory commands keep their original formats and do not launch anything.

## Separate the bottlenecks

- **GPU pairs:** check peer access and link state, then compare the same two-rank
  collective within one node and across two. [DCGM profiling](https://docs.nvidia.com/datacenter/dcgm/latest/learn/modules/profiling.html)
  NVLink and PCIe throughput fields are interval rates, not cumulative IB counters.
  Verify supported metrics first. Keep GPU clocks, CPU masks and memory placement
  constant. A missing sample is not evidence of inactivity.
- **Local GPU to NIC:** compare one rank per node, then scale up. Check the loaded
  topology and per-channel sends and receives: [NCCL checks GPU-direct eligibility](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/paths.cc#L494-L556),
  not just PCI distance. A transport log is not a byte counter.
- **Fabric:** compare equivalent pairs of nodes, not just repeated runs on a fixed
  pair. Change leaf placement separately from grants. For symmetric mappings,
  compare default cross-NIC behavior with `0` in a separate experiment. The
  [NCCL search](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L667-L690)
  distinguishes rail and plane. Never infer either from a device suffix.
- **Serving:** keep tensor-parallel NCCL and [NIXL KV transfer](https://docs.vllm.ai/en/v0.34.0/features/nixl_connector_usage/)
  experiments separate. An NCCL HCA filter does not configure UCX. Verify
  [payload transport](https://docs.nvidia.com/dynamo/dev/knowledge-base/modular-components/nixl/check-the-transport),
  not only handshake success. Hold traffic, batching and cache state constant;
  measure time to first token, inter-token tails and goodput at a fixed SLO.
