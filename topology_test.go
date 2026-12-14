package main

import (
	"bytes"
	"context"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"testing"
)

func write(t *testing.T, path, content string) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0644); err != nil {
		t.Fatal(err)
	}
}

func TestIMDSDiscovery(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		sku    string
		accept bool
	}{
		{"H100", 200, "Standard_ND96isr_H100_v5\n", true},
		{"unsupported", 200, "Standard_D2s_v5", false},
		{"unavailable", 503, "", false},
		{"redirect", 302, "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Host != "169.254.169.254" || r.Header.Get("Metadata") != "true" || r.URL.Path != "/metadata/instance/compute/vmSize" || r.URL.Query().Get("format") != "text" || r.URL.Query().Get("api-version") == "" {
					t.Errorf("unexpected IMDS request: %v", r.URL)
				}
				if tc.status == 302 {
					w.Header().Set("Location", "http://unexpected.invalid/redirect")
				}
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.sku))
			}))
			defer srv.Close()
			o := node(t)
			o.sku = ""
			o.dialIMDS = func(ctx context.Context, network, address string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, network, srv.Listener.Addr().String())
			}
			s, err := o.prepare(t.Context())
			if (err == nil) != tc.accept || (s != nil) != tc.accept {
				t.Fatalf("unexpected IMDS outcome %v %v", s, err)
			}
		})
	}
}

func TestCatalog(t *testing.T) {
	for _, sku := range []string{"Standard_ND96asr_v4", "Standard_ND96amsr_A100_v4", "Standard_ND96isr_H100_v5", "Standard_ND96isr_H200_v5"} {
		t.Run(sku, func(t *testing.T) {
			topo, err := lookup(sku)
			if err != nil {
				t.Fatal(err)
			}
			if len(topo.GPUs) != 8 || len(topo.NICs) != 8 {
				t.Fatal("incomplete profile")
			}
			if sku[len(sku)-2:] == "v4" {
				if len(topo.Pairs) != 0 {
					t.Fatal("NDv4 must not infer pairs by order")
				}
			} else if topo.Pairs["0008:00:00.0"] != "0104:00:00.0" || len(topo.Pairs) != 8 {
				t.Fatal(topo.Pairs)
			}
		})
	}
	if _, err := lookup("Standard_D2s_v5"); err == nil {
		t.Fatal("unsupported SKU")
	}
}

func TestWithdrawUnsupportedHardware(t *testing.T) {
	for _, tc := range []struct{ path, value string }{
		{"sys/bus/pci/devices/0001:00:00.0/vendor", "0x1002"},
		{"sys/bus/pci/devices/0104:00:00.0/class", "0x060400"},
		{"proc/0008:00:00.0/information", "Device Minor: 0"},
		{"proc/0008:00:00.0/information", ""},
	} {
		t.Run(tc.path, func(t *testing.T) {
			o := node(t)
			write(t, filepath.Join(filepath.Dir(o.sys), tc.path), tc.value)
			if _, err := o.prepare(t.Context()); err == nil {
				t.Fatal("published invalid hardware")
			}
		})
	}
}

func TestOfflineIBDoesNotDisableNCCL(t *testing.T) {
	o := node(t)
	write(t, o.sys+"/bus/pci/devices/0104:00:00.0/infiniband/mlx5_7/ports/1/state", "1: DOWN")
	s, err := o.prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if s.File == "" || len(s.Local) != 0 {
		t.Fatal(s)
	}
}

func TestPublishConcurrently(t *testing.T) {
	o := node(t)
	var wg sync.WaitGroup
	for range 8 {
		wg.Go(func() {
			if _, err := o.prepare(t.Context()); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	items, err := os.ReadDir(o.state)
	if err != nil || len(items) != 1 {
		t.Fatalf("unexpected state: %v %v", items, err)
	}
	file := filepath.Join(o.state, items[0].Name())
	got, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	want, err := data.ReadFile("profiles/ndv5-topo.xml")
	if err != nil || !bytes.Equal(got, want) {
		t.Fatal("published invalid topology")
	}
	if err = os.Chmod(file, 0644); err != nil {
		t.Fatal(err)
	}
	got[0] = '!'
	write(t, file, string(got))
	if err = os.Chmod(file, 0444); err != nil {
		t.Fatal(err)
	}
	if _, err = o.prepare(t.Context()); err == nil {
		t.Fatal("accepted wrong content with same size")
	}
}

// Deliberately nonmatching GPU ordinal, PCI segment, NIC and uverbs numbers.
func node(t *testing.T) options {
	t.Helper()
	base := t.TempDir()
	o := options{sku: "Standard_ND96isr_H100_v5", sys: base + "/sys", proc: base + "/proc", state: base + "/state"}
	for i, seg := range []int{1, 2, 3, 8, 9, 10, 11, 12} {
		gpu := fmt.Sprintf("%04x:00:00.0", seg)
		nic := fmt.Sprintf("%04x:00:00.0", 0x101+i)
		pci := o.sys + "/bus/pci/devices/"
		write(t, pci+gpu+"/vendor", "0x10de\n")
		write(t, pci+gpu+"/class", "0x030200\n")
		write(t, o.proc+"/"+gpu+"/information", fmt.Sprintf("Model: NVIDIA H100\nDevice Minor:    %d\n", i))
		write(t, pci+nic+"/vendor", "0x15b3\n")
		write(t, pci+nic+"/class", "0x020700\n")
	}
	hca := o.sys + "/bus/pci/devices/0104:00:00.0/"
	write(t, hca+"infiniband/mlx5_7/ports/1/link_layer", "InfiniBand\n")
	write(t, hca+"infiniband/mlx5_7/ports/1/state", "4: ACTIVE\n")
	write(t, hca+"infiniband_verbs/uverbs6/dev", "231:6\n")
	return o
}

func TestRefuseWritableSnapshot(t *testing.T) {
	o := node(t)
	s, err := o.prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if err = os.Chmod(s.File, 0666); err != nil {
		t.Fatal(err)
	}
	if _, err = o.prepare(t.Context()); err == nil {
		t.Fatal("adopted a writable topology file")
	}
}
