# Observe GPU–NIC allocations with DRANET

**Use this to check a pair after scheduling, not to choose one.** This is
an optional Linux [DRANET profile provider](https://dranet.sigs.k8s.io/docs/contributing/webhook-providers/),
not an admission webhook. It runs inside the AGCO topology provider. It
requires a source build and is off by default. Neither driver needs the AGCO SDK.

```text
Before scheduling                     After allocation, during node preparation
AGCO claim → scheduler picks pair → DRANET sends claim + NIC PCI address
                                             ↓  private Unix socket
                                   AGCO checks local GPU minor → PCI → pair
                                             ↓
                                   counts matched / mismatch / unknown
                                   returns {} (no network changes)
```

AGCO does not reserve a device, fix a mismatch, supply IP addresses, mount
XML in this callback or patch ResourceSlices. Use [DRA selectors](dra-scheduling.md)
to require a pair. For classic plugins see [available extension points](device-plugin-extensions.md).

## Before enabling it

- Use a dedicated Linux NDv5 validation pool with exclusive full GPUs and
  native IB NICs managed by NVIDIA DRA and DRANET. Do not expose the same
  devices through two allocators. Verify both drivers' actual ResourceSlices.
- **Reserve the DRANET profile-provider slot.** Its setting applies to the
  driver instance, not one namespace. Do not replace an IPAM integration or
  another profile provider. Do not enable this on nodes where a different
  profile can be requested. Keep the Azure cloud provider unchanged.
- **Observation is not outage protection.** Valid `agco-observe` callbacks
  return HTTP 200 even for a mismatch or missing inventory. However, DRANET
  needs a healthy socket at startup. A timeout, missing socket, unsupported
  profile (422), invalid request (400) or oversized body (413, over 2 MiB)
  can prevent initialization or device preparation. Plan startup order and
  rollback before changing the driver. Do not edit managed components without
  support for the required flags and mount.

## Enable in order

**1. Start AGCO first.** Set `provider.enabled=true` and
`provider.dranetWebhook=true` on the [source chart](local-provider.md).
The provider container gains read-only access to the NVIDIA proc inventory
and creates a separate socket directory under the existing `/run/agco` mount.
Alternatively, for a standalone provider on the host, reserve `/run/agco` as
a trusted parent and use the actual SKU:

```sh
bin/agent --topology-provider --sku Standard_ND96isr_H100_v5 \
  --dranet-webhook-dir=/run/agco/dranet
```

Check the socket on each target node. Health advertises the protocol, not
GPU availability. Check the [inventory](local-provider.md#enable-one-provider-per-node)
separately. No TCP port, TLS certificate or Kubernetes credentials are needed.

```sh
sock=/run/agco/dranet/dranet.sock
curl -fsS --unix-socket "$sock" http://localhost/health
# {"cloudProvider":false,"profileProvider":true}
```

**2. Configure the existing DRANET node driver separately.** Mount only the
already-created `/run/agco/dranet` directory at the same path, read-only
(`hostPath.type: Directory`). Do not mount the socket as a single file or
share `/run/agco/provider`. The driver must have the same host UID as the
publisher (directory 0700, socket 0600). Preserve the existing cloud-provider
discovery or explicit `AZURE` selection. Set these [DRANET v1.6.0 flags](https://github.com/kubernetes-sigs/dranet/blob/v1.6.0/cmd/dranet/app.go#L306-L356):

```text
--profile-provider=webhook
--webhook-url=unix:///run/agco/dranet/dranet.sock
```

Do **not** set `--cloud-provider-hint=webhook`. AGCO does not implement
`GetDeviceAttributes` or `GetDeviceConfig`. No Helm value here edits DRANET.

**3. Opt in the NIC requests only.** Substitute installed DeviceClass names.
The example prints JSON; use it with the [same-SKU worker](dra-scheduling.md#start-with-one-pair).

```sh
bin/agent --claim exact --groups ndv5-04 --sku Standard_ND96isr_H100_v5 \
  --gpu-class gpu.nvidia.com --nic-class dranet.net --dranet-profile
```

`--dranet-profile` adds `spec.spec.devices.config` to the template. Its
`opaque.driver` is `dra.net`, `parameters` contains only `profile: agco-observe`,
and `requests` contains the generated `nic-N` names. Do not attach competing
opaque configurations to those requests. DRANET [uses the first matching config](https://github.com/kubernetes-sigs/dranet/blob/v1.6.0/pkg/driver/dra_hooks.go#L267-L304).

## Interpret the result

```sh
curl -fsS --unix-socket /run/agco/dranet/dranet.sock http://localhost/metrics
```

`agco_dranet_profile_observations_total{result="matched"}` counts callbacks,
not unique Pods. Retries can repeat and cached preparations can skip a call.
Metrics contain no claim, node, GPU UUID or Pod identifiers.

- **matched:** the assigned NIC is the unique active partner of the GPU.
- **mismatch:** a unique active partner exists, but the claim assigned another NIC.
- **unknown:** missing or expired inventory, unresolved identity, shared or
  administrative grant, different pool names, or ambiguous/inactive locality.

For example, `nic-1` pairs with **request** `gpu-1`, not the second allocation
result. If that request received **device** `gpu-17`, use Linux minor 17 from
the [NVIDIA v0.5.1 naming contract](https://github.com/kubernetes-sigs/dra-driver-nvidia-gpu/blob/v0.5.1/cmd/gpu-kubelet-plugin/deviceinfo.go#L122-L124).
Resolve it in `/proc/driver/nvidia/gpus/*/information`. Match the callback's
`pci_address` to the [DRANET PCI device name](https://github.com/kubernetes-sigs/dranet/blob/v1.6.0/pkg/names/names.go#L58-L65).
This requires AGCO-style `gpu-N`/`nic-N` request names, the two stock driver
names and the same node pool name in both allocation results. This does not
prove that NCCL used the NIC. Check [actual traffic](local-provider.md#compare-allocation-with-the-observed-path).

**Rollback:** stop submitting profiled claims. Let their consumers finish and
release resources. Restore the previous DRANET profile settings and mount,
then disable `provider.dranetWebhook`. The release callback is stateless and
idempotent. No cluster-wide admission objects need removal.

## Reproduce the upstream client check

Use Linux, Go 1.26+, Python 3 and curl. Run from the checkout root. The
separate temporary module keeps DRANET dependencies out of the agent.

```sh
CGO_ENABLED=0 go build -mod=readonly -o bin/agent .
root=$PWD
work=$(mktemp -d)
(
  set -e
  cd "$work"
  go mod init agco-contract
  go get sigs.k8s.io/dranet/pkg/cloudprovider/webhook@v1.6.0
  CGO_ENABLED=0 go build -mod=readonly -o client "$root/test/dranet-client.go"
)
python3 test/verify-provider.py bin/agent "$work/client"
```

This uses the real DRANET client and its generic and RDMA-only configuration
validators against AGCO with a synthetic allocation. It is not a live driver,
AKS node, CNI execution or throughput test.
