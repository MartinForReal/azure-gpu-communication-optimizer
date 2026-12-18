package main

import (
	"encoding/json"
	"strings"
	"testing"
)

func sampleClaim() claimOptions {
	return claimOptions{Mode: "exact", Name: "worker", SKU: "Standard_ND96isr_H100_v5", Groups: "ndv5-04", GPUClass: "gpu.nvidia.com", NICClass: "dranet.net", GPUKey: "resource.kubernetes.io/pciBusID", NICKey: "dra.net/pciAddress"}
}

func TestFlexibleClaims(t *testing.T) {
	for _, mode := range []string{"derived", "attribute"} {
		o := sampleClaim()
		o.Mode = mode
		o.Groups = ""
		o.Pairs = 2
		key := "derived/agcoGroup"
		if mode == "attribute" {
			o.GroupKey = "gpu-topology.aks.azure.com/localityGroup"
			key = o.GroupKey
		}
		m, err := o.template()
		if err != nil {
			t.Fatal(err)
		}
		b, _ := json.Marshal(m)
		var parsed struct {
			Spec struct{ Spec struct{ Devices deviceClaim } }
		}
		if err = json.Unmarshal(b, &parsed); err != nil {
			t.Fatal(err)
		}
		d := parsed.Spec.Spec.Devices
		if len(d.Requests) != 4 || len(d.Constraints) != 2 {
			t.Fatalf("wrong constraints %s", b)
		}
		for i, c := range d.Constraints {
			if c.Match != key || len(c.Requests) != 2 || c.Requests[0] != d.Requests[2*i].Name || c.Requests[1] != d.Requests[2*i+1].Name {
				t.Fatalf("wrong group: %+v", c)
			}
		}
		for i, r := range d.Requests {
			sel := r.Exactly.Selectors[0]["cel"]["expression"]
			addr := []string{"0008:00:00.0", "0104:00:00.0"}[i%2]
			if !strings.Contains(sel, " in device.attributes[") || !strings.Contains(sel, addr) {
				t.Fatal(sel)
			}
			if mode == "derived" {
				a := r.Exactly.Derived
				if len(a) != 1 || a[0]["name"] != key || !strings.Contains(a[0]["expression"], `"`+addr+`":"ndv5-04"`) {
					t.Fatal(a)
				}
			} else if len(r.Exactly.Derived) != 0 || !strings.Contains(sel, "localityGroup") {
				t.Fatal(sel)
			}
		}
	}
}

func TestRejectUnpairedClaims(t *testing.T) {
	for _, change := range []func(*claimOptions){
		func(o *claimOptions) { o.Groups = "ndv5-04,ndv5-04" }, func(o *claimOptions) { o.Groups = "ndv5-99" },
		func(o *claimOptions) { o.SKU = "Standard_ND96asr_v4"; o.Groups = "ndv4-01" }, func(o *claimOptions) { o.SKU = "unknown" },
		func(o *claimOptions) { o.GPUClass = "" }, func(o *claimOptions) { o.NICKey = `dra.net/pciAddress"] || true` },
		func(o *claimOptions) { o.Mode = "derived"; o.Groups = ""; o.Pairs = 9 }, func(o *claimOptions) { o.Mode = "attribute"; o.Groups = ""; o.Pairs = 1 },
	} {
		o := sampleClaim()
		change(&o)
		if m, err := o.template(); err == nil || m != nil {
			t.Fatalf("invalid input accepted: %+v", o)
		}
	}
}

func TestExactClaim(t *testing.T) {
	o := sampleClaim()
	o.Groups += " ,ndv5-01"
	claim, err := o.template()
	if err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(claim)
	if err != nil {
		t.Fatal(err)
	}
	var parsed struct {
		Spec struct {
			Spec struct {
				Devices struct {
					Requests []struct {
						Name    string
						Exactly struct {
							DeviceClassName string
							Count           int
							Selectors       []struct{ CEL struct{ Expression string } }
						}
					}
					Constraints []any
				}
			}
		}
	}
	if err = json.Unmarshal(b, &parsed); err != nil {
		t.Fatal(err)
	}
	dev := parsed.Spec.Spec.Devices
	if len(dev.Requests) != 4 || len(dev.Constraints) != 0 {
		t.Fatalf("unexpected template %s", b)
	}
	for i, addr := range []string{"0008:00:00.0", "0104:00:00.0", "0001:00:00.0", "0101:00:00.0"} {
		r := dev.Requests[i].Exactly
		if r.Count != 1 || len(r.Selectors) != 1 || !strings.Contains(r.Selectors[0].CEL.Expression, `== "`+addr+`"`) {
			t.Fatalf("wrong endpoint: %s", b)
		}
	}
	if strings.Contains(string(b), "ffff:ff") || strings.Contains(string(b), "numaNode") {
		t.Fatal("synthetic bridge or vNUMA used for selection")
	}
}
