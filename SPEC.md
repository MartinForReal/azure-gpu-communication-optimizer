# Azure GPU Communication Optimizer — v0.1 specification

Goal: provide GPU/NIC topology to eligible Linux training and inference
containers without changing GPU Operator, driver/CDI files, training images,
device allocation or workload controllers. This is an optional optimization.

## Interfaces and invariants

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

## Failures and qualification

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
