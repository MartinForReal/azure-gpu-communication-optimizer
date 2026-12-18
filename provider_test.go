package main

import (
	"bytes"
	"encoding/json"
	"os"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestPCIMapRequiresNoPeers(t *testing.T) {
	o := node(t)
	base := o.sys + "/bus/pci/devices/0104:00:00.0/"
	write(t, base+"infiniband/mlx5_7/ports/1/state", "1: DOWN")
	write(t, base+"numa_node", "1")
	write(t, o.proc+"/0008:00:00.0/information", "GPU UUID: GPU-sample\n")
	m, err := pciMapping(o, false)
	if err != nil {
		t.Fatal(err)
	}
	gpu, nic := m.Devices["0008:00:00.0"], m.Devices["0104:00:00.0"]
	if m.Source != "guest+profile" || gpu.UUID != "GPU-sample" || gpu.Group != "ndv5-04" || nic.Group != gpu.Group || nic.Ports[0].Adapter != "mlx5_7" || nic.Ports[0].State != "1: DOWN" || *nic.NUMA != 1 || nic.ProfileNUMA == nil || *nic.ProfileNUMA != 0 {
		t.Fatalf("incorrect local mapping: %+v %+v", gpu, nic)
	}
	if _, ok := m.Devices["ffff:ff:04.0"]; ok {
		t.Fatal("synthetic XML bridge became an endpoint")
	}
	for _, numa := range []string{"-1", "0", "1"} {
		write(t, o.sys+"/bus/pci/devices/0008:00:00.0/numa_node", "0")
		write(t, base+"numa_node", numa)
		m, err = pciMapping(o, false)
		if err != nil || m.Devices["0104:00:00.0"].Group != "ndv5-04" || m.Devices["0008:00:00.0"].Group != "ndv5-04" {
			t.Fatalf("guest NUMA %s altered bridge membership: %v", numa, err)
		}
	}
	write(t, base+"infiniband/mlx5_7/ports/1/link_layer", "Ethernet")
	m, err = pciMapping(o, false)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := m.Devices["0104:00:00.0"]; ok {
		t.Fatal("advertised Ethernet as IB")
	}
	if m.Devices["0008:00:00.0"].Group != "ndv5-04" {
		t.Fatal("lost local GPU")
	}
}

func TestPCIMapReference(t *testing.T) {
	for _, tc := range []struct {
		sku              string
		groups, perGroup int
	}{{"Standard_ND96isr_H200_v5", 8, 2}, {"Standard_ND96amsr_A100_v4", 4, 4}} {
		m, err := pciMapping(options{sku: tc.sku}, true)
		if err != nil {
			t.Fatal(err)
		}
		counts := map[string]int{}
		for _, d := range m.Devices {
			counts[d.Group]++
		}
		if m.Source != "profile-only" || len(m.Devices) != 16 || len(counts) != tc.groups {
			t.Fatalf("bad reference: %+v", m)
		}
		for id, n := range counts {
			if id == "" || n != tc.perGroup {
				t.Fatal(id, n)
			}
		}
	}
}

func TestTopologyExample(t *testing.T) {
	data, err := os.ReadFile("examples/topology-evidence.json")
	if err != nil {
		t.Fatal(err)
	}
	at := time.Date(2026, 1, 1, 0, 3, 0, 0, time.UTC)
	var buf bytes.Buffer
	if err := replay(bytes.NewReader(data), &buf, at, time.Hour); err != nil {
		t.Fatal(err)
	}
	var r groupReport
	if err := json.Unmarshal(buf.Bytes(), &r); err != nil || !r.Complete || r.Passed != 2 || len(r.Preview) != 2 {
		t.Fatal(err, buf.String())
	}
	if !strings.Contains(buf.String(), `"feature.node.kubernetes.io/ib-validated-domain":"demo-one-path"`) {
		t.Fatal("missing proposed label")
	}
	var e evidence
	if err := json.Unmarshal(data, &e); err != nil {
		t.Fatal(err)
	}
	a, b := e.Nodes[0], e.Nodes[1]
	// A third worker can reach B. That does not establish A <-> C.
	var c nodeCapture
	other, _ := json.Marshal(b)
	if err := json.Unmarshal(other, &c); err != nil {
		t.Fatal(err)
	}
	c.UID, c.Name = "uid-c", "demo-c"
	gpu := c.Devices["0008:00:00.0"]
	gpu.UUID = "GPU-demo-c"
	numa := 1
	gpu.NUMA = &numa
	c.Devices["0008:00:00.0"] = gpu
	const guid = "3333333333333333"
	c.Devices["0104:00:00.0"].Ports[0].GUID = guid
	e.Nodes = append(e.Nodes, c)
	ports := e.Paths["demo-path"]
	ports[c.UID] = guid
	connect := func(n nodeCapture) {
		e.Tests = append(e.Tests, peerTest{n.UID, c.UID, ports[n.UID], guid, at, true}, peerTest{c.UID, n.UID, guid, ports[n.UID], at, true})
	}
	connect(b)
	r, err = evaluate(e, at, time.Hour)
	if err != nil || r.Complete || r.Passed != 4 || r.Required != 6 || len(r.Preview) > 0 {
		t.Fatal("inferred transitive connectivity", err)
	}
	connect(a)
	r, err = evaluate(e, at, time.Hour)
	if err != nil || !r.Complete || len(r.Preview) != 3 || !slices.Equal(r.Nodes[2].NUMADifferences, []string{"0008:00:00.0"}) {
		t.Fatal("missing NUMA diagnostic or peer evidence", err, r.Issues)
	}
	e.Tests = append(e.Tests, e.Tests[0])
	if _, err := evaluate(e, at, time.Hour); err == nil {
		t.Fatal("accepted duplicate direction")
	}
}

func TestReportLocality(t *testing.T) {
	o := node(t)
	n, err := captureNode(o, "a", time.Now().UTC())
	if err != nil {
		t.Fatal(err)
	}
	n.Grants = []grant{{ID: "nic", PCI: "00000104:00:00.0", DRAPCI: "0104:00:00.0", Adapter: "mlx5_7"}, {ID: "share", Shared: true}}
	r, err := inspect(n)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(r.Candidates["0008:00:00.0"], []string{"0104:00:00.0"}) || len(r.Issues) != 0 || r.Grants["nic"] != "0104:00:00.0" || r.Grants["share"] != "shared" {
		t.Fatalf("unexpected report: %+v", r)
	}
	n.Grants[0].PCI = "0103:00:00.0"
	r, err = inspect(n)
	if err != nil || len(r.Issues) == 0 || r.Grants["nic"] != "disputed" {
		t.Fatalf("accepted conflicting grant: %+v %v", r, err)
	}
	n.SKU = "Standard_ND96asr_v4"
	r, err = inspect(n)
	if err != nil || len(r.Candidates["0003:00:00.0"]) != 2 || len(r.Issues) == 0 {
		t.Fatalf("lost shared bridge or missing hardware: %+v %v", r, err)
	}
}

func TestCaptureTopology(t *testing.T) {
	o := node(t)
	base := o.sys + "/bus/pci/devices/0104:00:00.0/"
	write(t, base+"numa_node", "-1")
	write(t, base+"infiniband/mlx5_7/ports/1/gids/0", "fe80:0000:0000:0000:1234:5678:9abc:def0")
	write(t, base+"infiniband/mlx5_7/ports/1/pkeys/0", "0xffff")
	write(t, base+"infiniband/mlx5_7/ports/2/state", "1: DOWN")
	write(t, base+"infiniband/mlx5_7/ports/2/link_layer", "Ethernet")
	write(t, o.proc+"/0008:00:00.0/information", "GPU UUID: GPU-demo\nDevice Minor: 3\n")
	snap, err := captureNode(o, "uid-a", time.Now().UTC())
	if err != nil {
		t.Fatal(err)
	}
	gpu := snap.Devices["0008:00:00.0"]
	nic := snap.Devices["0104:00:00.0"]
	if len(snap.Devices) != 16 || gpu.UUID != "GPU-demo" || nic.NUMA != nil || len(nic.Ports) != 2 {
		t.Fatalf("unexpected snapshot: %+v", snap)
	}
	p := nic.Ports[0]
	if p.Adapter != "mlx5_7" || p.Number != 1 || p.GUID != "123456789abcdef0" || p.State != "4: ACTIVE" || len(p.PKeys) != 1 || p.PKeys[0] != "0xffff" || nic.Ports[1].State != "1: DOWN" || len(nic.Verbs) != 1 || nic.Verbs[0] != "uverbs6" {
		t.Fatalf("bad NIC: %+v", nic)
	}
}

func TestPeerEvidence(t *testing.T) {
	now := time.Now().UTC()
	a, err := captureNode(node(t), "a", now.Add(-time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	b, err := captureNode(node(t), "b", a.ObservedAt)
	if err != nil {
		t.Fatal(err)
	}
	ga, gb := "1111111111111111", "2222222222222222"
	a.Devices["0104:00:00.0"].Ports[0].GUID = ga
	b.Devices["0104:00:00.0"].Ports[0].GUID = gb
	batch := evidence{Nodes: []nodeCapture{a, b}, Paths: map[string]map[string]string{"test": {"a": ga, "b": gb}}, Tests: []peerTest{
		{"a", "b", ga, gb, now, true}, {"b", "a", gb, ga, now, true},
	}}
	check := func(want bool) {
		t.Helper()
		r, err := evaluate(batch, now, time.Hour)
		if err != nil || r.Complete != want {
			t.Fatalf("want complete=%v, got %v issues=%v err=%v", want, r.Complete, r.Issues, err)
		}
	}
	check(true)
	batch.Nodes[0].Name = "node-a"
	batch.Nodes[1].Name = "node-b"
	batch.PreviewDomain = "lab-a"
	result, err := evaluate(batch, now, time.Hour)
	if err != nil || len(result.Preview) != 2 {
		t.Fatalf("expected two previews: %+v %v", result, err)
	}
	batch.Nodes[0].Name = "node-b"
	if _, err = evaluate(batch, now, time.Hour); err == nil {
		t.Fatal("accepted two UIDs for one name")
	}
	batch.Nodes[0].Name = "node-a"
	batch.Nodes[0].Devices["0104:00:00.0"].Ports[0].Layer = "Ethernet"
	result, err = evaluate(batch, now, time.Hour)
	if err != nil || result.Complete || len(result.Preview) != 0 {
		t.Fatal("preview on Ethernet", err)
	}
	batch.Nodes[0].Devices["0104:00:00.0"].Ports[0].Layer = "InfiniBand"
	batch.Nodes[0].UID = "replacement"
	check(false)
	batch.Nodes[0].UID = "a"
	batch.Paths["second"] = batch.Paths["test"]
	check(false)
	delete(batch.Paths, "second")
	batch.Tests[0].Passed = false
	check(false)
	batch.Tests[0].Passed = true
	batch.Tests[0].At = now.Add(-2 * time.Minute)
	check(false)
	batch.Tests[0].At = now
	batch.Tests[0].ToGUID = ga
	check(false)
	batch.Tests[0].ToGUID = gb
	batch.Nodes[0].ObservedAt = now.Add(-time.Hour * 2)
	check(false)
	batch.Nodes[0].ObservedAt = a.ObservedAt
	batch.Tests = batch.Tests[:1]
	check(false)
}

func TestReportInput(t *testing.T) {
	for _, s := range []string{`{}`, `{"unknown":1}`, `{} {}`, `{"nodes":[{"uid":"a","sku":"Standard_D2s_v5","observedAt":"2026-01-01T00:00:00Z"}]}`} {
		var dst bytes.Buffer
		if err := replay(strings.NewReader(s), &dst, time.Now(), time.Hour); err == nil || dst.Len() != 0 {
			t.Fatalf("invalid input accepted: %s", s)
		}
	}
	n, err := captureNode(node(t), "a", time.Now().UTC())
	if err != nil {
		t.Fatal(err)
	}
	b, _ := json.Marshal(evidence{Nodes: []nodeCapture{n}})
	var dst bytes.Buffer
	if err := replay(bytes.NewReader(b), &dst, n.ObservedAt, time.Hour); err != nil || !strings.Contains(dst.String(), `"evidenceComplete":false`) {
		t.Fatal(err, dst.String())
	}
}
