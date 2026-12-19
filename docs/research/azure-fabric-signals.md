# Which Azure signals distinguish placement, rail identity and shared IB leaves?

**Placement tells you where Azure allocated compute; a port GUID tells you which endpoint you observed. Neither tells you which InfiniBand leaf that endpoint attaches to.**

## Placement and partition

[Azure IMDS](https://learn.microsoft.com/en-us/azure/virtual-machines/instance-metadata-service#get-vm-metadata) exposes logical and physical zone, scale-set placement group and fault domain. Logical zone numbers are [subscription-scoped](https://learn.microsoft.com/en-us/azure/reliability/availability-zones-overview#physical-and-logical-availability-zones); Uniform VMSS fault-domain numbers are [placement-group-scoped](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/virtual-machine-scale-sets-placement-groups#placement-groups). A [proximity placement group](https://learn.microsoft.com/en-us/azure/virtual-machines/co-location) constrains colocation, not switch attachment. Azure's [HPC InfiniBand guidance](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/high-performance-compute/setup-infiniband#cluster-configuration-options) calls for a single placement group for in-scale-set IB communication; that is not a same-leaf guarantee.

Azure [documents P_Key stability](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/high-performance-compute/setup-mpi#discover-partition-keys) for the lifetime of the HPC tenant (availability set or VMSS), including node churn. That key identifies a partition, not a rail or leaf.

## Ports and rails

Azure documents [a dedicated IB connection per GPU on ND H100 v5](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/gpu-accelerated/ndh100v5-series), not the corresponding leaf IDs.

The pinned [AKS node labeler](https://github.com/Azure/ai-infrastructure-on-azure/blob/3647635d3e2c7f43ceaebc92a48b3fb2aadc380c/utilities/aks/node_labeler/helm/templates/labeler_daemonset.yaml#L67-L126) copies Hyper-V KVP host data and a P_Key to labels. Despite its name, `ib/hca-guids` contains `ibstat` **Port GUIDs** in a flat list, with no port-to-rail mapping. Use the GUID as an endpoint join key for the observed inventory, not as a rail number or a promise of persistence across replacement. Likewise, `mlx5_0:1` is a local selector; [NCCL documents rail and plane as separate assignments](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html#nccl-ib-hca).

## Shared leaves

The pinned [ToR-set chart](https://github.com/Azure/ai-infrastructure-on-azure/blob/3647635d3e2c7f43ceaebc92a48b3fb2aadc380c/utilities/aks/torset_labeler/helm/README.md#2-prerequisites) requires SHARP support. Its [parser](https://github.com/Azure/ai-infrastructure-on-azure/blob/3647635d3e2c7f43ceaebc92a48b3fb2aadc380c/utilities/aks/torset_labeler/helm/torset_tool.py#L55-L90) queries through `mlx5_0:1`, takes `Nodes=` GUID lists, then assigns each node to its first matching row. The resulting `ib/torset` is a run-local ordinal, not a switch ID or a complete membership map.

```text
Synthetic two-rail example (same placement and P_Key):
Rail 0: leaf X = A0, B0      leaf W = C0
Rail 1: leaf Y = A1, C1      leaf Z = B1
```

If X is processed first, A and B share a label even though they share a leaf only on rail 0. Processing Y first instead groups A with C and hides the A-B relationship. The label cannot express both.

## What remains unknown

**Proposed rule:** Confirm a shared leaf only from supported SHARP output with known per-port leaf semantics and rail coverage, or an authoritative operator map. Scope that evidence to fabric, rail and snapshot, and refresh after changes. Without it, rail alignment and shared leaves are unknown; neither chart promises coverage across Azure SKUs or node pools. No live fabric was accessed.
