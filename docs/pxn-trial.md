# Can a peer GPU help send through one NIC?

**A GPU with a better PCIe path to the NIC can act as a send proxy.** NCCL
calls this PXN. Both GPUs participate in the same communicator. The network
hop still uses InfiniBand (IB). There is no matching receive proxy at this pin.

```text
Worker 0                                     Worker 1
GPU B -- NVLink --> GPU A -- PCIe --> NIC === IB === NIC --> GPU C
sender              send proxy                              receiver
```

The [native CPU model](../VALIDATION.md#native-nccl-path-model) changed the
proxy without changing ring endpoints. That does not establish live traffic
or speed. Do not restrict a production job to reproduce this test.

## 1. Read existing evidence first

Use `python3 -B scripts/nccl-trial.py inspect left right` on a private
[capture](nccl-trial.md#3-inspect-the-evidence-offline). Example:

```text
Sender rank 1    1[6] -> 3[6] [send]    via NET/IB/0(0)/GDRDMA
Remote rank 3    1[6] -> 3[6] [receive] via NET/IB/0/GDRDMA/flush=None
```

The number in parentheses is the **send proxy rank**, here rank 0. `/0`
before it is the local NET device index, not necessarily HCA 0. The sender
passes the index unchanged to the proxy. Both processes must resolve it to
the same port. The receiver uses its own index. The brackets hold NVML
indexes and can repeat on different hosts. See [send and receive setup](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/net.cc#L296-L399)
and [NET device selection](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/search.cc#L1573-L1653).

`relaySetups` joins the sender, distinct same-worker proxy, corresponding
profile port and matching receive connector. `[]` means no native IB proxy
record. `null` means the observed records were not fully resolved. Read
the two GDR flags separately. `txActive` and `rxActive` describe changes
on the **ports**, not bytes on a channel. A relay retains `proxy_path` and
never qualifies for the direct `railTraffic` summary.

## 2. Compare disabled and default behavior

Use the [fixed-port tools](pairing-trial.md#1-prepare-two-workers) on two
isolated, approved NDv5 workers. Use two exclusive GPU ranks per worker and
**one eligible port**. Unlike the GPU crossover, both GPUs stay fixed. Verify
peer access independently instead of assuming it from CPU or NUMA labels.

- **One assigned NIC per worker:** declare one required rail. The granted
  port must be paired to exactly one of the two GPUs on each worker. Both
  ranks must be able to open it. Do not request or invent a spare NIC.
- **Two assigned NICs per worker:** verify both complete pairs and both rails.
  Select one of those rails for both runs. Leave the other granted but idle.
  Never narrow an existing two-rail request to hide an incomplete grant.

Follow the [operator and launcher procedure](pairing-trial.md#2-run-the-four-combinations)
with these changes:

1. Make two runs, `control` and `candidate`, in randomized order. Hold the
   same `pairing.focusPodUID` and `pairing.rail` across both attempts. The
   focus UID orders plans; the policy applies to both workers. Refresh the
   whole cohort, identities and launch ID for each run.
2. Verify CUDA peer access between the two GPUs and check the NVLink
   topology separately. Set `grant.cudaPeerAccessVerified: true` and
   `grant.nccl.pxnUnset: true` on both workers only after checking them.
   Leave PXN, P2P, GDR and graph overrides unset. Use `inspect` only when
   the operator cannot establish the grant or the rail and leaf evidence.
3. For the launch ID and both private plans, use `--test-pxn` **instead of**
   `--fixed-port-pairing`. Use two slots on each host and **four** MPI
   processes. Replace `pairing-$arm` with `pxn-$arm` in both `check` and `run`.
   Keep the same exact port, GPU visibility and rank order throughout.

For the one-port input run `python3 -B test/verify-pxn.py bin/agent --example --single-port`.
Omit `--single-port` for the two-grant example.
The example is synthetic; never use it for real grants. The changes to the
[full commands](pairing-trial.md#2-run-the-four-combinations) are:

```text
Operator  compare-rails.py --test-pxn --launch-id control
          compare-rails.py --test-pxn --worker-plan control   once per target
Launcher  mpirun -np 4 --map-by ppr:2:node ... check pxn-control ...
          mpirun -np 4 --map-by ppr:2:node ... run   pxn-control ...
Repeat    use candidate instead of control, with fresh inputs
```

Each rank checks its own GPU ordinal and the **same selected NIC**. Wait for
all four checks before launching. Only the control benchmark child gets
`NCCL_PXN_DISABLE=1`. The candidate leaves it unset. `NCCL_P2P_PXN_LEVEL`
alone is not the [same control](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html#nccl-pxn-disable).
To stop, omit the trial and retire its private inputs. No agent setting changes.

## Optional NVLink payload counters

Skip this step unless both workers support GPU-wide NVML payload counters
under the normal job identity. Never raise privileges or reset counters.
On a Linux builder with the CUDA 12.8 NVML development files, run
`sh scripts/build-nvlink-reader.sh bin/nvlink`. Stage the trusted
`agco-nvlink` executable and license, not the build stub. The reader uses
the worker's real `libnvidia-ml.so.1`. No reader is needed by default.

- Verify counter support, isolation and a continuous counter lifetime on all
  four GPUs. Add `grant.nvlinkCountersVerified: true` to both grants in both
  attempts. Pass `--nvlink-reader /opt/agco/bin/agco-nvlink` to both worker
  commands if installed there.
- Each reader checks the full GPU UUID and PCI address. It reads [NVML
  aggregate fields](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlFieldValueEnums.html)
  138/139 with scope `UINT_MAX` and checks [each field result](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlFieldValueQueries.html).
  Missing, stale, decreasing or partial values withhold the instrumented
  comparison, including a decrease **between** attempts. A valid zero stays
  zero. Start a fresh uninstrumented block
  if unsupported. Discard suspected resets even if the new value is higher.
- `nvlinkActivity` reports separate TX and RX payload deltas in **KiB**
  for each GPU. Intervals are in microseconds. They include startup and
  validation, and cover all links and users of the GPU. Do not sum both ends
  or attribute changes to a specific peer, relay, channel or rail.

## 3. Read the result

Keep `run-1` and `run-2` in time order. Each contains the exact operator
`cohort.json`, `left/` and `right/` with two rank directories each. Run:

```sh
python3 -B scripts/nccl-trial.py pxn /private/pxn-block
```

Exit 0 describes a matched setup change: in each direction, a send proxy
with GDR setup replaced a nonlocal, non-GDR send on the same connector.
Both arms need matching receive setup (including GDR mapping and flush
mode), local P2P evidence, correct results
and isolated IB counters. Each arm alone can be diagnostic-only. Use `pxn`,
not `pair`, to compare them.

Read IB bytes once per worker. `timeChangePct` compares out-of-place time:
`100 × (defaultUs / disabledUs - 1)`. Negative is faster. A missing transition,
changed endpoints, active spare port or failed result withholds timing.
Diagnose each run and retain failures. Repeat at equal load and compare
[submission through correct result](performance-replay.md).
