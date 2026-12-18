package main

import (
	"fmt"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func TestReportingWithdrawal(t *testing.T) {
	o := node(t)
	o.nfdDir = t.TempDir()
	o.ibMetrics = true
	fn := o.nfdDir + "/agco"
	for i := 1; i <= 8; i++ {
		if i == 4 {
			continue
		}
		dir := fmt.Sprintf("%s/bus/pci/devices/%04x:00:00.0/infiniband/ib%d/ports/1/", o.sys, 0x100+i, i)
		write(t, dir+"link_layer", "InfiniBand")
		write(t, dir+"state", "1: DOWN")
	}
	s, err := o.prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{}
	metrics := func() string {
		w := httptest.NewRecorder()
		p.ServeHTTP(w, httptest.NewRequest("GET", "/metrics", nil))
		return w.Body.String()
	}
	if strings.Contains(metrics(), "gpu_topology_ib_") {
		t.Fatal("unexpected metrics before discovery")
	}
	o.railInventory = t.TempDir() + "/missing"
	p.report(o, s)
	data, err := os.ReadFile(fn)
	if err != nil || !strings.Contains(string(data), "agco-gpu-nic-pairs=8") || strings.Contains(string(data), "rail-profile") {
		t.Fatalf("missing external inventory corrupted local facts: %s %v", data, err)
	}
	if !strings.Contains(metrics(), `adapter="ib1",port="1"} 0`) || strings.Contains(metrics(), "tx_bytes_total") {
		t.Fatal(metrics())
	}
	write(t, o.sys+"/bus/pci/devices/0101:00:00.0/infiniband/ib1/ports/1/link_layer", "Ethernet")
	p.report(o, s)
	if _, err := os.Stat(fn); !os.IsNotExist(err) {
		t.Fatal("stale features after hardware change")
	}
	if strings.Contains(metrics(), `adapter="ib1"`) {
		t.Fatal("stale port after hardware change")
	}
	write(t, fn, "foreign=true\n")
	p.report(o, nil)
	if strings.Contains(metrics(), "gpu_topology_ib_") || text(fn) != "foreign=true" {
		t.Fatal("stale metrics or deleted another writer's file")
	}
}
