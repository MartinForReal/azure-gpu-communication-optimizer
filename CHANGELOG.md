# Release notes

## Unreleased

- [Observe DRANET profile callbacks](docs/dranet-webhook.md) over a private
  Unix socket. Optional, off by default; no network edits or allocation enforcement.
- [Share live GPU–NIC topology](docs/local-provider.md) with trusted local
  consumers via an opt-in provider, Go adapters and a private Unix socket.
  Inspect an assigned pair, external rail hints and cumulative port traffic.
- [Map GPU and InfiniBand PCI addresses](docs/topology-information-provider.md#map-one-node)
  from a supported SKU profile or compare it with guest inventory. Peer
  evidence replay is optional.
- [Render paired NDv5 DRA claims and worker Jobs](docs/dra-scheduling.md#try-two-workers-offline)
  and [Kueue placement objects](docs/fabric-placement.md). An optional
  [NFD rule](integrations/nfd/README.md) supplies a switch preference.

These tools require a source checkout. The default installation is unchanged.
See [what the scheduler test covers](VALIDATION.md#scheduler-validation).

## v0.1.0

The first stable AGCO release ships a Linux amd64 node agent, a container
image and an OCI Helm chart. AGCO mounts Azure's NCCL topology XML read-only
in eligible NVIDIA GPU containers. It does not allocate devices, install
drivers or require a GPU Operator change. This is a community release, not
a managed AKS feature.

### Hardware validation by Kevin Cho

Thanks to [Kevin Cho (@chokevin)](https://github.com/chokevin) for testing on
two Azure NDv5 H200 nodes (16 GPUs) and contributing the
[hardware report](docs/hardware-validation-ndv5-h200.md) in
[PR #1](https://github.com/MartinForReal/azure-gpu-communication-optimizer/pull/1).

- **Manual XML vs AGCO:** NCCL loaded the same topology structure. Five
  interleaved AllReduce runs per configuration used 16 ranks, one GPU each.
  At 2 GiB the out-of-place medians were 472.43 vs 471.67 GB/s (-0.16%) and
  the in-place medians were 471.97 vs 472.86 GB/s (+0.19%). All ten runs had
  zero numerical errors and 512/512 GPUDirect RDMA channels.
- **No XML vs AGCO:** in a separate two-rank test with eight GPUs per rank,
  1 GiB in-place bus bandwidth rose from 153.30 to 459.52 GB/s (about 3×).
  This measures the effect of supplying topology on those nodes, not a
  speedup over a correct manual configuration.
- The report also covers opt-out, user overrides, CPU sidecars, partial GPU
  allocation, restricted HCAs and one GPU per node. Kevin tested
  **v0.1.0-alpha.4** in native opt-in mode, not the v0.1.0 binary. The run
  did not validate other SKUs, DRA-only claims, auto mode or inference tuning.

### Upgrade from alpha.4

Use `gpu-topology.aks.azure.com/inject: "true"` on the worker Pod template.
The agent still reads legacy Pod keys. For optional admission, add
`gpu-topology.aks.azure.com/injection=enabled` to the selected namespaces
before upgrading. Upgrade the agent and chart together. Keep old opt-outs
until every node is upgraded. See [key migration](docs/user-guide.md#key-migration).

The default remains `opt-in`. Automatic injection requires admission to be
disabled. NIXL and vLLM hints remain experimental and off by default.
There are no agent code changes since `v0.1.0-beta.1`.
