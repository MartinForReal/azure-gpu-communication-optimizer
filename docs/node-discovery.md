# Node selection and InfiniBand monitoring

**Optional source features, off by default.** Prefer nodes with a matching
Azure PCI inventory. Leave allocation to Kubernetes. A matching inventory
is not evidence of free ports, working RDMA, successful injection or bandwidth.

```text
Azure XML + guest PCI devices -> AGCO -> features.d/agco -> existing NFD -> affinity preferences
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

### Optional leaf group for peer Pods

To prefer peers attached to the same first switch on **each of eight rails**,
use `feature.node.kubernetes.io/agco-leaf-group` as the `topologyKey` of a
[preferred Pod affinity term](peer-placement.md) selecting those peers. Compare
values only for equality. Different groups need not be disjoint; a missing
label means unknown.
This is not proof of reachability, capacity, device allocation or performance.
Keep required eligibility rules separate. AGCO does not schedule Pods or create
claims.

Opt in per node by adding `leafSet` alongside `sku`, `fabric`, `expiresAt` and
`ports` in the **same** `--rail-inventory` file. No new mount, permissions or
daemon. This fragment extends the example above (one of eight entries shown
in each required map):

```json
{
  "leafSet": {
    "authority": "source-a7",
    "generation": "revision-b2",
    "observedAt": "2029-12-31T23:30:00Z",
    "gpuUUIDsByPCI": {"0008:00:00.0": "GPU-00000000-0000-4000-8000-000000000004"},
    "leavesByGUID": {"0123456789abcdef": "id-c3"}
  }
}
```

- The fabric operator is authoritative. Authenticate the source, verify the
  **current machine instance** and refresh after replacement or rewiring. Use
  the same authority, generation and ID scheme across peers. AGCO cannot
  establish provenance or observe the switches from PCI or adapter order.
- `gpuUUIDsByPCI` must bind **all eight** canonical guest GPU PCI addresses to
  their current GPU UUIDs, as observed in the guest `--pci-map` without rail
  input. Use `GPU-` followed by 8-4-4-4-12 hex digits. IDs must be nonzero,
  distinct and match at each address, ignoring letter case. Replacing a GPU
  at the same address invalidates the old snapshot. Do not copy the example.
- Require a complete NDv5 match and one native InfiniBand port (port 1,
  `4: ACTIVE`) on each single-port HCA. Map exactly the eight local nonzero
  GUIDs to either eight distinct leaf IDs or **one verified shared leaf**.
  In both layouts supply all eight rail IDs and all eight attachments. Do
  not copy a single observation to the other ports. Partially shared layouts
  get no hint. The separate [four-worker comparison](rail-comparison.md#compare-worker-placement)
  still needs distinct leaves per rail. Use unique, case-sensitive JSON keys
  throughout the opted-in file. Missing, extra, duplicate or null
  fields are invalid. Rail-only files still accept legacy key casing; spelling
  `leafSet` differently or setting it to null is **not** an opt-out.
- Use opaque authority, generation and leaf IDs: 1–128 ASCII letters, digits,
  dots, underscores or hyphens, starting with a letter or digit. The existing
  fabric and rail syntax still applies. No `unknown`, `none` or `null` in any
  of these IDs (case-insensitive). Require `observedAt <= now < expiresAt` and
  at most 24 hours from observation to expiry. Use RFC 3339 with `T` and either
  `Z` or a numeric offset, and at most nine fractional digits.

`--pci-map` adds only `leafGroup` to the rail report. NFD gets the identical
32 lowercase hex digits: a versioned SHA-256 prefix over SKU, XML digest,
fabric, authority, generation and sorted (rail, leaf) pairs. Local PCI wiring,
adapter names, GPU UUIDs, GUIDs, input order and timestamps do not affect it.
Neither output adds raw leaves, authority or generation. **Protect the input and the
diagnostic report.** Labels reveal group membership and hashes of predictable
IDs can be guessed. Use non-identifying, hard-to-guess tokens and review who
can read labels before enabling this.

For a matched port reporting `1: DOWN`, `--pci-map` reports `ineligible` on
stderr. A missing or unverified port, unknown state or multiple ports report
`unknown` instead. Both fail without a partial report. On the next refresh,
invalid evidence withdraws operator hints but keeps independently verified local
facts. Correcting the evidence restores the hints without a restart.
The feature file expires at the earlier of three minutes or `expiresAt`;
allow for NFD reconciliation. Omit `leafSet` to keep
rail-only reporting, including before rollback to an agent that rejects the
new field. To exercise the CLI and daemon without hardware, run
`python3 -B test/verify-leaf-group.py bin/agent` on Linux. Add `--export PATH`
to save one short-lived synthetic feature file for a separate reader test.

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
