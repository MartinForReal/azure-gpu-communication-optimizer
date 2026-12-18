# Azure GPU Communication Optimizer

[Project website](https://martinforreal.github.io/azure-gpu-communication-optimizer/) · [Interactive quickstart](https://martinforreal.github.io/azure-gpu-communication-optimizer/#quickstart) · [Releases](https://github.com/MartinForReal/azure-gpu-communication-optimizer/releases)

A Linux [containerd NRI](https://github.com/containerd/nri) agent
for Azure NDv4 and NDv5 nodes. It mounts the Azure NCCL topology in selected
GPU containers. An optional adapter supplies NIC hints to NIXL/UCX or vLLM.
No NVIDIA CDI files, GPU Operator settings or training images are edited.

**Community project, not a managed AKS feature.** See the [spec](SPEC.md),
[validation record](VALIDATION.md) and [benchmark procedure](docs/aks-infiniband-pilot.md).

**Which decision do you need to change?**

```text
Placement manifests (source build only)           Runtime agent (v0.1.0)
Kueue admission → Kubernetes scheduler → drivers → containerd NRI → NCCL
Which domain?     Which host and pair?   Prepare   Mount XML       Choose paths
```

Try the [two-worker walkthrough](docs/dra-scheduling.md#try-two-workers-offline)
without a GPU or cluster. To use the released agent with devices your cluster
already assigns, go to the [installation guide](docs/user-guide.md).

## Hardware results: 16 H200 GPUs over InfiniBand

[Kevin Cho (@chokevin)](https://github.com/chokevin) ran the first hardware
validation and contributed the [full report](docs/hardware-validation-ndv5-h200.md)
in [PR #1](https://github.com/MartinForReal/azure-gpu-communication-optimizer/pull/1).
On two Azure NDv5 H200 nodes, NCCL saw the same GPU-to-NIC topology with AGCO
as with a manually mounted ConfigMap. Only the host hash differed in the dumps.

| 2 GiB AllReduce median bus bandwidth | Manual XML | AGCO | Difference |
| --- | ---: | ---: | ---: |
| Out-of-place | 472.43 GB/s | 471.67 GB/s | -0.16% |
| In-place | 471.97 GB/s | 472.86 GB/s | +0.19% |

Five interleaved runs per configuration, 16 ranks and one GPU per rank. All
ten runs had zero numerical errors and used GPUDirect RDMA on all 512 channels.
In a **separate** two-rank test with eight GPUs per rank, 1 GiB in-place bus
bandwidth was 459.52 GB/s with AGCO versus 153.30 GB/s with no XML. The roughly
3× difference is relative to missing topology, **not** the manual ConfigMap.

Kevin tested `v0.1.0-alpha.4` in native opt-in mode on December 15, 2026.
These measurements are not a rerun of v0.1.0 or a qualification of other
SKUs, DRA-only allocation, automatic policy, or NIXL/vLLM tuning.

## Start here

| I want to… | Read |
| --- | --- |
| Inspect an XML profile without a GPU or cluster | [Binary quickstart](docs/agentbaker.md) |
| Install on a validation pool and check a real Pod | [User guide](docs/user-guide.md) |
| Pull a released image and OCI chart from GHCR | [GitHub packages](docs/user-guide.md#github-packages) |
| Enable namespace defaults or tune NIXL/vLLM | [Workload and inference settings](docs/user-guide.md#workload-settings) |
| Debug a missing mount or roll back | [Operations reference](docs/operations.md) |
| Map GPU and IB PCI addresses without peer tests | [Read-only PCI map](docs/topology-information-provider.md#map-one-node) (source build) |
| Share local pairs with drivers or inspect IB traffic | [Local provider and Go adapters](docs/local-provider.md) (source build) |
| Observe DRANET allocations without modifying drivers | [Profile webhook](docs/dranet-webhook.md) · [Classic plugin alternatives](docs/device-plugin-extensions.md) (source build) |
| Request matched GPU and IB devices | [DRA claims and worker Jobs](docs/dra-scheduling.md) (source build) |
| Keep workers in one IB domain | [Kueue placement](docs/fabric-placement.md) · [Optional Topograph / NFD hint](integrations/nfd/README.md) (source build) |
| Stage the Linux binary in a node image instead of Helm | [AgentBaker packaging](docs/agentbaker.md#stage-the-image-offline) |
| Run CI checks or prepare a release | [Maintainer guide](docs/maintainers.md) |

Use **one** installation method per node. The chart deploys a DaemonSet by
default, not a webhook. The host binary is for image builders. Neither path
allocates GPUs or NICs, provisions Azure resources or installs drivers.

Get the Linux amd64 binary from [GitHub Releases](https://github.com/MartinForReal/azure-gpu-communication-optimizer/releases).
The [package workflow](.github/workflows/release-packages.yml) publishes stable
releases to GHCR. Prereleases require an explicit package dispatch. Check the
workflow result before assuming that a chart exists for a binary release.

## Build and inspect

For the unreleased commands, use the source revision that contains this guide,
not the v0.1.0 binary or chart. Use Go 1.25+ and a Linux target.
The agent uses an embedded catalog and does not download templates.
On a Linux development machine:

```sh
CGO_ENABLED=0 go build -mod=readonly -trimpath -o bin/agent .
go vet ./...
go test -race -shuffle=on -cover ./...
bin/agent --profile --sku Standard_ND96isr_H100_v5
```

`--profile` prints the selected GPU and HCA PCI addresses and unambiguous pairs.
It does not inspect the current machine when given a SKU. `--plan` reads one
NRI `CreateContainerRequest` JSON from stdin, inspects the local host inventory,
publishes the XML and prints the proposed adjustment without contacting NRI.
Use `--sysfs`, `--gpu-proc` and an isolated absolute `--state` directory to
replay against a captured inventory. The state path must be identical inside
the agent and on the host for actual runtime mounts.

For a **read-only** PCI map use `--pci-map --sku <size>` on the node. Add
`--profile` for the embedded reference only. No peer tests are necessary.
The optional `--inventory` capture and two-node replay below are separate
diagnostics. None of these modes join NRI or change node labels.
Build from this checkout; these flags are not in v0.1.0.

```sh
bin/agent --topology-report --as-of 2026-01-01T00:03:00Z < examples/topology-evidence.json
```

## Render placement before a job starts

This is separate from container injection. A source build can print a
[DRA claim](docs/dra-scheduling.md) for exact NDv5 GPU–NIC pairs or let
Kubernetes choose compatible pairs with driver attributes or alpha derived
attributes. For example, with these sample DeviceClass names:

```sh
bin/agent --claim exact --sku Standard_ND96isr_H100_v5 --groups ndv5-04 \
  --gpu-class gpu.nvidia.com --nic-class dranet.net
```

`--placement` renders [Kueue topology and flavor](docs/fabric-placement.md)
from existing node labels. No command installs a driver, submits objects,
or changes the default chart. Check the cluster's DRA classes and attributes
and constrain workers to the selected SKU before using the output.

## Install on a dedicated validation pool

1. Confirm containerd has NRI enabled, permits external connections on
   `/var/run/nri/nri.sock`, and the configured two-digit index is unused.
   Verify the host exposes `/proc/driver/nvidia/gpus` and the PCI sysfs tree.
   Deploy only one agent per node. Choose a separate namespace for the agent;
   workloads in the agent namespace are excluded.
2. Build the Dockerfile and publish the image to your trusted registry. Set
   `IMAGE` to that immutable image reference. Render the chart before installing:

```sh
helm lint chart --set-string image="$IMAGE"
helm template topology chart -n gpu-infra --set-string image="$IMAGE"
helm upgrade --install topology chart --namespace gpu-infra --create-namespace \
  --set-string image="$IMAGE"
```

3. The chart requires Linux and a supported instance type from
   [profiles.json](chart/profiles.json). Tolerations do not select nodes.
   Set `sku=Standard_ND96isr_H100_v5` to narrow placement to one SKU and avoid
   IMDS. Otherwise the agent fetches only VM size, with a timeout and no proxy.
   It checks PCI identities and driver device minors every minute. Unknown or
   incomplete inventory disables new adjustments; old mounts are untouched.
4. Verify `/readyz` on port 9090 (registered and topology available). `/metrics`
   counts adjustment requests, skips and inference adjustments. Neither proves
   library consumption. This is an optional plugin: Pods started before registration
   or while disconnected may receive nothing. Missing mounts at runtime can still
   prevent a container from starting. Do not delete state files on a live node.

## Workload policy

**Admission is off by default.** With `admission.enabled=false` Helm renders
only the NRI DaemonSet. No webhook, TLS certificate, namespace label or
admission policy is needed to opt in a Pod directly.

Set annotations on the **Pod template**, not the InferencePool, parent object
or Service. For LeaderWorkerSet check both leader and worker templates. For a
DisaggregatedSet check both prefill and decode roles. A CPU-only sidecar does
not get a mount even in an opted-in Pod.

```yaml
metadata:
  annotations:
    gpu-topology.aks.azure.com/inject: "true"
```

Set `inject: "false"` to opt out. Explicit annotations take precedence over labels.
**Using v0.1.0-alpha.4?** Use the [matching examples](https://github.com/MartinForReal/azure-gpu-communication-optimizer/tree/v0.1.0-alpha.4/examples)
until the agent is upgraded. See [key migration](docs/user-guide.md#key-migration).

### Automatic injection without Pod changes

`injection.policy=opt-in` is the default. On a dedicated validation pool, use
`--set-string injection.policy=auto --set admission.enabled=false` with the
matching chart and image, or `--injection-policy=auto` on the host. Unmarked
containers then qualify only when NRI sees matching NVIDIA GPU devices. This
also works with CDI-backed allocations that expose those devices in time.
No Kubernetes API access, Pod mutation or ResourceSlice patch is required.

**Auto applies to all non-excluded namespaces on matching nodes.** It does not
use namespace labels. Explicit Pod opt-outs and user topology settings still
win. NIC tuning is separate and remains off by default. Read the
[rollout and DRA limitations](docs/user-guide.md#automatic-injection-and-dra) first.

### Optional namespace defaults

To default new GPU Pods in selected namespaces, enable `admission.enabled=true` on a
cluster serving `admissionregistration.k8s.io/v1` MutatingAdmissionPolicy
(Kubernetes 1.36+), then label the desired namespace
`gpu-topology.aks.azure.com/injection=enabled`. The policy sets a separate
`gpu-topology.aks.azure.com/default-inject=true` Pod label when a regular container
requests positive `nvidia.com/gpu` limits. This label is an optimization hint,
not an identity or authorization credential. No external webhook is required.
On older clusters leave admission disabled. DRA claim names alone are not
interpreted; use explicit opt-in or auto and verify runtime device visibility.

`mode=native` uses NCCL's [documented fallback](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html#nccl-topo-file)
without changing the environment. Do not use it if that location belongs to an
existing topology provider or image. `mode=explicit` uses a dedicated path and
sets `NCCL_TOPO_FILE`; use only with images that do not configure their own
topology through files. Visible environment overrides and conflicting mounts
cause the agent to skip. Neither mode rewrites XML for partial allocations.

## Experimental inference options

These require **both** `inference=true` in Helm and a Pod annotation in addition
to the regular injection policy. Test the exact framework build before rollout.

| `gpu-topology.aks.azure.com/inference` | Adjustment |
| --- | --- |
| `nixl` | Set `NIXL_UCX_NET_DEVICES` only for one GPU with a matching active IB port. |
| `vllm` | Set `VLLM_GPU_NIC_PCIE_MAPPING` and `VLLM_NIC_SELECTION_VARS=UCX_NET_DEVICES:1` for worker-side selection. |

Only an XML bridge with one GPU and one HCA is a pair. NDv4's shared bridges
are deliberately ambiguous. The container must expose each matching uverbs
device to NRI by path **and** device number. No device access is granted. An
existing NIC selection variable cancels tuning. Use only where host IB device
names and PCI identities are visible unchanged in the workload. UCX restrictions
can reduce multi-rail performance. Validate GPU subsets and all-to-all reachability
before enabling on real jobs. Do not set both strategies in one container.

## Operator boundaries and rollback

The trusted agent runs as UID 0 with capabilities dropped, no service-account
token and a read-only root filesystem. NRI socket access remains highly privileged.
Only the state directory is a writable host mount by default. Reserve it for this agent.
The optional provider sidecar instead writes its own private host directory.
Do not co-install with another injector managing the same paths. Full GPUs
with standard NVIDIA device nodes visible during NRI creation are the target;
MIG, time slicing, legacy late device injection and network namespace remapping
are not qualified. Placement relies on accurate, administrator-controlled node
labels, then hardware verification on the node.

To roll back, disable admission defaulting, remove the namespace opt-in labels,
uninstall the release and recreate affected Pods. Existing mounts and environment
variables persist until container replacement. Remove unused state only on a
drained node. No runtime restart is required by the design.

## License

AGCO is licensed under the [MIT License](LICENSE). Release binaries include
`LICENSE` and `THIRD_PARTY_NOTICES.txt`. The OCI chart carries `LICENSE` and
the container image includes `/licenses/agco.txt`. Third-party materials
retain their own copyrights and license terms.

## Upstream material

The two XML files in `profiles/` come unmodified from
[Azure/azhpc-images at f7fac39](https://github.com/Azure/azhpc-images/tree/f7fac39dc56b4dea73fc9b36bcfb8fadd34ec836/topology).
Their upstream [MIT license](profiles/LICENSE) is included. Refresh the pinned
hashes and requalify the hardware mappings together. Also see the
[NIXL UCX configuration](https://github.com/ai-dynamo/nixl/blob/9fbb38ad6019b9cf2d7a23f20775d8923213a5e2/fern/docs/pages/user-guide/backends/ucx.md)
and [vLLM worker mapping](https://github.com/vllm-project/vllm/blob/main/vllm/v1/executor/vllm_net_devices.py).
