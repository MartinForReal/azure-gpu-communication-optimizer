# Validation

**Match the test to the question.** The offline example checks generated JSON.
The scheduler test checks allocations on synthetic devices. The H200 test
measures the runtime XML path, **not** the placement tools.

## Local provider validation

The [DRANET client check](docs/dranet-webhook.md#reproduce-the-upstream-client-check)
uses the v1.6.0 Go client, a rendered template and a synthetic grant. It checks
the capability handshake, RDMA-only validation, no network changes, a matched
observation and repeated release. A Kubernetes 1.36.4 kind API server retained
the NIC-only configuration in exact and attribute template dry runs. Neither
test exercises a deployed DRANET driver or real GPUs.

On Linux, run `python3 test/verify-provider.py bin/agent` after the
[source build](README.md#build-and-inspect). This starts a real provider
on a Unix socket with synthetic GPU and IB directories, exercises the
`--check-path` client with an explicitly supplied observation, reads the
counter endpoint and checks cleanup. No drivers or hardware are required.

The Go suite also exercises atomic replacement, expiry and crash recovery,
unavailable NICs, mismatched grants, unreadable ports, duplicate GUIDs inside
and outside the profile, expiring rail hints and counter resets. These tests
do not establish adoption by third-party drivers or identify traffic by Pod.

## Scheduler validation

The [two-worker walkthrough](docs/dra-scheduling.md#try-two-workers-offline)
uses a synthetic NodeList and the embedded H100 profile. To test allocation
separately, run the [disposable kind harness](test/verify-dra.py) with
`python3 test/verify-dra.py bin/agent` from the repository root. See
[prerequisites](docs/dra-scheduling.md#reproduce-the-scheduler-test).

Two local runs used the Kubernetes 1.37.0 scheduler, synthetic ResourceSlices
and the `DRADerivedAttributes` gate enabled. The observed results were:

- **Exact:** group `ndv5-04` allocated `gpu-04` and `nic-04`.
- **Busy NIC:** reserving only `nic-02` left the exact group 02 Pod
  unschedulable despite other free NICs. The scheduler did not substitute one.
- **Flexible:** the derived claim received two distinct matched pairs and
  the driver-attribute claim received a third. The choice of free groups is
  not an ordering guarantee.

No real node drivers were registered. Device preparation stopped after
allocation (`FailedPrepareDynamicResources`); no GPU workload ran. Separately,
server-side dry runs checked Kueue v0.21.2 Topology and ResourceFlavor and
NFD v0.20.1 NodeFeatureRule schemas. This does not test controller reconciliation,
AKS support, real fabric connectivity or performance. For a live trial, check
[each stage](docs/operations.md#where-did-the-worker-stop) before benchmarking.

## Hardware validation (NDv5 H200, 2026-12-15)

[Kevin Cho (@chokevin)](https://github.com/chokevin) tested `v0.1.0-alpha.4`
and contributed [PR #1](https://github.com/MartinForReal/azure-gpu-communication-optimizer/pull/1).
See [the NDv5 H200 hardware validation report](docs/hardware-validation-ndv5-h200.md)
for live 2 × `Standard_ND96isr_H200_v5` results (single-pod mount/control check,
Manual `ConfigMap` vs AGCO `NCCL_TOPO_DUMP_FILE` equivalence, 5× interleaved
AllReduce repeats with `-c 1`, and override/sidecar/subset/restricted-HCA/1-GPU
edge cases).

## Containerd CDI ordering

`test/verify-chart.sh` creates a **disposable** kind cluster and checks the
packaged chart through default installation, admission enablement, a switch to
`auto` with admission disabled, rollback to `opt-in` and uninstall. On a CPU
node the DaemonSet must schedule zero agents. To avoid kubelet garbage-collecting
direct CRI sandboxes, the harness stops kubelet **only on that temporary kind
node, after the Kubernetes checks**. Its exit trap removes the cluster.
Never run the fixture against a shared node.

`test/verify-cdi.py` then runs the built agent against containerd on the
temporary node. It checks default versus auto `--plan`, NRI readiness and
the final OCI spec from `crictl create` and `inspect`. The fixtures supply
synthetic PCI inventory and CDI device declarations, not host GPU devices.
The harness rejects collisions with real paths or kernel device numbers;
an unrelated adapter such as a runner's `uverbs0` does not invalidate a test.

| Container | Auto mode expectation |
| --- | --- |
| Unmarked GPU + NIC, or GPU alone | One read-only XML mount, no NIC hints |
| GPU + NIC and explicit NIXL request, inference enabled | XML and `NIXL_UCX_NET_DEVICES=mlx5_7:1` |
| Explicit opt-out, excluded namespace, CPU only or NIC only | No adjustment |
| Existing `NCCL_TOPO_FILE` | Preserve user setting, no AGCO mount |

The test containers are never started. This checks that CDI devices are
visible to NRI on the tested runtime, not a live DRA allocation, actual bind
mount, NCCL consumption, GPU traffic or AKS compatibility.

## Original local validation, 2026-12-14

No AKS deployment, GPU benchmark, hardware qualification or registry push.
All CUDA and InfiniBand inventory inputs below were synthetic.

## Repeatable checks

Run `./test/verify-optional-admission.ps1` in PowerShell with Helm installed
to check agent-only and opt-in rendering without a cluster. This checks the
resource kinds and version guard, not API server evaluation of the policy.

1. Run `go test -race -shuffle=on -count=10 -cover ./...` and `go vet ./...`
   on Linux. Alternatively use the Docker builder stage:

   ```sh
   docker build --target build -t agco-build:validation .
   docker run --network none --rm agco-build:validation go test -race -shuffle=on -count=10 -cover ./...
   docker run --network none --rm agco-build:validation go vet ./...
   docker build -t azure-gpu-topology:local-validated .
   docker run --rm --read-only --network none --cap-drop ALL azure-gpu-topology:local-validated --profile --sku Standard_ND96isr_H100_v5
   ```

   Passed: 10 shuffled race-enabled repetitions, 69.7% statement coverage,
   vet and the final Linux/amd64 image built and read all four SKU profiles.
   WSL also ran the suite and repeated the NRI transport case 40 times.
   This test uses the **real NRI v0.12.5 runtime adaptation and stub** with a
   private Unix socket and synthetic CreateContainer requests. It checks
   registration, delayed synchronization, proposed read-only mount and NIC
   hint, opt-out, and stop. It does not execute an OCI mount in a real GPU Pod.
   IMDS tests use a loopback server, including errors and redirects.

2. Exercise the actual admission policy in a disposable CPU-only kind cluster.
   Use a fresh name and kubeconfig, never an existing cluster. Example (pwsh):

   ```powershell
   $cfg = Join-Path ([IO.Path]::GetTempPath()) ('agco-' + [guid]::NewGuid() + '.yaml')
   $name = 'agco-' + [guid]::NewGuid().ToString('N').Substring(0,8)
   $node = 'kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed'
   kind create cluster --name $name --image $node --kubeconfig $cfg --wait 120s
   if ($LASTEXITCODE) { throw 'kind creation failed' }
   try {
       helm install agco ./chart --kubeconfig $cfg -n agco-system --create-namespace --set admission.enabled=true --set image=azure-gpu-topology:local-validated
       kubectl --kubeconfig $cfg create ns training
       kubectl --kubeconfig $cfg label ns training agco-system gpu-topology.aks.azure.com/injection=enabled
       # Give the admission controller time to observe the new policy and binding.
       Start-Sleep -Seconds 5
       ./test/verify-kind.ps1 -Kubeconfig $cfg
   } finally {
       kind delete cluster --name $name --kubeconfig $cfg
   }
   ```

   Passed on kind v0.33.0 / Kubernetes 1.36.4 / containerd 2.3.4:
   10 server-side admission dry runs and zero agents scheduled on the CPU node.
   The chart also passed lint with admission off/on, and a single-SKU explicit
   mode render passed server-side dry run. No device allocation was simulated
   on the node. The local cluster was removed.

## Regressions caught locally

- The API server rejected a quantity expression accepted by Helm lint. The
  policy now uses `isGreaterThan(quantity('0'))`.
- Do not reuse an existing snapshot with writable permission bits.
- Conflicting declarations of the same verbs path must not select a NIC.
- A configured NRI connection alone does not signal synchronization. Readiness
  waits for the synchronization callback and a valid node snapshot.

## Earlier offline checks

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

Verify AKS containerd registration and device visibility at CreateContainer time, inspect effective
mounts and NCCL topology dumps, and exercise the two-node benchmark matrix in
the spec. Validate Pod annotations survive each workload controller's templates.
Repeat during agent and driver upgrades. In particular, a missing NIC hint must
not be mistaken for evidence that UCX selected a local port.
