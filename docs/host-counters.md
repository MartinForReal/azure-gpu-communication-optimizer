# The Pod can open IB. Can it measure traffic?

**Use the worker's counters when possible.** If the Pod can identify its
InfiniBand (IB) ports but **both counter files are absent on every port**, an
authorized operator can measure the same ports on the two Linux VMs. Here
**host** means the AKS node (the Linux guest), not the physical server. Do
not change the image, grant privileges or expose the host filesystem to the
Pod. This is a source-only trial, not an installed service.

```text
                         GPU workers A and B
                         ┌──────────────────┐
Operator, VM A   before ─┤ ranks on A        ├─ after
Operator, VM B   before ─┤ ranks on B        ├─ after
                         └──────────────────┘
       both reads finish   one checked run   both reads start
                    └── private offline comparison ──┘
```

## 1. Choose one counter source

Use the [rank preflight](nccl-trial.md#check-the-environment-that-reaches-each-rank)
with `--check-ports` on each worker. Check the actual rank, not an init
container or an interactive shell.

- **Readable, including zero:** keep `--check-ports`. You do not need a host sample.
- **Both files absent on both workers:** use the procedure below only if the
  operator can see the full, active NDv5 inventory on each VM. Use isolated
  workers with [dedicated IB devices](operations.md#dedicated-ib-on-multi-nic-nodes).
  Verify the allocation, permission to measure and isolation independently.
- **Partial readings, failed reads, changed addresses, missing identities or
  no authorized host view:** stop. Do not substitute zeros, Ethernet statistics or a
  different device. A failed measurement does not imply a failed transfer.

Why this can happen: Linux can create a [compatibility view](https://github.com/torvalds/linux/blob/v6.18/drivers/infiniband/core/device.c#L956-L1006)
in a network namespace. The [port counter group](https://github.com/torvalds/linux/blob/v6.18/drivers/infiniband/core/sysfs.c#L1190-L1247)
is registered only on the full device with the required driver support.
This is about visibility, not shared allocation. Check your kernel and driver.

## 2. Bracket one attempt

This works for **two** matching NDv5 workers in [guarded XML trials](nccl-trial.md#1-establish-the-baseline)
and [peer matrices](peer-matrix.md). Keep the same counter source for both
arms. Use synchronized clocks. Run `check` first. For `check` and `run`,
replace `--check-ports` with `--host-counters` and keep `--expect-xml`.
The worker reader must report `countersAbsent: true` for each monitored port.
It sets this only when opening **both** files returns “not found”. Permission
errors, bad numbers, overflows and older snapshots with omitted fields do not
qualify (`unverified_counter_absence`). Any readable value, even zero, blocks
substitution (`mixed_counter_sources`). The worker never starts a host process.

On **each VM**, in an existing trusted operator context, use the same source
revision and the [independently verified identity](nccl-trial.md#keep-identity-and-captures-private)
of **its** target Pod. The sample command reads the local VM, not a named
remote host. Keep its output outside the worker. Supply a fresh, private
directory for each VM and attempt. This example is for worker A; use `B`
and the corresponding identity on the other VM.

```sh
set -eu
umask 077
label=A
out=/private/attempt-1
sample() {
  python3 -B scripts/nccl-trial.py sample "$1" --agent ./bin/agent \
    --sku Standard_ND96isr_H100_v5 --identity-dir /private/current-target \
    --output "$out/$label-$1.json"
}
sample before
```

1. Wait for **both** `before` commands to finish. Only then start the
   launcher's `run` phase on both workers. Keep the timeout.
2. Wait for **all** ranks to exit. Run `sample after` in each operator
   context. Each read must finish within 15 seconds. The full interval from
   first sample start to last sample end cannot exceed three minutes.
3. Keep the two worker captures separate. Collect exactly four fresh sample
   files in a private directory for this arm, for example `A-before.json`,
   `B-before.json`, `A-after.json`, `B-after.json`. Names do not establish
   identity. Files contain private machine and device data. Never publish
   them. Repeat with a new attempt ID for the other arm.

## 3. Check both ends offline

Example for a rotated control and matched candidate:

```sh
python3 -B scripts/nccl-trial.py inspect /private/rotated/A /private/rotated/B \
  --host-counters /private/rotated/samples
python3 -B scripts/nccl-trial.py inspect /private/matched/A /private/matched/B \
  --host-counters /private/matched/samples
python3 -B scripts/nccl-trial.py pair --peers \
  --control /private/rotated/A /private/rotated/B \
  --candidate /private/matched/A /private/matched/B \
  --host-counters /private/rotated/samples /private/matched/samples
```

For XML A/B, omit `--peers`. For explicit versus native delivery of the same
XML use `--delivery`. Pass sample directories in control, candidate order,
even when you ran the candidate first. Use `counterSource: host` and
`counterWindowSeconds` to distinguish these wider intervals from worker
measurements. Do not divide a whole-VM byte delta by the benchmark time.

Replay matches attempt, machine incarnation, Pod UID, SKU, GPU PCI and UUID,
IB PCI, adapter, port, GUID and rate. It requires the outer samples to cover
all rank sampling, stable endpoints, nondecreasing counters and nonoverlapping
arms. An unexplained active port withholds comparison even if invisible to
the Pod. Trust the collection process separately: files cannot prove their
author, continuous ownership, an undetected reset or which process sent a
byte. No switch or rail identity comes from this measurement.

**Rollback:** omit the host option and samples for new runs. Old captures
cannot be upgraded by supplying host files. Stop rather than changing the
worker's access policy if neither measurement path is available.
