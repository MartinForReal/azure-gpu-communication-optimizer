# Pair a GPU with an InfiniBand adapter without AGCO

**Already getting the right devices? Keep the existing claim.** Do not add a
second claim or change the network driver to mount an NCCL file. A second
request can reserve extra devices or leave the Pod pending.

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
there is no template to expand. A derived attribute is a calculation inside
a request, not a new resource. It changes how the scheduler compares devices,
not who creates the claim. AGCO does neither job.

## Choose a rule only if pairing is missing

For **one exclusive full GPU and one exclusive IB adapter** on a verified
NDv5 layout, use two requests in **one** claim. Independent claims cannot
share this constraint. If both drivers expose the same trusted locality key,
use `matchAttribute` on that key directly. Otherwise:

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
Inter-node fabric eligibility is a separate check: where available, a shared
`azure.dra.net/interconnectSubgroupId` selector can restrict the NICs of all
workers to a chosen [IB fabric](https://github.com/kubernetes-sigs/dranet/tree/main/examples/azure_aks_examples).

## Use a template with your workload

1. Inspect `kubectl get deviceclasses` and `kubectl get resourceslices -o yaml`
   on the validation cluster. Confirm that each class selects only eligible
   devices and the NIC class selects native IB. Adapt the sample class names
   `gpu.nvidia.com` and `dranet.net`, PCI keys, string formats, and any required
   driver-specific configuration. Unknown addresses must not match. These
   files are examples, not driver installation or network configuration.
2. Validate the chosen template in the workload namespace. For example:

   ```sh
   kubectl --context "${CTX:?}" -n "${NS:?}" create --dry-run=server -o yaml -f examples/ndv5-derived.json
   ```

   Confirm both `derivedAttributes` entries and `matchAttribute` survive.
   A dry run alone does not test scheduling. If the gate is unavailable,
   use the exact example or a driver-provided common attribute.
3. Manage the chosen template with your workload deployment. Reference it
   in the **Pod spec**, for example under `spec.template.spec` of a Job:

   ```yaml
   nodeSelector:
     kubernetes.io/os: linux
     node.kubernetes.io/instance-type: Standard_ND96isr_H100_v5
   resourceClaims:
   - name: pair
     resourceClaimTemplateName: ndv5-derived  # or ndv5-exact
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
