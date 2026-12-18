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

## Placement tools (unreleased)

These are **standalone commands**, not a new mode of the DaemonSet.
The inputs are independent. No command below registers with NRI, reads a
kubeconfig, patches driver inventory or submits Kubernetes resources.

```text
SKU profile + optional guest PCI inventory → --pci-map → device groups
SKU profile + driver class and key names   → --claim   → template [+ Job]
Node snapshot + trusted domain labels      → --placement → topology + flavor
```

- [Device identity](docs/topology-information-provider.md#map-one-node): keep
  the guest address and device kind. Group by profile bridge on one node,
  never by vNUMA, device ordinal or an inferred physical host address.
  `--profile` gives the model only. Inventory and peer replay are optional
  diagnostics, not prerequisites for placement.
- [Device selection](docs/dra-scheduling.md): require exclusive full devices
  from two DRA classes. Exact selectors require both endpoints of each named
  pair. Flexible modes match a driver-published or derived group per pair.
  Reject ambiguous NDv4 groups. A standalone claim template cannot enforce
  the SKU; the consuming Pod must constrain placement.
- [Node selection](docs/fabric-placement.md): require the configured fabric
  domain on matching Linux nodes. A switch hint from the optional NFD rule is
  a preference, not a connectivity guarantee. The operator owns the labels,
  queues and quotas. A snapshot does not reserve nodes or prove capacity.

Classic device plugins can still supply devices to the runtime agent. They
do not consume these DRA constraints. Neither rendering nor scheduling proves
driver preparation, GPUDirect RDMA use or higher bandwidth.

## Local driver interface (unreleased)

The [optional Linux provider](docs/local-provider.md) runs independently of
NRI. It must never require a service account, open a TCP listener or write
driver-owned objects. The chart must leave it off by default and scope the
opt-in sidecar to the existing supported GPU nodes. The provider can publish
only a complete profile-matched guest GPU and native IB inventory.

1. Publish a versioned, expiring JSON snapshot atomically to a private host
   directory and serve the same data on a read-only Unix socket. Prevent
   competing writers. Withdraw on inventory failure and orderly shutdown.
   Consumers must reject expired data, including files left by a crash.
2. The Go library must retain real PCI domains and plugin IDs. For a unique
   active pair, expose the same group to both DRA drivers, return only an
   available NIC ID to a classic plugin with a known GPU grant, or check the
   actual pair before CNI setup. Never fabricate NUMA, substitute a grant,
   or treat this library as an atomic classic allocator.
3. Report cumulative port traffic when available. Use only fresh external
   inventory bound to an active port's BDF and unique GUID for rail and switch
   information. If rejected, omit all such hints without losing local mapping.
   Compare an explicitly supplied allocation and observed port separately.
   Counters do not establish per-workload attribution or a bandwidth gain.
4. The [DRANET profile observer](docs/dranet-webhook.md) is a separate opt-in
   on the local provider. Only advertise the profile capability on a dedicated
   Unix socket. Use the assigned NIC and the paired GPU request's actual device
   minor, not the request order. Report unresolved or shared identities as
   unknown. Never log claim contents, change network settings, reject a valid
   observation because of its outcome, or assume the webhook can reschedule.
   The existing Azure cloud provider and the NRI socket are not part of this hook.
