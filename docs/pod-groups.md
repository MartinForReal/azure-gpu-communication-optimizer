# Can two Pods on each node use the right rails?

**Match the devices inside a Pod. Match the rails between its peers. Check
the actual process before treating either match as usable.** See the optional
[worker preflight](worker-access.md) for delivery without rebuilding the
training image. The following example uses two independent communication
groups on two NDv5 nodes. Each Pod gets two exclusive GPU and InfiniBand (IB)
NIC pairs.

```text
           Node A            Intended peer on Node B
           ------            -----------------------
Role X     Pod AX  0,1  <->  0,1  Pod BX        aligned
Role Y     Pod AY  2,3  <->  2,3  Pod BY        aligned

Swap the grants on B, not the peers:
Role X     Pod AX  0,1  <->  2,3  Pod BX        no common rail
Role Y     Pod AY  2,3  <->  0,1  Pod BY        no common rail
```

Numbers are operator rail indexes in local GPU rank order, **not** NIC
ordinals. In both layouts, all local pairs can be correct and both hosts can
have the same four ports. A node label alone cannot detect the swap. A
mismatch does not prove a communication failure: a different path may exist.
Two one-rail Pods can use two rails in aggregate, not two per Pod.
If a role has the right pairs in the wrong order, [check the rank
order](#same-rails-wrong-rank-order) before requesting different devices.

Use [dedicated devices](operations.md#dedicated-ib-on-multi-nic-nodes), not
shared RDMA slots. Compare actual PCI sets **on each node**. The same address
can recur on another VM, but it must not belong to both Pods on one VM.
Four devices per Pod can still be the wrong four for the assigned GPUs.

Keep tightly coupled ranks together. For one communicator across Pods on a
host, check local transport explicitly. In [NCCL 2.32.7](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/paths.cc#L320-L365),
different host hashes or `/dev/shm` device IDs can rule out ordinary GPU
peer-to-peer communication even on one machine. NVLink hardware alone is not
enough. Compare against a whole-node Pod with the same ranks and total work.
The upstream NVIDIA driver's [node-local fabric IPC](https://github.com/kubernetes-sigs/dra-driver-nvidia-gpu/blob/a624b6ac73a97dfb4a2fc9fab2b5aa19967f3b7e/site/content/docs/prerequisites.md#node-local-fabric-ipc)
is a separate alpha path on eligible systems. It needs a shared channel claim
and a compatible application. It does not enable legacy CUDA IPC across
isolated Pods. Check platform support separately.

## Check access in lifecycle order

```text
Operator              Kubernetes + drivers               Worker
map GPU / port / rail -> place Pod -> prepare devices -> create container
         |                                                  | AGCO: local XML
         |                                                  v
         +------- compare grants by role <------ launcher assigns ranks
                                                            |
                                             NCCL selects and uses paths
```

1. **Before scheduling:** the workload declares peer roles and device needs.
   Keep a trusted per-host inventory outside the workload. Match one GPU and
   one NIC per [DRA constraint](dra-scheduling.md#how-the-association-works).
   A claim is not a device in a container. Check the actual classes, attributes
   and [managed platform scope](https://learn.microsoft.com/en-us/azure/aks/managed-support-for-dranet).
   A driver example on another SKU does not establish support on NDv5.
   Even a [driver metadata file](https://github.com/kubernetes-sigs/dra-driver-nvidia-gpu/blob/a624b6ac73a97dfb4a2fc9fab2b5aa19967f3b7e/site/content/docs/reference/feature-gates.md#available-feature-gates)
   can list ordinary GPUs without their device attributes.
2. **Pod sandbox:** a host network namespace is not a device grant. In
   [upstream DRANET v1.6.0](https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/pkg/driver/nri_hooks.go#L135-L206),
   the device-claim path rejects host networking. The driver can move a link
   into the Pod namespace. Do not assume the host still sees it by the same
   name. Its [container hook](https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/pkg/driver/nri_hooks.go#L67-L117)
   uses the Pod UID to find RDMA character devices. Check the worker and any
   sidecars separately. These are upstream code observations, not a guarantee
   about the installed driver, its isolation or a managed AKS image.
3. **Container creation:** the [AGCO node agent](../injector.go) sees the
   current container specification, not future child processes. An eligible
   GPU can receive a read-only XML mount without a visible NIC. Optional
   inference hints also require matching verbs device paths and numbers.
   A successful mount proves neither device access nor the selected NIC.
   Devices added only later are too late for this decision. The agent does
   not wait for peers, create device permissions or update running processes.
4. **Before NCCL initialization:** in the actual worker, as its normal user,
   confirm the launcher rank, CUDA-visible GPU UUID and PCI address, ability to
   open the granted IB adapter with `ibv_devinfo -d <adapter>`, active IB port and
   readable XML. Check per-rank settings, not just the Pod spec; a launcher
   can change them. Check the [driver requirements](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html#gpu-to-nic-communication).
   When both devices open, [test local GPU memory registration](memory-registration.md)
   separately from transport and bandwidth.
   Use the job's own rendezvous for membership. Do not share a node socket,
   a cluster credential or the complete fabric map with the ranks.
5. **During the job and on retry:** compare [transport and port counters](diagnostics.md)
   under isolated load. An active port does not prove GPUDirect RDMA. Recheck
   the grant and identity on worker restart, replacement or rank changes. A
   retry needs a fresh attempt and peer list. The drivers own device release.

## Check a split allocation offline

Run on the trusted operator side, not inside each Pod. Rehearse on Linux with
Python 3.10+ and a [source build](../README.md#build-and-inspect):

```sh
python3 -B test/verify-pod-groups.py bin/agent --example |
  python3 -B scripts/check-pod-groups.py
```

The synthetic result is `aligned`, `hosts: 2`, `pods: 4`, `railsPerHost: 4`,
`railsPerPod: [2,2]`, `leafStatus: different`. Rail alignment does not require
the same first switch. This checker compares an assignment; it cannot discover
peers, authorize access, launch ranks, change claims or establish performance.

For real input use one private [comparison request](rail-comparison.md#input-contract)
with the following changes:

- Set `workload` to the current attempt. List each physical worker instance
  **once**, without a grant. Supply fresh evidence for every requested port.
  A missing leaf name gives `leafStatus: unknown` if every PCI, port number,
  GUID and rail still agrees. Missing port evidence cannot establish alignment.
- Add `groups`, one entry per communicating role (at least two). Give each a
  distinct `role`, a nonempty `requiredRails` list in intended local rank order
  and `grants`. Partition the top-level `requiredRails` exactly once.
- Supply one [grant](rail-comparison.md#run-an-opt-in-nic-filter-trial) per
  instance in each role. Include `authority`, `generation`, `fabric`, `podUID`
  and `peerPodUIDs` in `peerInstances` order for **that role**. Each Pod UID
  is unique. Order `gpuPCI` and `gpuUUIDs` by the launcher's GPU assignment,
  never by a guessed device or claim order. The NIC list can be in any order
  with matching GUIDs. Use only exclusive pairs with verified host adapter
  names and no HCA filter. No `nccl` declaration is required.

Exit 0 reports `aligned` for this snapshot only. `railsPerPod` follows group
order. Exit 1 means `mismatch`, `unknown` or `ineligible`. For a verified
conflict, `host` and `group` index `workers` and `groups`; `expected` and
`assigned` use zero-based indexes into the top-level `requiredRails`. A null
index is outside the requested set. For `rank_rail_mismatch`, check rank
order. For `rail_set_mismatch`, check the Pod grants. A filter cannot grant
a missing port. Exit 2 means malformed input or options.

If inventory or access is uncertain, leave tuning off. This check does not
model shared NICs, two NICs per GPU, relay paths or arbitrary communication
graphs. It does not replace the separate [two-worker trial](nccl-trial.md).

## Same rails, wrong rank order

**Try a different launch order, not a new allocation.** Use this only when
corresponding local ranks need to communicate with each other. A collective
can use other peers, and a deliberate relay can be beneficial.

```text
                     Rank 0    Rank 1    Rank 2
Intended rail           A         B         C
Current GPU's rail      B         C         A
Take GPU at position    2         0         1
```

On the operator side, keep the input private and in its original order:

```sh
python3 -B scripts/check-pod-groups.py --suggest-rank-order < /private/layout.json
```

For `rank_rail_mismatch` the command still exits **1**. Each conflict adds
`gpuPositions`, indexed by desired local rank. In the example `[2,0,1]`
means take the third, first and second entries from that grant's `gpuPCI`
and `gpuUUIDs` together. These are **not CUDA ordinals**. Keep the same NIC
set. Match `host` and `group` against the original request and find the grant
by instance, not by the position of a grant in its list. The recommendation
expires with the earliest evidence in the entire job (`expiresAt`). If it
expires during the check, the snapshot mismatch remains without advice. A missing
rail or invalid grant in **any** role withholds all suggestions.

The operator reviews the new launch plan. Keep the original observations;
do not edit allocation evidence to make it pass. Revalidate every role with
the proposed rank order and fresh grant evidence. Only an aligned plan can
produce a [worker assignment](worker-access.md#2-deliver-a-private-assignment-separately).
Then [check the live CUDA view](worker-access.md#which-cuda-ordinal-matches-each-rank)
before using it. Neither step changes the launcher or grants a device.
