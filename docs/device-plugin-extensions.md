# Can a classic device plugin call a topology webhook?

**Not in the stock versions checked below.** None exposes a configurable
callback like DRANET's `ProfileProvider`. You can generate pool configuration
or consume allocations without an AGCO SDK. A new allocation policy needs
plugin code, but it can read local JSON without importing an SDK.
Installing the [local provider](local-provider.md) alone changes no decisions.
For the opt-in DRA path, see the [AGCO DRANET observation webhook](dranet-webhook.md).

## Which decision needs to change on AKS?

- **NCCL paths after allocation:** keep the NVIDIA GPU and shared-RDMA plugins.
  Use opt-in AGCO NRI injection or a manual topology XML mount. The
  [two-node H200 test](hardware-validation-ndv5-h200.md) compared those paths,
  not exclusive NIC allocation.
- **Require a GPU and InfiniBand pair:** on a pool with both DRA drivers, use
  [one claim per worker](dra-scheduling.md) with [two device requests and
  selectors][claims] matching the paired guest PCI addresses. Check both
  drivers' ResourceSlices first. Don't advertise the same devices through
  both systems. A classic GPU plus network DRA cannot enforce the pair.
  [DRANET's AKS examples][aks] cover GB300 and MI300X, not H200.

## What the hooks actually do

**DRANET v1.6.0** has a real [HTTP/JSON contract][webhook] (`--profile-provider=webhook`
and `--webhook-url`). `GET /health` must advertise `profileProvider: true`.
For a nonempty merged profile, [prepare][prepare] posts the selected device,
claim and config to `/GetProfileConfig` and merges the returned `NetworkConfig`.
[/ReleaseProfileConfig][release] takes `claim_uid` instead of the full claim.
No SDK required. This configures an **already selected NIC**; it cannot swap
devices. [IB-only devices][ib] have no netdev to configure.

**Kubernetes v1.36, classic v1beta1:** the plugin registers a resource with
kubelet. [Kubelet calls the plugin][rpc], not a chain of providers.
`ListAndWatch` reports ID, health and optional NUMA affinity, not pair IDs.
Optional `GetPreferredAllocation` receives available IDs, required IDs and
count; its advice isn't binding. [Allocate][allocate] receives device IDs,
not a Pod, claim or peer resource assignment. It returns container edits or
CDI references. Optional `PreStartContainer` isn't a release callback;
there is no deallocation RPC.

| Stock plugin | What can be configured without rebuilding? |
| --- | --- |
| NVIDIA GPU v0.19.0 | [Device list strategies][gpu-config] control delivery (environment, mounts, CDI). [Preferred allocation][gpu-rpc] calls the [built-in NVML policy][gpu-policy], not a NIC-aware service. Even v0.20.2's [packed/distributed choice][gpu-shared] is for shared devices, not a custom callback. |
| Mellanox shared RDMA v1.5.3 | [Selectors][rdma-filter] such as `ifNames` and `linkTypes` define a pool. `rdmaHcaMax` creates [numeric share IDs][shares]. [Preferred allocation is a stub][rdma-pref]. [Allocate][pool] returns the pool's device specs or CDI annotations, not an HCA per ID. [v1.5.4][pool-next] retains this behavior. |
| SR-IOV network device plugin v3.11.0 | [Filter pools][filters] by `pciAddresses`, link type, PKey or RDMA capability. [Additional information][extra] supplies static `PCIDEVICE_*_INFO` metadata. [Preferred allocation and pre-start are disabled][sriov-options]. |

**SR-IOV's apparent extension points:** `DeviceProvider`, `DeviceInfoProvider`
and `DeviceSelector` are Go interfaces. The stock factory [constructs providers][providers]
and [switches over known selectors and info providers][factory]; it doesn't
load an external implementation. `ddpProfiles` can [query devlink or run][ddp]
the fixed [ddptool command][tool] to read a profile, not execute user policy.

## Observe or configure a grant, don't replace it

- **PodResources:** a trusted node agent can [list assignments][pod] via the
  [privileged kubelet socket][socket]. Join container resource names and IDs
  to verified node inventory. A GPU UUID can resolve to a PCI address; a
  shared-RDMA token identifies only a pool share. Neither proves traffic.
- **Downstream CNI:** Multus v4.3.2 can [read PodResources][multus-pod] and
  [use the NetworkAttachmentDefinition's][multus]
  `k8s.v1.cni.cncf.io/resourceName` annotation to pass an allocated `deviceID`
  to a delegate. [SR-IOV CNI v2.10.0][cni] resolves the VF and its physical
  function (PF). A custom delegate can validate a grant, not renegotiate it.
  In a guest [without the PF][vm], don't rely on `pfNames`, `rootDevices` or
  SR-IOV CNI.

[claims]: https://github.com/kubernetes/website/blob/48085192be509fff40d1372c2e228e221af55448/content/en/docs/concepts/scheduling-eviction/dynamic-resource-allocation.md#L148-L156
[aks]: https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/examples/azure_aks_examples/README.md#L1-L42
[webhook]: https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/site/content/docs/contributing/webhook-providers.md#L14-L111
[prepare]: https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/pkg/driver/dra_hooks.go#L810-L841
[release]: https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/pkg/cloudprovider/webhook/webhook.go#L38-L65
[ib]: https://github.com/kubernetes-sigs/dranet/blob/8cce7acd14067158875212e8c575d42172baee8d/pkg/driver/dra_hooks.go#L337-L364
[rpc]: https://github.com/kubernetes/kubelet/blob/eb8f71c979ae0c22dc2f15f76c6aae7dccd22a23/pkg/apis/deviceplugin/v1beta1/api.proto#L10-L130
[allocate]: https://github.com/kubernetes/kubelet/blob/eb8f71c979ae0c22dc2f15f76c6aae7dccd22a23/pkg/apis/deviceplugin/v1beta1/api.proto#L148-L188
[gpu-config]: https://github.com/NVIDIA/k8s-device-plugin/blob/1ae8e5f02a47ad80e2b4fcc6c35a757c61ddd81f/README.md#L305-L338
[gpu-rpc]: https://github.com/NVIDIA/k8s-device-plugin/blob/1ae8e5f02a47ad80e2b4fcc6c35a757c61ddd81f/internal/plugin/server.go#L287-L366
[gpu-policy]: https://github.com/NVIDIA/k8s-device-plugin/blob/1ae8e5f02a47ad80e2b4fcc6c35a757c61ddd81f/internal/rm/nvml_manager.go#L98-L135
[gpu-shared]: https://github.com/NVIDIA/k8s-device-plugin/blob/17ab9a55d400ecc8d5a6c781a35f2744907fdd60/cmd/nvidia-device-plugin/main.go#L218-L225
[rdma-filter]: https://github.com/Mellanox/k8s-rdma-shared-dev-plugin/blob/948098b7540b739463dc03e9010c0ff36c2afd78/pkg/resources/resources_manager.go#L351-L380
[shares]: https://github.com/Mellanox/k8s-rdma-shared-dev-plugin/blob/948098b7540b739463dc03e9010c0ff36c2afd78/pkg/resources/server.go#L138-L165
[pool]: https://github.com/Mellanox/k8s-rdma-shared-dev-plugin/blob/948098b7540b739463dc03e9010c0ff36c2afd78/pkg/resources/server.go#L369-L406
[rdma-pref]: https://github.com/Mellanox/k8s-rdma-shared-dev-plugin/blob/948098b7540b739463dc03e9010c0ff36c2afd78/pkg/resources/server.go#L492-L495
[pool-next]: https://github.com/Mellanox/k8s-rdma-shared-dev-plugin/blob/078f0c38d727deb2756ddbab6d7db217b0d33a87/pkg/resources/server.go#L393-L431
[filters]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/pkg/netdevice/netDeviceProvider.go#L96-L140
[extra]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/README.md#L679-L695
[sriov-options]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/pkg/resources/server.go#L230-L246
[providers]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/pkg/factory/factory.go#L173-L185
[factory]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/pkg/factory/factory.go#L66-L107
[ddp]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/pkg/netdevice/pciNetDevice.go#L119-L144
[tool]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/pkg/utils/ddp.go#L72-L85
[pod]: https://github.com/kubernetes/kubelet/blob/eb8f71c979ae0c22dc2f15f76c6aae7dccd22a23/pkg/apis/podresources/v1/api.proto#L10-L71
[socket]: https://github.com/kubernetes/website/blob/48085192be509fff40d1372c2e228e221af55448/content/en/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins.md#L392-L408
[multus-pod]: https://github.com/k8snetworkplumbingwg/multus-cni/blob/1d81062afcb32eb7290fa28bcbc482c3d0c5cae9/pkg/kubeletclient/kubeletclient.go#L112-L166
[multus]: https://github.com/k8snetworkplumbingwg/multus-cni/blob/1d81062afcb32eb7290fa28bcbc482c3d0c5cae9/pkg/k8sclient/k8sclient.go#L310-L350
[cni]: https://github.com/k8snetworkplumbingwg/sriov-cni/blob/6e57b33abf15d8f5d49d27ff61d7deab4bbb78a2/pkg/config/config.go#L39-L84
[vm]: https://github.com/k8snetworkplumbingwg/sriov-network-device-plugin/blob/d9b3819fcfaa15d40b9cdfdc4ee0888d956c17a1/README.md#L697-L710
