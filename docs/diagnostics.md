# Did the worker get the wrong NIC or use the wrong port?

**Check the assignment before changing NCCL settings.** Compare one exclusive
GPU and InfiniBand (IB) adapter on the same VM. For a multi-rail run, check
each relevant rank and port. Multiple ports in use can be intentional.

```text
Azure XML:   GPU 0008 -> expected NIC 0104
                               | compare allocation
Driver:                  assigned NIC 0104 -> mlx5_ib3:1
                                                   | compare runtime
NCCL log:                                 observed mlx5_ib3:1
```

## Why correct PCI addresses can still give a poor NCCL path

```text
NDv5 guest NUMA 0: GPU 0008 and NICs 0101, 0102, 0103, 0104 all qualify
Azure XML group 04: GPU 0008 ---- synthetic grouping ---- NIC 0104
```

The guest addresses identify endpoints. The guest CPU/memory domain need not
be wrong: it is simply too coarse to distinguish these four NICs. Never
publish the synthetic `ffff:ff:04.0` bridge as a real PCI root. A topology dump
after XML injection shows NCCL's model, not independent evidence of host wiring.

In the [two-node H200 trial](hardware-validation-ndv5-h200.md), the no-XML
baseline classified same-NUMA paths as PHB (via a host bridge). In NCCL
2.30.4 the [GDR check](https://github.com/NVIDIA/nccl/blob/v2.30.4-1/src/graph/paths.cc#L480-L504)
compares modeled path distance to a cutoff, in addition to checking capabilities.
A PHB path can fail even with an active IB connection. The same test with XML
reported 512/512 GDRDMA channels instead of zero. This does not diagnose a
scheduler failure or promise the same gain from changing affinity.

**Several ports are not necessarily several independent rails.** The built-in
[IB transport](https://github.com/NVIDIA/nccl/blob/v2.30.4-1/src/transport/net_ib/init.cc#L280-L330)
enumerates eligible verbs devices and ports. NCCL builds a graph, then picks
[network endpoints per channel](https://github.com/NVIDIA/nccl/blob/v2.30.4-1/src/graph/search.cc#L1334-L1350).
In that version the [non-crossing check](https://github.com/NVIDIA/nccl/blob/v2.30.4-1/src/graph/search.cc#L563-L575)
uses local adapter/port identity in the ordinary case, not a switch map.
Newer [NCCL 2.32 rail and plane syntax](https://docs.nvidia.com/deeplearning/nccl/archives/nccl_2323/user-guide/docs/env.html#nccl-ib-hca)
is version-specific. Do not infer rail IDs from adapter suffixes.

AGCO delivers the XML, not a global tuning preset. Start with default
`NCCL_CROSS_NIC=2`, compare `0` on symmetric nodes and test exact HCA lists
only with confirmed allocations. Never force a higher GDR threshold to hide a
bad graph. Keep QP count, affinity and PCI relaxed ordering separate experiments.
Use [port metrics and optional node preferences](node-discovery.md) to verify.

## 1. Identify the devices

Use a [Linux source build](../README.md#build-and-inspect), not v0.1.0.
These commands do not start the NRI plugin, write files or read the cluster.
Set the actual VM size explicitly. Run the second command on that VM.

```sh
SKU=Standard_ND96isr_H100_v5
bin/agent --sku "$SKU" --pci-map --profile  # reference only
bin/agent --sku "$SKU" --pci-map            # guest devices + reference groups
```

`devices` is keyed by guest PCI domain:bus:device.function. A group describes
one bridge in the reference, not a physical PCI root, IB switch or rail.
`numa` is the guest view; `profileNUMA` is the XML view. Neither number is
used to pair devices. Partial guest inventory is not runtime readiness.

## 2. Compare a real grant with a real observation

Resolve [the allocated device IDs](user-guide.md#inspect-gpu-and-ib-device-identity)
to guest PCI addresses. Read the adapter and port independently from the
worker's NCCL transport logs. Resolve container names to the same host names
first. Omit `observedPort` when uncertain. Replace these sample values:

```sh
echo '{"gpuPCI":"0008:00:00.0","nicPCI":"0104:00:00.0","observedPort":"mlx5_ib3:1"}' |
  bin/agent --sku "$SKU" --check-path
```

- `allocation: mismatch`: the grant differs from the unique reference pair.
  Check the [request and driver inventory](dra-scheduling.md) before tuning NCCL.
- `runtime: mismatch`: the supplied port does not belong to the assigned NIC.
  Check namespace renaming, NCCL transport selection and user overrides. A
  runtime match checks port identity, not link health or exclusive use.
- `unknown`: do not infer success. For example, NDv4 has ambiguous pairs,
  a port may be down, or the observation may be absent. Invalid or invisible
  assigned devices cause an error. Read both verdicts, not just the exit code.

## 3. Check traffic separately

Compare `txBytes` and `rxBytes` on the same port before and after an isolated
run. These cumulative counters cover **all users of that port**. Missing or
overflowing counters are omitted, not zero. Only `countersAbsent: true`
identifies two missing counter files; omitted bytes alone can mean a failed
read. See [operator sampling](host-counters.md) for the limited fallback.
Discard reset intervals. Use
[controlled benchmarks](aks-infiniband-pilot.md) to test bandwidth; neither
port counters nor matching addresses prove an application's data path alone.
