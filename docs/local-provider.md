# Share GPU and InfiniBand topology on one node

**Use this when two drivers need the same answer to “which NIC is near this
GPU?”** For a one-time inspection use the [PCI map](topology-information-provider.md#map-one-node).
For scheduling without changing either driver, use an [exact DRA claim](dra-scheduling.md).
The provider is optional and requires a source build. It is not in v0.1.0.

```text
                     One supported Linux GPU node
  guest PCI + IB ports   pinned SKU profile    trusted rail file (optional)
           └─────────────────────┼──────────────────────┘
                          local provider
                   ┌─────────────┴──────────────┐
              topology.json                topology.sock
              atomic snapshot           GET /v1/topology or /metrics
                   └─────────────┬──────────────┘
                         trusted consumers
                 ┌───────────────┼───────────────┐
             DRA drivers    classic plugin    CNI integration
             report group    prefer NIC       check grant
```

**This is a local interface, not a cluster controller.** Use the optional
[DRANET profile webhook](dranet-webhook.md) to observe DRA allocations without
an SDK change. Installing the provider does not change any NVIDIA or network driver, configure
CNI, edit ResourceSlices, publish labels, inject XML or submit workloads.
Use [Kueue placement](fabric-placement.md) for groups of nodes. A local group
does not identify a switch or a rail.

## Try it without a GPU

On Linux, from the repository root with Go, Python 3 and curl:

```sh
CGO_ENABLED=0 go build -mod=readonly -trimpath -o bin/agent .
python3 test/verify-provider.py bin/agent
```

This starts the actual provider in a private temporary directory, supplies
synthetic sysfs and a rail file, checks the client and metrics, then stops it.
No NRI, Kubernetes context, device grant or network traffic is needed.

## Enable one provider per node

Choose **one** method. The provider needs read access to host sysfs and a
dedicated host-local directory. Do not share the writer directory with Pods
or expose this socket on the network.

- **Helm:** use the [source chart and matching image](user-guide.md) with
  `--set provider.enabled=true`. The extra container runs alongside the NRI
  agent on the same supported nodes. It gets read-only `/host-sys` and writable
  `/run/agco`, not the NRI socket, XML state or service-account token. The NRI
  readiness probe is independent. The chart creates no publisher by default.
- **Host process:** on a matching Linux VM, reserve a root-owned, non-shared
  parent directory (for example `install -d -m 0755 /run/agco` on a new host).
  Run `bin/agent --topology-provider --sku Standard_ND96isr_H100_v5` under
  the host supervisor. Set the actual SKU or omit it for Azure IMDS. The
  standalone process does not require the NRI agent.

The provider creates `/run/agco/provider` (0700) under the trusted parent.
Use `--provider-dir` to change it. It needs Linux procfs, advisory locks,
hard links and Unix sockets. Mount the **directory**, not the individual file,
read-only in trusted driver containers running with the same host UID.
Do not mount it into training containers. Treat captures as private inventory.

```sh
dir=/run/agco/provider
curl -fsS --unix-socket "$dir/topology.sock" http://localhost/v1/topology |
  jq '.devices["0008:00:00.0"], .devices["0104:00:00.0"]'
curl -fsS --unix-socket "$dir/topology.sock" http://localhost/metrics
```

Every 15 seconds the provider matches guest BDFs to the pinned profile.
`topology.json` and the socket expose the same `v1` snapshot, valid for at
most 45 seconds. Each reader must check `observedAt`, `expiresAt` and
`profileSHA256`. Incomplete inventory withdraws the file and both endpoints
return HTTP 503. A crash can leave a file behind: never extend its lifetime.
The socket does not fall back to that file. A down port is observable but
cannot be selected by the pairing helpers.

## Integrate a driver

Import `github.com/MartinForReal/azure-gpu-communication-optimizer/topology`
from the same source revision as the provider. The [Go interface](../topology/lookup.go)
uses no Kubernetes client. Fetch a new snapshot for each decision:

```go
s, err := topology.Fetch(ctx, "/run/agco/provider")
if err != nil { return err } // withdraw the old hint; do not reuse a cached pair
key, group, err := s.DRAAttribute(guestBDF, time.Now())
if err != nil { return err } // no attribute for an ambiguous or inactive pair
// Publish key and group as a string on this driver's own device only.
```

`topology.ReadFile(dir)` is an alternative for file consumers. Each lookup
checks freshness again. Callers own refresh, withdrawal and the decision to
wait or continue without the optimization.

- **DRA:** each owning driver supplies its own full PCI address. For example,
  GPU `0008:00:00.0` and NIC `0104:00:00.0` both return the string attribute
  `gpu-topology.aks.azure.com/localityGroup=ndv5-04`. Retain each original PCI
  attribute. Remove the extra attribute on expiry or failure: the Kubernetes
  API will not expire it for you. Use [one equality constraint per pair](dra-scheduling.md#let-the-scheduler-choose-free-pairs).
- **Classic plugin:** `s.PreferredNIC(gpuBDF, availableIDs, idToBDF, now)`
  returns the original available plugin ID, not an ordinal. Supply an already
  known GPU grant and the complete exclusive NIC inventory. If the plugin has
  no GPU context, skip the preference. Two independent allocations are not atomic.
- **Network setup:** `s.ValidateCNI(gpuBDF, nicBDF, now)` checks the actual
  grant before setup. On mismatch it returns an error, never a replacement.
  This is a library hook, not a new CNI binary.

All three require a unique GPU and NIC under one profile bridge and a single
active IB port. NDv4 bridges are ambiguous. Do not use for MIG or shared grants.

## Compare allocation with the observed path

For one exclusive pair on this host, resolve the allocation to guest PCI
addresses. Supply the **observed** adapter and port from the same worker's
runtime logs. Do not assume the NCCL network index equals the adapter suffix.

```sh
echo '{"gpuPCI":"0008:00:00.0","nicPCI":"0104:00:00.0","observedPort":"mlx5_ib3:1"}' |
  bin/agent --check-path
```

`allocation` compares the assigned NIC with the expected NIC. `runtime`
compares the observed port with the assigned NIC. Both can be `matched` or
`mismatch`; omit `observedPort` for `unknown` runtime. A down or ambiguous
pair yields `allocation: unknown` with a reason, without suppressing the port
comparison. A mismatch is a report, not a process failure. Missing or expired
topology is an error. The command
does not read Kubernetes or parse logs for you.

`assignedPorts` includes cumulative `txBytes` and `rxBytes` when available.
The socket exposes `agco_ib_port_tx_bytes_total` and `agco_ib_port_rx_bytes_total`
with group, adapter, port and rail labels. Use a trusted local collector and
compute `rate(agco_ib_port_tx_bytes_total[5m])` per series before summing.
Unknown is not zero. The counters cover **all** users of that port, not a
particular Pod or proof of GPUDirect. Renamed adapters outside numeric `mlx5_`,
`mlx5_ib` and `ib` names use a PCI-based label when unambiguous. Within one
verified fabric, aggregate known rails separately from unknown ports:

```promql
sum by (rail) (rate(agco_ib_port_tx_bytes_total{rail!=""}[5m]))
```

## Supply switch and rail evidence

Only use a trusted inventory source. Set `--rail-file=/etc/agco/rails.json`
on the host, or also set `provider.railInventory=true` in Helm to mount that
host directory read-only. Kubelet can create an empty directory. Replace
the file atomically. This
synthetic example is deliberately expired; use current UTC timestamps and
the observed IB **port** GUID, not a node GUID.

```json
{
  "observedAt": "2026-01-01T00:00:00Z",
  "expiresAt": "2026-01-01T00:05:00Z",
  "ports": [{"bdf":"0104:00:00.0", "guid":"0123456789abcdef",
             "railID":"rail-a", "switchID":"leaf-01"}]
}
```

The limit is 64 KiB, 1–256 entries and one hour of validity. Each entry must
match a unique active GUID and BDF. Use short identifiers such as `rail-a`
or `r1` and `leaf-01`; see [accepted formats](../traffic.go). One invalid
entry rejects all rail hints. Basic mapping and counters continue without
them. Hints must remain valid for the full snapshot lifetime; refresh them
before fewer than 45 seconds remain. No rail is inferred
from a PCI group, adapter name or guest NUMA number.

**Rollback:** stop consuming hints and remove driver-published attributes
first. Disable both Helm options or stop the standalone provider. A clean
shutdown retires its file and socket. No driver restart or Pod eviction is
performed by AGCO.
