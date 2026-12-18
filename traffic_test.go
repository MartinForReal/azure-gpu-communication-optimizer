//go:build linux

package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	topo "github.com/MartinForReal/azure-gpu-communication-optimizer/topology"
)

const trafficBDF = "0104:00:00.0"
const trafficCounters = "/bus/pci/devices/" + trafficBDF + "/infiniband/mlx5_7/ports/1/counters/"
const trafficInventory = `{
	"observedAt":"2026-01-01T00:00:00Z", "expiresAt":"2026-01-01T00:01:45Z",
	"ports":[{"bdf":"0104:00:00.0","guid":"0123456789abcdef","railID":"rail-a","switchID":"leaf-1"}]
}`

func writeTraffic(t *testing.T, file, data string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(file), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(file, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
}

func trafficSnapshot() *topo.Snapshot {
	now := time.Date(2026, 1, 1, 0, 1, 0, 0, time.UTC)
	return &topo.Snapshot{
		ObservedAt: now, ExpiresAt: now.Add(45 * time.Second),
		Devices: map[string]topo.Device{
			trafficBDF: {Kind: "ib", Group: "ndv5-04", Ports: []topo.Port{
				{Adapter: "mlx5_7", Number: 1, GUID: "0123456789abcdef", State: "4: ACTIVE"},
			}},
		},
	}
}

func TestTrafficCumulativeBytes(t *testing.T) {
	sys, s := t.TempDir(), trafficSnapshot()
	writeTraffic(t, sys+trafficCounters+"port_xmit_data", "123\n")
	writeTraffic(t, sys+trafficCounters+"port_rcv_data", "0\n")
	metrics, err := enrichTraffic(sys, "", s, s.ObservedAt)
	p := s.Devices[trafficBDF].Ports[0]
	if err != nil || p.TxBytes == nil || *p.TxBytes != 492 || p.RxBytes == nil || *p.RxBytes != 0 {
		t.Fatalf("expected 492 transmitted and 0 received: %+v, %v", p, err)
	}
	const labels = `{group="ndv5-04",adapter="mlx5_7",port="1",rail=""} `
	for _, line := range []string{
		"# TYPE agco_ib_port_tx_bytes_total counter",
		"agco_ib_port_tx_bytes_total" + labels + "492",
		"# TYPE agco_ib_port_rx_bytes_total counter",
		"agco_ib_port_rx_bytes_total" + labels + "0",
	} {
		if !strings.Contains(metrics, line+"\n") {
			t.Errorf("missing %s in %s", line, metrics)
		}
	}
}

func TestTrafficUnknownAndReset(t *testing.T) {
	sys := t.TempDir()
	for _, tc := range []struct{ tx, rx, want string }{
		{"4611686018427387903", "", "18446744073709551612"},
		{"1", "4611686018427387904", "4"}, // reset, not a delta; receive would wrap
		{"2", "not a counter", "8"},
		{"3", strings.Repeat("0", 1000) + "1", "12"},
	} {
		s := trafficSnapshot()
		writeTraffic(t, sys+trafficCounters+"port_xmit_data", tc.tx)
		if tc.rx != "" {
			writeTraffic(t, sys+trafficCounters+"port_rcv_data", tc.rx)
		}
		metrics, err := enrichTraffic(sys, "", s, s.ObservedAt)
		if err != nil || !strings.Contains(metrics, "} "+tc.want+"\n") || strings.Contains(metrics, "rx_bytes_total{") || s.Devices[trafficBDF].Ports[0].RxBytes != nil {
			t.Fatalf("expected %s transmitted and unknown received; got %s, %v", tc.want, metrics, err)
		}
	}
}

func TestTrafficNoUntrustedLabels(t *testing.T) {
	sys := t.TempDir()
	for _, tc := range []struct{ group, adapter string }{
		{"ndv5-04", "0123456789abcdef"},
		{"ndv5-04", "secret-device-name"},
		{"ndv5-04", "mlx5_12345678901234567890"},
		{"GPU-abcdef00-0000-0000-0000-123456789abc", "mlx5_7"},
		{"ndv5-04\"}\nsecret 0", "mlx5_7"},
		{"ndv5-04", "mlx5_7"},
	} {
		s := trafficSnapshot()
		d := s.Devices[trafficBDF]
		d.Group, d.Ports[0].Adapter = tc.group, tc.adapter
		d.Ports[0].RailID, d.Ports[0].SwitchID = "secret", "secret"
		s.Devices[trafficBDF] = d
		writeTraffic(t, sys+strings.Replace(trafficCounters, "mlx5_7", tc.adapter, 1)+"port_xmit_data", "10")
		metrics, err := enrichTraffic(sys, "", s, s.ObservedAt)
		if err != nil || d.Ports[0].RailID != "" || d.Ports[0].SwitchID != "" || strings.Contains(metrics, "secret") ||
			strings.Contains(metrics, "0123456789abcdef") || strings.Contains(metrics, "GPU-") || strings.Contains(metrics, "1234567890") {
			t.Errorf("leaked untrusted labels: %s, %v", metrics, err)
		}
	}
}

func TestTrafficRenamedAdapterFallback(t *testing.T) {
	sys, s := t.TempDir(), trafficSnapshot()
	d := s.Devices[trafficBDF]
	d.Ports = []topo.Port{
		{Adapter: "private-a", Number: 1},
		{Adapter: "private-b", Number: 1},
		{Adapter: "private-a", Number: 2},
		{Adapter: "mlx5_ib7", Number: 1},
	}
	s.Devices[trafficBDF] = d
	s.Devices["invalid-bdf"] = topo.Device{Kind: "ib", Group: d.Group, Ports: []topo.Port{{Adapter: "private-c", Number: 1}}}
	for _, path := range []string{"private-a/ports/1", "private-b/ports/1", "private-a/ports/2", "mlx5_ib7/ports/1"} {
		writeTraffic(t, sys+strings.Replace(trafficCounters, "mlx5_7/ports/1", path, 1)+"port_xmit_data", "11")
	}
	writeTraffic(t, sys+"/bus/pci/devices/invalid-bdf/infiniband/private-c/ports/1/counters/port_xmit_data", "12")
	metrics, err := enrichTraffic(sys, "", s, s.ObservedAt)
	if err != nil || strings.Count(metrics, "tx_bytes_total{") != 2 || strings.Contains(metrics, "private") ||
		!strings.Contains(metrics, `adapter="pci-0104:00:00.0",port="2",rail=""} 44`) ||
		!strings.Contains(metrics, `adapter="mlx5_ib7",port="1",rail=""} 44`) {
		t.Fatalf("expected only unique, safe adapter labels: %s, %v", metrics, err)
	}
	for _, p := range d.Ports {
		if p.TxBytes == nil || *p.TxBytes != 44 {
			t.Fatalf("metric suppression lost snapshot reading: %+v", p)
		}
	}
}

func TestTrafficExternalRail(t *testing.T) {
	sys := t.TempDir()
	file := sys + "/rails.json"
	writeTraffic(t, sys+trafficCounters+"port_rcv_data", "9\n")
	for _, expiry := range []string{"00:01:45", "00:03:00"} {
		writeTraffic(t, file, strings.Replace(trafficInventory, "00:01:45", expiry, 1))
		s := trafficSnapshot()
		d := s.Devices[trafficBDF]
		d.Ports = append(d.Ports, topo.Port{Adapter: "mlx5_7", Number: 2, GUID: "1234567890abcdef", State: "4: ACTIVE"})
		s.Devices[trafficBDF] = d
		metrics, err := enrichTraffic(sys, file, s, s.ObservedAt)
		if err != nil || !strings.Contains(metrics, `rail="rail-a"} 36`) || strings.Contains(metrics, "leaf-1") {
			t.Fatalf("expected only verified rail label: %s, %v", metrics, err)
		}
		ports := s.Devices[trafficBDF].Ports
		if ports[0].RailID != "rail-a" || ports[0].SwitchID != "leaf-1" || ports[1].RailID != "" || ports[1].SwitchID != "" {
			t.Fatalf("rail must bind only the named port: %+v", ports)
		}
		if !s.ExpiresAt.Equal(s.ObservedAt.Add(45 * time.Second)) {
			t.Fatalf("wrong expiry: %v", s.ExpiresAt)
		}
	}
}

func TestTrafficRejectsEntireRailFile(t *testing.T) {
	sys := t.TempDir()
	writeTraffic(t, sys+trafficCounters+"port_xmit_data", "5\n")
	change := func(from, to string) string { return strings.Replace(trafficInventory, from, to, 1) }
	second := `,{"bdf":"0104:00:00.0","guid":"0123456789abcdef","railID":"rail-b","switchID":"leaf-2"}]`
	for name, input := range map[string]string{
		"missing":             "",
		"malformed":           `{`,
		"oversize":            trafficInventory + strings.Repeat(" ", 64<<10),
		"trailing":            trafficInventory + `{}`,
		"expired":             change("00:01:45", "00:01:00"),
		"expires too early":   change("00:01:45", "00:01:44.999999999"),
		"future":              change("00:00:00", "00:01:01"),
		"excessive lifetime":  change("00:01:45", "01:01:30"),
		"missing observation": change(`"observedAt":"2026-01-01T00:00:00Z",`, ""),
		"unknown key":         change(`"ports"`, `"secret":true,"ports"`),
		"wrong case":          change("railID", "railId"),
		"duplicate key":       change(`"ports"`, `"ports":[],"ports"`),
		"duplicate rail key":  change(`"railID"`, `"rail\u0049D":"secret","railID"`),
		"duplicate binding":   change("]", second),
		"unmatched second":    change("]", strings.Replace(second, "0123", "abcd", 1)),
		"wrong BDF":           change(trafficBDF, "0105:00:00.0"),
		"wrong GUID":          change("0123", "abcd"),
		"unsafe rail":         change("rail-a", `secret\"\nfoo`),
		"GUID as rail":        change("rail-a", "0123456789abcdef"),
		"invalid switch":      change("leaf-1", "secret/leaf"),
		"unknown switch":      change("leaf-1", "UnKnOwN"),
		"placeholder switch":  change("leaf-1", "no-topology"),
		"missing switch":      change(`,"switchID":"leaf-1"`, ""),
		"down":                trafficInventory,
		"ambiguous GUID":      trafficInventory,
	} {
		t.Run(name, func(t *testing.T) {
			s := trafficSnapshot()
			expires := s.ExpiresAt
			if name == "down" {
				s.Devices[trafficBDF].Ports[0].State = "1: DOWN"
			}
			if name == "ambiguous GUID" {
				p := s.Devices[trafficBDF].Ports[0]
				p.Adapter = "mlx5_8"
				s.Devices["0105:00:00.0"] = topo.Device{Kind: "ib", Group: "ndv5-05", Ports: []topo.Port{p}}
			}
			file := t.TempDir() + "/secret.json"
			if input != "" {
				writeTraffic(t, file, input)
			}
			metrics, err := enrichTraffic(sys, file, s, s.ObservedAt)
			p := s.Devices[trafficBDF].Ports[0]
			if err == nil || strings.ContainsAny(err.Error(), "/\\:") || strings.Contains(err.Error(), "secret") || strings.Contains(err.Error(), p.GUID) {
				t.Fatalf("expected non-sensitive warning; got %v", err)
			}
			if p.RailID != "" || p.SwitchID != "" || s.ExpiresAt != expires || p.TxBytes == nil || *p.TxBytes != 20 ||
				!strings.Contains(metrics, `rail=""} 20`) || strings.Contains(metrics, p.GUID) {
				t.Fatalf("expected unmodified topology and basic counters, got %+v %s", s, metrics)
			}
		})
	}
}
