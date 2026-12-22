package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"slices"
	"strings"
	"time"
)

// This is a per-host operator input, never a Pod annotation. One rail per
// single-port HCA; a name by itself is not proof of port identity.
type railInventory struct {
	SKU       string   `json:"sku"`
	Fabric    string   `json:"fabric"`
	ExpiresAt string   `json:"expiresAt"`
	LeafSet   *leafSet `json:"leafSet,omitempty"`
	Ports     []struct {
		PCI  string `json:"pci"`
		GUID string `json:"guid"`
		Rail string `json:"rail"`
	} `json:"ports"`
}

type leafSet struct {
	Authority     string            `json:"authority"`
	Generation    string            `json:"generation"`
	ObservedAt    string            `json:"observedAt"`
	GPUUUIDsByPCI map[string]string `json:"gpuUUIDsByPCI"`
	LeavesByGUID  map[string]string `json:"leavesByGUID"`
}

var labelValue = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
var opaqueID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
var gpuUUID = regexp.MustCompile(`^gpu-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
var leafTimestamp = regexp.MustCompile(`^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$`)
var inventoryKey = regexp.MustCompile(`^(sku|fabric|expiresAt|ports|pci|guid|rail|leafSet|authority|generation|observedAt|gpuUUIDsByPCI|leavesByGUID|[0-9a-f]{16})$`)

// Only a leaf opt-in requires exact, unique keys. Preserve the legacy
// rail-only decoder, but reject null even if the final "LEAFSET":null
// hid an earlier opt-in from the typed decoder.
func unambiguousInventory(d *json.Decoder, exactKeys bool) bool {
	token, err := d.Token()
	if err != nil || token == nil {
		return false
	}
	if _, ok := token.(json.Delim); !ok {
		return true
	}
	seen := map[string]bool{}
	for d.More() {
		if token == json.Delim('{') {
			field, err := d.Token()
			key, _ := field.(string)
			if err != nil || (exactKeys && (seen[key] || (!inventoryKey.MatchString(key) && !guestBDF.MatchString(key)))) {
				return false
			}
			seen[key] = true
		}
		if !unambiguousInventory(d, exactKeys) {
			return false
		}
	}
	_, err = d.Token()
	return err == nil
}

// Match the offline rail comparison's opaque IDs. Spaces and newlines are
// reserved for separating fields and records in the fingerprint.
func validLeafID(id string) bool {
	switch strings.ToLower(id) {
	case "unknown", "none", "null":
		return false
	}
	return opaqueID.MatchString(id)
}

func (inv railInventory) deadline(now time.Time) (time.Time, error) {
	// Rail-only inputs bound the remaining lifetime. For a leaf set, bound
	// the entire observation window, not just the time left to serve it.
	start := now
	if set := inv.LeafSet; set != nil {
		observed, err := time.Parse(time.RFC3339, set.ObservedAt)
		// time.Parse alone normalizes some invalid offsets and fractions.
		if err != nil || observed.After(now) ||
			!leafTimestamp.MatchString(set.ObservedAt) || !leafTimestamp.MatchString(inv.ExpiresAt) {
			return time.Time{}, errors.New("invalid leaf observation window")
		}
		start = observed
	}
	end, err := time.Parse(time.RFC3339, inv.ExpiresAt)
	if err != nil || !now.Before(end) || end.After(start.Add(24*time.Hour)) {
		return time.Time{}, errors.New("invalid or stale rail inventory deadline")
	}
	return end, nil
}

func (m *pciMapReport) attachRails(path string, t *topology, now time.Time) error {
	if !m.ProfileMatched || t.Family != "ndv5" {
		return errors.New("unknown: rail inventory requires a complete NDv5 profile with one native IB port per HCA")
	}
	fi, err := os.Lstat(path)
	if err != nil || !fi.Mode().IsRegular() {
		return errors.New("rail inventory must be a regular file")
	}
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, 16385))
	if err != nil || len(raw) > 16384 {
		return errors.New("cannot read rail inventory within 16 KiB")
	}
	var inv railInventory
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	if dec.Decode(&inv) != nil || dec.Decode(new(json.RawMessage)) != io.EOF ||
		!unambiguousInventory(json.NewDecoder(bytes.NewReader(raw)), inv.LeafSet != nil) {
		return errors.New("invalid or ambiguous rail inventory JSON")
	}
	if inv.SKU != t.sku || !labelValue.MatchString(inv.Fabric) || len(inv.Ports) != len(t.NICs) {
		return errors.New("invalid or wrong-SKU rail inventory")
	}
	deadline, err := inv.deadline(now)
	if err != nil {
		return err
	}
	rails := map[string]string{}
	seenGUID, seenRail := map[string]bool{}, map[string]bool{}
	for _, r := range inv.Ports {
		d := m.Devices[r.PCI]
		if d.Kind != "ib" || rails[r.PCI] != "" || r.GUID == "" || d.Ports[0].GUID != r.GUID || seenGUID[r.GUID] || !labelValue.MatchString(r.Rail) || seenRail[r.Rail] {
			return errors.New("unknown: rail inventory does not uniquely match local IB ports")
		}
		rails[r.PCI] = r.Rail
		seenRail[r.Rail] = true
		seenGUID[r.GUID] = true
	}
	if inv.LeafSet != nil {
		if err := m.verifyLeafDevices(t, inv.LeafSet.GPUUUIDsByPCI); err != nil {
			return err
		}
		m.LeafGroup, err = inv.leafGroup(t)
		if err != nil {
			return err
		}
	}
	// Hash the canonical wiring, not host-specific GUIDs or interface names.
	// Publish no hints until every mapping is validated.
	h := sha256.New()
	fmt.Fprintln(h, t.Digest, inv.Fabric)
	for _, pci := range t.NICs {
		m.Devices[pci].Ports[0].Rail = rails[pci]
		fmt.Fprintln(h, pci, rails[pci])
	}
	m.RailProfile = fmt.Sprintf("%x", h.Sum(nil)[:16])
	m.Fabric = inv.Fabric
	m.ExpiresAt = &deadline
	return nil
}

func (m pciMapReport) verifyLeafDevices(t *topology, expectedGPUs map[string]string) error {
	// Bind this operator snapshot to the guest, not the peer fingerprint.
	// As in compare-rails, UUID identity and uniqueness ignore letter case.
	if len(expectedGPUs) != len(t.GPUs) {
		return errors.New("unknown: leaf inventory must cover every GPU")
	}
	seen := map[string]bool{}
	for _, pci := range t.GPUs {
		id := strings.ToLower(m.Devices[pci].UUID)
		if !gpuUUID.MatchString(id) || id == "gpu-00000000-0000-0000-0000-000000000000" ||
			seen[id] || id != strings.ToLower(expectedGPUs[pci]) {
			return errors.New("unknown: leaf inventory does not match current GPU identities")
		}
		seen[id] = true
	}
	// A confirmed down port rules the host out even if another state is
	// unknown. Do not infer a failure from an ambiguous or absent reading.
	unverified := false
	for _, pci := range t.NICs {
		d := m.Devices[pci]
		if !d.otherPorts && d.Ports[0].State == "1: DOWN" {
			return errors.New("ineligible: required IB port is down")
		}
		if d.otherPorts || d.Ports[0].State != "4: ACTIVE" {
			unverified = true
		}
	}
	if unverified {
		return errors.New("unknown: expected one verified active IB port per single-port HCA")
	}
	return nil
}

// Unlike the PCI wiring fingerprint, peers compare leaf attachments by rail.
func (inv railInventory) leafGroup(t *topology) (string, error) {
	set := inv.LeafSet
	if !validLeafID(inv.Fabric) || !validLeafID(set.Authority) || !validLeafID(set.Generation) {
		return "", errors.New("invalid leaf inventory scope")
	}
	// Each GUID already matched a distinct, nonzero local GID 0 interface ID.
	// Equal size plus a lookup for every port excludes both gaps and extras.
	if len(set.LeavesByGUID) != len(inv.Ports) {
		return "", errors.New("leaf set must cover exactly the local IB ports")
	}
	leaves := map[string]bool{}
	var pairs []string
	for _, port := range inv.Ports {
		leaf := set.LeavesByGUID[port.GUID]
		if !validLeafID(port.Rail) || !validLeafID(leaf) {
			return "", errors.New("invalid rail or leaf ID")
		}
		leaves[leaf] = true
		pairs = append(pairs, port.Rail+" "+leaf)
	}
	// Even a shared first switch needs a verified attachment on every rail.
	if len(leaves) != 1 && len(leaves) != len(inv.Ports) {
		return "", errors.New("leaf set requires one shared leaf or a distinct leaf per rail")
	}
	slices.Sort(pairs)
	h := sha256.New()
	fmt.Fprintln(h, "agco-leaf-group-v1", t.sku, t.Digest, inv.Fabric, set.Authority, set.Generation)
	for _, pair := range pairs {
		fmt.Fprintln(h, pair)
	}
	return fmt.Sprintf("%x", h.Sum(nil)[:16]), nil
}
