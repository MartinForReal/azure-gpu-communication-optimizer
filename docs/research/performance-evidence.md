# GPU locality, transport, and throughput: what counts as evidence?

A nearby network adapter (NIC) is not necessarily the one the library uses. Allocation shows what was granted; transport logs show the selected adapter and transport; a timed collective shows how fast that run was. InfiniBand (IB) alone does not establish GPU-direct RDMA (transfer without staging through host memory).

## What the public runs show

### NDv5 H200 (NCCL)

[AGCO's validation summary](https://github.com/MartinForReal/azure-gpu-communication-optimizer/blob/29d512e7a4fdd4a499f072e5963148d9259fba18/VALIDATION.md#scheduler-validation) distinguishes synthetic allocation and schema checks from hardware results. On two nodes, [Kevin Cho's report](https://github.com/MartinForReal/azure-gpu-communication-optimizer/blob/29d512e7a4fdd4a499f072e5963148d9259fba18/docs/hardware-validation-ndv5-h200.md#verification-gate) matched XML hashes, effective topology dumps and IB/GDRDMA channels for manual versus injected XML. Across five interleaved repeats, 2 GiB out-of-place median bus bandwidth was 472.43 versus 471.67 GB/s.

A separate two-rank comparison (no XML vs injected XML) reported 153.16 → 457.93 GB/s at 1 GiB and 0 → 512 GDRDMA channels while both used IB. That's evidence for topology configuration on those nodes, not an injector speedup over equivalent XML or a placement win. A [one-GPU run](https://github.com/MartinForReal/azure-gpu-communication-optimizer/blob/29d512e7a4fdd4a499f072e5963148d9259fba18/docs/hardware-validation-ndv5-h200.md#L105-L113) also mapped the selected `mlx5_ib3` to the GPU's bridge in the topology model. The dump is not an independent measurement of physical wiring.

### MI300X (RCCL)

The [dranet table](https://github.com/kubernetes-sigs/dranet/blob/fd7988b64bd22b4cfa1634cbd693fe6f248e0836/examples/azure_aks_examples/mi300x/README.md#benchmark-results) reports 6.10 versus 42.53 GB/s average bus bandwidth for cross- versus same-NUMA (CPU/memory locality) at 4 GPUs/4 NICs, and 67.73 GB/s at 8/8. The [4-NIC claims](https://github.com/kubernetes-sigs/dranet/blob/fd7988b64bd22b4cfa1634cbd693fe6f248e0836/examples/azure_aks_examples/mi300x/resource-claim-template.yaml#L1-L35) filter NIC NUMA, not GPU assignment. The 8/8 row changes both counts.

[The supplied job](https://github.com/kubernetes-sigs/dranet/blob/fd7988b64bd22b4cfa1634cbd693fe6f248e0836/examples/azure_aks_examples/mi300x/mpi-job.yaml#L15-L62) covers only 8/8: two workers on distinct hosts, `amd.com/gpu: 8` and an `8nic-all` claim for NICs, not GPUs. `mlx5` is an [adapter-name filter](https://github.com/ROCm/rccl/blob/01dfdacf4278d4369dc8c34c8877f4210f1f486b/src/transport/net_ib.cc#L589-L596), not a pairing; DMA-BUF enabled, `WARN` logging and `-c 0` don't establish GPU-direct use or numerical correctness. The table and YAML don't establish switch placement.

## Proposed test: two nodes per run (not run)

```text
                          Same leaf group     Different leaf groups
Local NICs                     A                        B
Nonlocal NICs                  C                        D

Compare A vs C for NIC locality. Compare A vs B for placement.
```

1. On matching nodes in one [verified IB fabric](https://github.com/MartinForReal/azure-gpu-communication-optimizer/blob/29d512e7a4fdd4a499f072e5963148d9259fba18/docs/fabric-placement.md#choose-existing-labels), cross local versus nonlocal NIC selection with same versus different switch groups. Compare NIC selections on the same pair; compare switch groups with equivalent local GPU/NIC mappings on multiple matched pairs to reduce host bias. Verify actual domains, device grants and GPU/NIC PCI addresses, not labels alone.
2. Fix device counts, image/driver versions, rank binding, topology XML and message sizes. Use equal warmups, interleaved repeats and [correctness checks](https://github.com/MartinForReal/azure-gpu-communication-optimizer/blob/29d512e7a4fdd4a499f072e5963148d9259fba18/docs/aks-infiniband-pilot.md#L28-L52). Capture per-rank adapter/port and IB/GDRDMA/socket logs, isolated port-counter deltas and median/range of latency and bus bandwidth by size. Use a separate forced-socket control to identify fallback logs.
3. Keep queue, quota and priority comparable. Time submit → admit → workers ready → benchmark start → finish separately; the example's 60-second sleep is startup delay, not queue wait. Gate on readiness instead. Report timeouts/requeues and actual placement: [required topology can wait; preferred can spread](https://github.com/kubernetes-sigs/kueue/blob/5e537d62592922a20ca487605f271a0020957c5f/site/content/en/docs/concepts/topology_aware_scheduling.md#L109-L122). Compare time to result as well as runtime.
