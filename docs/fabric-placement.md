# Offline fabric placement for Kueue

`bin/agent --placement` (source build only) reads a node snapshot and prints a JSON `v1/List`
with two cluster-scoped `kueue.x-k8s.io/v1beta2` objects. It never contacts
the cluster, discovers switches, writes labels or creates queues.

Start with the [two-worker example](dra-scheduling.md#try-two-workers-offline).
The example connects the objects like this after an operator configures the queues:

```text
Job train → LocalQueue fabric-test → ClusterQueue (operator supplies quota)
                                          ↓
                                 ResourceFlavor blue-trial → Topology blue-trial
                                 Linux + SKU + blue          domain → tier → host
```

## Choose existing labels

Use a domain key whose writers the operator controls. The default `ib/fabric`
must already identify a verified group; `--domain` selects **one exact value**.
Override `--domain-key` if the trusted publisher uses a different key. A raw
switch label is a locality hint, not proof of connectivity.

For a real trial, replace the [synthetic input](../examples/fabric-nodes.json)
with a complete `v1/List` or `v1/NodeList` up to 64 MiB. With permission to
list nodes, set `CTX` to the validation context. Keep live inventory outside
the repository. This example assumes an existing Node Feature Discovery (NFD) label:

```sh
kubectl --context "${CTX:?set validation context}" get nodes -o json |
  bin/agent --placement --sku Standard_ND96isr_H100_v5 --name blue-trial --domain blue \
    --tier-key feature.node.kubernetes.io/ib-switch-group
```

The NFD key is an example of a site-defined label, not a built-in feature.
For [Topograph](https://github.com/dsx-ai-factory/topograph/blob/main/docs/reference/node-labels.md),
use `--tier-key fabric.topograph.run/tier-0` if present, or use `ib/torset`
for an existing torset publisher. Reference **one** key directly; do not copy
or overwrite another controller's inventory. Omit `--tier-key` for domain →
hostname only.

Both objects use `--name` (DNS label, at most 40 characters). The `ResourceFlavor`
selects `node.kubernetes.io/instance-type=Standard_ND96isr_H100_v5`, `kubernetes.io/os=linux`
and `ib/fabric=blue`. Its `topologyName` references the `Topology` ordered by
domain, optional tier, then `kubernetes.io/hostname`. At least one matching node
must be Ready and uncordoned. A missing, empty, invalid or `unknown` hostname or
requested tier on any such node stops rendering: the flavor cannot exclude
individual nodes with placeholder values.

## Use an opt-in queue

The [DRA worker generator](dra-scheduling.md#combine-with-cluster-placement)
sets these workload fields automatically when passed `--queue`, `--domain`
and an optional `--tier-key`. The [NFD integration](../integrations/nfd/README.md)
is optional; it does not provide a hard domain gate.

1. Verify the installed [Kueue topology-aware scheduling](https://kueue.sigs.k8s.io/docs/concepts/topology_aware_scheduling/)
   configuration and v1beta2 CRDs. Review the Topology before the ResourceFlavor.
2. In a dedicated `ClusterQueue`, restrict `spec.namespaceSelector` to trial
   namespaces. Set `spec.resourceGroups[].flavors[].name` to `blue-trial` and
   assign quotas for all covered resources. Keep CPU, memory and applicable
   accelerators together and omit fallback flavors that could escape the domain.
3. In a permitted namespace, point a `LocalQueue` named `fabric-test` at that
   ClusterQueue via `spec.clusterQueue`. Opt in with the **Job** label below.
   Set one topology annotation on the **Pod template** for each worker PodSet.

```yaml
# Job fragment: prefer one switch group; allow spill within the selected domain.
metadata:
  labels:
    kueue.x-k8s.io/queue-name: fabric-test
spec:
  template:
    metadata:
      annotations:
        kueue.x-k8s.io/podset-preferred-topology: feature.node.kubernetes.io/ib-switch-group
```

```yaml
# Alternative for a maintained, authoritative tier (not the optional NFD hint).
# Also render --placement with --tier-key ib/torset for this example.
metadata:
  annotations:
    kueue.x-k8s.io/podset-required-topology: ib/torset
```

Use a key in the generated levels, not its value. Without a tier, use `ib/fabric`
for the required domain. `ResourceFlavor.spec.topologyName` is immutable once
set. Current [Topology rules](https://github.com/kubernetes-sigs/kueue/blob/main/apis/kueue/v1beta2/topology_types.go)
allow level changes only if hostname stays last before and after. Prefer a new
name and switch the trial queue after review; keep the previous pair for rollback.

The snapshot is not a node allowlist. Labels can outlive evidence or change on
replacement. Recheck freshness and label ownership before admission; pause the
queue if that cannot be enforced. Verify actual Pod placement and GPU/NIC grants
separately. Neither rendering nor admission proves device allocation, connectivity,
AKS support or a performance gain.
