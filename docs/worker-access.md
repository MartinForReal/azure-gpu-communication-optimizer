# Run the access check without rebuilding the training image

**The launcher runs a short check in each worker. The init container only
copies the tools.** This optional source kit is for the [split-Pod
trial](pod-groups.md). The released AGCO node agent [mounts the topology
XML](../injector.go) with `noexec`. It does not mount or run a checker.

**Both devices open but the network path is slow?** The ordinary check tests
them independently. Use the same staged binaries for the optional
[GPU memory registration check](memory-registration.md) before measuring traffic.

For a [fixed-port pairing experiment](pairing-trial.md), use only the staging
step below. The benchmark wrapper calls the same native probe for both GPUs;
it uses a different plan, not this split-Pod `--grant` command.

```text
Trusted trial operator            One worker Pod
----------------------            -----------------------------------------
                                  Init: install two tools in an emptyDir
                                               | read-only in worker
                                               v
Confirm all roles and ports <---- Worker starts and reports its device view
       |                                       | launcher assigns ranks
       v                                       v
One expiring file per Pod ------> Launcher runs agco-access once per rank
                                               | one status per rank
                                  Job owner checks all workers before timing
```

This requires a change to the **worker Pod template and launcher**, not the
training image. Create new trial Pods; the kit does not update running Pods.
The checker does not need Python, a shell, Kubernetes credentials, host mounts
or the NRI socket in the worker. It does need compatible Linux x86-64 user
space. Even when [Network Operator installs the node driver](operations.md#who-supplies-infiniband-on-aks),
the **worker process** must resolve `libcuda.so.1`, `libibverbs.so.1` and the
[adapter provider](https://github.com/linux-rdma/rdma-core/blob/v50.0/README.md)
(usually `mlx5`). The init copies only the two tools. If the image and runtime
do not supply compatible libraries, use a compatible worker image. Do not
bind-mount host libraries. Test with the worker's normal UID, groups and CUDA
environment. A shared RDMA resource count alone cannot supply this trial's
exclusive GPU and adapter assignments. The trusted trial operator, not
NVIDIA Network Operator, verifies the assignments and issues the check files.

## 1. Build and stage the tools

From this checkout on Linux x86-64 with Go 1.25+, GCC, binutils, glibc,
libibverbs development files and CUDA headers with driver stubs, set
`CUDA_HOME` to the toolkit root. For DMA-BUF, both sets of headers need
the optional declarations (tested with rdma-core 50 and CUDA 12.8 and 12.9).
The builder warns and omits DMA-BUF when those declarations are absent.
Use a fresh output directory:

```sh
mkdir -p bin
sh scripts/build-worker-access.sh bin/access-payload
docker build --network=none -f worker/Dockerfile -t agco-access-stager:trial bin/access-payload
```

Use only those three payload files as build context. The [init image](../worker/Dockerfile)
contains a static checker, a small native probe and the license, not the node
agent, a training program or drivers. Do not ship link-time stubs. Build
against a compatible libc and provider stack. Verify provenance and the emitted
checksums.

Merge [the Pod spec fragment](../examples/worker-access.json) into each GPU
worker template, not into the launcher or a Service. Replace the placeholder
with your trusted init image digest. Preserve existing worker settings,
device requests, volumes, init containers and required identity policy. The
fragment **does not replace the worker command** or set service-account policy.
Neither tool needs a cluster token. For trial Pods that do not need one, set
`automountServiceAccountToken: false` in the workload. If a token is needed,
keep it scoped to its consumer and review access by the new init container.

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

**Start the worker before requesting the file.** Use the job's existing
launcher or rendezvous to hold back the timed step. Check the actual device
names and allocation in each worker, and [verify the grant conditions](rail-comparison.md#run-an-opt-in-nic-filter-trial).
Do not infer access from the node's device list. Prepare the [split-Pod request](pod-groups.md#check-a-split-allocation-offline)
on the trusted operator side. Use one fresh snapshot for all roles. The GPU PCI list is the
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

The default file contains only this worker's identity, ordered GPU and NIC pairs,
reference digest and validity times. It contains no peer, leaf or fabric map.
Deliver its exact bytes to that worker, for example as `/run/assignment/access.json`
through an existing private job input channel. The job owner supplies the
channel. The staging fragment does not deliver this input. Do not use a shared
grant for all replicas, place grants in the image or log their contents.

### Example: deliver after startup with a Secret

Use this only if you can assign a **unique name per Pod and attempt**. Do not
paste a fixed Secret name into a replicated template.

1. Before creating each Pod, declare an [optional Secret volume](https://kubernetes.io/docs/concepts/configuration/secret/#optional-secrets)
   with that unused name. Mount the **directory** read-only at `/run/assignment`
   only in the worker. Use file permissions readable by the worker (for example,
   `0440` with an approved `fsGroup`). A required Secret blocks startup;
   `subPath` does not receive later updates.
2. Start the worker without the file. Confirm its view, export the assignment
   above, then supply `access.json` as the Secret's only data key. The job
   owner, not the Pod or AGCO, manages that Secret and its cleanup.
3. Wait for the file via the launcher, with a deadline. Projection is
   asynchronous. **Optional at startup does not mean optional at invocation.**
   On delay, expiry or failure, withhold the trial. Recheck all roles and
   use a new attempt instead of reusing or extending a stale assignment.

### Check the target and deadline

Use the worker's **independent** identity, not values read from the grant.
Choose how each rank receives it:

- **Environment:** the fragment supplies `AGCO_TRIAL_POD_UID` from `metadata.uid`.
  Also provide `AGCO_TRIAL_WORKLOAD` and `AGCO_TRIAL_INSTANCE` to each rank.
  Verify the actual rank environment, not just the Pod spec.
- **Files:** if SSH does not preserve these variables, use the benchmark's
  [identity directory](nccl-trial.md#keep-identity-and-captures-private).
  Mount `/run/trial/id` read-only in each worker. Use a [projected volume](https://kubernetes.io/docs/concepts/storage/projected-volumes/)
  with `podUID` from the Downward API (`metadata.uid`) and `workload` and
  `instance` from the job owner's independent per-worker input. Each file
  holds one ID with at most one trailing LF. With `--identity-dir`, all
  three files are required. Any inherited variables must agree. A missing
  file or a conflict returns `wrong_target` before the native probe runs.
  If a source depends on placement, let the worker start before supplying it.

A node name or rank is not a machine incarnation. Identity checks detect
stale or mixed files, not forgery. Only accept inputs from a trusted source.

Keep clocks synchronized. The grant expires at the earliest validated inventory
or grant deadline across the whole group, at most three minutes. Avoid slow
image pulls in this interval. For long-running workers stage the binaries
once and deliver fresh input just before the check. Revalidate on restart,
replacement, reallocation or changed ranks. A same-Pod container restart
can retain both the Pod UID and the volume; change the attempt identifier.

## 3. Invoke inside the worker

Run this command once per local rank after the launcher sets GPU visibility,
**before** the timed job. There is no automatic execution or entrypoint change.
With the environment method:

```sh
/opt/agco-access/agco-access --grant /run/assignment/access.json
```

### Open MPI: one launch across the workers

With an existing Open MPI launcher, use that executable and its arguments in
place of the benchmark for a separate check step. Keep the same hostfile,
placement, GPU order and rank count. Example for two Pods in one role on
different nodes, two GPUs each. This example uses the file method. Run it
from the launcher, not the init container:

```sh
mpirun --hostfile "$hosts" -np 4 --map-by ppr:2:node --bind-to none \
  --wdir / --tag-output --timeout 60 \
  /opt/agco-access/agco-access --grant /run/assignment/access.json \
  --identity-dir /run/trial/id || exit 1
```

The same input paths must resolve to **each Pod's own files**. The staging
fragment does not create the assignment or identity mounts. A launcher that
only stages the tools has not run the check. Use the same training user and
check remote launcher and library paths. The launcher needs no copy of the
tools if it hosts no ranks. The [Open MPI output tag](https://www.open-mpi.org/doc/v4.1/man1/mpirun.1.php)
prefixes the JSON with the global rank. Match each tag to the launcher's
worker mapping: local rank 0 occurs in **both** Pods. Never use launcher-wide
exports for the instance, Pod UID or worker-specific GPU masks. If using
[SSH launch](https://www.open-mpi.org/faq/?category=rsh), verify each required
hop and the noninteractive environment before the short grant window.
Check the XML and library paths [from an actual remote rank](nccl-trial.md#check-the-environment-that-reaches-each-rank).
An `accessible` result can still report `topologyFile: absent`.

### torchrun: a separate local check on each worker

If the image already includes PyTorch, run this **once inside each two-GPU
worker**, instead of the MPI check. The [no-python option](https://github.com/pytorch/pytorch/blob/v2.16.0/torch/distributed/run.py#L1056-L1078)
executes the checker directly. The launcher still needs Python. This example
uses the file method and checks local devices, not peer communication.

```sh
torchrun --standalone --nnodes=1 --nproc-per-node=2 --max-restarts=0 --no-python \
  /opt/agco-access/agco-access --grant /run/assignment/access.json \
  --identity-dir /run/trial/id || exit 1
```

### Keep rank placement the same for the test and the job

The checker accepts [Open MPI](https://docs.open-mpi.org/en/main/tuning-apps/environment-var.html)
`OMPI_COMM_WORLD_LOCAL_RANK` and `OMPI_COMM_WORLD_LOCAL_SIZE`, or
[torchrun](https://docs.pytorch.org/docs/stable/elastic/run.html) `LOCAL_RANK`
and `LOCAL_WORLD_SIZE`. If both are present they must agree. Use a shared
ordered GPU view within each Pod, one full GPU per local rank, ordinary local
ordinals (leave [virtual local rank](https://github.com/pytorch/pytorch/blob/v2.16.0/torch/distributed/run.py#L785-L793) off where available) and
no `NCCL_TESTS_DEVICE` override. Do not use a per-rank one-GPU mask for a
multi-GPU Pod. Keep the same mapping for the actual application and verify it
again in its logs. The [pinned benchmark](https://github.com/NVIDIA/nccl-tests/blob/826b3e67e00e479cba37196806a5e310bf1adb20/src/control_mpi.h#L22-L38)
computes its own local index from host identities.

### Which CUDA ordinal matches each rank?

**When the grant is correct but `--grant` reports `gpu_identity`, check the
order before reallocating.** Use the matching pair of staged tools from
this source build, a v1 access file and the same identity method as above.
Run once per local rank, in a separate launcher step. No image edits, shell
inside the worker or changes to device permissions are needed.

```sh
/opt/agco-access/agco-access --grant /run/assignment/access.json --cuda-order
```

```json
{"status":"candidate","scope":"visible_gpu_order","localRank":0,"cudaOrdinals":[1,0]}
```

The probe matches **every** visible GPU's PCI address and full UUID to the
ordered assignment. Here local rank 0 needs the GPU currently at CUDA ordinal
1, and rank 1 needs ordinal 0. These are positions in this process's view,
not node device IDs, NIC numbers or the [operator's input positions](pod-groups.md#same-rails-wrong-rank-order).
Do not apply the two permutations in succession. The worker result already
uses the approved rank order as its target.

1. Require the same complete permutation on all ranks of each Pod. Stop on a
   mismatch, missing rank, expired input, singleton mask in a multi-GPU Pod or
   different device set. An identity permutation needs no change.
2. If the launcher owns the order, test the **same** full GPU UUIDs in the
   approved order for every rank on that worker, before starting new CUDA
   processes. For example, a verified `B,A` view becomes `A,B` for `[1,0]`.
   Use the full UUIDs, not the letters or `1,0` as a new mask.
   [CUDA enumerates visible devices in list order](https://docs.nvidia.com/cuda/cuda-programming-guide/05-appendices/environment-variables.html#cuda-visible-devices).
   Never broaden a mask, override a provider's policy or broadcast one
   worker's UUIDs to peers. If you cannot control the launcher, stop here.
3. Revalidate live identity, assignments and expiry. In the **final** launcher
   environment require `--cuda-order` to return `[0,1,...]` on **every** rank.
   Then run ordinary `--grant` on all ranks and verify application bindings.
   Each ordinary check tests only its own pair, not the full visible set.

Order-only exit 0 is **not** a device access pass: it does not open the NIC,
test GPU memory, read XML or register memory. A `NCCL_TESTS_DEVICE` override
does not change enumeration, but still invalidates the ordinary rank check.
Do not combine `--cuda-order` with `--registration`.

For a separate rank-order experiment hold node placement, GPU and NIC sets,
XML and workload fixed. Record actual communicating peers, send proxies,
channel ports, traffic, correctness and job times. Restore the original
launcher order on regression. The [NCCL host model](../VALIDATION.md#peer-rank-order)
shows why the effect can vary. Do not mix this change into an XML, placement
or fixed-port A/B comparison.

## 4. Interpret the result

```json
{"status":"accessible","scope":"local_devices","localRank":1,"topologyFile":"matches_grant"}
```

- Ordinary `--grant` exit 0: the rank's CUDA device count, selected PCI address and UUID matched.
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
  For example, `nic_pci` means a different PCI endpoint was observed;
  `nic_pci_unverified` means the expected endpoint could not be checked.
  An empty or unusable GID is `unknown`, not proof of a different port.
  `ineligible` means the port was not active native IB. `unknown` includes
  expired or malformed inputs, timeouts and missing evidence. For
  `probe_unavailable`, check the helper and its library dependencies. For
  `adapter_not_visible`, check the provider, the worker's device namespace
  and the assigned name. Neither result identifies a missing node driver.
  The child is bounded by 20 seconds or the remaining grant
  lifetime, whichever is shorter. Exit 2 means invalid command syntax.

Check every expected rank in every role before proceeding. Keep the original
job launcher responsible for starting the benchmark. A file, a successful init, or
`agco-access --version` alone is **not** evidence of worker access. This default
check does not register GPU memory with the NIC. Neither check sends network
traffic, picks a rail or launches an application. Use the [NCCL trial](nccl-trial.md) to verify transport,
traffic and correctness. Record check overhead separately and include it in
end-to-end timing. To opt out, remove this launcher step, the dedicated init,
mounts and input references from future trials. The AGCO agent is unchanged.

See the [CPU-only checks](../VALIDATION.md#worker-access) to reproduce the
delivery test without a GPU.
