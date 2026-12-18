package main

import (
	"fmt"
	"slices"
	"strings"
	"time"
)

type pciEndpoint struct {
	GPUMinor    *int     `json:"gpuMinor,omitempty"`
	Kind        string   `json:"kind"`
	Group       string   `json:"localityGroup,omitempty"`
	ProfileNUMA *int     `json:"profileNUMA,omitempty"`
	NUMA        *int     `json:"numa,omitempty"`
	UUID        string   `json:"uuid,omitempty"`
	Ports       []ibPort `json:"ports,omitempty"`
	Verbs       []string `json:"verbs,omitempty"`
}

type pciMapReport struct {
	SKU             string                 `json:"sku"`
	Source          string                 `json:"source"`
	Digest          string                 `json:"profileSHA256"`
	Devices         map[string]pciEndpoint `json:"devices"`
	IncompletePorts bool                   `json:"incompletePorts,omitempty"`
}

// Endpoint identity comes from the guest. Only group membership comes from
// the pinned profile. No health, peer evidence or allocation is required.
func pciMapping(o options, profileOnly bool) (pciMapReport, error) {
	var m pciMapReport
	if o.sku == "" {
		return m, fmt.Errorf("--pci-map requires --sku or AZURE_VM_SKU")
	}
	t, err := lookup(o.sku)
	if err != nil {
		return m, err
	}
	m = pciMapReport{SKU: o.sku, Source: "profile-only", Digest: t.Digest, Devices: make(map[string]pciEndpoint)}
	attach := func(bdf string, d pciEndpoint) {
		if (d.Kind == "gpu" && slices.Contains(t.GPUs, bdf)) || (d.Kind == "ib" && slices.Contains(t.NICs, bdf)) {
			d.Group = t.Groups[bdf]
			numa := t.NUMA[bdf]
			d.ProfileNUMA = &numa
		}
		m.Devices[bdf] = d
	}
	if profileOnly {
		for _, bdf := range t.GPUs {
			attach(bdf, pciEndpoint{Kind: "gpu"})
		}
		for _, bdf := range t.NICs {
			attach(bdf, pciEndpoint{Kind: "ib"})
		}
		return m, nil
	}
	n, err := capturePCI(o, "", time.Time{})
	if err != nil {
		return pciMapReport{}, err
	}
	m.Source = "guest+profile"
	for bdf, d := range n.Devices {
		m.IncompletePorts = m.IncompletePorts || d.IncompletePorts
		if d.Vendor == "0x10de" && strings.HasPrefix(d.Class, "0x03") {
			attach(bdf, pciEndpoint{Kind: "gpu", NUMA: d.NUMA, UUID: d.UUID, GPUMinor: d.GPUMinor})
			continue
		}
		var ports []ibPort
		for _, p := range d.Ports {
			if p.Layer == "InfiniBand" {
				ports = append(ports, p)
			}
		}
		if len(ports) > 0 {
			attach(bdf, pciEndpoint{Kind: "ib", NUMA: d.NUMA, Ports: ports, Verbs: d.Verbs})
		}
	}
	return m, nil
}
