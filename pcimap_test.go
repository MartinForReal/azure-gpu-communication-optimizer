package main

import "testing"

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
