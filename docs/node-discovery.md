# Node selection and InfiniBand monitoring

**Optional source features, off by default.** Prefer nodes with a matching
Azure PCI inventory. Leave allocation to Kubernetes. A matching inventory
is not evidence of free ports, working RDMA, successful injection or bandwidth.

```text
Azure XML + guest PCI devices -> AGCO -> features.d/agco -> existing NFD -> node affinity
                                |       (optional trusted rail map)
                                +-----> /metrics -> per-port rates
Driver ResourceSlices + workload claim -> scheduler -> device grant -> NCCL chooses paths
```

## Enable only what you need

Use the [source installation](user-guide.md) with a matching image. Add to
Helm values on a dedicated validation pool:

```yaml
ibMetrics: true
nfd:
  enabled: true
  railInventory: false
```

`ibMetrics` needs no Node Feature Discovery (NFD). For `nfd.enabled` first
confirm a single working NFD installation, the `local` feature and label
sources enabled, and the host directory `/etc/kubernetes/node-feature-discovery/features.d`
visible to the NFD worker. Check its label filters. A missing host directory
prevents Pod startup. This opt-in grants write access to the **whole** feature
directory; use only with trusted operators and one AGCO writer. Reserve `agco`
for this purpose. No Node write permission, token, new sidecar or NFD install.
The host equivalents are `--ib-metrics` and `--nfd-dir` with the absolute
path (a hardened systemd service also needs explicit directory write access).

The agent refreshes approximately once a minute and atomically replaces its
file. Only a complete supported inventory with one distinct native IB adapter
and port 1 per expected HCA qualifies. `--pci-map` shows `profileMatched` on
live inventory; offline profile data alone never qualifies. Link state is
separate. If devices disappear from host view after allocation, do not assume
hardware failure. Missing inventory withdraws the file. A clean exit removes
it. After a crash the file expires after at most three minutes; NFD must still
run discovery and reconcile labels. Use **preferences**, not security gates.

```sh
kubectl get nodes -L feature.node.kubernetes.io/agco-pci-profile,feature.node.kubernetes.io/agco-rail-profile
```

Under `feature.node.kubernetes.io/`, look for `agco-pci-profile=ndv5`,
`agco-topology-matched=true`, `agco-ib-port-count=8` and `agco-gpu-nic-pairs=8`.
NDv4 reports zero unique pairs because its bridges are shared. Example Pod spec:

```yaml
affinity:
  nodeAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:
    - weight: 50
      preference:
        matchExpressions:
        - key: feature.node.kubernetes.io/agco-pci-profile
          operator: In
          values: [ndv5]
```

Keep required SKU and fabric rules separate. Labels are not inputs to device
CEL. See [native DRA selectors](dra-scheduling.md) to select the NIC itself.

## Optional trusted rail inventory (NDv5)

Leave disabled unless the fabric operator can identify **every** port. The
agent does not discover physical switch wiring. `nfd.railInventory: true`
requires `nfd.enabled` and an existing trusted, read-only host mount from
`/etc/azure-gpu-topology/rails`. Supply `inventory.json` per node by atomic
replacement. Do not copy the same GUIDs to all machines. Example shape (one
entry shown; incomplete by design, replace the timestamp and all values):

```json
{
  "sku": "Standard_ND96isr_H100_v5",
  "fabric": "lab-a",
  "expiresAt": "2030-01-01T00:00:00Z",
  "ports": [
    {"pci":"0104:00:00.0", "guid":"0123456789abcdef", "rail":"r3"}
  ]
}
```

- Use a regular file up to 16 KiB with eight distinct canonical PCI addresses,
  eight distinct port GUIDs (16 lowercase hex digits from IB link-local GID 0),
  and eight distinct operator-provided rail IDs. Use lowercase alphanumeric
  tokens with internal hyphens (1–63 characters). Expiry must be in the future
  and at most 24 hours away. Use synchronized clocks. Protect input ownership:
  matching local identities validates the join, **not** the fabric source.
- Inspect on the node: `bin/agent --pci-map --sku Standard_ND96isr_H100_v5 --rail-inventory /etc/azure-gpu-topology/rails/inventory.json`.
  A rejected input fails this explicit check. The daemon logs the error and
  drops all external hints while retaining independently verified local facts.
- `agco-fabric-group` and `agco-rail-profile` are present only on a validated
  join. The latter is a 128-bit fingerprint of the XML digest, fabric and
  ordered PCI-to-rail map, excluding host-specific names and GUIDs. It means
  **same layout**, not same free ports or same leaf switch. The NFD deadline
  never exceeds the inventory deadline. The next refresh can renew just the
  local facts. No automatic NCCL rail pinning or driver changes.

## Observe the ports

Scrape the [existing metrics endpoint](operations.md) from trusted clients.
The endpoint exposes hardware details; restrict access. The cache refreshes
with node discovery, not each scrape. Use a multi-minute measurement window;
for short tests capture [before/after deltas](diagnostics.md) directly.

```promql
# Transmit link utilization (%), by target, PCI address, adapter and port
100 * 8 * rate(gpu_topology_ib_tx_bytes_total[5m]) / gpu_topology_ib_link_bps
```

Use `gpu_topology_ib_rx_bytes_total` separately for receive. Check
`gpu_topology_ib_active` and missing series. Counters are cumulative across
**all** users. Missing counters and unknown rates are not zero. Compare port
deltas on both nodes, not just the sum. Activity cannot prove a physical rail.

To roll back, remove affinity preferences and set all three switches to false.
Verify the next NFD reconciliation. Never remove other producers' files.
See [NFD local source](https://github.com/kubernetes-sigs/node-feature-discovery/blob/v0.20.1/source/local/local.go).
