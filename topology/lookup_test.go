package topology

import (
	"fmt"
	"testing"
	"time"
)

var observed = time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)

// Profile endpoints from profiles/ndv5-topo.xml; port observations are synthetic.
func testSnapshot(now time.Time) Snapshot {
	s := Snapshot{
		Version: "v1", SKU: "Standard_ND96isr_H100_v5",
		ProfileSHA256: "c26ff47f1decf03d44ee6e90c4a8afd3bddeec334c5545008f33af2a297e2834",
		ObservedAt:    now, ExpiresAt: now.Add(45 * time.Second),
		Devices: make(map[string]Device),
	}
	for i, domain := range []string{"0001", "0002", "0003", "0008", "0009", "000a", "000b", "000c"} {
		group := fmt.Sprintf("ndv5-%02d", i+1)
		s.Devices[domain+":00:00.0"] = Device{Kind: "gpu", Group: group}
		s.Devices[fmt.Sprintf("010%d:00:00.0", i+1)] = Device{Kind: "ib", Group: group,
			Ports: []Port{{Adapter: fmt.Sprintf("mlx5_%d", 7-i), Number: 1, State: "4: ACTIVE"}},
		}
	}
	return s
}

func TestValidateProfileAndLifetime(t *testing.T) {
	s := testSnapshot(observed)
	s.ExpiresAt = observed.Add(2 * time.Minute)
	for _, now := range []time.Time{observed, s.ExpiresAt.Add(-time.Nanosecond)} {
		if err := s.Validate(now); err != nil {
			t.Fatal(err)
		}
	}
	for name, edit := range map[string]func(*Snapshot){
		"version":          func(s *Snapshot) { s.Version = "v2" },
		"future":           func(s *Snapshot) { s.ObservedAt = observed.Add(time.Second) },
		"expired":          func(s *Snapshot) { s.ObservedAt = observed.Add(-time.Minute); s.ExpiresAt = observed },
		"long TTL":         func(s *Snapshot) { s.ExpiresAt = observed.Add(2*time.Minute + time.Nanosecond) },
		"unknown SKU":      func(s *Snapshot) { s.SKU = "other" },
		"malformed digest": func(s *Snapshot) { s.ProfileSHA256 = "invalid" },
		"wrong digest":     func(s *Snapshot) { s.ProfileSHA256 = "0" + s.ProfileSHA256[1:] },
		"incomplete":       func(s *Snapshot) { delete(s.Devices, "0001:00:00.0") },
		"alias":            func(s *Snapshot) { s.Devices["00000001:00:00.0"] = s.Devices["0001:00:00.0"] },
		"wrong group":      func(s *Snapshot) { s.Devices["0001:00:00.0"] = s.Devices["0002:00:00.0"] },
		"wrong kind":       func(s *Snapshot) { s.Devices["0001:00:00.0"] = s.Devices["0101:00:00.0"] },
		"malformed BDF": func(s *Snapshot) {
			s.Devices["00:00.0"] = s.Devices["0001:00:00.0"]
			delete(s.Devices, "0001:00:00.0")
		},
	} {
		t.Run(name, func(t *testing.T) {
			s := testSnapshot(observed)
			edit(&s)
			if err := s.Validate(observed); err == nil {
				t.Fatal("accepted invalid snapshot")
			}
		})
	}
}

func TestValidateRequiresPortButNotActiveLink(t *testing.T) {
	s := testSnapshot(observed)
	const nic = "0104:00:00.0"
	d := s.Devices[nic]
	d.Ports[0].State = "1: DOWN"
	if err := s.Validate(observed); err != nil {
		t.Fatalf("down port should remain visible: %v", err)
	}
	d.Ports = nil
	s.Devices[nic] = d
	if s.Validate(observed) == nil {
		t.Fatal("accepted an expected IB NIC without a port")
	}
}

func TestValidatePortIdentity(t *testing.T) {
	for name, edit := range map[string]func(Snapshot){
		"GPU with ports": func(s Snapshot) {
			d := s.Devices["0008:00:00.0"]
			d.Ports = s.Devices["0104:00:00.0"].Ports
			s.Devices["0008:00:00.0"] = d
		},
		"invalid adapter":   func(s Snapshot) { s.Devices["0104:00:00.0"].Ports[0].Adapter = "../mlx5" },
		"invalid port":      func(s Snapshot) { s.Devices["0104:00:00.0"].Ports[0].Number = 0 },
		"duplicate adapter": func(s Snapshot) { s.Devices["0104:00:00.0"].Ports[0].Adapter = "mlx5_7" },
		"bad GUID":          func(s Snapshot) { s.Devices["0104:00:00.0"].Ports[0].GUID = "0000000000000000" },
		"duplicate GUID": func(s Snapshot) {
			s.Devices["0101:00:00.0"].Ports[0].GUID = "1234567890abcdef"
			s.Devices["0104:00:00.0"].Ports[0].GUID = "1234567890abcdef"
		},
	} {
		t.Run(name, func(t *testing.T) {
			s := testSnapshot(observed)
			edit(s)
			if s.Validate(observed) == nil {
				t.Fatal("accepted invalid port identity")
			}
		})
	}
}

func TestGuestBDFHelpers(t *testing.T) {
	if got := CanonicalBDF("0000000A:FF:1F.7"); got != "000a:ff:1f.7" || !ValidBDF(got) {
		t.Fatalf("unexpected normalized BDF: %q", got)
	}
	if got := CanonicalBDF("1000000A:00:00.0"); got != "1000000a:00:00.0" {
		t.Fatalf("lost nonzero domain digits: %q", got)
	}
	for _, bdf := range []string{"000A:00:00.0", "0000000a:00:00.0", "00:00.0", "000a:00:20.0", "000a:00:00.8"} {
		if ValidBDF(bdf) {
			t.Errorf("accepted noncanonical BDF %q", bdf)
		}
	}
}

func TestValidPortGUID(t *testing.T) {
	if !ValidPortGUID("0123456789abcdef") {
		t.Fatal("rejected valid GUID")
	}
	for _, guid := range []string{"", "0000000000000000", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", "0123456789abcdeg"} {
		if ValidPortGUID(guid) {
			t.Errorf("accepted invalid GUID %q", guid)
		}
	}
}

func TestPairByFullGuestAddress(t *testing.T) {
	s := testSnapshot(observed)
	s.Devices["0010:00:00.0"] = Device{Kind: "gpu"} // outside the profile
	for _, bdf := range []string{"0000000A:00:00.0", "0106:00:00.0"} {
		gpu, nic, err := s.Pair(bdf, observed)
		if err != nil || gpu != "000a:00:00.0" || nic != "0106:00:00.0" {
			t.Errorf("Pair(%q) = %q, %q, %v", bdf, gpu, nic, err)
		}
	}
	for _, bdf := range []string{"", "00:00.0", "1000000a:00:00.0", "000a:00:00.1", "0010:00:00.0"} {
		if gpu, nic, err := s.Pair(bdf, observed); err == nil || gpu != "" || nic != "" {
			t.Errorf("Pair(%q) = %q, %q, %v", bdf, gpu, nic, err)
		}
	}
}

func TestPairNeedsExactlyOneActivePort(t *testing.T) {
	active := Port{Adapter: "mlx5_4", Number: 1, State: "4: ACTIVE"}
	down := Port{Adapter: "mlx5_4", Number: 2, State: "1: DOWN"}
	for _, ports := range [][]Port{nil, {down}, {active, down}, {{Adapter: "mlx5_4", Number: 1, State: "4: UNKNOWN"}}} {
		s := testSnapshot(observed)
		s.Devices["0104:00:00.0"] = Device{Kind: "ib", Group: "ndv5-04", Ports: ports}
		if gpu, nic, err := s.Pair("0008:00:00.0", observed); err == nil || gpu != "" || nic != "" {
			t.Errorf("returned pair for ports %v", ports)
		}
	}
}

func TestNDv4ValidButNotPaired(t *testing.T) {
	s := testSnapshot(observed)
	s.SKU = "Standard_ND96asr_v4"
	s.ProfileSHA256 = "c3583efb0b6e53f52410e32643b46bb6af99f5f34dcebc1868c47c233f84d2cf"
	clear(s.Devices)
	for i, domain := range []string{"0001", "0002", "0003", "0004", "000b", "000c", "000d", "000e"} {
		group := []string{"ndv4-02", "ndv4-01", "ndv4-04", "ndv4-03"}[i/2]
		s.Devices[domain+":00:00.0"] = Device{Kind: "gpu", Group: group}
		s.Devices[fmt.Sprintf("010%d:00:00.0", i+1)] = Device{Kind: "ib", Group: group,
			Ports: []Port{{Adapter: fmt.Sprintf("mlx5_%d", i), Number: 1, State: "4: ACTIVE"}},
		}
	}
	if err := s.Validate(observed); err != nil {
		t.Fatal(err)
	}
	for bdf := range s.Devices {
		if _, _, err := s.Pair(bdf, observed); err == nil {
			t.Fatalf("invented pair for %s", bdf)
		}
	}
}

func TestPrepareAllocation(t *testing.T) {
	s := testSnapshot(observed)
	const gpu = "00000008:00:00.0"
	devices := map[string]string{"driver-A": "0101:00:00.0", "driver-B": "00000104:00:00.0"}
	for _, bdf := range []string{gpu, devices["driver-B"]} {
		key, value, err := s.DRAAttribute(bdf, observed)
		if err != nil || key != "gpu-topology.aks.azure.com/localityGroup" || value != "ndv5-04" {
			t.Fatalf("DRAAttribute(%s) = %q, %q, %v", bdf, key, value, err)
		}
	}
	id, err := s.PreferredNIC(gpu, []string{"driver-A", "driver-B"}, devices, observed)
	if err != nil || id != "driver-B" {
		t.Fatalf("PreferredNIC = %q, %v", id, err)
	}
	if err := s.ValidateCNI(gpu, devices[id], observed); err != nil {
		t.Fatal(err)
	}
	if err := s.ValidateCNI(gpu, devices["driver-A"], observed); err == nil {
		t.Fatal("accepted a different allocated NIC")
	}
}

func TestRejectConflictingNICInventory(t *testing.T) {
	s := testSnapshot(observed)
	const gpu, nic = "0008:00:00.0", "0104:00:00.0"
	for _, tt := range []struct {
		name      string
		available []string
		inventory map[string]string
	}{
		{"not available", []string{"other"}, map[string]string{"other": "0101:00:00.0", "preferred": nic}},
		{"unknown ID", []string{"preferred", "unknown"}, map[string]string{"preferred": nic}},
		{"wrong kind", []string{"preferred", "other"}, map[string]string{"preferred": nic, "other": gpu}},
		{"duplicate ID", []string{"preferred", "preferred"}, map[string]string{"preferred": nic}},
		{"blank ID", []string{" "}, map[string]string{" ": nic}},
		{"shared NIC", []string{"a", "b"}, map[string]string{"a": nic, "b": "00000104:00:00.0"}},
		{"unavailable alias", []string{"a"}, map[string]string{"a": nic, "b": nic}},
		{"conflicting PCI ID", []string{"0101:00:00.0"}, map[string]string{"0101:00:00.0": nic}},
	} {
		t.Run(tt.name, func(t *testing.T) {
			if id, err := s.PreferredNIC(gpu, tt.available, tt.inventory, observed); err == nil || id != "" {
				t.Fatalf("PreferredNIC = %q, %v", id, err)
			}
		})
	}
}

func TestAdaptersWithholdUnusablePair(t *testing.T) {
	const gpu, nic = "0008:00:00.0", "0104:00:00.0"
	for _, reason := range []string{"expired", "down", "rail without GUID"} {
		t.Run(reason, func(t *testing.T) {
			s := testSnapshot(observed)
			now := observed
			switch reason {
			case "expired":
				now = s.ExpiresAt
			case "down":
				s.Devices[nic].Ports[0].State = "1: DOWN"
			case "rail without GUID":
				s.Devices[nic].Ports[0].RailID = "rail-a"
			}
			if k, v, err := s.DRAAttribute(gpu, now); err == nil || k != "" || v != "" {
				t.Error("returned DRA attribute")
			}
			if id, err := s.PreferredNIC(gpu, []string{"a"}, map[string]string{"a": nic}, now); err == nil || id != "" {
				t.Error("returned NIC preference")
			}
			if s.ValidateCNI(gpu, nic, now) == nil {
				t.Error("accepted CNI grant")
			}
		})
	}
	s := testSnapshot(observed)
	if _, err := s.PreferredNIC(nic, []string{"a"}, map[string]string{"a": nic}, observed); err == nil || s.ValidateCNI(nic, nic, observed) == nil {
		t.Error("accepted a NIC as the allocated GPU")
	}
}
