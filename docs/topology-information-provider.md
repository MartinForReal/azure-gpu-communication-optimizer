# Topology information provider for InfiniBand jobs

**Read-only CLI, source build only.** Map local PCI devices without a peer
test, a Kubernetes connection or vNUMA affinity. The separate offline replay
is optional. AGCO does not probe the network, publish labels or change placement.

To make Kubernetes use these relationships, render [paired DRA claims](dra-scheduling.md)
and [Kueue placement objects](fabric-placement.md) for operator review. These
commands do not depend on the offline evidence report or its NFD preview.

**Need continuous updates instead of a one-time map?** The opt-in
[local provider](local-provider.md) refreshes a private snapshot for drivers
and exports IB counters over a Unix socket. It does not distribute the
offline preview or patch a Node or ResourceSlice.

## Map one node

Build `bin/agent` as in the [README](../README.md#build-and-inspect).
Supply the actual supported VM size, or set `AZURE_VM_SKU`.

```sh
# On a matching Linux GPU node: guest endpoints plus profile groups
bin/agent --pci-map --sku Standard_ND96isr_H100_v5

# Anywhere: the XML model only, not a hardware observation
bin/agent --pci-map --profile --sku Standard_ND96isr_H100_v5
```

```text
Guest PCI address      Kind     Profile localityGroup
0008:00:00.0           gpu      ndv5-04
0104:00:00.0           ib       ndv5-04
```

JSON `devices` is keyed by PCI address. Join on the full address and device
kind, not a GPU index, `mlx5` suffix or NUMA ID. `localityGroup` names an
XML bridge **within this node and profile digest**, not a cross-node fabric
or a host PCI root. NDv4 groups may contain two GPUs and two adapters. Never
force a one-to-one match in such a group.

- `guest+profile`: read sysfs and optional GPU UUIDs. Include native IB ports
  even when down; omit Ethernet-only devices. Missing devices are not filled
  from the profile. Unrecognized endpoints have no `localityGroup`.
- `profile-only`: show expected addresses without reading hardware. No UUID,
  port name, port health or guest NUMA is asserted.
- `numa` (guest) and `profileNUMA` (model) are context only. Changing or
  omitting guest NUMA does not change the address lookup. The group still
  depends on the SKU profile matching the VM's endpoint layout.

For a separate view, [NVIDIA SMI](https://docs.nvidia.com/deploy/nvidia-smi/index.html)
offers `nvidia-smi topo -m` and, on supporting versions, `topo -nic`. The
matrix includes PCI path categories and NUMA-related distances. It cannot
be assumed to reveal a switch hidden by the VM. AGCO does not parse the
matrix or use its distances as the mapping key.

For comparison, the open-source [Topograph PCI classifier](https://github.com/dsx-ai-factory/topograph/blob/612850f20d36c27eb7c5db5917846a59e961a2eb/pkg/pcitopo/pcitopo.go#L243-L274)
uses NUMA when devices have different host bridges. It uses the PCI path
for devices under the same host bridge. This is an independent implementation,
not the source of NVIDIA SMI. [NVIDIA's NCCL guide](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/gpu_troubleshooting.html)
explains why a virtual PCI tree can lead to a poor path choice.

## Optional cross-node evidence

Can four workers communicate over InfiniBand (IB)? If so, does keeping them
near one another make the job finish sooner? These are different questions.
Require evidence of connectivity. Prefer a closer group only if it helps.

## Try the report

These commands do not require NRI, Kubernetes credentials or the running DaemonSet.
Use the [synthetic example](../examples/topology-evidence.json) first:

```sh
bin/agent --topology-report --as-of 2026-01-01T00:03:00Z \
  < examples/topology-evidence.json | jq '{evidenceComplete,passedDirections,requiredDirections,issues,nfdPreview}'
```

Expect 2 of 2 directions and two preview objects. Change the clock to
`2026-01-01T01:03:00Z`: the evidence expires and the preview disappears.
The result covers **one named test path**. It does not qualify all eight
adapters, a particular GPU, GPUDirect, switch locality or bandwidth.
Never apply the preview: it cannot enforce expiry or check a live node UID.

### Capture a Linux node

On an authorized NVIDIA NDv4 or NDv5 node, substitute its actual VM size,
Kubernetes name and UID. Protect captures: they contain device identifiers.

```sh
umask 077
bin/agent --inventory --sku Standard_ND96isr_H100_v5 \
  --node-name "$NODE_NAME" --node-uid "$NODE_UID" > node.json
jq -s '{nodes: .}' node.json | bin/agent --topology-report
```

This second command is an inventory comparison only. A single node always
has incomplete peer evidence. Inspect `nodes[].inventory.devices`,
`profileCandidates`, `profileNUMA`, `numaDifferences`, `activeIBPorts` and
`issues`. A NUMA difference is diagnostic, not a reason to rewrite a device.
`--inventory` uses `--sysfs` and `--gpu-proc` or their host defaults. It
requires `--sku` or `AZURE_VM_SKU`, never IMDS. Missing optional files mean
unknown. For native IB it derives the port GUID from the low 64 bits of a
nonzero `fe80::/64` GID at index 0; it does not substitute the node GUID.

<details>
<summary>Input contract, checks and failure behavior</summary>

- Submit one trusted JSON object (8 MiB maximum). Use one snapshot per UID
  in `nodes` (1–32). Key devices by lowercase guest BDF. Optional per-port
  `switchID` and `railID` are supplied observations, not inferred or verified.
  Never send production captures to public issues.
- Optionally attach `grants` to a node. Use a unique `id` and available
  `pciBusID`, `pciAddress`, `rdmaDevice` or `uuid` after resolving allocation
  records yourself. `shared: true` means no dedicated mapping. The report
  resolves identifiers to one function or marks them shared, unknown or
  disputed. AGCO does not fetch claims or prove access from inside a Pod.
- Define up to 16 required `paths`. For each, map every UID to a distinct
  active IB port GUID (16 lowercase hex digits). A path name is **not** a
  switch or rail identifier. Supply `tests` from one run, each with `from`,
  `to` (UIDs), `fromGUID`, `toGUID`, `at` and boolean `passed`. For N nodes
  require N × (N − 1) directed successes per path. No transitive inference.
- Use RFC3339 times. A test must not precede either capture. Captures and
  tests must not be in the future and must be younger than `--max-age`
  (default `1h`). Omit `--as-of` to use the current clock.
- Set optional `previewDomain` to a short, unique DNS label and provide
  unique short DNS node names to see `nfdPreview` only on complete evidence.
  It is a simulation using caller-supplied data, **not** an attestation.
  No expiry controller, SHARP query, clustering or admission policy runs.
- Invalid input such as duplicate node UIDs or duplicate test directions
  exits nonzero. A successfully generated report can still describe a failed
  or incomplete group. Inspect `evidenceComplete` and both levels of `issues`.

</details>

## Which component answers which question?

```text
Before placement: Which nodes can work together?

  Trusted domain + optional switch tier → --placement → Kueue flavor
  Azure profile + DRA PCI attributes   → --claim     → claim template
                                                          |
                           Operator submits manifests     |
                           Queue and scheduler choose nodes and devices

At container creation: Which local paths can NCCL use?

  AGCO on each selected node -> local topology XML -> NCCL
```

Node Feature Discovery (NFD) can publish labels. It cannot establish remote
connectivity from a local PCI device. All CLI modes run separately
from the [AGCO runtime](../SPEC.md). They work without XML injection and
do not give the runtime Kubernetes credentials. They do not provision VMs,
allocate devices, edit Pods or DRA ResourceSlices, or change network routes.

## Example: four workers, one per node

```text
One tested group of nodes                    Unknown
  Switch set A       Switch set B              n7
  n1 n2 n3 n4        n5 n6                (not tested)
  |_________|        |___|
   4 workers fit      2 more candidates
```

This is a synthetic example. Four workers can fit in A. Six can use A and B
only if the cross-group paths were verified. If the job requires a single
switch set, it waits. A matching pool name, partition key (PKey), or placement
group alone does not qualify n7. A switch set is not a per-port rail map.

## Which adapter did the worker get?

**Report the PCI address the VM can verify.** A PCI address identifies a
function on one node, not an IB port, a physical switch or a GPU–NIC pair.
Keep these records separate and show the source of each observation:

```text
Node UID + inventory snapshot
  GPU UUID -> GPU PCI address      ┐
                                   ├─ local pairing evidence (if known)
  NIC ID   -> NIC PCI address      ┘
                └─ RDMA adapter -> port number -> port GUID -> switch / rail?

Allocation -> assigned device(s) -> visible to container -> used by NCCL?
```

- **One record per PCI function.** Keep the full domain:bus:device.function
  (BDF), vendor and device IDs, guest PCI path, root and NUMA node when known.
  For a virtual function report its guest BDF, never a guessed host address.
  Store physical mappings separately with their source. Matching virtual NUMA
  IDs do not establish proximity.
- **One record per IB port.** Keep the parent BDF, RDMA adapter name, port
  number, port GUID (not node GUID), link layer, state, rate and available
  PKeys. Record the adapter's verbs device and optional network interface.
  IB can exist without an Ethernet interface. Preserve down and unknown ports.
  Only attach switch or rail IDs with independent evidence. Never equate
  `mlx5_0`, `uverbs0`, port 1 and GPU 0 by index.
- **One record per allocation when available.** Preserve the allocator's ID.
  Check which device the container can access on the same node and snapshot.
  Confirm actual use with NCCL logs and per-port counter changes in isolation.

### Who should report the PCI address?

**Classic device plugin:** the [kubelet API](https://github.com/kubernetes/kubernetes/blob/c70ccf7c8f1927fe81406f6cae6fb99b33fc7d2b/staging/src/k8s.io/kubelet/pkg/apis/deviceplugin/v1beta1/api.proto)
has a plugin-defined ID, health and optional NUMA topology, not a dedicated
PCI field. Resolve a GPU UUID or documented NIC ID through inventory without
changing the ID format. An allocation may be a share of a
[device pool](https://github.com/Mellanox/k8s-rdma-shared-dev-plugin/blob/a90bedc0865dca5eaaa97e7d7666cc8c7a5a3a80/pkg/resources/server.go#L688-L704).
Report the candidate set, not a fictitious dedicated port.

**Dynamic Resource Allocation (DRA):** the owning GPU or NIC driver should
publish [standard attributes](https://kubernetes.io/docs/reference/node/dra-standard-device-attributes/)
where known: `resource.kubernetes.io/pciBusID`, `resource.kubernetes.io/pcieRoot`
and `resource.kubernetes.io/numaNode`. Omit unknown NUMA affinity (`-1`).
Join an allocated claim to the current slice inventory by driver, pool and
device, then verify the node. Accept documented driver-specific fields such as
`dra.net/pciAddress` and `dra.net/rdmaDevice`. Compare both addresses if both
exist. Compare each device with its own sysfs entry, **not** the GPU BDF with
the NIC BDF. The provider reports discrepancies; the driver owns corrections.

**On conflict:** retain both observations, mark the mapping disputed and
withhold any conclusion that depends on it. Do not patch driver objects.
See the [read-only inspection example](user-guide.md#inspect-gpu-and-ib-device-identity).

## Can a correct PCI address still give the wrong path?

Yes. **Identity is not distance.** A VM can expose the correct endpoint and
virtual NUMA (vNUMA) group without exposing the upstream switch. Here is one
example from the [NDv5 profile](../profiles/ndv5-topo.xml). The left side lists
guest observations, not a physical wiring diagram.

```text
Guest: vNUMA 0                         NCCL model: one of four pairs in group 0
GPU 0008:00:00.0                       ffff:ff:04.0  (synthetic bridge)
  same group as four IB functions         ├─ GPU 0008:00:00.0
  0101, 0102, 0103, 0104                  └─ IB  0104:00:00.0
  (domains shown; each ends :00:00.0)
```

Keep the endpoint addresses. Treat the XML bridge as a relationship in the
model, **never** as a discoverable NIC, a DRA `pciBusID` or `pcieRoot`, or an
IB switch ID. Do not identify synthetic bridges by a numeric prefix alone.
Preserve vNUMA for guest CPU and memory placement. Do not use it to break a
tie between adapters or to claim that traffic staged through CPU memory.

<details>
<summary>Evidence, gaps and the next test</summary>

- **Offline check:** both embedded XML files match the pinned
  [public Azure samples](aks-infiniband-pilot.md#reuse-the-upstream-control).
  A [published H100 guest capture](https://jingchaozhang.github.io/Decoding-Azure-NCCL-Topology-Files/)
  matches all 16 NDv5 endpoints by address, device type and NUMA assignment.
  Two groups × four GPUs × four IB adapters give **32 same-group combinations**.
  Only eight pairs share an XML bridge. In [NDv4](../profiles/ndv4-topo.xml),
  each of four bridges has two GPUs and two adapters. Report sets, not unique
  pairs. Do not pair by sorting PCI addresses.
- **Runtime evidence:** the [H200 report](hardware-validation-ndv5-h200.md)
  lists all eight NDv5 pairs and observed `0008` using `0104` with GPUDirect
  RDMA in the one-GPU test. [NCCL loads the XML before discovery](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html#nccl-topo-file).
  A matching dump shows consumption, not independent proof of physical wiring.
- **Collector gap:** the [current runtime](../topology.go) checks vendor and
  broad PCI class at expected endpoints. The optional NIC hint separately
  checks for an active, unambiguous IB port. The report checks link layer per
  port, distinguishes Ethernet from IB and retains all profile candidates.
  Keep validated endpoints, profile predictions and measured paths separate.
- **Controlled test, not yet run:** fix GPU `0008`, peer, CPU affinity, rank
  layout and transfer size. Compare `0104` (profile), `0101` (same vNUMA) and
  `0105` (other vNUMA), one eligible adapter at a time. Repeat with XML off
  and on. Check the actual grant, NCCL transport, GPUDirect use, port byte
  deltas, correctness and throughput. Rotate peers. If the profile disagrees
  with inventory, stop before testing that mapping. If results conflict, keep
  the recommendation unresolved. Never rewrite guest PCI identities to fit XML.

</details>

## What a future evidence controller would publish

This is distinct from the optional [Topograph NFD rule](../integrations/nfd/README.md),
which projects an existing switch observation only as a preference.

1. **Inventory:** reuse existing observations where available. Record the
   node UID, adapter and port identifiers, link state, partition, source and
   observation time. Keep individual port-to-switch mappings in the report.
   Never infer a rail from a device index or a guest NUMA number.
2. **Locality:** use supported switch discovery when available. The Azure
   [Node Labeler](https://github.com/Azure/ai-infrastructure-on-azure/tree/main/utilities/aks/node_labeler)
   supplies `ib/hca-guids` and `ib/pkey`. Its companion
   [Torset Labeler](https://github.com/Azure/ai-infrastructure-on-azure/tree/main/utilities/aks/torset_labeler/helm)
   uses SHARP to produce `ib/torset`. Treat this as a hint scoped to that
   discovery run. Do not take ownership of another tool's labels. If switch
   data is missing or ambiguous, omit the locality hint.
3. **Connectivity:** for the small pilot, require a successful bidirectional
   RDMA test for every node pair on every path required by the test profile.
   A–B and B–C passing says nothing about A–C. Keep the test profile, results
   and expiry with the report. A slow but reachable path is not a failed link.

Only a trusted controller would request a label for a verified group. Use a
unique group ID per validation scope; never reuse one across unrelated groups.
Keep bandwidth, latency and raw identifiers out of scheduling labels.

<details>
<summary>Example NFD output contract (illustrative, not an install manifest)</summary>

```yaml
apiVersion: nfd.k8s-sigs.io/v1alpha1
kind: NodeFeature
metadata:
  namespace: ib-topology
  name: ib-validation-n1
  labels:
    nfd.node.kubernetes.io/node-name: n1
spec:
  labels:
    feature.node.kubernetes.io/ib-validated-domain: pool1-a
```

The key and value are examples, not built-in NFD features. Each verified node
gets its own object. Check the installed [NFD API](https://github.com/kubernetes-sigs/node-feature-discovery/blob/v0.20.1/docs/usage/customization-guide.md#nodefeature-custom-resource)
and [master restrictions](https://github.com/kubernetes-sigs/node-feature-discovery/blob/v0.20.1/docs/reference/master-configuration-reference.md#restrictions-experimental)
first. Limit writers to trusted identities in a watched namespace. Only permit
the provider's intended keys and target nodes through admission controls;
namespaced write access alone does not restrict the node named in the object.
If direct labels are disabled, evaluate an administrator-owned `NodeFeatureRule`
over raw features instead of weakening the policy.

</details>

## Delivery plan and acceptance tests

- [x] **1. Read-only mapping and optional replay.** Map PCI devices by profile
  bridge independently of vNUMA. Replay synthetic port inventories and peer results
  offline. Print group membership, missing evidence and reasons for exclusion.
  Test reordered adapters, two ports on one function, an IB-only device, a
  shared allocation, conflicting BDFs, missing switch data, a failed pair,
  expired evidence and a replacement with the same name. No cluster writes or
  automatic traffic generation. If extra inventory is needed, restrict any
  collector to explicitly selected Linux NVIDIA GPU nodes with IB.
- [x] **2. Render paired claims.** Exact selectors, independent driver or
  derived constraints per pair. Exercise scheduling with synthetic devices.
- [x] **3. Render fabric placement.** Support existing topology labels and an
  optional NFD switch hint. Render a scoped Kueue topology, flavor and worker.
- [ ] **Hardware pilot: publish evidence in a disposable NFD cluster.** Use a separate identity with
  no Node patch permission. Verify that two eligible nodes receive the same
  label and an unverified third node does not. Revoke evidence and verify
  removal on the actual Node, not just deletion of the `NodeFeature`. Preserve
  unrelated labels. Test restart, denied writes and a stopped controller.
  Labels have no automatic expiry: until an independent freshness check can
  block stale placements, use the output for observation only.
- [ ] **Hardware pilot: test placement.** On an opt-in queue, constrain the worker set to
  one verified domain. With [Kueue topology-aware scheduling](https://kueue.sigs.k8s.io/docs/concepts/topology_aware_scheduling/),
  configure the corresponding `Topology` and `ResourceFlavor`. Prefer a single
  switch set *inside* that domain. Test the four- and six-worker cases above,
  missing labels and insufficient capacity. Check actual Pod placement and
  [DRA device allocation](https://kueue.sigs.k8s.io/docs/concepts/dynamic_resource_allocation/)
  separately. Admission does not prove that every worker got its devices.
- [ ] **Hardware pilot: measure before enabling a preference.** On reserved hardware,
  alternate equal-size packed and mixed runs. Hold the SKU, image, rank map,
  GPU and NIC assignments, XML and message sizes constant. Verify IB transport
  and per-port traffic. Compare median throughput, p95 step time and elapsed
  time from submission through completion. If waiting costs more than locality
  saves, do not enable the preference. The existing [H200 result](hardware-validation-ndv5-h200.md)
  tests XML delivery, not worker placement.

**Rollback:** pause affected submissions, remove the opt-in placement rules,
then withdraw only provider-owned objects. Verify label removal before removing
the controller. Resume with the previous placement policy. Do not evict running
workers or uninstall a shared NFD deployment.
