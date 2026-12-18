package topology

import (
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
)

var (
	guestBDF    = regexp.MustCompile(`^[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]$`)
	adapterName = regexp.MustCompile(`^[a-zA-Z0-9_.-]+$`)
	portGUID    = regexp.MustCompile(`^[0-9a-f]{16}$`)
)

// Validate checks freshness and the complete guest endpoint set against the
// pinned profile. Group membership alone does not establish a usable pair.
func (s Snapshot) Validate(now time.Time) error {
	if s.Version != Version {
		return errors.New("unsupported topology snapshot version")
	}
	if s.ObservedAt.IsZero() || now.Before(s.ObservedAt) || !now.Before(s.ExpiresAt) || s.ExpiresAt.Sub(s.ObservedAt) > 2*time.Minute {
		return errors.New("invalid or expired topology snapshot lifetime")
	}
	digest, groups, kinds, err := profileFor(s.SKU)
	if err != nil {
		return err
	}
	// The profile loader verifies the lowercase hex SHA-256 of the XML.
	if s.ProfileSHA256 != digest {
		return errors.New("topology profile digest mismatch")
	}
	for bdf, d := range s.Devices {
		if !ValidBDF(bdf) || (kinds[bdf] == "" && d.Group != "") {
			return fmt.Errorf("unexpected topology endpoint %q", bdf)
		}
	}
	adapters := make(map[string]string)
	ports := make(map[string]bool)
	guids := make(map[string]bool)
	for bdf, kind := range kinds {
		d, ok := s.Devices[bdf]
		if !ok || d.Kind != kind || d.Group == "" || d.Group != groups[bdf] {
			return fmt.Errorf("topology endpoint %s missing or inconsistent with profile", bdf)
		}
		if kind == "ib" && len(d.Ports) == 0 {
			return fmt.Errorf("missing native IB port at %s", bdf)
		}
		for _, p := range d.Ports {
			if kind != "ib" || p.Number < 1 || !adapterName.MatchString(p.Adapter) || p.Adapter == "." || p.Adapter == ".." {
				return fmt.Errorf("invalid IB port at %s", bdf)
			}
			key := fmt.Sprintf("%s:%d", p.Adapter, p.Number)
			if owner := adapters[p.Adapter]; ports[key] || (owner != "" && owner != bdf) {
				return fmt.Errorf("conflicting IB adapter or port at %s", bdf)
			}
			adapters[p.Adapter], ports[key] = bdf, true
			if (p.RailID != "" || p.SwitchID != "") && (p.GUID == "" || p.State != "4: ACTIVE") {
				return fmt.Errorf("fabric metadata requires an identified active port at %s", bdf)
			}
			if p.GUID != "" {
				if !ValidPortGUID(p.GUID) || guids[p.GUID] {
					return fmt.Errorf("invalid or duplicate IB port GUID at %s", bdf)
				}
				guids[p.GUID] = true
			}
		}
	}
	return nil
}

// CanonicalBDF lowercases a guest PCI address and removes NVIDIA's four
// leading domain padding zeros. It does not validate the result.
func CanonicalBDF(bdf string) string {
	if len(bdf) == 16 {
		bdf = strings.TrimPrefix(bdf, "0000")
	}
	return strings.ToLower(bdf)
}

// ValidBDF reports whether bdf is a full, lowercase guest PCI address.
func ValidBDF(bdf string) bool {
	return guestBDF.MatchString(bdf)
}

// ValidPortGUID reports whether guid is a nonzero 16-digit lowercase hex ID.
func ValidPortGUID(guid string) bool {
	return portGUID.MatchString(guid) && guid != "0000000000000000"
}

// Pair resolves either full guest PCI address to a unique GPU and single-port
// active IB NIC. Shared bridges stay ambiguous regardless of port health.
func (s Snapshot) Pair(bdf string, now time.Time) (gpu, nic string, err error) {
	if err := s.Validate(now); err != nil {
		return "", "", err
	}
	group := s.Devices[CanonicalBDF(bdf)].Group
	if group == "" {
		return "", "", errors.New("no profile group for guest PCI address")
	}
	for addr, d := range s.Devices {
		if d.Group != group {
			continue
		}
		switch {
		case d.Kind == "gpu" && gpu == "":
			gpu = addr
		case d.Kind == "ib" && nic == "":
			nic = addr
		default:
			return "", "", fmt.Errorf("ambiguous topology group %s", group)
		}
	}
	ports := s.Devices[nic].Ports
	if gpu == "" || len(ports) != 1 || ports[0].State != "4: ACTIVE" {
		return "", "", fmt.Errorf("no single active GPU/IB pair in %s", group)
	}
	return gpu, nic, nil
}

// DRAAttribute returns a string attribute for the owning GPU or NIC driver to
// publish. It does not edit a ResourceSlice or claim.
func (s Snapshot) DRAAttribute(bdf string, now time.Time) (key, value string, err error) {
	gpu, _, err := s.Pair(bdf, now)
	if err != nil {
		return "", "", err
	}
	return "gpu-topology.aks.azure.com/localityGroup", s.Devices[gpu].Group, nil
}

// PreferredNIC returns the classic device plugin's original available ID for
// an already allocated GPU. The plugin supplies its NIC ID-to-guest-BDF
// inventory. A shared NIC is not a dedicated grant, even with one ID free.
func (s Snapshot) PreferredNIC(gpuBDF string, available []string, deviceBDF map[string]string, now time.Time) (string, error) {
	gpu, nic, err := s.Pair(gpuBDF, now)
	if err != nil {
		return "", err
	}
	if gpu != CanonicalBDF(gpuBDF) {
		return "", errors.New("expected an allocated GPU address")
	}
	seen := make(map[string]bool)
	for _, id := range available {
		if strings.TrimSpace(id) == "" || seen[id] || s.Devices[CanonicalBDF(deviceBDF[id])].Kind != "ib" {
			return "", errors.New("invalid or duplicate available NIC ID")
		}
		seen[id] = true
	}
	var preferred string
	for id, address := range deviceBDF {
		bdf := CanonicalBDF(address)
		if pciID := CanonicalBDF(id); ValidBDF(pciID) && pciID != bdf {
			return "", errors.New("NIC PCI ID conflicts with driver inventory")
		}
		if bdf != nic {
			continue
		}
		if preferred != "" || id == "" {
			return "", errors.New("ambiguous NIC device IDs")
		}
		preferred = id
	}
	if !seen[preferred] {
		return "", errors.New("paired NIC is unavailable")
	}
	return preferred, nil
}

// ValidateCNI checks the actual grant before network setup. A mismatch is an
// error, never permission to substitute a different device.
func (s Snapshot) ValidateCNI(gpuBDF, nicBDF string, now time.Time) error {
	gpu, nic, err := s.Pair(gpuBDF, now)
	if err != nil {
		return err
	}
	if gpu != CanonicalBDF(gpuBDF) || nic != CanonicalBDF(nicBDF) {
		return errors.New("allocated GPU and NIC do not match the topology pair")
	}
	return nil
}
