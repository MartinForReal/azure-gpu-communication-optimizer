# Operator reference

Start with the [installation guide](user-guide.md). These instructions assume
the `agco` release in `agco-system` and an explicit validation context `CTX`.
Do not run the host service alongside the DaemonSet. The agent is optional:
containers created while it is absent may start without any adjustment.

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
