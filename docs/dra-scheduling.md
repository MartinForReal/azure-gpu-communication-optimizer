# Pair a GPU with an InfiniBand adapter without AGCO

**Already getting the right dedicated devices? Keep the existing claim.**
Do not add a second claim or change the network driver to mount an NCCL file.
A second request can reserve extra devices or leave the Pod pending.

## Who makes the decision?

```text
Workload owner          Kubernetes                         Device drivers
Pod -> template ------> controller creates one claim       publish device inventory
                              |                                 |
                              v                                 v
                        scheduler matches requests against ResourceSlices
                              |
                        allocated devices ----------------> prepare devices
                                                                |
                        NCCL selects paths <--- optional AGCO XML at container start
```

A Pod can also reference an existing ResourceClaim directly. In that case
there is no template to expand. For [multi-NIC trials](operations.md#dedicated-ib-on-multi-nic-nodes),
give each worker Pod an independent IB claim. Do not reuse one network claim
across workers. A derived attribute is a calculation inside a request, not a
new resource. It changes how the scheduler compares devices, not who creates
the claim. AGCO does neither job.

## Reserve all eight NDv5 adapters

**One worker Pod using the whole node:** request all eight verified guest IB
functions. The [network-only example](../examples/ndv5-dedicated-ib.json) is
for an NDv5 H100 or H200 worker with a separate GPU allocation. It replaces
the network request, not the GPU request.

```text
7 dedicated + 1 shareable         → wait
7 dedicated + 1 duplicate address → wait
8 dedicated, distinct addresses   → allocate the set → NCCL chooses paths
```

- Use the [managed DRANET procedure](https://learn.microsoft.com/en-us/azure/aks/managed-support-for-dranet)
  to verify the pool, `rdma.kubernetes.azure.com` class and `dra.net` driver.
  This example uses `resource.k8s.io/v1`. Confirm the API server and scheduler
  support [DRAConsumableCapacity](https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/dra-features/#consumable-capacity).
  AKS managed networking alone does not establish support for this selector.
- [`!device.allowMultipleAllocations`](https://github.com/kubernetes/kubernetes/blob/v1.37.0/staging/src/k8s.io/api/resource/v1/types.go#L1685-L1699)
  rejects devices advertised as shareable.
  [`distinctAttribute`](https://github.com/kubernetes/kubernetes/blob/v1.37.0/staging/src/k8s.io/api/resource/v1/types.go#L1912-L1933)
  requires different `dra.net/pciAddress` values **within
  this claim**. The allowlist is the eight addresses in the [NDv5 profile](../profiles/ndv5-topo.xml).
  Neither rule disables a classic device plugin. Different claims can select
  aliases of the same function even within one pool. Verify one publisher
  and one allocatable identity per function.
- Check native InfiniBand on **each** allowed function before using this
  example. The selector requires RDMA and rejects explicit non-IB encapsulation.
  An IB-only virtual function can lack that attribute. Missing encapsulation
  is not proof of IB. Confirm link layer, active port and PCI identity in
  the worker too. If you cannot verify them, do not use the result.
- Reference `ndv5-dedicated-ib` from the [worker Pod and container](#use-a-template-with-your-workload)
  on the intended NDv5 pool. Check that admission preserved the constraint
  and selectors. Require eight ordinary results with no `shareID` or admin
  access. Resolve their driver, pool and device IDs to the expected set.
  Do not fall back to a count-only request.
  See the [synthetic scheduler test](../VALIDATION.md#scheduler-validation).

**Two workers on one node:** for four adapters each, copy the template with
`metadata.name: ndv5-four-ib` and set `spec.spec.devices.requests[0].exactly.count`
to `4`. Keep all selectors and the distinct-address constraint. Reference the
new template from both Pods so Kubernetes creates **two** claims. Verify the
two PCI sets have no overlap and together cover all eight expected addresses.
This does not place the Pods on one node or select which four each gets. If
GPU locality matters, use the [pairing rules](#how-the-association-works)
instead of choosing by count. Do not request the same adapters twice.

## Choose a rule only if pairing is missing

For **one exclusive full GPU and one exclusive IB adapter**, use two requests
in **one** claim. Independent claims cannot share a `matchAttribute` constraint.
The pairing examples below assume exclusive device classes. If the NIC class
also offers shareable devices, require an additional NIC selector
`!device.allowMultipleAllocations` where supported, or use an operator-verified
exclusive class. A locality match is not an exclusivity check.

**Trusted PCIe roots:** use [pcie-root-v1](../examples/pcie-root.json) only
when both drivers publish the [standard `resource.kubernetes.io/pcieRoot`](https://kubernetes.io/docs/reference/node/dra-standard-device-attributes/)
and you have verified its meaning on this platform. Both requests require a
`pci<domain>:<bus>` string because two empty strings would also compare equal.
The scheduler compares the roots directly, without an alpha gate or a mapping
from endpoint addresses. A shared root does not prove exact PCIe neighbors or
GPUDirect RDMA.

The NIC must also report `dra.net/rdma: true` and `dra.net/encapsulation: infiniband`.
[DRANET v1.6.0](https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/pkg/inventory/db.go#L983-L1002)
gets encapsulation from a network interface and publishes the root only if
discovery succeeds. An IB-only virtual function (VF) can lack that interface.
The [GB300 sample](https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/examples/azure_aks_examples/gb300/resourceslice-dranet.yaml)
reports RDMA and a PCI address but neither encapsulation nor `pcieRoot`. The
strict template excludes a VF missing **either** field.

If guest roots are missing or misleading on a verified NDv5 layout:

- **Any compatible pair:** the [derived example](../examples/ndv5-derived.json)
  maps each driver's guest PCI address to a group with CEL. The scheduler
  compares `derived/localityGroup` for the two requests. It can pick another
  free pair, but not a GPU from one group and a NIC from another. This needs
  `DRADerivedAttributes` (alpha in Kubernetes 1.37). Verify the API server and
  scheduler support it. Do not infer support from an AKS version alone.
- **One fixed pair:** the [exact example](../examples/ndv5-exact.json) uses
  ordinary selectors on both addresses. It needs no derived attributes.
  It waits when group 04 is busy, even if other pairs are free.

```text
GPU 0008:00:00.0 -> ndv5-04 <- IB 0104:00:00.0   allow
GPU 0008:00:00.0 -> ndv5-04     IB 0101:00:00.0   reject (ndv5-01)
```

The group comes from the [NDv5 reference](../profiles/ndv5-topo.xml), not
vNUMA, an ordinal or a switch ID. The same address on a different VM is a
different endpoint. Do not reuse this table on NDv4, with shared devices,
or when a device is represented by multiple allocatable aliases.

## How the association works

The scheduler evaluates each candidate separately. The two expressions read
**different** keys. Each maps an address to the same kind of value:

```text
GPU  device.attributes["resource.kubernetes.io"]["pciBusID"] -> ndv5-04
NIC  device.attributes["dra.net"]["pciAddress"]              -> ndv5-04
```

The template guards the lookup, requires an RDMA-capable NIC and joins the
results with this constraint under `spec.spec.devices`:

```yaml
constraints:
- requests: [gpu, nic]
  matchAttribute: derived/localityGroup
```

The value exists only during scheduling. Neither driver needs to consume
AGCO data. Do not equate the endpoint addresses, rewrite ResourceSlices or
use the GPU index to guess `mlx5_N`. The [upstream AKS example](https://github.com/kubernetes-sigs/dranet/tree/main/examples/azure_aks_examples/gb300)
illustrates the driver keys on GB300, **not** the NDv5 pairing table.

**Multiple pairs:** name each GPU and NIC request separately and use one
constraint per pair, for example `[gpu-a, nic-a]` and `[gpu-b, nic-b]`.
Do not put `count: 2` on both sides of one match: that requires all four
devices to share a group. For a full node with every endpoint already granted,
let NCCL use the topology to choose paths. DRA does not bind ranks to ports.
Across nodes, use [`azure.dra.net/interconnectSubgroupId`](https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/pkg/cloudprovider/azure/azure.go)
only to filter for subgroup membership where you have verified the mapping.
A match does not establish IB fabric eligibility, identify a physical rail or
leaf, or prove end-to-end reachability. For several Pods on the same host,
[check who received each pair and which peers can use it](pod-groups.md).

## Where can I add data?

```text
NFD label             -> Pod affinity (which nodes?)
ResourceSlice field   -> selector (which NIC?)
Request-derived value -> constraint (which pair?)
Annotation            -> no effect unless a controller or policy reads it
```

For each request in `ResourceClaimTemplate.spec.spec.devices.requests`, add
`exactly.derivedAttributes` with a `name` and a CEL `expression` as in the
[complete example](../examples/ndv5-derived.json). Use the same name for both
requests and reference it from `constraints`. For a direct ResourceClaim drop
one `spec` level. A claim annotation in template `spec.metadata.annotations`
propagates to the claim but does not enter `device.attributes`. A deployment
renderer can select a reviewed template from an opt-in profile; do not trust
Pod-provided PCI or rail IDs. NFD labels also do not become device attributes.

**Driver authors:** add typed attributes *before* publication. DRANET's
[inventory](https://github.com/kubernetes-sigs/dranet/blob/fd7988b64bd22b4cfa1634cbd693fe6f248e0836/pkg/inventory/db.go#L659-L701)
passes the guest PCI address to the cloud provider. An upstream
[Azure provider](https://github.com/kubernetes-sigs/dranet/blob/fd7988b64bd22b4cfa1634cbd693fe6f248e0836/pkg/cloudprovider/azure/azure.go#L125-L162)
change could look up a verified port mapping **before** the empty-MAC return.
Keep the original NIC address and GPU `pciBusID`. Add a distinct provider key;
omit it if stale or ambiguous. A NIC-only attribute can filter NICs; a join
also needs a matching GPU value, native or derived. The
[AWS provider](https://github.com/kubernetes-sigs/dranet/blob/fd7988b64bd22b4cfa1634cbd693fe6f248e0836/pkg/cloudprovider/aws/aws.go#L83-L102)
already uses PCI identity for Neuron/EFA-specific groups. A preparation-time
profile hook is too late. Do not patch driver-owned slices or assume a managed
service allows replacing its cloud provider.

For a shared wiring layout, [NFD](node-discovery.md) can help choose nodes;
select the same trusted PCI subset on every worker if physical rail alignment
is required. The local profile alone cannot establish that correspondence.

## Override a misleading PCI root constraint

**Replace the comparison, not the device identity.** If you own the rule,
replace the old `matchAttribute: resource.kubernetes.io/pcieRoot` with
`derived/localityGroup` and use both mappings above. Do not keep both equality
constraints: the original would still block the pair.

If the existing constraint must keep its name, **shadow** that key: give
both requests a derived attribute named `resource.kubernetes.io/pcieRoot`.
Kubernetes uses the calculated value for that request's constraints, without
changing the driver's published value. For example, in the synthetic test:

```text
                    guest root       constraint sees
GPU 0009:00:00.0    pci0009:00   ->   ndv5-05  ┐
                                              ├── match
NIC 0105:00:00.0    pci0105:00   ->   ndv5-05  ┘
```

Preview this variant locally. The [patch](../examples/ndv5-pcie-root.patch.json)
only targets this repository's derived example, not arbitrary user manifests:

```sh
kubectl patch --local -f examples/ndv5-derived.json --type=json \
  --patch-file examples/ndv5-pcie-root.patch.json -o yaml
```

This prints a **new template**, `ndv5-shadow`; it submits nothing. In your
own template source, keep the real device classes, RDMA requirements, SKU
restriction and driver configuration. Change only the locality rule. Verify
both derived fields survive a server dry run and test the scheduler before
use. If the gate is off and fields are dropped, matching the original key
could silently revert to guest roots. Use the exact example instead.

- **A selector rejects the device:** DeviceClass and request selectors see
  original attributes. Correct that specific topology filter in the workload
  or select an appropriate administrator-approved class. Shadowing cannot
  undo an earlier rejection or bypass eligibility checks.
- **The template already exists:** its spec is immutable. Deploy a versioned
  replacement in the same namespace and switch `resourceClaimTemplateName`
  for new Pods. Do not add another claim or edit an allocated one. Roll back
  by switching the reference back for replacement Pods.
- **The grant is right but traffic is wrong:** leave DRA alone. Check the
  [observed transport and port](diagnostics.md); a derived key does not change
  guest PCI paths, vNUMA or the topology that NCCL reads.

See the [Kubernetes 1.37 API definitions](https://github.com/kubernetes/kubernetes/blob/v1.37.0/staging/src/k8s.io/api/resource/v1/types.go)
and the [scheduler controls](../VALIDATION.md#scheduler-validation).

## Use a template with your workload

1. Inspect `kubectl get deviceclasses` and `kubectl get resourceslices -o yaml`
   on the validation cluster. Confirm that each class selects only eligible
   devices and the NIC class selects native IB. Adapt the pairing sample class
   names `gpu.nvidia.com` and `dranet.net`, PCI keys, string formats, and any required
   driver-specific configuration. Unknown addresses must not match. These
   files are examples, not driver installation or network configuration.
2. Validate the chosen template in the workload namespace. For example:

   ```sh
   kubectl --context "${CTX:?}" -n "${NS:?}" create --dry-run=server -o yaml -f examples/ndv5-derived.json
   ```

   For the derived example, confirm both `derivedAttributes` entries and
   `matchAttribute` survive. For `pcie-root-v1`, use `-f examples/pcie-root.json`
   instead and check both requests' selectors and the root `matchAttribute`.
   A dry run alone does not test scheduling. If `DRADerivedAttributes` is off,
   use the exact example or a driver-provided common attribute.
3. Manage the chosen template with your workload deployment. Reference it
   in the **Pod spec**, for example under `spec.template.spec` of a Job:

   ```yaml
   nodeSelector:
     kubernetes.io/os: linux
     node.kubernetes.io/instance-type: Standard_ND96isr_H100_v5
   resourceClaims:
   - name: pair
     resourceClaimTemplateName: ndv5-derived  # or ndv5-exact, pcie-root-v1
   containers:
   - name: worker
     image: registry.k8s.io/pause:3.10  # replace with your workload
     resources:
       claims:
       - name: pair
   ```

   A template alone does not pin the SKU. Keep any trusted inter-node fabric
   constraints separately. Do not double-request the same hardware as extended
   resources. Classic device plugins do not evaluate DRA selectors.
4. Verify the actual [grant and port](diagnostics.md). A valid allocation
   does not prove GPUDirect RDMA use, switch proximity or bandwidth.

See the [scheduler test](../VALIDATION.md#scheduler-validation),
[Kubernetes DRA guide](https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/)
and [KEP-6080 status](https://github.com/kubernetes/enhancements/issues/6080).
