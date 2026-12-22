# Install and verify Azure GPU Communication Optimizer

This guide is for cluster operators and model owners using Azure NDv4/NDv5
Linux GPU VMs. AGCO supplies Azure's description of which GPU and InfiniBand
adapter share a PCIe path. The runtime agent does **not** enable RDMA, change scheduling, or
allocate a network device. A successful adjustment is not a bandwidth result.

**Several InfiniBand NICs per node?** [Reserve dedicated adapters](operations.md#dedicated-ib-on-multi-nic-nodes)
for each worker. Do not use shared RDMA slots for the multi-NIC trial.

**Wrong device assigned?** Check [native DRA pairing](dra-scheduling.md).
Keep an existing correct claim. Do not add another request to enable AGCO.

**Wrong port in use?** [Compare the grant with the observed path](diagnostics.md).
For a cross-node slowdown, hold the XML and local assignments fixed and
compare transfers with different peers. XML does not identify remote switches.

For a node-image installation use [the binary guide](agentbaker.md) **instead**
of installing the DaemonSet. For a no-cluster check, use `agco --profile` there.

For released packages, check [key migration](#key-migration) before using
examples from the default branch.

## 1. Decide whether this fits your cluster

| Azure instance type | NCCL template | Experimental NIC hints |
| --- | --- | --- |
| `Standard_ND96asr_v4` | NDv4 | No: multiple possible pairs per bridge |
| `Standard_ND96amsr_A100_v4` | NDv4 | No: same ambiguity |
| `Standard_ND96isr_H100_v5` | NDv5 | Conditional, off by default |
| `Standard_ND96isr_H200_v5` | NDv5 | Conditional, off by default |

Use a dedicated Linux amd64 validation cluster first. The chart selects **all**
nodes of matching instance types, not a named AKS pool. Two pools with the same
SKU both match. A toleration does not constrain placement. Do not test on a
shared production pool. There is no AMD GPU, Windows, MIG or time-slicing
qualification. The [catalog](../chart/profiles.json) pins XML digests.

Before installation, confirm these requirements with the node pool and driver
owners. On AKS, [check who supplies InfiniBand](operations.md#who-supplies-infiniband-on-aks)
before treating the node image as the source of the driver.

- A working NVIDIA driver and device allocation path. At container creation,
  NRI must see `/dev/nvidiaN` character devices with matching major/minor
  numbers. Device injection performed only later in an OCI hook is too late.
- Eight expected GPU and eight HCA PCI addresses visible on the host. Inspect
  `/sys/bus/pci/devices` and `/proc/driver/nvidia/gpus`. A workload can receive
  fewer devices; the node inventory still must match the whole profile.
- [containerd NRI](https://github.com/containerd/containerd/blob/main/docs/NRI.md)
  enabled, external connections allowed, `/var/run/nri/nri.sock` present and
  an unused two-digit index (`80` by default). Check coexistence with other
  plugins. Do not edit a managed node's runtime settings as an installation step.
- Approval for this trusted root process and the chart's host mounts. The
  socket can affect other workloads, even though its directory is mounted
  read-only. By default, only the state directory should be writable. Optional
  [NFD reporting](node-discovery.md) adds a writable host directory. Reserve the target
  topology path; the agent cannot see files baked into a container image.

### Inspect GPU and IB device identity

**Check each device against its own PCI address.** The GPU and network
adapter are separate PCI functions. Their addresses need not match.

For the [local PCI map](diagnostics.md), use
`bin/agent --pci-map --sku Standard_ND96isr_H100_v5` on a matching host.
Use the node's actual SKU. Neither a peer test nor vNUMA affinity is required.

<details>
<summary>Read a device report without confusing a port with a PCI function</summary>

```text
Synthetic example: one node, one snapshot
GPU UUID G       -> 0000:41:00.0
IB adapter H     -> 0000:42:00.0 -> port 1, GUID A, active
                                 -> port 2, GUID B, down
```

1. In a DRA setup, look up the allocated claim's driver, pool and device in
   the current ResourceSlices. The public DRANET [GPU example](https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/examples/azure_aks_examples/gb300/resourceslice-gpu.yaml)
   has `resource.kubernetes.io/pciBusID`. Its [NIC example](https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/examples/azure_aks_examples/gb300/resourceslice-dranet.yaml)
   has `dra.net/pciAddress` and `dra.net/rdmaDevice`. Your driver may differ.
   For classic plugins use the [PodResources device IDs](https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins/)
   and the plugin's inventory. A shared grant may not identify one adapter.
2. On the same VM, compare the GPU UUID and PCI address from `nvidia-smi`
   with the GPU record. Compare the adapter's PCI path in Linux sysfs with
   the NIC record. Ignore padding differences, but keep the PCI domain.
3. Check each port's GUID, state and rate with `ibstat`. Both ports above
   share a PCI address. Neither that address nor the allocation tells you
   which port carried traffic. Confirm with NCCL logs and port counters.

This example describes inventory, not AGCO support for multi-port tuning.
The current optional NIC hint skips ambiguous mappings. See the
[reporting rules](diagnostics.md).

</details>

## 2. Build and stage the image

Run shell examples from the checkout root. Commands assume a POSIX shell, Helm,
kubectl and access to a registry your nodes can pull from. CI does not publish
an image. The binary release is **not** a container image.

```sh
docker build --platform linux/amd64 -t agco:local .
docker run --rm --network none --read-only --cap-drop ALL agco:local \
  --profile --sku Standard_ND96isr_H100_v5
```

Expect `Family` equal to `ndv5`, eight `GPUs`, eight `NICs` and eight `Pairs`.
This reads embedded data, **not** host hardware. Push through your normal
approved image pipeline. Record the registry digest and use that immutable
reference for `IMAGE` below. Do not use a local-only tag on remote nodes.

### GitHub packages

For releases with a successful **Release Docker image and Helm chart** run,
you can skip the local build. Take the version from that run (no leading `v`).
Package permissions are separate from source visibility. For private
packages, sign in to GHCR using your approved read-only registry access for
Helm and Docker. Registry access on your laptop does not grant access to the
node. Arrange an authorized mirror or a pre-provisioned image pull Secret
in `agco-system`. Never put credentials in the chart or commit them.

```sh
VERSION=0.1.0
CHART=oci://ghcr.io/martinforreal/charts/azure-gpu-topology
docker pull "ghcr.io/martinforreal/azure-gpu-communication-optimizer:$VERSION"
helm pull "$CHART" --version "$VERSION"
PKG="./azure-gpu-topology-$VERSION.tgz"
helm show values "$PKG"
helm template agco "$PKG" -n agco-system --set-string sku=Standard_ND96isr_H100_v5 \
  --set-string 'imagePullSecrets[0].name=ghcr-pull'
```

Compare the rendered `image` with the run's **Image** digest. For the install
and upgrades below, replace `chart` with `"$PKG"`, omit the `image` override
to keep the pin, and include the same `imagePullSecrets` setting if needed.
For a mirror, explicitly use its reviewed immutable digest. The source chart
does not provide a default image. Do not reuse old image values on upgrade.

## 3. Install without admission

Replace all example values. Use a dedicated agent namespace, separate from
`training`. Keep arguments identical for render, installation and upgrades.

```sh
CTX='your-validation-context'
IMAGE='registry.example.org/compute/agco@sha256:REPLACE_WITH_DIGEST'
kubectl --context "$CTX" get nodes -L node.kubernetes.io/instance-type,kubernetes.io/os
helm lint chart -f examples/h100.yaml --set-string image="$IMAGE"
helm template agco chart -n agco-system -f examples/h100.yaml --set-string image="$IMAGE"
```

The [sample values](../examples/h100.yaml) pin H100 and avoid IMDS. For
mixed supported SKUs remove the `sku` override or set `sku: ""`; the agent
then reads `compute.vmSize` from Azure IMDS. If IMDS is inaccessible, use a
specific matching SKU. Never supply a different SKU to force a match.

Review placement and all host paths before applying. Only a DaemonSet should
render in this mode. No ClusterRole, webhook, TLS or admission API is needed.

```sh
helm upgrade --install agco chart --kube-context "$CTX" \
  -n agco-system --create-namespace -f examples/h100.yaml --set-string image="$IMAGE"
kubectl --context "$CTX" -n agco-system get ds agco-gpu-topology
kubectl --context "$CTX" -n agco-system get pods -o wide
kubectl --context "$CTX" -n agco-system rollout status ds/agco-gpu-topology --timeout=3m
```

Stop if `DESIRED` is zero or does not equal the expected target count. Check
that `READY == DESIRED` before creating workers. Readiness means a validated
snapshot and NRI synchronization, not that a particular Pod received a mount.

## 4. Check a single GPU Pod

This step consumes a GPU temporarily. Use a namespace and name reserved for the
check, an approved Linux image with `/bin/sh` and `sha256sum`, and a pool with
capacity. The [example](../examples/check-pod.yaml) is for H100. Adjust the
worker's node selector and tolerations for another pool. The check image should
not already contain the topology file or set `NCCL_TOPO_FILE`.

```sh
CHECK_IMAGE='registry.example.org/compute/check@sha256:REPLACE_WITH_DIGEST'
kubectl set image --local -f examples/check-pod.yaml worker="$CHECK_IMAGE" -o yaml |
  kubectl --context "$CTX" -n training create -f -
kubectl --context "$CTX" -n training get pod agco-check -o wide
kubectl --context "$CTX" -n training logs agco-check -c worker
```

Compare the printed SHA-256 to `ndv5.sha256` in the catalog. Compare against a
fresh Pod with `inject: "false"` and a different name. The check should report a
missing file on that control; if it still succeeds, investigate another provider.
Remove only the check Pod you just created when done:

```sh
kubectl --context "$CTX" -n training delete pod agco-check
```

This verifies file visibility, not NCCL consumption. For a real job capture the
effective topology and GPU/NIC paths, then compare against manual configuration
using the [two-node benchmark](aks-infiniband-pilot.md).

## Key migration

Starting with `v0.1.0-beta.1`, the chart and agent use `gpu-topology.aks.azure.com`. The published
`v0.1.0-alpha.4` packages understand only `gpu-topology.example.com`.
Use the [alpha.4 examples](https://github.com/MartinForReal/azure-gpu-communication-optimizer/tree/v0.1.0-alpha.4/examples)
with that release. The prefix identifies AGCO settings, not a managed AKS feature.

1. If admission is enabled, add `gpu-topology.aks.azure.com/injection=enabled`
   to each previously opted-in namespace **before** upgrading. Leave the old
   namespace label in place for rollback. The new policy selects only the new key.
2. Upgrade the chart and agent together. Keep old Pod keys until every target
   node runs the new agent, especially opt-outs in `auto` mode. The new agent
   also reads the old `inject`, `default-inject` and `inference` Pod keys.
3. Migrate Pod templates and recreate workers. If both prefixes are present,
   use identical values. Conflicting annotations for `inject` or conflicting
   default labels at the deciding level skip injection; conflicting `inference`
   annotations skip only NIC tuning. Annotations still take priority over labels.
4. Remove the old namespace label once rollback is no longer needed. Restore old
   Pod keys and namespace labels **before** rolling back to alpha.4.

## Workload settings

### Choose how to set the topology path

**Use one owner.** Update the worker Pod template, not the launcher alone.
Recreate workers for a change to take effect. A running container's environment
cannot be updated by changing a Pod annotation.

- **Agent-managed:** set Helm `mode: explicit` on the agent, then put
  `gpu-topology.aks.azure.com/inject: "true"` on the Pod template's metadata.
  Keep `NCCL_TOPO_FILE` and `NCCL_CONF_FILE` unset. The NRI adjustment mounts
  `/run/azure-gpu-topology/topology.xml` read-only and sets `NCCL_TOPO_FILE`
  inside eligible containers only. Check inside the container, not the API's
  Pod YAML. Default `mode: native` instead mounts the NCCL fallback file at
  `/var/run/nvidia-topologyd/virtualTopology.xml` without adding that variable.
- **Workload-managed:** to use a custom path visible in the Pod spec, create a
  versioned ConfigMap from the right XML in the workload namespace. Example
  for a dedicated H100 NDv5 pool from the repository root:

```sh
kubectl --context "${CTX:?}" -n "${NS:?}" create configmap ndv5-topology-v1 --from-file=topo.xml=profiles/ndv5-topo.xml
```

Merge this fragment into your worker template. Preserve the image, GPU/NIC
requests and other settings. Reserve an unused mount directory.

```yaml
metadata:
  annotations:
    gpu-topology.aks.azure.com/inject: "false"
spec:
  nodeSelector:
    node.kubernetes.io/instance-type: Standard_ND96isr_H100_v5
  containers:
  - name: worker
    env:
    - name: NCCL_TOPO_FILE
      value: /opt/worker-topology/topo.xml
    volumeMounts:
    - name: topology
      mountPath: /opt/worker-topology
      readOnly: true
  volumes:
  - name: topology
    configMap:
      name: ndv5-topology-v1
```

For either explicit path, check `printenv NCCL_TOPO_FILE` and `test -r
"$NCCL_TOPO_FILE"` inside the actual worker. Verify NCCL loaded that file in
its initialization logs. If a launcher filters environment variables, pass
the setting through to each rank. This selects an XML model, not an IB route.


Put annotations on the **Pod template**. In a Deployment that is
`spec.template.metadata.annotations`. For LeaderWorkerSet check both leader
and worker Pod templates. For disaggregated serving check both prefill and
decode. An annotation on an InferencePool or Service does not reach a worker.

```yaml
metadata:
  annotations:
    gpu-topology.aks.azure.com/inject: "true"
```

| Pod setting | Result on an eligible GPU container |
| --- | --- |
| `inject: "true"` | Request injection even without namespace defaulting |
| `inject: "false"` or any other explicit value | Skip even if the default label is present |
| No annotation, `gpu-topology.aks.azure.com/default-inject: "true"` label | Request injection |
| No annotation, default label present but not exactly `"true"` | Skip, including in auto mode |
| Neither marker | Skip in `opt-in` (default); consider the container in `auto` |

The agent excludes its Helm release namespace, `kube-system`, `kube-public`,
`kube-node-lease`, `gpu-operator` and configured exclusions. CPU-only sidecars
are skipped. Labels and annotations express intent, **not authorization**.
Changes do not retrofit an existing running container. Replace Pods through
their owning controller when safe.

### Automatic injection and DRA

For a dedicated validation pool whose GPU workloads should receive topology
without editing their Pod templates, use the following values:

```yaml
injection:
  policy: auto
admission:
  enabled: false
inference: false
```

**Scope:** every non-excluded namespace on every selected node, including
new containers in existing Pods. `auto` is not limited to DRA, a namespace
label, one worker controller or a named AKS pool. If you need namespace
opt-in, use `opt-in` instead. The chart rejects `auto` plus admission so
an operator cannot accidentally mistake namespace labels for a boundary.
Reserve the target path in every affected image before enabling this.

With the downloaded chart from [GitHub packages](#github-packages) and the
H100 example, render and inspect first. Use your full reviewed values,
including any pull Secret or registry mirror. Do not retain an older image:
the new chart passes `--injection-policy`, which older agents do not accept.

```sh
helm template agco "$PKG" -n agco-system -f examples/h100.yaml \
  --set-string injection.policy=auto --set admission.enabled=false
helm upgrade agco "$PKG" --kube-context "$CTX" -n agco-system --reset-values \
  -f examples/h100.yaml --set-string injection.policy=auto --set admission.enabled=false
kubectl --context "$CTX" -n agco-system rollout status ds/agco-gpu-topology --timeout=3m
```

For a source install, use `chart` instead of `"$PKG"` and supply the matching
`--set-string image="$IMAGE"`. For a host installation, use
[the systemd instructions](agentbaker.md) instead of Helm.

**Verify with a fresh worker.** Repeat the single-Pod check with the `inject`
annotation removed and no `default-inject` label. Verify the XML checksum in
the GPU container, not the CPU sidecar. Repeat with `inject: "false"`; expect
no AGCO mount. To test DRA, use your pool's existing GPU ResourceClaim and
reference it from the worker container instead of using a GPU resource limit.
Check that the claim was allocated and that the runtime exposes the assigned
`/dev/nvidiaN` character devices **before** NRI CreateContainer. A claim by
itself, or devices added only by a later hook, is insufficient. No additional
Kubernetes permissions are needed by AGCO. It does not select a GPU or NIC,
modify ResourceSlices or decide whether a device came from DRA.

The [runtime check](../VALIDATION.md#containerd-cdi-ordering) uses real
containerd and synthetic CDI definitions. It does not replace a test of your
NVIDIA DRA driver on actual hardware. To roll back, repeat the upgrade with
`injection.policy=opt-in`, verify readiness and recreate affected containers.
Remove any opt-in labels and annotations you no longer want.

### Optional namespace defaulting

Use `injection.policy=opt-in`. On Kubernetes 1.36+ first confirm that both native resources are served:

```sh
kubectl --context "$CTX" api-resources --api-group=admissionregistration.k8s.io
```

Look for `MutatingAdmissionPolicy` and `MutatingAdmissionPolicyBinding` at v1.
If either is absent, keep direct opt-in. Otherwise use the same values as above:

```sh
helm upgrade agco chart --kube-context "$CTX" -n agco-system \
  -f examples/h100.yaml --set-string image="$IMAGE" --set admission.enabled=true
kubectl --context "$CTX" label namespace training gpu-topology.aks.azure.com/injection=enabled
```

The policy adds a **label**, not a forced annotation, on Pod CREATE if a regular
container has a positive `nvidia.com/gpu` limit. It preserves an existing marker.
No webhook server runs. DRA-only claims and init-container-only requests do not
trigger this admission policy. The default label can coexist with an explicit
opt-out; the agent honors the annotation. Removing the namespace label stops
future defaulting, not explicit Pod requests or existing labels.

### NIXL or vLLM (experimental)

**Choose the setting the running worker reads.** An NCCL topology file does
not select the port for a NIXL cache transfer. Set `inference: true` in your
Helm values and use the full values file on upgrade. In the worker Pod
template, request **one** mode:

```yaml
metadata:
  annotations:
    gpu-topology.aks.azure.com/inject: "true"
    gpu-topology.aks.azure.com/inference: "vllm"
```

```text
One GPU, direct NIXL       Does the backend ask UCX for the NIXL prefix?
                             yes -> nixl   NIXL_UCX_NET_DEVICES
                             no  -> ucx    UCX_NET_DEVICES (broader scope)
Several GPUs in a worker   vllm -> each supported process selects its own NIC
```

- `nixl`: scoped to prefix-aware NIXL, one GPU only. The [upstream change](https://github.com/ai-dynamo/nixl/commit/957c3eb838ad6a5aa682e8b1d221c2073e99dbc5)
  passes `NIXL` to UCX. In contrast, [v1.5.2](https://github.com/ai-dynamo/nixl/blob/e72c52c78478d2e1ca9e9c57b872114e113ad767/src/plugins/ucx/config.cpp#L88-L97)
  and [v1.6.0](https://github.com/ai-dynamo/nixl/blob/cf2461e0efd5839a975d325c92c317b827462745/src/plugins/ucx/config.cpp#L106-L115)
  use a null prefix. On those builds, seeing `NIXL_UCX_NET_DEVICES` in the
  environment does **not** mean the UCX backend used it.
- `ucx`: **source build only**, one GPU. Set both `inference: true` and
  `allowUCX: true` in Helm (host binary: `--inference --allow-ucx`). Use
  the current annotation above with value `"ucx"`. The agent proposes e.g.
  `UCX_NET_DEVICES=mlx5_ib3:1`. This can restrict **all UCX users** that
  inherit the setting, including MPI. Use only with explicit agreement on
  that scope and an unchanged IB device name in the worker. There is no
  automatic fallback from `nixl`. A backend [device list](https://github.com/ai-dynamo/nixl/blob/cf2461e0efd5839a975d325c92c317b827462745/src/plugins/ucx/ucx_utils.cpp#L555-L566)
  can override the environment. When scope is uncertain, leave tuning off.
- `vllm`: supplies `VLLM_GPU_NIC_PCIE_MAPPING` and
  `VLLM_NIC_SELECTION_VARS=UCX_NET_DEVICES:1`. The [worker translator](https://github.com/vllm-project/vllm/blob/4cc0dd4cb95e7cbe783e2532778520cfda95b914/vllm/v1/executor/vllm_net_devices.py#L139-L218)
  needs matching GPU and NIC PCI identities inside the worker. On vLLM
  v0.35.0, [uni](https://github.com/vllm-project/vllm/blob/4cc0dd4cb95e7cbe783e2532778520cfda95b914/vllm/v1/executor/uniproc_executor.py#L49-L70)
  and [mp](https://github.com/vllm-project/vllm/blob/4cc0dd4cb95e7cbe783e2532778520cfda95b914/vllm/v1/executor/multiproc_executor.py#L1023-L1060)
  call it before worker initialization. The [Ray actor](https://github.com/vllm-project/vllm/blob/4cc0dd4cb95e7cbe783e2532778520cfda95b914/vllm/v1/executor/ray_executor_v2.py#L158-L191)
  calls the worker constructor directly. Do not assume these hints bind a
  Ray worker or assign one HCA to all ranks in a multi-GPU worker.

All three need an unambiguous XML pair per GPU, active single-port IB and
the matching allocated verbs path **and** device number. If that evidence is
missing, NCCL can still receive its XML without any NIC restriction. A visible
`NCCL_TOPO_FILE` or `NCCL_CONF_FILE` skips the entire adjustment. An existing
UCX or vLLM selection variable suppresses only NIC tuning. `NCCL_IB_HCA`
alone does not configure UCX or suppress these hints. Measure KV transfer correctness, latency and
TTFT separately; a collective benchmark cannot establish inference performance.
Compare default, manual and injected selection at the same load. Verify the
actual payload port on both ends, not only the connection handshake. To
remove the broader setting, remove the `ucx` request, turn off `allowUCX`
and recreate the affected workers. Existing processes retain their settings.

See [Operations](operations.md) for configuration, monitoring and rollback.
