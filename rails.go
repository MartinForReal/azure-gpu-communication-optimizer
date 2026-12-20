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
	"time"
)

// This is a per-host operator input, never a Pod annotation. One rail per
// single-port HCA; a name by itself is not proof of port identity.
type railInventory struct {
	SKU       string    `json:"sku"`
	Fabric    string    `json:"fabric"`
	ExpiresAt time.Time `json:"expiresAt"`
	Ports     []struct {
		PCI  string `json:"pci"`
		GUID string `json:"guid"`
		Rail string `json:"rail"`
	} `json:"ports"`
}

var labelValue = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)

func (m *pciMapReport) attachRails(path string, t *topology, now time.Time) error {
	if !m.ProfileMatched || t.Family != "ndv5" {
		return errors.New("rail inventory requires a complete NDv5 profile")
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
	if dec.Decode(&inv) != nil || dec.Decode(new(json.RawMessage)) != io.EOF || inv.SKU != t.sku || !labelValue.MatchString(inv.Fabric) || len(inv.Ports) != len(t.NICs) || !now.Before(inv.ExpiresAt) || inv.ExpiresAt.After(now.Add(24*time.Hour)) {
		return errors.New("invalid, stale or wrong-SKU rail inventory")
	}
	rails := map[string]string{}
	seenGUID, seenRail := map[string]bool{}, map[string]bool{}
	for _, r := range inv.Ports {
		d := m.Devices[r.PCI]
		if d.Kind != "ib" || rails[r.PCI] != "" || r.GUID == "" || d.Ports[0].GUID != r.GUID || seenGUID[r.GUID] || !labelValue.MatchString(r.Rail) || seenRail[r.Rail] {
			return errors.New("rail inventory does not uniquely match local IB ports")
		}
		rails[r.PCI] = r.Rail
		seenRail[r.Rail] = true
		seenGUID[r.GUID] = true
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
	m.ExpiresAt = &inv.ExpiresAt
	return nil
}
