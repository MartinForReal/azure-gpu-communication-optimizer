# AKS InfiniBand: opt-in benchmark procedure

**Question:** Can a stock GPU worker get the same NCCL behavior as an explicitly
configured MPIJob, without carrying Azure-specific volumes, command flags or
environment variables in the job? [Kevin Cho's H200 report](hardware-validation-ndv5-h200.md)
records the first run on `v0.1.0-alpha.4`. That run used shared RDMA and a
different rank layout for the no-XML comparison. For a new multi-NIC run,
use [dedicated IB devices](operations.md#dedicated-ib-on-multi-nic-nodes).
Keep the allocation method and rank layout fixed across all three arms.

Use `gpu-topology.aks.azure.com/inject: "true"` on the GPU worker Pod template
for `v0.1.0` or `v0.1.0-beta.1`. With the published `v0.1.0-alpha.4` agent use the
[matching example](https://github.com/MartinForReal/azure-gpu-communication-optimizer/blob/v0.1.0-alpha.4/examples/check-pod.yaml)
instead. Set the same annotation to `"false"` for the controls.

**Need runnable controls?** [Rehearse and capture a fixed AllReduce](nccl-trial.md)
with the source tools. Use the pinned worker image requirements there, not
the historical report's build. First isolate XML delivery. Test rail identity
and HCA selection in separate experiments.

## Reuse the upstream control

The [AKS RDMA InfiniBand sample](https://github.com/Azure/aks-rdma-infiniband/tree/94b59125afce4ad876aea23a74a73c3d293a20fa/tests)
already [builds a ConfigMap](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/scenarios/util.sh#L139-L144),
[mounts it on workers](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/scenarios/k8s/templates/mpi-job.yaml#L94-L107)
and [sets the NCCL file in the launcher](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/scenarios/k8s/templates/mpi-job.yaml#L45-L56).
Both [upstream templates](https://github.com/Azure/aks-rdma-infiniband/tree/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/scenarios/nvidia-topology)
match this repository byte-for-byte. Git blob IDs:

| Profile | Blob |
| --- | --- |
| NDv4 | `dde6f06d1a6c39ade87a06c79550662d815b3457` |
| NDv5 | `fce65815a40cadb6e7edea633a5985d74d5f19b2` |

**Self-managed allocation:** use the sample's [SR-IOV GPU scenario](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/scenarios/test.sh#L118-L164)
as a reference. The wrapper derives the NIC count from the GPU count. Verify
each independently. With eight full GPUs and eight dedicated `rdma/ib`
devices, the **worker** container for the full-node run can use:

```yaml
resources:
  requests: {nvidia.com/gpu: 8, rdma/ib: 8}
  limits:   {nvidia.com/gpu: 8, rdma/ib: 8}
```

Check both maps after rendering. Remove shared RDMA keys, including any
inherited values. For managed DRANET use a [network claim instead](dra-scheduling.md#reserve-all-eight-ndv5-adapters)
of `rdma/ib`. In either case verify the full set in the worker. Do not use
the eight-device request for a split worker or a one-pair test.

**Reuse the pattern, not the unmodified job.** The [sample image](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/containers/nccl-tests/Dockerfile#L43-L65)
builds nccl-tests at `da0b547` and uses SSH port 2222 on both ends. For the
[source trial](nccl-trial.md#build-and-check-the-real-benchmark-before-allocating-gpus),
use the pinned build and wrapper instead. Match the launcher's SSH client to
the workers' server configuration. Replace the sample's debug exports, size
sweep and unchecked command. Retain private results before the MPI operator
[cleans up running workers](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/tests/scenarios/k8s/templates/mpi-job.yaml#L7-L16).

## Prepare two replicated workers

Start with one full GPU and one verified local IB device per worker on two
distinct authorized hosts. Scale up only after the
[rank preflight](nccl-trial.md#check-the-environment-that-reaches-each-rank)
and a correct two-rank run. For a Kubeflow MPIJob with Open MPI:

1. Set two Worker replicas, `slotsPerWorker: 1` and `runLauncherAsWorker: false`.
   Require separate hosts. Use the [operator hostfile](https://github.com/kubeflow/mpi-operator/blob/v0.8.2/pkg/controller/mpi_job_controller.go#L1335-L1363)
   with two distinct entries. Use `-np 2 --map-by ppr:1:node`, not a process
   count calculated from the full node capacity. Wait for the SSH workers
   to be ready before launch.
2. The [replicas use one template](https://github.com/kubeflow/mpi-operator/blob/v0.8.2/pkg/controller/mpi_job_controller.go#L1496-L1533).
   Supply each worker's own [identity files](nccl-trial.md#keep-identity-and-captures-private).
   For example, let a trusted init stage the Pod UID and an operator-approved
   binding for this attempt and node. A node name alone is not the machine
   incarnation. Never use one identity or one private grant for both workers.
3. Retain outputs separately. Use durable, private per-worker storage or
   export and verify both roots **before the launcher exits**. A worker's
   `emptyDir` disappears with its Pod. Save failed attempts too. Keep the
   same **global rank → machine → GPU** mapping for the next arm. Reversing
   the input directories cannot fix a different physical assignment.

## First run: two matching NDv5 nodes

Use an isolated, approved GPU pool. Record the [IB driver owner](operations.md#who-supplies-infiniband-on-aks),
GPU and IB driver versions, device allocation method, worker image digest,
NCCL, NRI and containerd versions. Confirm the GPU devices are visible to NRI
and no other provider owns the fallback path. Keep inference hints off. Use
the same eight GPUs per node, IB devices, rank layout, workload image and
message sizes across arms. Verify actual placement on distinct nodes.

| Arm | Configuration | Trial preflight |
| --- | --- | --- |
| A | No XML, no NCCL topology setting, plugin opt-out | `--expect-xml absent` |
| B | Upstream ConfigMap + explicit `NCCL_TOPO_FILE`, opt-out | `--expect-xml explicit` |
| C | Same template as A, opt-in; only the native fallback mount | `--expect-xml native` |

The upstream launcher has `-c 0` (no correctness checks). Use `-c 1` in **all**
three arms so numerical errors are measured. Remove the explicit launcher
`-x NCCL_TOPO_FILE=...` as well as the Worker ConfigMap and volume mount in
A and C. Enable the injector on workers, not on the CPU-only MPI launcher.
Warm up, interleave arms and repeat at least five times. Record out-of-place
`all_reduce_perf` bus bandwidth per message size, numerical errors, selected
GPU/HCA paths, GDR logs and port-counter deltas. Collect NCCL topology dumps
separately. Confirm the effective XML hash in each worker. Proposed gate:
zero correctness errors and C median large-message bus bandwidth within 5%
of B or better. Report variability and absolute values, including null results.
An A-to-B improvement belongs to topology configuration, not to the injector.
Use ordinary `pair` for A vs B or A vs C and [pair --delivery](nccl-trial.md#3-inspect-the-evidence-offline)
for B vs C. Its timings cover the collective, not startup or injection latency.

Verify explicit overrides and CPU sidecars stay unchanged. Repeat with one GPU,
non-contiguous GPU subsets, restricted HCA assignments and after node replacement.
If testing both managed DRANET and self-managed Network Operator, use separate
pools. Verify that no overlapping Network Operator driver or device plugin
targets the managed nodes. Pool names alone do not enforce this. Keep the IB
stack fixed across arms. For inference run a separate
prefill/decode comparison: default vs explicit vs injected worker bindings,
KV correctness, remote transfer failures, TTFT and p95 transfer latency. Do not
extrapolate collective results to NIXL.

## Upstream proposal

After release and licensing review, ask the [sample owners](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/CODEOWNERS)
whether an optional third arm would be useful. Keep the default sample intact.
Offer the reproducible comparison before proposing a maintained node extension.
Device allocation remains with the existing drivers; this experiment concerns
how already-assigned devices are described to the communication library.
