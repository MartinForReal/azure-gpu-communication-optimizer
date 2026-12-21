# Run the access check without rebuilding the training image

**The launcher runs a short check in each worker. The init container only
copies the tools.** This optional source kit is for the [split-Pod
trial](pod-groups.md). The released AGCO node agent [mounts the topology
XML](../injector.go) with `noexec`. It does not mount or run a checker.

```text
Trusted operator                One worker Pod
----------------                ------------------------------------------
Check all roles                 Init: install two files in an emptyDir
       |                              |  read-only mount in worker
       |                              v
One short-lived file per Pod -> Launcher: run agco-access once per local rank
                                      |  one status per rank
                                Job owner: check all workers, then benchmark
```

This requires a change to the **worker Pod template and launcher**, not the
training image. Create new trial Pods; the kit does not update running Pods.
The checker does not need Python, a shell, Kubernetes credentials, host mounts
or the NRI socket in the worker. It does need a compatible Linux x86-64 user
space, the NVIDIA driver library, libibverbs and the adapter's provider. An
init container cannot supply working drivers or the training process's device
permissions. Test with the worker's normal UID, groups and CUDA environment.

## 1. Build and stage the tools

From this checkout on Linux x86-64 with Go 1.25+, GCC, binutils, libibverbs
development files and CUDA development headers with driver stubs (tested with
12.9), set `CUDA_HOME` to the toolkit root. Use a fresh directory:

```sh
sh scripts/build-worker-access.sh bin/access-payload
docker build --network=none -f worker/Dockerfile -t agco-access-stager:trial bin/access-payload
```

Use only those three payload files as build context. The [init image](../worker/Dockerfile)
contains a static checker, a small native probe and the license, not the node
agent, a training program or drivers. `libcuda.so.1` and `libibverbs.so.1`
resolve in the worker. Do not ship link-time stubs. Build against a compatible
libc and provider stack. Verify provenance and the emitted checksums.

Merge [the Pod spec fragment](../examples/worker-access.json) into each GPU
worker template, not into the launcher or a Service. Replace the placeholder
with your trusted init image digest. Preserve existing worker settings,
device requests, volumes, init containers and required identity policy. The
fragment **does not replace the worker command**. The example does not need
a service-account token. Do not remove a token an existing application needs.

- Reserve `/opt/agco-access`. Only the staging init mounts the `emptyDir`
  writable at `/out`. Use an approved Pod `fsGroup` if needed to let UID
  65532 write there. The worker mounts it read-only. No mount in sidecars.
- Check that the worker can execute files on this volume. If policy disallows
  execution, skip the experiment or supply a reviewed image with the tools
  already installed. Do not relax the policy.
- The [init container](https://kubernetes.io/docs/concepts/workloads/pods/init-containers/)
  runs before the worker. It has no assigned rank and **does not probe the GPU**.
  A failed init prevents startup; use this only on a trial template. A
  [postStart hook](https://kubernetes.io/docs/concepts/containers/container-lifecycle-hooks/)
  can race the application. NRI must not block container creation on peer checks.

## 2. Deliver a private assignment separately

On the trusted operator side prepare the [split-Pod request](pod-groups.md#check-a-split-allocation-offline)
after scheduling. Use a fresh snapshot for all roles. The GPU PCI list is the
intended **local rank order**, not a sorted device list. For each target Pod,
set `AGCO_TRIAL_WORKLOAD`, `AGCO_TRIAL_INSTANCE` and `AGCO_TRIAL_POD_UID` to
the current attempt, machine incarnation and Pod UID. Then run:

```sh
umask 077
python3 -B scripts/check-pod-groups.py --access-file /private/this-pod/access.json < /private/layout.json
```

Create the private parent directory first. The command requires a new path on
a local Linux filesystem supporting hard links. It writes a mode-0600 file only
after the entire layout passes and exactly one target matches. Existing files
are never overwritten. Stop on a nonzero exit; never distribute an old file.
The normal report on stdout contains no device identities. Without the option
the command still writes only that report.

The file contains **only** this worker's identity, ordered GPU and NIC pairs,
reference digest and validity times. It contains no peer, leaf or fabric map.
Deliver its exact bytes to that worker, for example as `/run/assignment/access.json`
through an existing private job input channel. The job owner supplies the
channel. A per-Pod read-only Secret volume is one option when you control the
template and can provide a separate Secret for each Pod. The fragment does
not create a Secret or mount this input for you. Do not use a shared
grant for all replicas, place grants in the image or log their contents.
Do not make the producer depend on a worker waiting for that same input.

Use the worker's **independent** identity, not values read from the grant. The
fragment supplies `AGCO_TRIAL_POD_UID` from `metadata.uid`. Provide the other
two variables through your launcher. Check SSH forwarding per worker. A node
name or rank is not a machine incarnation. Identity checks detect stale or
mixed files, not forgery. Only accept inputs from a trusted source.

Keep clocks synchronized. The file expires at the earliest validated inventory
or grant deadline across the whole group, at most three minutes. Avoid slow
image pulls in this interval. For long-running workers stage the binaries
once and deliver fresh input just before the check. Revalidate on restart,
replacement, reallocation or changed ranks. A same-Pod container restart
can retain both the Pod UID and the volume; change the attempt identifier.

## 3. Invoke inside the worker

Run this argv once per local rank after the launcher sets GPU visibility,
**before** the timed job. There is no automatic execution or entrypoint change.

```sh
/opt/agco-access/agco-access --grant /run/assignment/access.json
```

With an existing Open MPI launcher, use that executable and its arguments in
place of the benchmark for a separate check step. Keep the same hostfile,
placement, GPU order and rank count. Example for two Pods in one role on
different nodes, two GPUs each. Run it from the launcher, not the init:

```sh
mpirun --hostfile "$hosts" -np 4 --map-by ppr:2:node --bind-to none --timeout 60 \
  /opt/agco-access/agco-access --grant /run/assignment/access.json || exit 1
```

The same input path must resolve to **different files in the two Pods**.
Never use launcher-wide exports for the instance or Pod UID. The checker
accepts [Open MPI](https://docs.open-mpi.org/en/main/tuning-apps/environment-var.html)
`OMPI_COMM_WORLD_LOCAL_RANK` and `OMPI_COMM_WORLD_LOCAL_SIZE`, or
[torchrun](https://docs.pytorch.org/docs/stable/elastic/run.html) `LOCAL_RANK`
and `LOCAL_WORLD_SIZE`. If both are present they must agree. With torchrun,
use `--no-python` to invoke the binary. This requires a shared ordered GPU
view within each Pod, one full GPU per local rank, ordinary local ordinals and
no `NCCL_TESTS_DEVICE` override. Do not use a per-rank one-GPU mask for a
multi-GPU Pod. Keep the same mapping for the actual application and verify it
again in its logs. The [pinned benchmark](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/control_mpi.h#L22-L38)
computes its own local index from host identities.

## 4. Interpret the result

```json
{"status":"accessible","scope":"local_devices","localRank":1,"topologyFile":"matches_grant"}
```

- Exit 0: the rank's CUDA device count, selected PCI address and UUID matched.
  The probe retained a [CUDA primary context](https://docs.nvidia.com/cuda/cuda-driver-api/group__CUDA__PRIMARY__CTX.html),
  wrote and read back a byte, then released resources. It opened the exact
  verbs adapter, matched its PCI endpoint and verified native active IB port 1
  and the [GID at index zero](https://github.com/linux-rdma/rdma-core/blob/v66.0/libibverbs/man/ibv_query_gid.3.md).
- `topologyFile` compares the bytes at `NCCL_TOPO_FILE` or the native fallback
  with the supplied digest. `absent`, `unreadable` or `different` is not an XML
  match. This is separate from device access. `matches_grant` says only that
  the bytes match the operator's digest, not that NCCL loaded the file.
- Exit 1: inspect the static reason. `denied` requires an explicit verbs
  permission error. `mismatch` identifies a different count or identity.
  `ineligible` means the port was not active native IB. `unknown` includes
  expired or malformed inputs, missing libraries or helpers, timeouts, and
  missing evidence. The child is bounded by 20 seconds or the remaining grant
  lifetime, whichever is shorter. Exit 2 means invalid command syntax.

Check every expected rank in every role before proceeding. Keep the original
job launcher responsible for starting the benchmark. A file, a successful init, or
`agco-access --version` alone is **not** evidence of worker access. The helper
does not register GPU memory with the NIC, transfer bytes, pick a rail or
launch an application. Use the [NCCL trial](nccl-trial.md) to verify transport,
traffic and correctness. Record check overhead separately and include it in
end-to-end timing. To opt out, remove this launcher step, the dedicated init,
mounts and input references from future trials. The AGCO agent is unchanged.

See the [CPU-only checks](../VALIDATION.md#worker-access) to reproduce the
delivery test without a GPU.
