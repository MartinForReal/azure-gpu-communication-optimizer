# Allocate a GPU and its InfiniBand adapter together

**Use Dynamic Resource Allocation (DRA) when each worker needs a specific
GPU and InfiniBand (IB) adapter.** Use Kueue separately to group workers
across nodes. If the devices are already assigned and only the NCCL path
is wrong, start with the [runtime guide](user-guide.md) instead.

## Try two workers offline

**Source build only, not v0.1.0.** Start in the repository root with
[bin/agent built from this revision](../README.md#build-and-inspect) and `jq`.
No GPU, cluster credentials, peer tests or NRI installation are needed.
These commands print JSON. They do not submit a Job or reserve anything.

```text
                  IB domain: blue (required)
                switch group: leaf-01 (preferred)
           ┌───────────────┐       ┌───────────────┐
           │ worker-a      │       │ worker-b      │
           │ GPU 0008      │       │ GPU 0008      │
           │   ↕ ndv5-04   │       │   ↕ ndv5-04   │
           │ NIC 0104      ├── IB ─┤ NIC 0104      │
           └───────────────┘       └───────────────┘
            one local claim         another local claim
```

**1. Find the local pair.** The diagram abbreviates each PCI address. Keep
the full address, including its domain, when comparing it with a driver.

```sh
bin/agent --profile --pci-map --sku Standard_ND96isr_H100_v5 |
  jq -r '.devices | to_entries[] | select(.value.localityGroup == "ndv5-04") | "\(.value.kind) \(.key)"'
```

Expect `gpu 0008:00:00.0` and `ib 0104:00:00.0`. The Azure XML groups these
endpoints under one bridge. The same addresses on a second VM describe
**different devices**. The group is not a switch ID or a guest NUMA number.

**2. Request that pair on each host.** The claim reads the same embedded SKU
profile, not the previous command's output. The class names are examples.

```sh
bin/agent --sku Standard_ND96isr_H100_v5 --claim exact --groups ndv5-04 \
  --gpu-class gpu.nvidia.com --nic-class dranet.net --name train \
  --worker-image registry.k8s.io/pause:3.10 --workers 2 --domain blue \
  --queue fabric-test --tier-key feature.node.kubernetes.io/ib-switch-group |
  jq '.items[0].spec.spec.devices.requests[].exactly.selectors[].cel.expression,
      (.items[1].spec | {parallelism, suspend, nodes: .template.spec.nodeSelector})'
```

Look for both PCI addresses in the template selectors and a suspended Job
with two workers in `blue`. Each Pod gets its own claim from one template.
The pause image does not run NCCL. Omit the pipe and `jq` to see the full JSON.

**3. Inspect the placement policy.** Use the [synthetic two-node snapshot](../examples/fabric-nodes.json),
not a device map. Both nodes have the same switch hint.

```sh
bin/agent --placement --sku Standard_ND96isr_H100_v5 --domain blue \
  --tier-key feature.node.kubernetes.io/ib-switch-group --name blue-trial \
  < examples/fabric-nodes.json | jq '.items[] | {kind, name: .metadata.name, spec}'
```

The `Topology` orders domain → switch group → hostname. The `ResourceFlavor`
selects Linux, the SKU and `blue`. Neither object creates a queue or binds a
worker. [Connect the flavor to the queue](fabric-placement.md#use-an-opt-in-queue)
before a trial. To skip Kueue, start with the single-worker example below.

## Start with one pair

1. [Build the binary](../README.md#build-and-inspect). Choose a homogeneous
   NDv5 pool. Both GPU and NIC need DRA classes for **exclusive full devices**.
   Do not also request these devices through classic extended resources. A
   classic GPU plugin plus network DRA cannot enforce this joint constraint.
2. Inspect the installed DeviceClasses and ResourceSlices. Copy class names
   from the former and the actual PCI attribute names from the latter. The
   defaults are `resource.kubernetes.io/pciBusID` and `dra.net/pciAddress`.
   Override with `--gpu-pci-attribute` and `--nic-pci-attribute`. Values must
   be the same lowercase full addresses as the [map](topology-information-provider.md#map-one-node).
3. Render the example. Replace both class names and the placeholder image to
   match your cluster. The pause image is not a benchmark.

```sh
bin/agent --sku Standard_ND96isr_H100_v5 --claim exact --groups ndv5-04 \
  --gpu-class gpu.nvidia.com --nic-class dranet.net \
  --name pair04 --worker-image registry.k8s.io/pause:3.10
```

This prints a `v1/List` containing a `resource.k8s.io/v1` ResourceClaimTemplate
and a `batch/v1` Job. Selectors require `0008:00:00.0` and `0104:00:00.0`.
If one is busy, the pair is unavailable even when a different NIC is free.
`--groups ndv5-04,ndv5-01` requests **both** pairs per worker. NDv4 is
rejected: its two-GPU/two-NIC bridges do not identify unique pairs.

Omit `--worker-image` for just the template. Reference it in `spec.resourceClaims`
and the container's `resources.claims` as in the generated Job. Preserve the
**Linux and exact instance-type node selectors**: a template alone cannot
constrain SKU. Its metadata annotations are not filters. Use one namespace for
the Job and template. Use a new name for changes. Add your command, requests,
tolerations and framework settings. Check the server-side dry-run result
before submitting any workload.

## Let the scheduler choose free pairs

`--pairs N` generates N GPU requests, N NIC requests and N independent
`matchAttribute` constraints. One equality across all devices would incorrectly
require all pairs to share one bridge. Do not use shared resources, MIG,
time slicing or multiple logical devices per address.

**Driver attributes:** both drivers must publish a dedicated string key whose
values match `ndv5-01` through `ndv5-08`. The example key is not a built-in
Azure attribute. Selectors reject values inconsistent with the profile.
Driver authors can use the [node-local Go adapters](local-provider.md#integrate-a-driver)
to obtain this attribute. The provider alone does not add it to either driver.

```sh
bin/agent --sku Standard_ND96isr_H100_v5 --claim attribute --pairs 2 \
  --gpu-class gpu.nvidia.com --nic-class dranet.net \
  --locality-attribute gpu-topology.aks.azure.com/localityGroup
```

**Derived attributes:** compute the locality tables inside the claim in CEL.
No new driver attribute is needed. `DRADerivedAttributes` is alpha and off by
default in Kubernetes 1.37. Both API server and scheduler need it. Confirm
the API retains `derivedAttributes` on every request. Do not assume managed
cluster support. Use `exact` instead if unsupported.

```sh
bin/agent --sku Standard_ND96isr_H100_v5 --claim derived --pairs 2 \
  --gpu-class gpu.nvidia.com --nic-class dranet.net
```

## Combine with cluster placement

Use the same domain and tier as the [Kueue flavor](fabric-placement.md).
`--domain` is a hard node selector. `--tier-policy preferred` allows spill
within that domain. `required` waits for an authoritative tier. The
[optional NFD hint](../integrations/nfd/README.md) is for preference only.

In the [two-worker example](#try-two-workers-offline), `--queue` labels
and suspends the Job for an existing LocalQueue. Without a
queue, applying a Job can start it immediately. Concurrent workers use separate
hosts via required Pod anti-affinity. This is not an MPI launcher. Check Kueue
DRA accounting and feasibility support. Admission does not guarantee device
allocation or simultaneous startup. [Diagnose a waiting worker](operations.md#where-did-the-worker-stop)
before changing the NCCL configuration.

If DRANET already has an AGCO profile provider, add `--dranet-profile` to
observe the assigned pair at preparation time. [Set up the webhook first](dranet-webhook.md).
This flag is optional and does not change the scheduler's pairing rules.

## Reproduce the scheduler test

`python3 test/verify-dra.py bin/agent` creates and deletes a **new disposable
kind cluster** (kind, Docker and kubectl required). Kubernetes 1.37.0 receives
synthetic DeviceClasses and ResourceSlices in deliberately different orders.
The test checks an exact pair, a busy NIC, two derived pairs, and a driver
attribute pair. `FailedPrepareDynamicResources` is expected: the test has no
device drivers. It checks allocation records, not hardware execution. For
actual GPU tests, see the [pilot](aks-infiniband-pilot.md).

To roll back, stop new submissions, restore the previous workload template
and retire unused generated objects after their consumers finish.

[DRA API](https://kubernetes.io/docs/concepts/resource-management/dynamic-resource-allocation/dra-api/)
· [Azure DRANET sample (different SKU)](https://github.com/kubernetes-sigs/dranet/tree/8cce7acd14067158875212e8c575d42172baee8d/examples/azure_aks_examples/gb300)
· [Kueue DRA](https://kueue.sigs.k8s.io/docs/concepts/dynamic_resource_allocation/)
