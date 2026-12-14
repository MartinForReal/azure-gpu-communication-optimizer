# Prototype validation record

Scope: local Linux/amd64 executable run in WSL and Helm rendering, not an
AKS or GPU qualification report. No training data or internal manifests used.

## Build and configuration

- Go 1.27.4: `go mod verify`, Linux/amd64 build with `CGO_ENABLED=0` and
  `-mod=readonly`, and `go vet ./...` succeeded.
- Helm v4.3.2: lint and template with an explicit image value, with and
  without admission enabled. The 1.36 rendering includes a policy and binding.
  A single H100 SKU override narrowed node affinity. A CPU SKU was rejected.
- The standalone `--profile` command returned eight GPU and eight HCA addresses
  on each of NDv4 and NDv5. Only NDv5 returned eight unambiguous pairs.
  An unsupported VM SKU returned a nonzero exit status.

## Offline NRI request replay

On a synthetic NDv5 sysfs tree and simulated NVIDIA proc inventory, device
minor 3 mapped to GPU `0008:00:00.0`, paired with HCA `0104:00:00.0`. The HCA
was named `mlx5_7`, active port 1, uverbs6 (231:6). Different ordinals were
intentional. The replay used `--plan --inference` and the admission default
label, with the indicated inference annotation. These are proposed adjustments,
not actual mounts.

| Input | Observed result |
| --- | --- |
| `nixl`, GPU and matching verbs | Read-only XML and `NIXL_UCX_NET_DEVICES=mlx5_7:1` |
| `vllm`, same allocation | XML, GPU-to-HCA BDF pair and worker selection variable |
| `nixl`, GPU only | XML only, no NIC restriction |
| No GPU device | No adjustment |
| Explicit Pod opt-out with default label | No adjustment |
| Existing `NCCL_TOPO_FILE` | No adjustment |

## Required before rollout

Build the OCI image, verify admission CEL on a real API server, verify containerd
registration and device visibility at CreateContainer time, inspect effective
mounts and NCCL topology dumps, and exercise the two-node benchmark matrix in
the spec. Validate Pod annotations survive each workload controller's templates.
Repeat during agent and driver upgrades. In particular, a missing NIC hint must
not be mistaken for evidence that UCX selected a local port.
