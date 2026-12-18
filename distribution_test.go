//go:build linux

package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	sdk "github.com/MartinForReal/azure-gpu-communication-optimizer/topology"
)

func providerNode(t *testing.T) (options, string, *sdk.Publisher) {
	t.Helper()
	o := node(t)
	base := o.sys + "/bus/pci/devices/"
	for i := 1; i <= 8; i++ {
		if i == 4 {
			continue
		}
		port := fmt.Sprintf("%s01%02x:00:00.0/infiniband/ib%d/ports/1/", base, i, i)
		write(t, port+"state", "4: ACTIVE")
		write(t, port+"link_layer", "InfiniBand")
	}
	port := base + "0104:00:00.0/infiniband/mlx5_7/ports/1/"
	write(t, port+"counters/port_xmit_data", "123")
	dir := filepath.Join(t.TempDir(), "local")
	pub, err := sdk.OpenPublisher(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pub.Close() })
	return o, dir, pub
}

func TestDriverReceivesCurrentInventory(t *testing.T) {
	o, dir, pub := providerNode(t)
	port := o.sys + "/bus/pci/devices/0104:00:00.0/infiniband/mlx5_7/ports/1/"
	if err := publishLocal(t.Context(), o, pub, ""); err != nil {
		t.Fatal(err)
	}
	file, err := sdk.ReadFile(dir)
	if err != nil {
		t.Fatal(err)
	}
	live, err := sdk.Fetch(t.Context(), dir)
	if err != nil || !reflect.DeepEqual(live, file) {
		t.Fatalf("local snapshots differ: %v", err)
	}
	gpu, nic, err := live.Pair("0008:00:00.0", time.Now())
	if err != nil || gpu != "0008:00:00.0" || nic != "0104:00:00.0" {
		t.Fatalf("pair: %q %q %v", gpu, nic, err)
	}
	p := live.Devices[nic].Ports[0]
	if p.Adapter != "mlx5_7" || p.TxBytes == nil || *p.TxBytes != 492 || p.RxBytes != nil {
		t.Fatalf("wrong counters: %+v", p)
	}
	if _, err := os.Stat(o.state); !os.IsNotExist(err) {
		t.Fatal("provider wrote to NRI state")
	}
	for _, tc := range []struct{ nic, observed, allocation, runtime string }{
		{"0104:00:00.0", "mlx5_7:1", "matched", "matched"},
		{"0101:00:00.0", "mlx5_7:1", "mismatch", "mismatch"},
		{"0104:00:00.0", "ib1:1", "matched", "mismatch"},
		{"0104:00:00.0", "", "matched", "unknown"},
	} {
		input := fmt.Sprintf(`{"gpuPCI":"0008:00:00.0","nicPCI":%q,"observedPort":%q}`, tc.nic, tc.observed)
		var out bytes.Buffer
		if err := checkLocalPath(t.Context(), dir, strings.NewReader(input), &out); err != nil {
			t.Fatal(err)
		}
		var report struct{ Allocation, Runtime, ExpectedNIC string }
		if json.Unmarshal(out.Bytes(), &report) != nil || report.Allocation != tc.allocation || report.Runtime != tc.runtime || report.ExpectedNIC != "0104:00:00.0" {
			t.Fatalf("%s -> %s", input, out.String())
		}
	}
	if err := checkLocalPath(t.Context(), dir, strings.NewReader(`{"gpuPCI":"0104:00:00.0","nicPCI":"0008:00:00.0"}`), &bytes.Buffer{}); err == nil {
		t.Fatal("accepted reversed roles")
	}
	write(t, port+"link_layer", "Ethernet")
	if publishLocal(t.Context(), o, pub, "") == nil {
		t.Fatal("published incomplete IB inventory")
	}
	if _, err := sdk.Fetch(t.Context(), dir); err == nil {
		t.Fatal("socket still serving old inventory")
	}
	if _, err := sdk.ReadFile(dir); err == nil {
		t.Fatal("file still serving old inventory")
	}
}

func TestUncertainLocalityDoesNotHideObservedPort(t *testing.T) {
	o, dir, pub := providerNode(t)
	write(t, o.sys+"/bus/pci/devices/0104:00:00.0/infiniband/mlx5_7/ports/1/state", "1: DOWN")
	if err := publishLocal(t.Context(), o, pub, ""); err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	in := strings.NewReader(`{"gpuPCI":"0008:00:00.0","nicPCI":"0101:00:00.0","observedPort":"ib1:1"}`)
	if err := checkLocalPath(t.Context(), dir, in, &buf); err != nil {
		t.Fatal(err)
	}
	var got struct{ Allocation, Runtime, Reason string }
	if json.Unmarshal(buf.Bytes(), &got) != nil || got.Allocation != "unknown" || got.Runtime != "matched" || got.Reason == "" {
		t.Fatal(buf.String())
	}
}

func TestUnreadableSecondPortWithdrawsLocalMap(t *testing.T) {
	o, dir, pub := providerNode(t)
	if err := publishLocal(t.Context(), o, pub, ""); err != nil {
		t.Fatal(err)
	}
	write(t, o.sys+"/bus/pci/devices/0104:00:00.0/infiniband/mlx5_7/ports/2/state", "4: ACTIVE")
	if publishLocal(t.Context(), o, pub, "") == nil {
		t.Fatal("accepted incomplete multiport discovery")
	}
	if _, err := sdk.ReadFile(dir); err == nil {
		t.Fatal("old map still available")
	}
}

func TestOptionalRailCannotInvalidateOrMislabelLocalPair(t *testing.T) {
	for _, tc := range []string{"duplicate-in-profile", "duplicate-outside-profile", "near-expiry"} {
		t.Run(tc, func(t *testing.T) {
			o, dir, pub := providerNode(t)
			base := o.sys + "/bus/pci/devices/"
			write(t, base+"0104:00:00.0/infiniband/mlx5_7/ports/1/gids/0", "fe80::1234")
			now := time.Now().UTC()
			expires := now.Add(5 * time.Minute)
			switch tc {
			case "duplicate-in-profile":
				write(t, base+"0101:00:00.0/infiniband/ib1/ports/1/gids/0", "fe80::1234")
			case "duplicate-outside-profile":
				extra := base + "0111:00:00.0/"
				write(t, extra+"vendor", "0x15b3")
				write(t, extra+"class", "0x020700")
				port := extra + "infiniband/ib9/ports/1/"
				write(t, port+"state", "1: DOWN")
				write(t, port+"link_layer", "InfiniBand")
				write(t, port+"gids/0", "fe80::1234")
			case "near-expiry":
				expires = now.Add(3 * time.Second)
			}
			file := filepath.Join(t.TempDir(), "rails.json")
			write(t, file, fmt.Sprintf(`{"observedAt":%q,"expiresAt":%q,"ports":[{"bdf":"0104:00:00.0","guid":"0000000000001234","switchID":"leaf-01","railID":"rail-a"}]}`, now.Format(time.RFC3339Nano), expires.Format(time.RFC3339Nano)))
			if err := publishLocal(t.Context(), o, pub, file); err != nil {
				t.Fatal(err)
			}
			a, err := sdk.ReadFile(dir)
			if err != nil {
				t.Fatal(err)
			}
			b, err := sdk.Fetch(t.Context(), dir)
			if err != nil || !reflect.DeepEqual(a, b) {
				t.Fatal("inconsistent file and socket")
			}
			if _, _, err := a.Pair("0008:00:00.0", now.Add(20*time.Second)); err != nil || a.Devices["0104:00:00.0"].Ports[0].RailID != "" {
				t.Fatalf("invalid rail affected pairing: %v", err)
			}
		})
	}
}
