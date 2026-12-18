package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	topo "github.com/MartinForReal/azure-gpu-communication-optimizer/topology"
)

var (
	trafficGroup  = regexp.MustCompile(`^ndv[45]-[0-9]{2}$`)
	trafficHCA    = regexp.MustCompile(`^(mlx5_|mlx5_ib|ib)[0-9]{1,5}$`)
	trafficRail   = regexp.MustCompile(`^(rail[-_]?[a-z0-9]{1,8}|r[0-9]{1,4})$`)
	trafficSwitch = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,31}$`)
)

// Decode exactly one object with each required key present once. Struct
// decoding would also accept case-insensitive matches and repeated keys.
func railObject(data []byte, fields map[string]any) bool {
	d := json.NewDecoder(bytes.NewReader(data))
	if tok, err := d.Token(); err != nil || tok != json.Delim('{') {
		return false
	}
	for d.More() {
		tok, err := d.Token()
		key, ok := tok.(string)
		if err != nil || !ok || fields[key] == nil || d.Decode(fields[key]) != nil {
			return false
		}
		delete(fields, key)
	}
	end, err := d.Token()
	return len(fields) == 0 && err == nil && end == json.Delim('}') && d.Decode(new(json.RawMessage)) == io.EOF
}

func applyRailInventory(file string, s *topo.Snapshot, now time.Time) error {
	invalid := errors.New("invalid or unavailable rail inventory")
	const limit = 64 << 10
	if info, err := os.Stat(file); err != nil || !info.Mode().IsRegular() || info.Size() > limit {
		return invalid
	}
	f, err := os.Open(file)
	if err != nil {
		return invalid
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	var observed, expires time.Time
	var ports []json.RawMessage
	if err != nil || len(data) > limit || !railObject(data, map[string]any{
		"observedAt": &observed, "expiresAt": &expires, "ports": &ports,
	}) || len(ports) == 0 || len(ports) > 256 || observed.IsZero() ||
		observed.After(now) || !expires.After(now) || expires.Sub(observed) > time.Hour || expires.Before(s.ExpiresAt) {
		return invalid
	}

	// A second observation anywhere (even on a down port) makes a GUID
	// ambiguous. Never use the BDF alone to disambiguate it.
	counts := make(map[string]int)
	for _, d := range s.Devices {
		for _, p := range d.Ports {
			counts[p.GUID]++
		}
	}
	type hint struct{ rail, sw string }
	pending := make(map[*topo.Port]hint)
	for _, raw := range ports {
		var bdf, guid string
		var h hint
		if !railObject(raw, map[string]any{
			"bdf": &bdf, "guid": &guid, "railID": &h.rail, "switchID": &h.sw,
		}) || !topo.ValidBDF(bdf) || !topo.ValidPortGUID(guid) || counts[guid] != 1 ||
			!trafficRail.MatchString(h.rail) || !trafficSwitch.MatchString(h.sw) || !knownDomain(h.sw) {
			return invalid
		}
		d := s.Devices[bdf]
		var match *topo.Port
		for i := range d.Ports {
			p := &d.Ports[i]
			if p.GUID == guid && p.State == "4: ACTIVE" {
				match = p
			}
		}
		if _, duplicate := pending[match]; d.Kind != "ib" || match == nil || duplicate {
			return invalid
		}
		pending[match] = h
	}
	for p, h := range pending {
		p.RailID, p.SwitchID = h.rail, h.sw
	}
	return nil
}

// Linux Documentation/ABI/stable/sysfs-class-infiniband: port_xmit_data
// and port_rcv_data count octets divided by four. Unknown is not zero.
func ibBytes(sys fs.FS, path string) *uint64 {
	f, err := sys.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	// At most 20 decimal digits and the sysfs newline.
	b, err := io.ReadAll(io.LimitReader(f, 22))
	if err != nil || len(b) > 21 {
		return nil
	}
	units, err := strconv.ParseUint(strings.TrimSpace(string(b)), 10, 62)
	if err != nil {
		return nil // includes values that would overflow after scaling
	}
	bytes := units * 4
	return &bytes
}

// enrichTraffic takes a fresh, profile-validated local snapshot. Use Prometheus
// rate(agco_ib_port_tx_bytes_total[5m]) per series to account for resets, not
// the difference between two refreshes. A rail warning never invalidates bytes.
func enrichTraffic(sys, railFile string, s *topo.Snapshot, now time.Time) (string, error) {
	for _, d := range s.Devices {
		for i := range d.Ports {
			p := &d.Ports[i]
			p.RailID, p.SwitchID, p.TxBytes, p.RxBytes = "", "", nil, nil
		}
	}
	var warning error
	if railFile != "" {
		warning = applyRailInventory(railFile, s, now)
	}
	root, err := os.OpenRoot(sys)
	if err != nil {
		return "", warning
	}
	defer root.Close()
	tree := root.FS()
	var tx, rx strings.Builder
	tx.WriteString("# TYPE agco_ib_port_tx_bytes_total counter\n")
	rx.WriteString("# TYPE agco_ib_port_rx_bytes_total counter\n")
	for _, bdf := range slices.Sorted(maps.Keys(s.Devices)) {
		d := s.Devices[bdf]
		if d.Kind != "ib" || !topo.ValidBDF(bdf) {
			continue
		}
		// Count candidates before reading counters so transient read failures
		// cannot switch which adapter a fallback series represents.
		fallbacks := make(map[int]int)
		for _, p := range d.Ports {
			if !trafficHCA.MatchString(p.Adapter) {
				fallbacks[p.Number]++
			}
		}
		for i := range d.Ports {
			p := &d.Ports[i]
			if p.Number < 1 || p.Number > 255 || strings.Contains(p.Adapter, "/") {
				continue
			}
			base := fmt.Sprintf("bus/pci/devices/%s/infiniband/%s/ports/%d/counters/", bdf, p.Adapter, p.Number)
			p.TxBytes = ibBytes(tree, base+"port_xmit_data")
			p.RxBytes = ibBytes(tree, base+"port_rcv_data")
			if !trafficGroup.MatchString(d.Group) {
				continue
			}
			adapter := p.Adapter
			if !trafficHCA.MatchString(adapter) {
				if fallbacks[p.Number] != 1 {
					continue
				}
				adapter = "pci-" + bdf
			}
			labels := fmt.Sprintf(`{group="%s",adapter="%s",port="%d",rail="%s"}`, d.Group, adapter, p.Number, p.RailID)
			if p.TxBytes != nil {
				fmt.Fprintf(&tx, "agco_ib_port_tx_bytes_total%s %d\n", labels, *p.TxBytes)
			}
			if p.RxBytes != nil {
				fmt.Fprintf(&rx, "agco_ib_port_rx_bytes_total%s %d\n", labels, *p.RxBytes)
			}
		}
	}
	return tx.String() + rx.String(), warning
}
