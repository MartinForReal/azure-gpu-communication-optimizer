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
overflowing counters are omitted, not zero. Discard reset intervals. Use
[controlled benchmarks](aks-infiniband-pilot.md) to test bandwidth; neither
port counters nor matching addresses prove an application's data path alone.
