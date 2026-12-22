# Does the GPU next to the NIC help?

**Keep both IB ports fixed and change the GPU at one end.** Use two
existing NDv5 workers, two exclusive GPU and InfiniBand (IB) pairs per
worker, and **one active GPU and port per worker at a time**. This opt-in
test changes the benchmark child, not a running application or the scheduler.
For two participating GPU ranks on each worker, see the separate
[send relay trial](pxn-trial.md).

```text
                     Focus worker              Peer worker
                  GPU     IB port             IB port    GPU
Rail 0  control     B ---- 0 =================== 0 ---- A
        candidate   A ---- 0 =================== 0 ---- A

Rail 1  candidate   B ---- 1 =================== 1 ---- B
        control     A ---- 1 =================== 1 ---- B
                    ^                            ^
            Only this GPU changes       Peer fixed within each pair
```

Letters mean **local** GPU roles: A is paired with the port on rail 0,
B with the port on rail 1. These are not hardware ordinals. Either worker's
port names and CUDA order can differ. Both GPUs on a worker must belong to
one CPU group in the pinned XML. A pair means a shared reference bridge,
not an observed physical PCI root.

Both contrasts matter. A GPU-specific issue could make one comparison look
good and the reverse comparison look bad. Comparing only rail 0 against
rail 1 also changes the network path. This is neither a concurrent multi-rail
test nor a [node placement experiment](nccl-trial.md#compare-six-worker-pairs).

## Rehearse without a cluster

Use Linux, Python 3.10+ and a [fresh agent](../README.md#build-and-inspect):

```sh
python3 -B test/verify-pairing.py bin/agent
python3 -B test/verify-pairing.py bin/agent --example
```

The first command runs four synthetic captures through the real commands.
One rail gets faster and the other slower **by construction**. The second
prints the input shape only. Never use that data to authorize a run.
The separate [native CPU model](../VALIDATION.md#native-nccl-path-model)
checks whether changing the GPU can affect NCCL's path decision.

## 1. Prepare two workers

Follow the [NCCL trial prerequisites](nccl-trial.md#prepare-an-existing-worker-pool)
and first verify a correct two-worker IB baseline. Use the same H100 or H200
SKU, image, driver, NCCL 2.32.7, pinned MPI `all_reduce_perf` 2.22.0, CPU
binding and background load. Keep the reference XML on **both** workers in
**all four runs**. Keep one worker Pod per host throughout the block.

- Give each Pod two exclusive full GPUs and their two unique local HCAs.
  Verify the same two rails and corresponding leaves on the peer. Check
  all four links have the same active rate. Without a trusted operator map,
  run the [XML comparison](nccl-trial.md#1-establish-the-baseline) instead.
- Keep the same CUDA view. **Do not set or rewrite** `CUDA_VISIBLE_DEVICES`
  between runs. Use one MPI process per worker for this experiment. The
  [device report](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/util.cu#L774-L815)
  and [benchmark](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/common.cu#L1594-L1611)
  both honor a process-local `NCCL_TESTS_DEVICE`. It is a CUDA ordinal, not
  an MPI rank, NVML index or HCA number. The wrapper supplies it only to the
  benchmark. The other GPU is not a second local rank for an [NVLink proxy](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/graph/paths.cc#L825-L855).
- [Stage the native probe](worker-access.md#1-build-and-stage-the-tools)
  alongside the existing benchmark kit. This experiment uses the probe
  directly, **not** `agco-access --grant` or a split-Pod assignment. The
  worker script checks both GPU ordinals, UUIDs, PCI addresses and verbs
  ports before it selects one GPU. Neither the probe nor `check` sends IB traffic.

## 2. Run the four combinations

Randomize the order in advance. For each run, use a different attempt ID
and fresh [two-worker comparison input](rail-comparison.md#input-contract).
Refresh both workers' observations and grants after the preceding run finishes.
Keep the same `requiredRails` order, grants, inventory generation and placement.
For each grant, include `authority`, `fabric`, `generation`, `podUID`,
`peerPodUIDs` in peer order, and the [native transport attestations](rail-comparison.md#compare-rail-identity-without-changing-ports).
Require the untouched default `crossNic: 2` and `crossNicUnset: true`.
Order `gpuPCI` and `gpuUUIDs` by actual visible CUDA ordinal. The NIC lists
need not follow GPU order. Keep both complete pairs granted even when idle.

Add this field to the operator input. Use the live focus Pod UID and the
chosen rail's name from `requiredRails`. Keep the focus Pod fixed.

```json
{"pairing": {"focusPodUID": "pod-worker-1", "rail": "r0"}}
```

On the trusted operator side, set `arm` to `control` or `candidate`. Generate
**one launch ID per attempt** from the frozen input. Give that value to the
launcher, not a different value to each worker. The two fingerprints bind
both exact plans, including the common inventory, active rail and arm. They
detect mixed files; they do not authorize a job or authenticate an operator.

Earlier experimental captures (for example, `be10d5d`) have no `launchId`.
Inspect those with the revision that produced them. Do not add an ID after
the run: only a new launch can establish that both ranks checked the same ID.

```bash
set -euo pipefail
umask 077
launch_id=$(python3 -B scripts/compare-rails.py --fixed-port-pairing --launch-id "$arm" < "$cohort")
```

Now export one plan **per worker** using that same input and arm. Set
`attempt`, `instance` and `uid` independently from the current job. Use a
new private directory for each target. Stop if either plan is withheld.

```bash
AGCO_TRIAL_WORKLOAD="$attempt" AGCO_TRIAL_INSTANCE="$instance" AGCO_TRIAL_POD_UID="$uid" \
  python3 -B scripts/compare-rails.py --fixed-port-pairing --worker-plan "$arm" \
  < "$cohort" > "$private/plan.json"
```

On exit 1 there is no plan or ID on stdout. The JSON diagnostic on stderr
distinguishes `ineligible` (for example, a down port), `different` (leaves do
not match) and `unknown` (such as stale evidence). Exit 2 is invalid input.

Use the job's existing private input channel to deliver each plan to just
its worker after startup. Use a new directory on each worker for every
attempt, with `plan.json` and the independent [identity files](nccl-trial.md#keep-identity-and-captures-private)
under `id/`. The same path must resolve to different files in the two Pods.
Allow for propagation time. Never extend the expiry or reuse a previous
attempt's input. Do not restart the Pods to deliver each new plan.

On the launcher, use your existing two-worker hostfile with one slot per host.
Set `out` to a fresh path on each worker. Do not export a common GPU or HCA
selector. Use the same paths and the same hostfile order for each run.

```bash
set -euo pipefail
for action in check run; do
  mpirun --hostfile "$hosts" -np 2 --map-by ppr:1:node --bind-to none --timeout 120 \
    python3 -B /opt/agco/scripts/nccl-trial.py "$action" "pairing-$arm" \
    --launch-id "$launch_id" --plan "/run/trial/$attempt/plan.json" \
    --identity-dir "/run/trial/$attempt/id" --output "$out" \
    --access-probe /opt/agco-access/agco-access-probe \
    --agent /opt/agco/bin/agent --binary /opt/nccl_tests/build/all_reduce_perf
done
```

`check` verifies the common launch ID and opens devices but does not start a
collective. Wait for both checks to pass. `run` repeats the local checks and
starts the same validated AllReduce as the baseline. There is no distributed
lock: keep the launch ID and all inputs unchanged between steps, and abort
the job if either worker fails. Only the benchmark child gets
one [exact HCA port](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html#nccl-ib-hca)
and one verified CUDA ordinal. Only the focus control deliberately selects
the GPU from the **other** pair. Do not force GPUDirect RDMA (GDR), import
graphs or override the filter. Do not copy the control into a real job.

## 3. Read the whole block

Keep private directories `run-1` through `run-4` in time order. Each contains
the exact `cohort.json` used for that attempt, plus `left/` and `right/` with
one worker's `rank-*/` captures each. Directory order does not select the focus.

```sh
python3 -B scripts/nccl-trial.py pairing /private/pairing-block
```

The replay checks the original plans against both hosts at run time. Both
ports must stay fixed within an arm pair. The selected port must carry bytes
in both directions. The other visible ports must remain idle. Only the focus
control may have a nonlocal path or a non-GDR connector. Wrong results, changed
grants, mixed attempts, missing evidence or a failed run withhold **all**
comparisons. Diagnose one attempt with `inspect`; the intentional nonlocal
control should be diagnostic-only. Do not discard failures from the job ledger.

The setup digest compares each worker's inherited CPU mask, CUDA, NCCL,
OpenMP, NVIDIA and loader settings, configuration files, benchmark and probe
bytes across attempts. It does not identify the actual libraries the process
loaded or how it pinned threads later. Independently check the worker image,
driver, loaded builds, runtime affinity, isolation and equal offered load.

On exit 0, `runs` shows endpoint slots, GDR connector counts and isolated port
deltas. `rails` shows out-of-place times, bus bandwidth and connector changes
by rail. Negative `timeChangePct` means lower local time:
`100 × (localUs / nonlocalUs - 1)`. Report both rails, including ties and
regressions. A block is descriptive; it cannot prove causation, simultaneous
rail use or a production gain. Repeat on independent pairs, swap focus workers
between blocks, and measure [time to a correct result](performance-replay.md)
including checks, queueing and retries before recommending any policy.

To stop, omit this trial and retire the private plans. No driver, cluster or
application setting is changed by the planner. Remove test-only worker mounts
and the init container from future Pods if no longer needed.
