# Operator reference

Start with the [installation guide](user-guide.md). These instructions assume
the `agco` release in `agco-system` and an explicit validation context `CTX`.
Do not run the host service alongside the DaemonSet. The agent is optional:
containers created while it is absent may start without any adjustment.

## Who supplies InfiniBand on AKS?

**Check the worker's node pool first.** A driver on the VM, an adapter assigned
to a container and a working RDMA connection are different results.

```text
Node       AKS managed DRANET or self-managed IB (Network Operator or host)
   ↓
Container  DRA network claim or device plugin → allowed verbs devices
   ↓
Worker     open adapter → test GPU memory registration separately → measure traffic
```

1. **Managed pool.** Check `networkProfile.dranet.mode` and provisioning
   state [on this pool](https://learn.microsoft.com/en-us/azure/aks/managed-support-for-dranet#verify-managed-support-for-dranet).
   With `Managed`, AKS manages compatible network drivers. Use DRA network
   claims. Do not run overlapping Network Operator components there.
2. **Self-managed networking.** NVIDIA Network Operator can install the IB
   kernel driver. The [Azure sample policy](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/configs/nicclusterpolicy/base/nic.yaml#L6-L22)
   requests DOCA-OFED through `spec.ofedDriver`. Its [SR-IOV overlay](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/configs/nicclusterpolicy/sriov-device-plugin/kustomization.yaml)
   keeps that base. Other installations can use [an existing host driver](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-operator-rdma.html).
   The sample is not an AKS default or a support matrix.

For Network Operator, set `OP_NS` to the driver workload namespace and `NODE`
to the worker node. Check the cluster policy and, where supported, the
[node policy](https://docs.nvidia.com/networking/network-operator/v26.4.0/customizations/nic-node-policy)
whose selector matches that node. The driver may be in the node policy only.

```sh
cols='NAME:.metadata.name,STATE:.status.state,DRIVER:.spec.ofedDriver.image,SRIOV:.spec.sriovDevicePlugin.image,SHARED:.spec.rdmaSharedDevicePlugin.image'
kubectl --context "${CTX:?}" get nicclusterpolicies.mellanox.com -o "custom-columns=$cols"
# Only when the NicNodePolicy API is installed:
kubectl --context "$CTX" get nicnodepolicies.mellanox.com -o "custom-columns=$cols,SELECTOR:.spec.nodeSelector"
kubectl --context "$CTX" -n "${OP_NS:?}" get pods --field-selector "spec.nodeName=${NODE:?}"
```

Check the effective policy and the driver Pod on that node with the pool
owner. A shared plugin without a driver entry does not identify the loaded
driver: the host may use Linux inbox modules or separately installed OFED.
A failed query leaves ownership unknown. Check the [GPU driver](https://learn.microsoft.com/en-us/azure/aks/use-nvidia-gpu)
separately. Use the [registration method](memory-registration.md) supported
by the whole stack, not one inferred from the presence of Network Operator.

**Before starting an IB trial**, wait for driver rollout and device publication.
AGCO `/readyz` can return 200 with the expected PCI devices but no usable
verbs interface. [Inventory refresh](../main.go) runs roughly once a minute;
it can lag a driver reload. For optional NIC hints, verify fresh port and
`uverbs` identities before creating workers. The agent does not repair an
existing container's environment. Recheck assignments after a reload.

**In the worker**, use the normal job user. Set `HCA` to the intended adapter
name in that container. If available, run `ibv_devinfo -d "${HCA:?}" -i 1`
and check for `PORT_ACTIVE` and `link_layer: InfiniBand` on every assigned port.

## Dedicated IB on multi-NIC nodes

**Use dedicated IB devices for new multi-NIC trials. Do not deploy the RDMA
Shared Device Plugin on those nodes.** This is the trial policy, not an AKS
limitation. A [shared slot](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/website/docs/configurations/01-network-operator.md#L101-L129)
can expose the same set of adapters to multiple Pods. An NCCL filter limits
selection inside one process; it does not reserve a device.

```text
Eight verified IB functions on one worker node (example)
Whole node   Pod A ← 1 2 3 4 5 6 7 8
Split node   Pod A ← 1 2 3 4          Pod B ← 5 6 7 8
```

Numbers stand for distinct guest PCI functions, not adapter names or rails.
Two ranks in one Pod can use the same assigned NIC. Different worker Pods
on that node must have disjoint assignments. Choose one allocation path:

- **Self-managed:** use the [SR-IOV Network Device Plugin](https://github.com/Azure/aks-rdma-infiniband/blob/94b59125afce4ad876aea23a74a73c3d293a20fa/configs/nicclusterpolicy/sriov-device-plugin/sriov.yaml#L7-L26)
  with RDMA enabled if it discovers the intended IB functions. The Azure
  sample advertises `rdma/ib`. Request the [verified device count](aks-infiniband-pilot.md#reuse-the-upstream-control),
  not `rdma/shared_ib`. Keep GPU and NIC quantities independent.
- **Managed DRANET:** request [dedicated devices per worker](dra-scheduling.md#reserve-all-eight-ndv5-adapters)
  with a network claim. Do not add a second device plugin or request the
  same NICs as extended resources.

Before a trial, check the effective policies, device publishers and rendered
worker requests. Confirm that `rdmaSharedDevicePlugin` does not target these
nodes and that no other resource exposes the same functions.
If migrating, move or stop affected consumers under the pool owner's change
process first. Changing a request does not revoke existing device access.
Check [allocated IDs](user-guide.md#inspect-gpu-and-ib-device-identity)
against the worker's usable adapters. A count alone cannot guarantee GPU
locality. If identity, exclusivity or native IB is unverified, stop the trial
rather than falling back to shared slots. [Measure actual traffic](diagnostics.md#3-check-traffic-separately)
separately: even distinct guest functions can share physical infrastructure.

## Where did the worker stop?

For a [paired DRA workload](dra-scheduling.md), start with the **first missing
result**. The runtime agent cannot repair a queue or change a device grant.
Set `CTX`, `NS` and `JOB` to the validation context, namespace and Job name.
Use read access to that namespace and, for driver inventory, cluster-wide
list access to DeviceClasses and ResourceSlices. The offline CLI needs neither.

```sh
kubectl --context "${CTX:?}" -n "${NS:?}" describe job "${JOB:?}"
kubectl --context "$CTX" -n "$NS" describe pods -l "batch.kubernetes.io/job-name=$JOB"
kubectl --context "$CTX" -n "$NS" get resourceclaims.resource.k8s.io -o yaml
kubectl --context "$CTX" get deviceclasses.resource.k8s.io
kubectl --context "$CTX" get resourceslices.resource.k8s.io -o yaml
```

1. **Suspended Job, no Pods.** If using Kueue, inspect the Kueue Workload's
   admission conditions, LocalQueue, flavor and quota. A preference for a
   nearby switch does not relax the hard domain or SKU requirements.
2. **Pending Pod, no allocation.** Check scheduling events and node eligibility.
   For two concurrent workers, check two distinct hostnames. Compare class names
   and PCI attribute keys and values with the workload selectors. An exact
   request for `ndv5-04` must wait if `0104:00:00.0` is busy on every eligible host.
3. **Allocated claim, device preparation failed.** Follow the Pod's claim name
   to `status.allocation.devices.results`. Match each driver, pool and device
   against its ResourceSlice on the selected node. For `FailedPrepareDynamicResources`,
   inspect kubelet events and the respective node driver. Missing drivers are
   intentional **only** in the [synthetic scheduler test](../VALIDATION.md#scheduler-validation).
4. **Worker running, wrong path or slow traffic.** Check the [mount](#missing-mount-or-nic-hint),
   then compare NCCL's selected transport and per-port traffic with the
   [allocated devices](user-guide.md#inspect-gpu-and-ib-device-identity).
   For a [split node](pod-groups.md#check-access-in-lifecycle-order), test device
   access as the worker and check each peer role. A matched pair does not
   prove that the application used it.

## Settings

Use [one-shot diagnostics](diagnostics.md) to check a specific device grant.
The agent readiness probe does not check which port NCCL used.

| Helm value | Binary equivalent | Default / effect |
| --- | --- | --- |
| `nfd.enabled` | `--nfd-dir` | Off. Adds a writable host features directory. See [node discovery](node-discovery.md). |
| `nfd.railInventory` | `--rail-inventory` | Off. Requires NFD and a read-only per-host inventory mount. |
| `ibMetrics` | `--ib-metrics` | Off. Adds per-port counters and link gauges, not per-Pod attribution. |
| `image` | — | Required from source; releases pin a digest. |
| `imagePullSecrets` | — | `[]`; list of `{name: ...}` references in the agent namespace. |
| `sku` | `--sku` | Empty uses IMDS. Binary also accepts `AZURE_VM_SKU` when the flag is omitted. A chart override also restricts placement. |
| `nriIndex` | `--index` | `"80"`; keep as a two-digit string unique on the node. |
| `injection.policy` | `--injection-policy` | `opt-in` skips unmarked containers. `auto` checks them for GPUs across all non-excluded namespaces on selected nodes. Requires admission off. |
| `mode` | `--mode` | `native` mounts `/var/run/nvidia-topologyd/virtualTopology.xml`. `explicit` mounts `/run/azure-gpu-topology/topology.xml` and sets `NCCL_TOPO_FILE`. |
| `inference` | `--inference` | `false`; enabling still requires a per-Pod adapter choice. |
| `excludedNamespaces` | `--exclude` | List in Helm, comma-separated in CLI. Chart adds its own namespace. Built-in exclusions always apply. |
| `admission.enabled` | — | `false`; optional cluster-scoped native policy and binding, not a webhook server. |
| `tolerations` | — | `nvidia.com/gpu` Exists NoSchedule. Setting a list replaces it. |

The CLI uses `--socket=/var/run/nri/nri.sock`, `--sysfs=/sys`,
`--gpu-proc=/proc/driver/nvidia/gpus` and `--state=/var/lib/azure-gpu-topology`.
The chart remaps the two discovery roots to `/host-sys` and `/host-gpus` but
keeps the state path identical on the host. State is content-addressed. A
matching source file must remain available to the runtime. Never edit it in
place or share write access with workloads. A failed refresh clears the
in-memory snapshot for new adjustments, not existing mounts.

## Observe one agent

```sh
kubectl --context "$CTX" -n agco-system get pods -o wide
POD='replace-with-agent-pod-on-the-worker-node'
kubectl --context "$CTX" -n agco-system logs "$POD" -c agent --tail=60
kubectl --context "$CTX" -n agco-system port-forward "pod/$POD" 19090:9090
```

In a second terminal use `curl -i http://127.0.0.1:19090/readyz` and
`curl -fsS http://127.0.0.1:19090/metrics`. Stop the forward when done.
These endpoints have no authentication. Restrict access; the binary listens
on `:9090` by default, and the sample unit binds only `127.0.0.1:9090`.

- HTTP 200 means synchronized with NRI **and** a current inventory snapshot.
  HTTP 503 means at least one is missing. A log entry starting with `ready:`
  refers to the snapshot only. Refresh runs every minute; reconnect waits 5s.
- `gpu_topology_adjustments_total` counts requested XML mounts, not successful
  container starts. `gpu_topology_inference_adjustments_total` is the subset
  with NIC hints. `gpu_topology_skips_total` includes ineligible containers,
  even ordinary CPU workloads. Counters are per process and reset on restart.

## Missing mount or NIC hint

1. Check that the workload landed on a node with a ready agent **before**
   creation. Zero desired agents is not success. Check SKU and Linux labels,
   additional taints and image pull events. If not ready, distinguish a socket
   or index conflict from unavailable IMDS, driver inventory or state access.
2. Check the actual agent's `--injection-policy`, Pod annotations, labels and
   namespace. In `auto`, a negative or malformed marker still prevents the
   fallback. In `opt-in` with admission, verify the namespace label, v1 policy
   and binding, and regular container GPU limit. Test a fresh Pod with explicit
   opt-in to isolate policy. DRA claims alone do not trigger admission.
3. Check the runtime's device declarations at CreateContainer. A GPU limit is
   not a device node. A missing or mismatched GPU minor, a visible NCCL setting
   or a conflicting mount prevents adjustment. Inspect target paths inside
   the check container; the scratch agent image has no shell.
4. If XML is correct but NIC hints are absent, check both inference switches,
   active port 1, unique GPU/HCA pairing, matching uverbs devices and existing
   UCX/NIXL/vLLM settings. NDv4 intentionally does not infer a pairing.
5. If a container fails to start, inspect Pod events and runtime errors. A
   missing bind source is different from a skipped adjustment. Pause rollout
   rather than deleting files or restarting containerd.

For a controlled reproduction on Linux, use a matching captured inventory
and the [synthetic request](../examples/request.json). **`--plan` writes XML**
but does not register an NRI plugin. Use a new scratch directory, not live state.

```sh
STATE=$(mktemp -d)
agco --plan --sku Standard_ND96isr_H100_v5 --state="$STATE" \
  --sysfs=/path/to/capture/sys --gpu-proc=/path/to/capture/gpus < examples/request.json
```

Inventory errors exit before the decision. `policy`, `no-matching-gpu`,
`user-config` and `mount-conflict` mean no adjustment. `requested` shows the
proposal; it does not perform the bind. The live callback can also skip as
`not-ready` if its snapshot is missing. No per-Pod decision log is emitted.

## Upgrade and rollback

Record the old package, image digest, values and Helm revision. Pause new
workers during agent replacement. Render the target version with full values,
check admission separately, then repeat the positive and negative Pod checks.
Use `helm history agco -n agco-system --kube-context "$CTX"` and, if safe,
`helm rollback agco REVISION -n agco-system --kube-context "$CTX"` with the
actual prior revision. Check that its admission APIs are still supported.

For removal, stop namespace defaulting first. Remove only labels you own:

```sh
kubectl --context "$CTX" label namespace training gpu-topology.aks.azure.com/injection-
helm uninstall agco -n agco-system --kube-context "$CTX"
```

Remove explicit opt-ins from owning templates as appropriate and replace
affected workloads under their availability policy. Existing environments
and mounts are not retroactively changed. Keep state until the node is drained
and no runtime references remain. Do not remove shared namespaces or drivers.
