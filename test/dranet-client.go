//go:build ignore

// Build in a separate module with sigs.k8s.io/dranet v1.6.0. The upstream
// driver's dependencies are deliberately not linked into the node agent.
package main

import (
	"context"
	"encoding/json"
	"log"
	"os"
	"reflect"

	resource "k8s.io/api/resource/v1"
	"sigs.k8s.io/dranet/pkg/apis"
	"sigs.k8s.io/dranet/pkg/cloudprovider"
	"sigs.k8s.io/dranet/pkg/cloudprovider/webhook"
)

func main() {
	var template resource.ResourceClaimTemplate
	if err := json.NewDecoder(os.Stdin).Decode(&template); err != nil {
		log.Fatal(err)
	}
	claim := &resource.ResourceClaim{Spec: template.Spec.Spec}
	claim.UID = "synthetic"
	cfg := claim.Spec.Devices.Config
	if len(cfg) != 1 || cfg[0].Opaque == nil || cfg[0].Opaque.Driver != "dra.net" || !reflect.DeepEqual(cfg[0].Requests, []string{"nic-0"}) {
		log.Fatal("expected NIC-only profile")
	}
	raw := &cfg[0].Opaque.Parameters
	user, errs := apis.ValidateConfig(raw)
	if len(errs) > 0 || user == nil || user.Profile != "agco-observe" {
		log.Fatalf("invalid config: %v", errs)
	}
	if errs := apis.ValidateRDMAOnlyConfig(raw); len(errs) > 0 {
		log.Fatal(errs)
	}
	claim.Status.Allocation = &resource.AllocationResult{Devices: resource.DeviceAllocationResult{
		Results: []resource.DeviceRequestAllocationResult{
			{Driver: "gpu.nvidia.com", Pool: "node-a", Request: "gpu-0", Device: "gpu-17"},
			{Driver: "dra.net", Pool: "node-a", Request: "nic-0", Device: "pci-0104-00-00-0"},
		},
		Config: []resource.DeviceAllocationConfiguration{{Source: "FromClaim", Requests: cfg[0].Requests, DeviceConfiguration: cfg[0].DeviceConfiguration}},
	}}
	provider, err := webhook.NewWebhookProvider(context.Background(), "unix://"+os.Args[1])
	if err != nil {
		log.Fatal(err)
	}
	if !provider.HasProfileProvider() || provider.HasCloudProvider() {
		log.Fatal("unexpected capabilities")
	}
	id := cloudprovider.DeviceIdentifiers{PCIAddress: "0104:00:00.0"}
	merged := apis.MergeNetworkConfig(user, nil)
	extra, err := provider.GetProfileConfig(id, claim, merged)
	if err != nil {
		log.Fatal(err)
	}
	if !reflect.DeepEqual(extra, &apis.NetworkConfig{}) {
		log.Fatal("unexpected network edits")
	}
	final := apis.MergeNetworkConfig(merged, extra)
	if errs := final.Validate(); len(errs) != 0 {
		log.Fatal(errs)
	}
	for range 2 {
		if err := provider.ReleaseProfileConfig(id, claim.UID, final); err != nil {
			log.Fatal(err)
		}
	}
	log.Print("PASS: upstream DRANET profile client and RDMA-only validation")
}
