# Azure GPU Communication Optimizer — specification

## Runtime agent (v0.1.0)

Goal: provide GPU/NIC topology to eligible Linux training and inference
containers without changing GPU Operator, driver/CDI files, training images,
device allocation or workload controllers. This is an optional optimization.

### Interfaces and invariants

1. **Prepare on the node.** Schedule the external containerd NRI agent only on
   supported Linux NVIDIA SKUs. An administrator-supplied SKU or Azure IMDS
   `compute.vmSize` selects a pinned Azure HPC NDv4/NDv5 XML. Validate expected
   NVIDIA GPU and Mellanox HCA PCI identities before publishing. Never infer
   PCI wiring from guest NUMA ordinals. Publish immutable digest-addressed files
   on the host. Retry in the background and withdraw invalid snapshots.
   No network, XML parsing or filesystem calls in container callbacks.
2. **Choose one defaulting mechanism.** In `opt-in` mode (the default),
   an optional Kubernetes 1.36+ native mutation policy
   sets a `gpu-topology.aks.azure.com/default-inject: "true"` label on new Pods requesting a
   positive `nvidia.com/gpu` limit in namespaces labeled
   `gpu-topology.aks.azure.com/injection=enabled`. Preserve explicit overrides.
   Explicit `gpu-topology.aks.azure.com/inject` Pod annotations override the label.
   Accept legacy Pod keys during [migration](docs/user-guide.md#key-migration).
   Conflicting values at the same priority disable that adjustment.
   Namespace selection controls defaulting, not authorization. No extra webhook Pod.
   In `auto` mode the chart rejects admission defaulting. Unmarked containers
   are candidates on all selected nodes without any Pod mutation. This is
   independent of `native` versus `explicit` mount mode and NIC tuning.
3. **Decide per container.** In both modes, consult the `inject` annotation
   first, then the `default-inject` label. If present, only the exact string
   `true` opts in. If both are absent, only `auto` opts in. Skip missing and
   excluded namespaces, unknown devices, CPU sidecars
   and containers without an allocated NVIDIA GPU visible to NRI. Annotations
   cannot choose host paths, arbitrary environment or devices. Native mode mounts
   the XML at `/var/run/nvidia-topologyd/virtualTopology.xml`; explicit mode uses
   a dedicated path and `NCCL_TOPO_FILE`. Preserve existing overrides and
   conflicting mounts. Operators must reserve the target: NRI cannot see files
   baked into the workload image.
   Device Plugin and DRA/CDI allocations follow the same path: use the actual
   character devices visible to NRI at CreateContainer, never a claim name,
   device count or annotation as allocation evidence. Do not watch or patch
   ResourceSlices, ResourceClaims or Pods. Late device injection is unsupported.
4. **Optional inference tuning.** Off by default. Allow the annotation
   `gpu-topology.aks.azure.com/inference` to request `nixl` or `vllm` only when
   enabled by the operator. Direct NIXL tuning requires a single GPU and a
   uniquely paired, assigned, active IB port. For vLLM pass GPU/NIC PCI pairs
   for worker-side selection. Never assume GPU and NIC indexes match. Skip
   ambiguous pairs, conflicting settings and unobservable network allocations.

### Failures and qualification

An optional plugin cannot change running containers or guarantee coverage before
registration. Retry registration on disconnect. Distinguish a skip, a requested
injection and actual library use. The socket and state directory are trusted
infrastructure. No API credentials. Roll back by opting out, removing the chart
and recreating affected workloads. Preserve old files until no consumers remain.

- Discovery: full/missing PCI sets, unsupported SKU, stale output, IMDS failure.
- NRI: opt-out, sidecar, conflicting mounts/env, partial GPU/HCA assignments,
  ambiguous NIC pairing, runtime restart.
- Chart and admission: NVIDIA-only placement, namespace policy, overrides.
- Hardware gate: compare no XML, explicit XML and auto-injection on two nodes
  with full and partial allocations. Check NCCL dumps, numerical correctness,
  HCA counters and AllReduce bus bandwidth. For llm-d/LWS prefill/decode verify
  remote NIXL transfers, selected devices, latency and TTFT vs manual binding.
  Do not infer hardware or performance acceptance from local checks.

Non-goals: per-rank XML rewriting, custom scheduler/InferencePool controller,
guaranteed injection, MIG/time-slice qualification, firmware or runtime changes.

## Direct UCX opt-in (source only)

Preserve scoped `nixl` and worker-side `vllm` behavior. Only with `--inference`,
`--allow-ucx` and the current `gpu-topology.aks.azure.com/inference: "ucx"`
annotation can an eligible single-GPU worker get `UCX_NET_DEVICES`. Require
one unambiguous active IB pair and one matching verbs declaration. Keep
the existing policy, override and XML gates. Never switch a scoped request
to the broader process-wide setting on a version guess. See the
[consumer compatibility checks](docs/user-guide.md#nixl-or-vllm-experimental).

## One-shot diagnostics (source only)

[Inspect the path](docs/diagnostics.md) without an agent installation, NRI
socket, kubeconfig, peer service or host writes. Require an explicit SKU.

- `--pci-map --profile` shows the reference. `--pci-map` joins local devices
  to it by kind and guest PCI address. Keep guest NUMA separate from profile
  NUMA. Never invent physical addresses, rails or switch membership.
- `--check-path` compares one supplied exclusive GPU and NIC grant against
  the profile, then a supplied adapter and port against the assigned NIC.
  An unknown result is not a match. Counter values are cumulative per port.

- [Offline rail comparison](docs/rail-comparison.md) joins complete NDv5
  inventories to operator evidence. Only an explicit request with current
  attested grants can produce a candidate NCCL filter. A filter is not a
  runtime setting, rank binding, placement policy or proof of a speedup.
  An optional [SHARP input](docs/sharp-leaves.md) joins each supplied port GUID
  to a single leaf; the operator still verifies provenance, time and scope.
  Separately, [placement pairs](docs/rail-comparison.md#compare-worker-placement)
  identify two within-group and four cross-group comparisons only for four
  workers with matched controls and two disjoint groups of leaves. No placement
  output may authorize a launch or relax the normal matching-leaf gate.
  For [several Pods per worker](docs/pod-groups.md), check each role's
  exclusive GPU-to-port grants and ordered rails against its intended peers.
  Keep rail alignment separate from first-switch equality and runtime use.
  `--suggest-rank-order` may report expiring, grant-relative permutations
  for an order-only mismatch. Never change that verdict, issue access files
  from a mismatch, or suggest a partial fix across different rail sets.
  The optional [rail-ID experiment](docs/rail-comparison.md#compare-rail-identity-without-changing-ports)
  varies NCCL rail identity while holding the HCA set fixed. [Worker output](docs/rail-comparison.md#select-a-worker-by-identity)
  selects one value by workload attempt, machine incarnation and worker Pod
  UID after validating the full group. The operator retains launch authority.
- [Optional rank check](docs/worker-access.md): after a complete aligned
  comparison, an operator may export one expiring private assignment for a
  specific attempt, machine and Pod. No peer data or launch instructions.
  Copy executables in an opt-in init container and invoke them as the normal
  worker user after rank assignment. Match an independent per-worker identity
  from the rank environment or the benchmark's mounted identity directory.
  Require agreement when both are present. Compare actual CUDA and verbs identities
  and local access. No NRI callback work, worker-image changes, permission
  grants or application launches. A local pass does not prove GPUDirect RDMA.
  An optional `--cuda-order` on a v1 grant reports the complete visible GPU
  permutation by rank, matching both PCI and UUID. It is not an access or
  registration pass. The launcher retains control of CUDA visibility.
  An optional [registration check](docs/memory-registration.md) requires the
  same explicit method from the operator and launcher. Keep the original v1
  access contract. Bind a v2 grant to one method and the original target and
  deadline. Check one fresh local GPU region on the verified adapter. Never
  substitute host memory or another method. No peer connection or key exchange.
  Only report `registered` after successful deregistration and cleanup.
- [Benchmark kit](docs/nccl-trial.md) for an operator-managed NDv5 allocation:
  compare no XML vs reference XML, HCA pruning, explicit rail identity or
  cross-NIC policy, one change per pair. Cross-NIC is a separate opt-in
  `2` vs `0` experiment on two aligned workers with no existing override and
  identical untagged HCA sets within each worker. Verify the effective policy
  on every rank; distinguish rail grouping from directed connector changes.
  `check` must not launch. Only `run` starts a fixed checked AllReduce in the
  worker. Check that the capture destination has a writable ancestor before
  launch. An optional `--check-libs` checks the trusted benchmark's startup
  dependencies on the rank. `--check-ports` optionally requires valid IB
  identities, link rates and both readable counters on the ports monitored
  for network trials. A down, ungranted PXN control port need not report
  a link rate, but must stay down and idle with readable counters. Keep
  GPU-only checks independent of IB. A guarded XML baseline requires a single input
  (`absent`, `explicit` or `native`) and matching NCCL evidence on every rank.
  Only `pair --delivery` compares explicit and native delivery of identical
  reference bytes. It cannot identify who mounted the file, measure container
  startup or certify AGCO. Keep unguarded XML A/B available for old captures.
  An optional private, expiring `--worker-plan` binds
  the workload, machine and Pod to a local grant. Preserve existing overrides.
  Keep raw captures private. Offline inspection must join every rank, the
  correct result, the loaded topology, both connector directions and traffic
  on the same ports. Distinguish unknown evidence from an observed poor path.
  Neither a channel log nor a byte delta establishes a performance improvement.
  `railTraffic` joins aligned directed endpoints to per-port deltas once per
  rail and direction. Unknown or inconclusive paths have no rail summary.
  It is not a per-rank byte count or evidence of concurrent transmission.
  Ordinary A/B comparisons require distinct, completed, nonoverlapping runs
  and stable rates for compared network ports. Planned rails need evidence
  in both directions. Pruning must remove an observed eligible port on at
  least one worker. An XML comparison does not require a rail map.
  The [placement replay](docs/nccl-trial.md#compare-six-worker-pairs) requires
  all six two-worker captures on the same four machines and retained Pods.
  Report both peer contrasts per anchor only with complete matching controls,
  distinct attempts and authorization covering every run. Never substitute
  this descriptive comparison for a scheduling result.
  For a two-worker guarded baseline only, [operator samples](docs/host-counters.md)
  can supply counters only when the worker reader confirms both files absent
  on each monitored port. Failed reads and omitted values are not proof. Require explicit
  opt-in on every rank, both hosts, a full identity and time join, and the
  same source for both arms. No host mount, inference of allocation or
  silent substitution for a reset, zero or partial worker reading.
  In the separate [pairing crossover](docs/pairing-trial.md) use two verified
  pairs per worker but one MPI rank and one active HCA per host. Check both
  plans against one launcher-supplied ID. Verify the granted GPU ordinals and
  NICs with the native probe. Hold both ports and the peer GPU fixed, changing
  only the focus GPU in the benchmark child. Repeat
  with the other port. Compare only complete four-run blocks. A deliberately
  nonlocal control must never be a job recommendation or an ordinary filter.
  For the [PXN comparison](docs/pxn-trial.md), keep two local ranks on each
  worker and one eligible IB port each. Either grant that port alone or keep
  two declared pairs and hold one port idle. Verify peer access, a paired
  proxy GPU and access to the selected port from both ranks. Never infer
  a second port or reduce the declared rails. Compare disabled with default PXN,
  not different allocations. Require a verified send proxy transition in
  both directions on the same connectors. Join the sender's NET index to
  the proxy's device view and the receiver's own port. Relays remain outside
  the direct comparisons. Report local P2P and SHM setups separately; neither
  proves NVLink traffic. Only collect GPU-wide payload counter intervals when
  both grants and the operator opt in. Unavailable is not zero.
- [Peer matrix trial](docs/peer-matrix.md): opt into the pinned MPI
  `alltoallv_perf` from a guarded baseline. Preserve GPU assignments and
  one communicator; exchange 16 MiB per rank with one reciprocal peer.
  Check one approved executable digest on every rank. Join the child PID,
  matrix, contiguous worker groups and both directions. Require a consistent
  P2P channel declaration during Init and a complete cyclic set of declared
  channels on each directed peer. This does not identify the schedule base
  or which channels carried bytes. Include counter
  sampling in nonoverlap checks. Ignore unrelated ring setup. Report known
  suboptimal paths separately from incomplete evidence.
  Each worker's distinct selected IB ports must cover at least the timed
  out-of-place payload volume in both directions before comparing times.
  Compare only rotated versus matched on the same workers, devices, settings
  and XML. Use checked out-of-place time, never dense bus bandwidth. A
  complete proxy join is allowed here, not in direct AllReduce comparisons.
  Keep the single-worker control and CPU rehearsal separate from network timing.
  The optional `pair --peers --peer-cohorts` join requires two fresh private
  assignments valid throughout their respective sample windows. Check the
  granted GPU order and IB identities against the actual ranks and ports.
  Report each rank's paired rail separately from each directed setup's two
  endpoint rails, including a resolved proxy. Compare whole-port counters
  once, not once per channel. Preserve unknown first switches and known
  cross-rail outcomes. Omit the join without operator evidence.
- [Paired replay](docs/performance-replay.md) screens time to a correct result
  including queueing and retries, separately from path evidence.

## Ownership and roadmap

**Multi-NIC trial policy:** reserve distinct, dedicated guest IB functions
per worker Pod. Do not use the RDMA Shared Device Plugin for those nodes.
Check the [allocation path](docs/operations.md#dedicated-ib-on-multi-nic-nodes)
and disjoint worker grants before tuning. This is a workload prerequisite,
not a new NRI policy: device paths alone cannot establish exclusivity. The
optional [NDv5 network claim](examples/ndv5-dedicated-ib.json) requests all
eight profile addresses without DRA device sharing. This does not identify
physical rails or force a GPU-to-port mapping.

1. Keep existing workload allocations when correct. For new pairing requirements,
   [use native DRA](docs/dra-scheduling.md). The workload owns the template;
   Kubernetes owns claim generation and allocation. Drivers own inventory and
   device preparation. No AGCO admission hook for claims, driver SDK, node
   API writes, queue configuration or second topology daemon. The optional
   [NFD feature file](docs/node-discovery.md) advertises inventory and optional
   placement hints only. With a trusted, fresh NDv5 `leafSet`, publish one
   opaque group for a complete active rail-to-leaf map. No hint for incomplete
   or ambiguous evidence. The [workload](docs/peer-placement.md) can prefer the
   group of a peer without requiring it. No raw switch IDs in node labels.
2. Validate the reference against real driver attributes, then compare the
   allocation with the observed port on the same host. Verify alpha feature
   availability separately. Keep classic device plugin support at runtime.
3. Benchmark XML delivery with identical grants before attributing any change
   to scheduling. Measure inter-node placement separately under operator policy.
