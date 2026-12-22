# Can this adapter register memory from this GPU?

**Opening both devices is not enough.** On an isolated NDv5 trial worker,
test one short-lived memory region on the assigned GPU and InfiniBand
adapter before you spend time tuning rails. Use the same user, device grant
and CUDA visibility as the job. This optional source check sends no data to
a peer. It is not a managed AKS feature.

```text
Worker rank      GPU ── fresh buffer ──┐
                                       ├─ register → release → registered
                 HCA ── private domain ┘

Separate test    GPU → HCA ===== IB ===== HCA → GPU   verify real transfers
```

## Run one method

1. [Stage the two tools and check access](worker-access.md). The same init
   image and read-only worker mount suffice. Use the [split-Pod input](pod-groups.md#check-a-split-allocation-offline)
   and the live attempt, machine and Pod identity. This is not a flag for the
   node agent, a pairing plan or a change to the benchmark.
2. Choose the method used by the target stack. `dmabuf` tests CUDA export and
   verbs import. `cuda-pointer` tests registration of the CUDA virtual address
   on a compatible peer-memory stack. Inspect [platform prerequisites](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-operator-rdma.html)
   separately. Do not load drivers, change permissions or raise limits just
   to make this test pass.
3. On the **trusted operator**, generate a new file per Pod after the worker
   starts. Use a private, unused output path and the same identity variables
   as the [ordinary grant](worker-access.md#2-deliver-a-private-assignment-separately).

   ```sh
   umask 077
   python3 -B scripts/check-pod-groups.py --access-file /private/this-pod/mr.json \
     --registration dmabuf < /private/layout.json || exit 1
   ```

4. Deliver only that Pod's file to `/run/assignment/mr.json`. Have the
   **launcher** invoke the following once per local rank, not in the init or
   a sidecar. Omit `--identity-dir` only if each rank receives its own
   [independent identity variables](worker-access.md#check-the-target-and-deadline).

   ```sh
   /opt/agco-access/agco-access --grant /run/assignment/mr.json \
     --identity-dir /run/trial/id --registration dmabuf
   ```

The method must match on both commands. For a separate `cuda-pointer` check,
change **both** commands and use fresh inputs. No automatic fallback. The
default v1 assignment and `accessible` report are unchanged. The opt-in v2
assignment adds only the method to the same private data and expiry rules.
Older tools cannot qualify it. A file alone cannot enable registration.
To opt out, omit both flags and issue a fresh v1 assignment. Never edit an
old assignment or treat a method mismatch as a pass.

## Read one result per worker and local rank

```json
{"status":"registered","scope":"local_memory_region","method":"dmabuf","localRank":1,"topologyFile":"matches_grant"}
```

- **`registered`:** the provider accepted one region and the cleanup calls
  succeeded. The protection domain belongs to an adapter, not a particular
  port. This does not prove that NCCL loaded the XML, chose that method,
  bypassed host memory, or used a particular port, switch or rail.
- **`registration_not_authorized`:** check the assignment version and requested
  method. `dmabuf_unavailable` means the export or import interface or CUDA
  capability could not be confirmed. `dmabuf_export_failed` means the buffer
  export did not produce a usable descriptor. A pointer check can instead
  fail at `sync_memops_failed` before calling verbs.
- **`protection_domain_failed` or `memory_registration_failed`:** check the
  provider, device view, GPU memory support and existing [locked memory limits](https://docs.kernel.org/infiniband/user_verbs.html).
  `denied` requires explicit verbs permission evidence. A failure does not
  by itself identify the cause or rule out a different registration method.
- **Stop on any nonzero exit.** `unverified_cleanup_policy` means either
  `RDMAV_ALLOW_DISASSOC_DESTROY` or `MLX4_DEVICE_FATAL_CLEANUP` was present.
  [Some settings can hide destruction errors](https://github.com/linux-rdma/rdma-core/blob/v50.0/libibverbs/cmd_write.h#L323-L338).
  `invalid_window` rejects an expired grant or late success. A registration
  interrupted at the deadline returns `probe_timeout`. On `cleanup_failed`
  or timeout, do not assume successful release. Investigate before another
  trial. The checker never changes these settings.

## What the probe does

After checking identities and active port 1, the probe initializes 128 KiB of
private device memory and selects a 64 KiB aligned region fully inside it.
It uses [CUDA DMA-BUF export](https://docs.nvidia.com/cuda/archive/12.8.1/cuda-driver-api/group__CUDA__MEM.html)
with flags zero and [verbs registration](https://github.com/linux-rdma/rdma-core/blob/v50.0/libibverbs/man/ibv_reg_mr.3#L103-L142)
at offset zero, or [synchronous pointer operations](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html#pinning-gpu-memory)
for the virtual address. Both request the [NCCL 2.32.7 base access flags](https://github.com/NVIDIA/nccl/blob/351f33fd087e0c4d0cfb99f1c61dc13da7996c28/src/transport/net_ib/reg.cc#L28-L46):
local write, remote read, write and atomic access. These are permissions, not
operations. No queue pair, network request or key exchange. The probe does
not test relaxed ordering, mlx5 Data Direct or the application's buffers.

If deregistration fails, the disposable child stops without explicitly
freeing the still-registered memory. Only a clean exit can pass. Use the
[NCCL trial](nccl-trial.md) for actual transport, isolated byte deltas and
correctness. Count preflight time in end-to-end comparisons. See the
[CPU rehearsal](../VALIDATION.md#worker-access) for what has been tested.
