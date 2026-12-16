# Hardware Validation Report: NDv5 H200 (2×8 GPUs, InfiniBand)

Hardware testing and report by [Kevin Cho (@chokevin)](https://github.com/chokevin)
on December 15, 2026 · [Original contribution, PR #1](https://github.com/MartinForReal/azure-gpu-communication-optimizer/pull/1).

First live-hardware execution of the [AKS InfiniBand pilot](aks-infiniband-pilot.md)
comparing auto-discovery (no topology XML), manual `ConfigMap` + `NCCL_TOPO_FILE`,
and transparent AGCO containerd NRI injection on two `Standard_ND96isr_H200_v5` nodes.

## Environment

| Component | Version / Value |
| --- | --- |
| VM SKU | 2 × `Standard_ND96isr_H200_v5` (16 × NVIDIA H200 total, 8 × 400 Gb/s NDR ConnectX-7 HCAs per node) |
| Node runtimes | `containerd v2.1.8` (inferred NRI `v0.8.0`) and `containerd v2.3.7` (NRI `v0.12.0`) |
| GPU device path | NVIDIA GPU Operator `v26.3.0`, `nvidia-device-plugin v0.19.0`, `CDI_ENABLED=true`, `DEVICE_LIST_STRATEGY=cdi-annotations,cdi-cri`, `PASS_DEVICE_SPECS=true` |
| RDMA device plugin | NVIDIA Network Operator `k8s-rdma-shared-dev-plugin v1.5.3` (`rdma/rdma_shared_device_a`), host inbox MOFED (`mlx5_ib0..7`) |
| Workload runner | Kubeflow MPI Operator (`v2beta1`), `nccl-tests v2.18.3`, `NCCL 2.30.4+cuda12.8`, CUDA driver `13000` |
| AGCO build tested | `v0.1.0-alpha.4` (`42ea7db`), `mode=native`, `injection.policy=opt-in`, `sku=Standard_ND96isr_H200_v5`, `admission.enabled=false`, `inference=false` |
| Topology XML SHA-256 | `c26ff47f1decf03d44ee6e90c4a8afd3bddeec334c5545008f33af2a297e2834` (NDv5) |
| Date | 2026-12-15 |

*(Note: `v0.1.0-alpha.4` used `gpu-topology.example.com/inject`; `v0.1.0-beta.1` renames this annotation prefix to `gpu-topology.aks.azure.com/inject`.)*

## 1. Single-Pod Injection and Control Check

Two minimal single-GPU pods (`mcr.microsoft.com/azurelinux/base/core:3.0`, `nvidia.com/gpu: 1`)
were run on the H200 nodes with no existing `/var/run/nvidia-topologyd` directory on the hosts:

- **`inject: "true"`:** `/var/run/nvidia-topologyd/virtualTopology.xml` mounted read-only
  (`-r--r--r--`, 3,305 bytes) with SHA-256
  `c26ff47f1decf03d44ee6e90c4a8afd3bddeec334c5545008f33af2a297e2834`.
- **`inject: "false"`:** `/var/run/nvidia-topologyd/virtualTopology.xml` absent.

## 2. Two-Node AllReduce: Manual ConfigMap vs AGCO

Both arms ran the identical 2-node × 8-GPU `MPIJob` (`slotsPerWorker: 8`, `-np 16`,
`CUDA_DEVICE_ORDER=PCI_BUS_ID`, `NCCL_NET=IB`, `NCCL_IB_DISABLE=0`,
`NCCL_IB_HCA=mlx5_ib0..7`, `NCCL_IB_PCI_RELAXED_ORDERING=1`,
`NCCL_DEBUG=INFO`, `NCCL_DEBUG_SUBSYS=INIT,NET,GRAPH`,
`all_reduce_perf -c 1 -b 8 -e 4G -f 4 -g 1 -n 10`), collecting a separate
`NCCL_TOPO_DUMP_FILE` per run:

- **Manual arm:** Worker annotated `inject: "false"`, `ConfigMap/nvidia-topology` mounted read-only
  at `/opt/nvidia-topology/topo.xml`, launcher passed `-x NCCL_TOPO_FILE=/opt/nvidia-topology/topo.xml`.
- **AGCO arm:** Worker annotated `inject: "true"` (launcher unannotated), `ConfigMap` volume/mount
  removed, `NCCL_TOPO_FILE` unset.

### Verification Gate

| Criterion | Manual | AGCO | Verdict |
| --- | --- | --- | --- |
| Input XML SHA-256 on both workers | `c26ff47f…2834` (`/opt/nvidia-topology/topo.xml`) | `c26ff47f…2834` (`/var/run/nvidia-topologyd/virtualTopology.xml`) | PASS |
| Alternate mount absent | `/var/run/nvidia-topologyd/virtualTopology.xml` absent | `/opt/nvidia-topology/topo.xml` absent | PASS |
| Effective file loaded by NCCL | `Loading topology file /opt/nvidia-topology/topo.xml` | `Loading topology file /var/run/nvidia-topologyd/virtualTopology.xml` | PASS |
| Data-path channels (`NET/IB` / `GDRDMA` / `Socket`) | 512 / 512 / 0 | 512 / 512 / 0 | PASS |
| Numerical validation (`-c 1`) | `0` out-of-bounds (`OK`) | `0` out-of-bounds (`OK`) | PASS |
| `NCCL_TOPO_DUMP_FILE` structure (9,022 B) | 8 bridges, 8 GPUs (`gdr="1"`), 8 HCAs | Identical (only `host_hash` differed between worker-0 pods) | PASS |

### Verified GPU-to-IB Bridge Groupings (Both Dumps)

| NUMA | PCIe Bridge | GPU PCI | IB HCA PCI | Interface |
| --- | --- | --- | --- | --- |
| 0 | `ffff:ff:01.0` | `0001:00:00.0` | `0101:00:00.0` | `mlx5_ib0` |
| 0 | `ffff:ff:02.0` | `0002:00:00.0` | `0102:00:00.0` | `mlx5_ib1` |
| 0 | `ffff:ff:03.0` | `0003:00:00.0` | `0103:00:00.0` | `mlx5_ib2` |
| 0 | `ffff:ff:04.0` | `0008:00:00.0` | `0104:00:00.0` | `mlx5_ib3` |
| 1 | `ffff:ff:05.0` | `0009:00:00.0` | `0105:00:00.0` | `mlx5_ib4` |
| 1 | `ffff:ff:06.0` | `000a:00:00.0` | `0106:00:00.0` | `mlx5_ib5` |
| 1 | `ffff:ff:07.0` | `000b:00:00.0` | `0107:00:00.0` | `mlx5_ib6` |
| 1 | `ffff:ff:08.0` | `000c:00:00.0` | `0108:00:00.0` | `mlx5_ib7` |

### Sweep Bus Bandwidth (`-np 16 -g 1 -c 1 -n 10`)

| Message Size | Manual out-of-place (GB/s) | AGCO out-of-place (GB/s) | Manual in-place (GB/s) | AGCO in-place (GB/s) |
| --- | --- | --- | --- | --- |
| 8 MiB | 118.98 | 109.55 | 119.52 | 119.26 |
| 32 MiB | 243.54 | 230.65 | 234.39 | 243.35 |
| 128 MiB | 348.01 | 348.78 | 347.79 | 347.21 |
| 512 MiB | 435.91 | 436.13 | 437.22 | 437.28 |
| 2 GiB | 473.41 | 473.52 | 473.44 | 473.77 |
| **Overall Avg (8 B – 2 GiB)** | **112.02** | **111.66** | — | — |

### Auto-Discovery Baseline Reference (No Topology XML)

For context on the same two nodes (`-np 2 -g 8`, `256 MiB – 1 GiB`, `-c 1`):

- **Baseline (no XML, `inject` omitted):** `152.88 GB/s` avg (`153.16 / 153.30 GB/s` at `1 GiB`),
  `512 NET/IB` channels with **`0` `GDRDMA`** (all same-NUMA GPU↔NIC paths detected as `PHB`
  and mispaired, e.g. GPU 1 → `NET/IB/2`, GPU 2 → `NET/IB/1`, GPU 5 → `NET/IB/6`, GPU 6 → `NET/IB/5`).
- **AGCO (`inject: "true"`, identical job):** `429.49 GB/s` avg (`457.93 / 459.52 GB/s` at `1 GiB`,
  **3.00×** at `1 GiB`), `512/512 GDRDMA`, `0` out-of-bounds.

## 3. Five Interleaved Repeats (`256 MiB – 2 GiB`, `-np 16 -g 1 -c 1 -n 10`)

Interleaved order `M1, A1, M2, A2, M3, A3, M4, A4, M5, A5`. All 10/10 runs recorded `0`
out-of-bounds errors and `512/512 GDRDMA` channels (`0 NET/Socket`).

| Metric | Manual (5×) Median (Min – Max) | AGCO (5×) Median (Min – Max) | Delta (AGCO vs Manual) |
| --- | --- | --- | --- |
| 2 GiB out-of-place | 472.43 GB/s (470.94 – 473.45) | 471.67 GB/s (468.64 – 472.87) | -0.16% |
| 2 GiB in-place | 471.97 GB/s (470.69 – 473.32) | 472.86 GB/s (472.37 – 473.06) | +0.19% |
| Avg busbw (256 MiB – 2 GiB) | 440.76 GB/s (440.30 – 441.61) | 441.44 GB/s (440.91 – 441.92) | +0.15% |

## 4. Additional Edge Cases

| Test Case | Configuration | Observed Result | Verdict |
| --- | --- | --- | --- |
| Explicit `NCCL_TOPO_FILE` override | `inject: "true"` + `NCCL_TOPO_FILE=/custom/user-topo.xml` | Env var preserved; `/var/run/nvidia-topologyd/virtualTopology.xml` not mounted | PASS |
| CPU-only sidecar in GPU Pod | `inject: "true"`, 1-GPU container + 0-GPU sidecar | GPU container (`/dev/nvidia2`) received read-only XML (`c26ff47f…2834`); CPU sidecar untouched | PASS |
| Partial GPU subset | `inject: "true"`, 2-GPU pod while another pod held `/dev/nvidia3` | Container allocated `/dev/nvidia5`, `/dev/nvidia6` and received read-only XML (`c26ff47f…2834`) | PASS |
| Restricted HCA subset (`mlx5_ib0..3`) | 2-node × 8-GPU `all_reduce_perf -c 1`, `NCCL_IB_HCA=mlx5_ib0..3`, `inject: "true"` | All 16 ranks loaded `virtualTopology.xml`; `64/64 GDRDMA` (`0 Socket`), `0` errors, `307.30 / 307.71 GB/s` at `2 GiB`; host `hw_counters/rx_write_requests` delta `+6,267,000` on each of `mlx5_ib0..3` and `0` on `mlx5_ib4..7` | PASS |
| 1-GPU cross-node IB | `-np 2 -g 1` (`1` GPU/node), `inject: "true"`, all 8 HCAs visible | Both workers allocated physical GPU `0008:00:00` (Bridge 04) and selected local `NET/IB/3/GDRDMA` (`0104:00:00` / `mlx5_ib3`), `16/16 GDRDMA`, `0` errors, `46.94 / 46.78 GB/s` at `1 GiB` (~94% single-port NDR line rate) | PASS |

## Scope Limits

- Tested on `Standard_ND96isr_H200_v5` only (`NDv4` A100 nodes in the same cluster ran `containerd 1.7.x` without `/var/run/nri/nri.sock`).
- Tested with `v0.1.0-alpha.4` (`opt-in`, `inference=false`); DRA-only `ResourceClaim` allocations and experimental NIXL/vLLM inference hints were not exercised in this run.
