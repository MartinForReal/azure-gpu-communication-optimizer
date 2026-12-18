// Package topology shares read-only, node-local GPU and InfiniBand inventory
// with trusted device drivers. A snapshot is neither an allocation nor a lease.
package topology

import (
	"time"

	"github.com/MartinForReal/azure-gpu-communication-optimizer/profiles"
)

const Version = "v1"

type Snapshot struct {
	Version       string            `json:"version"`
	SKU           string            `json:"sku"`
	ProfileSHA256 string            `json:"profileSHA256"`
	ObservedAt    time.Time         `json:"observedAt"`
	ExpiresAt     time.Time         `json:"expiresAt"`
	Devices       map[string]Device `json:"devices"`
}

type Device struct {
	GPUMinor *int   `json:"gpuMinor,omitempty"`
	Kind     string `json:"kind"`
	Group    string `json:"localityGroup"`
	Ports    []Port `json:"ports,omitempty"`
}

type Port struct {
	Adapter  string  `json:"adapter"`
	Number   int     `json:"number"`
	GUID     string  `json:"guid,omitempty"`
	State    string  `json:"state"`
	RailID   string  `json:"railID,omitempty"`
	SwitchID string  `json:"switchID,omitempty"`
	TxBytes  *uint64 `json:"txBytes,omitempty"`
	RxBytes  *uint64 `json:"rxBytes,omitempty"`
}

func profileFor(sku string) (string, map[string]string, map[string]string, error) {
	p, err := profiles.Lookup(sku)
	if err != nil {
		return "", nil, nil, err
	}
	kinds := make(map[string]string)
	for _, b := range p.GPUs {
		kinds[b] = "gpu"
	}
	for _, b := range p.NICs {
		kinds[b] = "ib"
	}
	return p.Digest, p.Groups, kinds, nil
}
