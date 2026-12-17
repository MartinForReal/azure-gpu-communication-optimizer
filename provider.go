package main

import (
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"
)

type nodeReport struct {
	ProfileNUMA     map[string]int      `json:"profileNUMA"`
	NUMADifferences []string            `json:"numaDifferences,omitempty"`
	Inventory       nodeCapture         `json:"inventory"`
	ProfileDigest   string              `json:"profileSHA256"`
	Candidates      map[string][]string `json:"profileCandidates"`
	Grants          map[string]string   `json:"grantResolution,omitempty"`
	Active          map[string]string   `json:"activeIBPorts"` // port GUID -> PCI address
	Issues          []string            `json:"issues"`
}

var guidPattern = regexp.MustCompile(`^[0-9a-f]{16}$`)

func normalizedPCI(id string) string {
	id = strings.ToLower(id)
	if len(id) == 16 {
		id = strings.TrimPrefix(id, "0000")
	}
	return id
}

// Consider every identifier together. Multiple ports on one PCI function
// are fine; multiple matching functions or a conflicting ID are not.
func resolveGrant(g grant, devices map[string]pciObservation) string {
	if g.Shared {
		return "shared"
	}
	if g.PCI == "" && g.DRAPCI == "" && g.Adapter == "" && g.UUID == "" {
		return "unknown"
	}
	found := ""
	for bdf, d := range devices {
		if g.PCI != "" && normalizedPCI(g.PCI) != bdf || g.DRAPCI != "" && normalizedPCI(g.DRAPCI) != bdf || g.UUID != "" && d.UUID != g.UUID {
			continue
		}
		if g.Adapter != "" && !slices.ContainsFunc(d.Ports, func(p ibPort) bool { return p.Adapter == g.Adapter }) {
			continue
		}
		if found != "" {
			return "disputed"
		}
		found = bdf
	}
	if found == "" {
		return "disputed"
	}
	return found
}

func inspect(n nodeCapture) (nodeReport, error) {
	t, err := lookup(n.SKU)
	if err != nil {
		return nodeReport{}, err
	}
	r := nodeReport{Inventory: n, ProfileDigest: t.Digest, Candidates: t.candidates, Grants: map[string]string{}, Active: map[string]string{}, Issues: []string{}}
	r.ProfileNUMA = t.numa
	for _, gpu := range t.GPUs {
		d := n.Devices[gpu]
		if d.Vendor != "0x10de" || !strings.HasPrefix(d.Class, "0x03") {
			r.Issues = append(r.Issues, "missing or mismatched GPU "+gpu)
		}
	}
	for _, nic := range t.NICs {
		d := n.Devices[nic]
		if d.Vendor != "0x15b3" || !strings.HasPrefix(d.Class, "0x02") {
			r.Issues = append(r.Issues, "missing or mismatched adapter "+nic)
		} else if len(d.Ports) > 0 && !slices.ContainsFunc(d.Ports, func(p ibPort) bool { return p.Layer == "InfiniBand" }) {
			r.Issues = append(r.Issues, "no InfiniBand link layer at "+nic)
		}
	}
	seen := map[string]bool{}
	for _, bdf := range slices.Sorted(maps.Keys(n.Devices)) {
		if !bdfPattern.MatchString(bdf) {
			return nodeReport{}, fmt.Errorf("invalid inventory BDF %q", bdf)
		}
		d := n.Devices[bdf]
		if expected, ok := t.numa[bdf]; ok && d.NUMA != nil && *d.NUMA >= 0 && *d.NUMA != expected {
			r.NUMADifferences = append(r.NUMADifferences, bdf)
		}
		if d.UUID != "" {
			if seen["uuid:"+d.UUID] {
				r.Issues = append(r.Issues, "duplicate GPU UUID at "+bdf)
			}
			seen["uuid:"+d.UUID] = true
		}
		for _, p := range d.Ports {
			key := fmt.Sprintf("%s:%d", p.Adapter, p.Number)
			if !nicRE.MatchString(p.Adapter) || p.Number < 1 || seen[key] {
				r.Issues = append(r.Issues, "invalid or duplicate port "+key)
				continue
			}
			seen[key] = true
			if p.Layer != "InfiniBand" || !guidPattern.MatchString(p.GUID) || p.GUID == "0000000000000000" {
				continue
			}
			if seen[p.GUID] {
				delete(r.Active, p.GUID)
				r.Issues = append(r.Issues, "duplicate port GUID "+p.GUID)
				continue
			}
			seen[p.GUID] = true
			if p.State == "4: ACTIVE" && slices.Contains(t.NICs, bdf) && d.Vendor == "0x15b3" && strings.HasPrefix(d.Class, "0x02") {
				r.Active[p.GUID] = bdf
			}
		}
	}
	for _, g := range n.Grants {
		if g.ID == "" || r.Grants[g.ID] != "" {
			return nodeReport{}, fmt.Errorf("missing or duplicate grant ID")
		}
		result := resolveGrant(g, n.Devices)
		r.Grants[g.ID] = result
		if result == "disputed" {
			r.Issues = append(r.Issues, "disputed grant "+g.ID)
		}
	}
	return r, nil
}
