# Optional Topograph switch hint

Disabled by default; not part of the chart. [nodefeaturerule.yaml](nodefeaturerule.yaml)
is a single cluster-wide NFD rule. It copies `topograph.network` attribute
`fabric-tier-0` to `feature.node.kubernetes.io/ib-switch-group` for **soft locality
only**. It cannot establish a fabric domain, rail, connectivity or isolation.

## Scope the source first

Use an existing Topograph installation with the [Node label provider](https://github.com/dsx-ai-factory/topograph/blob/612850f20d36c27eb7c5db5917846a59e961a2eb/docs/providers/k8s-node-labels.md)
and [NFD engine](https://github.com/dsx-ai-factory/topograph/blob/612850f20d36c27eb7c5db5917846a59e961a2eb/docs/engines/nfd.md),
and an NFD master watching its `NodeFeature` objects with rules enabled. Topograph
also writes `NodeFeatureGroup` objects: confirm `featureGates.NodeFeatureGroupAPI=true`
in the existing NFD installation and the engine's existing access before use.
Reserve `topograph.network` for that trusted producer and the output key for this
rule. NFD matches merged features, **not** the Node selector or writer identity.

Example **Topograph Helm values** (not a Kubernetes resource). Replace the example
keys with operator-controlled labels. Mark only the chosen Linux NVIDIA GPU nodes
with confirmed InfiniBand in this cluster. Supply the actual nearest switch from
inventory, e.g. `ib/leaf=leaf-12`. Never infer it from the
SKU, VMSS, PCI or NUMA layout, or feed the output label back as input.

```yaml
nfdNamespace: node-feature-discovery
provider:
  name: k8s-node-labels
  params:
    topologyLabels: [ib/leaf]
    onMissingLabel: skip
    nodeSelector: &selected
      kubernetes.io/os: linux
      nvidia.com/gpu.present: "true"
      ib/nvidia-pool: cluster-a
engine:
  name: nfd
  params:
    nodeSelector: *selected
    cleanup: true
nodeObserver:
  topograph:
    trigger:
      nodeSelector: *selected
      nodeLabels: [ib/leaf]
```

Use the actual NFD namespace. Check for old or out-of-scope `NodeFeature` inputs
before enabling the rule separately. Verify `leaf-12` appears as the tier and
then as the switch hint only on the intended nodes.

## Consumption and withdrawal

Keep an independent operator-owned hard gate, for example `ib/fabric=fabric-a`.
For [placement](../../docs/fabric-placement.md), use the switch tier as a
**preference, never a requirement**. Example with a complete saved NodeList
and a current hint on every eligible node:

```sh
agco --placement --sku Standard_ND96isr_H100_v5 \
  --domain-key ib/fabric --domain fabric-a --tier-key feature.node.kubernetes.io/ib-switch-group < nodes.json
```

**No automatic expiry.** Missing, malformed or placeholder values such as
`unknown` produce no new hint. This does not withdraw an old one immediately:
[Topograph retains prior objects on empty generation](https://github.com/dsx-ai-factory/topograph/blob/612850f20d36c27eb7c5db5917846a59e961a2eb/pkg/engines/nfd/engine.go#L159-L172),
and reconciliation can stop. Treat stale or uncertain topology as unknown. Omit
`--tier-key` (keep the domain gate), reconcile obsolete inputs and verify label
removal. To disable, stop consuming the hint first, then remove the rule and
check that NFD withdrew the label.

[NFD rule syntax](https://github.com/kubernetes-sigs/node-feature-discovery/blob/v0.20.1/docs/usage/customization-guide.md#templating)
and [CRD schema](https://github.com/kubernetes-sigs/node-feature-discovery/blob/v0.20.1/deployment/base/nfd-crds/nfd-api-crds.yaml).
Offline contract checks from this directory: `python -B test_rule.py` (PyYAML).
