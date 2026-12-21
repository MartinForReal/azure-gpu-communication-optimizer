package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"
	"time"
)

type pciEndpoint struct {
	Kind        string   `json:"kind"`
	Group       string   `json:"localityGroup,omitempty"`
	ProfileNUMA *int     `json:"profileNUMA,omitempty"`
	NUMA        *int     `json:"numa,omitempty"`
	UUID        string   `json:"uuid,omitempty"`
	Ports       []ibPort `json:"ports,omitempty"`
	Verbs       []string `json:"verbs,omitempty"`
	otherPorts  bool     // This HCA also has ports omitted from the native IB view.
}

type pciMapReport struct {
	ProfileMatched  bool       `json:"profileMatched"`
	RailProfile     string     `json:"railProfile,omitempty"`
	LeafGroup       string     `json:"leafGroup,omitempty"`
	Fabric          string     `json:"fabric,omitempty"`
	ExpiresAt       *time.Time `json:"expiresAt,omitempty"`
	pairs           map[string]string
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
		return m, fmt.Errorf("diagnostics require --sku or AZURE_VM_SKU")
	}
	t, err := lookup(o.sku)
	if err != nil {
		return m, err
	}
	m = pciMapReport{pairs: t.Pairs, SKU: t.sku, Source: "profile-only", Digest: t.Digest, Devices: make(map[string]pciEndpoint)}
	attach := func(bdf string, d pciEndpoint) {
		if (d.Kind == "gpu" && slices.Contains(t.GPUs, bdf)) || (d.Kind == "ib" && slices.Contains(t.NICs, bdf)) {
			d.Group = t.groups[bdf]
			numa := t.numa[bdf]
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
	n, err := capturePCI(o)
	if err != nil {
		return pciMapReport{}, err
	}
	m.Source = "guest+profile"
	for bdf, d := range n {
		m.IncompletePorts = m.IncompletePorts || d.IncompletePorts
		if d.Vendor == "0x10de" && strings.HasPrefix(d.Class, "0x03") {
			attach(bdf, pciEndpoint{Kind: "gpu", NUMA: d.NUMA, UUID: d.UUID})
			continue
		}
		var ports []ibPort
		for _, p := range d.Ports {
			if p.Layer == "InfiniBand" {
				ports = append(ports, p)
			}
		}
		if len(ports) > 0 {
			attach(bdf, pciEndpoint{
				Kind: "ib", NUMA: d.NUMA, Ports: ports, Verbs: d.Verbs,
				otherPorts: len(ports) != len(d.Ports),
			})
		}
	}
	m.ProfileMatched = m.complete(t)
	if o.railInventory != "" {
		err = m.attachRails(o.railInventory, t, time.Now())
		return m, err
	}
	return m, nil
}

// NVIDIA tools sometimes zero-pad the PCI domain to eight digits.
func canonicalPCI(address string) string {
	if len(address) == 16 {
		address = strings.TrimPrefix(address, "0000")
	}
	return strings.ToLower(address)
}

// Compare one exclusive grant and an optional independently resolved NCCL
// adapter:port. Port counters cover the whole port, not just this workload.
func checkLocalPath(s pciMapReport, in io.Reader, out io.Writer) error {
	var req struct {
		GPU      string `json:"gpuPCI"`
		NIC      string `json:"nicPCI"`
		Observed string `json:"observedPort"`
	}
	r := &io.LimitedReader{R: in, N: 4097}
	dec := json.NewDecoder(r)
	dec.DisallowUnknownFields()
	if dec.Decode(&req) != nil || dec.Decode(new(json.RawMessage)) != io.EOF || r.N == 0 {
		return errors.New("expected one path observation up to 4 KiB")
	}
	gpu, nic := canonicalPCI(req.GPU), canonicalPCI(req.NIC)
	if s.Devices[gpu].Kind != "gpu" || s.Devices[nic].Kind != "ib" {
		return errors.New("expected assigned GPU and IB guest PCI addresses")
	}
	allocation, runtime, reason := "mismatch", "unknown", ""
	expected := s.pairs[gpu]
	if expected == "" {
		allocation, reason = "unknown", "no unique profile pair"
	} else if s.IncompletePorts || s.Devices[expected].Kind != "ib" {
		allocation, reason = "unknown", "incomplete guest inventory"
	} else if ports := s.Devices[expected].Ports; len(ports) != 1 || ports[0].State != "4: ACTIVE" {
		allocation, reason = "unknown", "expected NIC has no unique active port"
	} else if nic == expected {
		allocation = "matched"
	}
	if req.Observed != "" && !s.IncompletePorts {
		runtime = "mismatch"
		for _, p := range s.Devices[nic].Ports {
			if fmt.Sprintf("%s:%d", p.Adapter, p.Number) == req.Observed {
				runtime = "matched"
			}
		}
	}
	return json.NewEncoder(out).Encode(map[string]any{
		"sku": s.SKU, "profileSHA256": s.Digest, "gpuPCI": gpu, "nicPCI": nic, "expectedNIC": expected,
		"localityGroup": s.Devices[gpu].Group, "allocation": allocation, "runtime": runtime,
		"observedPort": req.Observed, "assignedPorts": s.Devices[nic].Ports, "reason": reason,
	})
}
