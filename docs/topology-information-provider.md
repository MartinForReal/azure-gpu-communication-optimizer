# Topology information provider for InfiniBand jobs

**Proposal only.** No provider, node labels or placement policy ship with
AGCO. The first deliverable is a read-only report, not a scheduling change.

Can four workers communicate over InfiniBand (IB)? If so, does keeping them
near one another make the job finish sooner? These are different questions.
Require evidence of connectivity. Prefer a closer group only if it helps.

## Which component answers which question?

```text
Before placement: Which nodes can work together?

  Adapter inventory + switch information + peer tests
                         |
             Proposed topology information provider
                         |
             NodeFeature -> existing NFD -> node labels
                                             |
                             Queue and scheduler choose nodes
                                             |
                             Device allocation supplies GPUs and NICs

At container creation: Which local paths can NCCL use?

  AGCO on each selected node -> local topology XML -> NCCL
```

Node Feature Discovery (NFD) can publish labels. It cannot establish remote
connectivity from a local PCI device. The proposed provider would run separately
from the [AGCO runtime](../SPEC.md). It would work without XML injection and
would not give the runtime Kubernetes credentials. It would not provision VMs,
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

## What the provider would publish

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

- [ ] **1. Report only.** Replay synthetic port inventories and peer results
  offline. Print group membership, missing evidence and reasons for exclusion.
  Test reordered adapters, two ports on one function, an IB-only device, a
  shared allocation, conflicting BDFs, missing switch data, a failed pair,
  expired evidence and a replacement with the same name. No cluster writes or
  automatic traffic generation. If extra inventory is needed, restrict any
  collector to explicitly selected Linux NVIDIA GPU nodes with IB.
- [ ] **2. Publish in a disposable NFD cluster.** Use a separate identity with
  no Node patch permission. Verify that two eligible nodes receive the same
  label and an unverified third node does not. Revoke evidence and verify
  removal on the actual Node, not just deletion of the `NodeFeature`. Preserve
  unrelated labels. Test restart, denied writes and a stopped controller.
  Labels have no automatic expiry: until an independent freshness check can
  block stale placements, use the output for observation only.
- [ ] **3. Test placement.** On an opt-in queue, constrain the worker set to
  one verified domain. With [Kueue topology-aware scheduling](https://kueue.sigs.k8s.io/docs/concepts/topology_aware_scheduling/),
  configure the corresponding `Topology` and `ResourceFlavor`. Prefer a single
  switch set *inside* that domain. Test the four- and six-worker cases above,
  missing labels and insufficient capacity. Check actual Pod placement and
  [DRA device allocation](https://kueue.sigs.k8s.io/docs/concepts/dynamic_resource_allocation/)
  separately. Admission does not prove that every worker got its devices.
- [ ] **4. Measure before enabling a preference.** On reserved hardware,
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
