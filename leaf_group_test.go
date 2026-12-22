package main

import (
	"bytes"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

func leafInventory(t *testing.T, o options, start, end string) string {
	t.Helper()
	var gpus, ports, leaves []string
	for i, domain := range []int{1, 2, 3, 8, 9, 10, 11, 12} {
		pci := fmt.Sprintf("%04x:00:00.0", domain)
		id := fmt.Sprintf("GPU-abc00000-0000-4000-8000-%012x", i+1)
		write(t, o.proc+"/"+pci+"/information", fmt.Sprintf("Device Minor: %d\nGPU UUID: %s\n", i, id))
		gpus = append(gpus, fmt.Sprintf(`%q:%q`, pci, id))
	}
	for i := 1; i <= 8; i++ {
		pci := fmt.Sprintf("%04x:00:00.0", 0x100+i)
		// node already has mlx5_7 at 0104.
		dir := fmt.Sprintf("%s/bus/pci/devices/%s/infiniband/mlx5_%d/ports/1/", o.sys, pci, i+3)
		write(t, dir+"link_layer", "InfiniBand")
		write(t, dir+"state", "4: ACTIVE")
		write(t, dir+"gids/0", fmt.Sprintf("fe80::a%d", i))
		ports = append(ports, fmt.Sprintf(`{"pci":%q,"guid":"00000000000000a%d","rail":"r%d"}`, pci, i, i))
		leaves = append(leaves, fmt.Sprintf(`"00000000000000a%d":"private-L%d"`, i, i))
	}
	return fmt.Sprintf(`{"sku":%q,"fabric":"lab","expiresAt":%q,"ports":[%s],
		"leafSet":{"authority":"private-op.A","generation":"private-G_1","observedAt":%q,
		"gpuUUIDsByPCI":{%s},"leavesByGUID":{%s}}}`,
		o.sku, end, strings.Join(ports, ","), start, strings.Join(gpus, ","), strings.Join(leaves, ","))
}

func TestLeafSetCLI(t *testing.T) {
	// Re-exec the real CLI in a child: rejection uses log.Fatal, not a report.
	if flag.Arg(0) == "--pci-map" {
		os.Args = append(os.Args[:1], flag.Args()...)
		main()
		return
	}
	o := node(t)
	now := time.Now().UTC().Truncate(time.Second)
	start := now.Add(-time.Minute).Format(time.RFC3339)
	end := now.Add(time.Hour).Format(time.RFC3339)
	valid := leafInventory(t, o, start, end)
	const firstLeaf = `"00000000000000a1":"private-L1"`
	path := t.TempDir() + "/inventory.json"
	args := []string{"-test.run=^TestLeafSetCLI$", "--", "--pci-map", "--sku", o.sku, "--sysfs", o.sys,
		"--gpu-proc", o.proc, "--rail-inventory", path}
	for _, tc := range []struct{ name, from, to string }{
		{"current", "", ""},
		{"missing authority", `"authority":"private-op.A",`, ""},
		{"empty generation", "private-G_1", ""},
		{"unknown authority", "private-op.A", "UnKnOwN"},
		{"null generation", "private-G_1", "NULL"},
		{"placeholder leaf", "private-L2", "none"},
		{"placeholder fabric", "lab", "unknown"},
		{"placeholder rail", `"r3"`, `"none"`},
		{"unsafe leaf", "private-L1", `private-x\nunsafe=true`},
		{"unsafe authority", "private-op.A", "private/source"},
		{"overlong generation", "private-G_1", strings.Repeat("x", 129)},
		{"missing observation", `"observedAt":"` + start + `",`, ""},
		{"future observation", start, now.Add(time.Hour / 2).Format(time.RFC3339)},
		{"longer than 24 hours", start, now.Add(-23*time.Hour - time.Second).Format(time.RFC3339)},
		{"stale evidence", start, now.Add(-25 * time.Hour).Format(time.RFC3339)},
		{"expired", end, now.Add(-time.Second).Format(time.RFC3339)},
		{"no observation zone", start, strings.TrimSuffix(start, "Z")},
		{"invalid offset minutes", start, strings.TrimSuffix(start, "Z") + "+00:60"},
		{"non-RFC3339 fraction", start, strings.TrimSuffix(start, "Z") + ",1Z"},
		{"ambiguous expiry", end, strings.TrimSuffix(end, "Z") + ",1Z"},
		{"duplicate fabric", `"fabric":`, `"fabric":"other","fabric":`},
		{"duplicate port GUID field", `"guid":`, `"guid":"bad","guid":`},
		{"duplicate leaf set", `"leafSet":`, `"leafSet":{},"leafSet":`},
		{"duplicate authority", `"authority":`, `"authority":"private-b","authority":`},
		{"duplicate leaf map", `"leavesByGUID":`, `"leavesByGUID":{},"leavesByGUID":`},
		{"duplicate GUID key", firstLeaf, firstLeaf + "," + firstLeaf},
		{"duplicate GPU map", `"gpuUUIDsByPCI":`, `"gpuUUIDsByPCI":{},"gpuUUIDsByPCI":`},
		{"duplicate GPU key", `"0001:00:00.0":`, `"0001:00:00.0":"bad","0001:00:00.0":`},
		{"noncanonical GPU field", `"gpuUUIDsByPCI":`, `"gpuUUIDsByPci":`},
		{"escaped duplicate", `"generation":`, `"g\u0065neration":"private-b","generation":`},
		{"case alias", `"rail":`, `"RAIL":"other","rail":`},
		{"wrong opt-in key", `"leafSet":`, `"leafset":`},
		{"null opt-in", valid[strings.Index(valid, `"leafSet"`):], `"leafSet":null}`},
		{"unexpected field", `"authority":`, `"private-extra":true,"authority":`},
		{"trailing value", `}}}`, `}}} {}`},
		{"uppercase GUID key", firstLeaf, strings.Replace(firstLeaf, "a1", "A1", 1)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			write(t, path, strings.Replace(valid, tc.from, tc.to, 1))
			cmd := exec.CommandContext(t.Context(), os.Args[0], args...)
			var stderr bytes.Buffer
			cmd.Stderr = &stderr
			out, err := cmd.Output()
			if bytes.Contains(out, []byte("private-")) || strings.Contains(stderr.String(), "private-") {
				t.Fatal("private leaf evidence in CLI output")
			}
			if tc.from == "" {
				if err != nil || !bytes.Contains(out, []byte(`"leafGroup":"`)) {
					t.Fatalf("valid control failed: %v %s", err, stderr.String())
				}
			} else if cmd.ProcessState.ExitCode() != 1 || len(out) != 0 || stderr.Len() == 0 {
				t.Fatalf("expected rejection without a partial report, got %v", err)
			}
		})
	}
}

func TestLeafGroupRefresh(t *testing.T) {
	o := node(t)
	o.railInventory = t.TempDir() + "/inventory.json"
	o.nfdDir = t.TempDir()
	now := time.Now().UTC()
	input := leafInventory(t, o, now.Format(time.RFC3339), now.Add(time.Hour).Format(time.RFC3339))
	write(t, o.railInventory, input)
	s, err := o.prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{}
	report := func() string {
		t.Helper()
		p.report(o, s)
		data, err := os.ReadFile(o.nfdDir + "/agco")
		if err != nil {
			t.Fatal(err)
		}
		_, labels, _ := strings.Cut(string(data), "\n") // ignore the moving expiry
		return labels
	}
	initial := report()
	// Same PCI address, but the operator has not attested the replacement yet.
	const replacement = "GPU-def00000-0000-4000-8000-000000000001"
	write(t, o.proc+"/0001:00:00.0/information", "Device Minor: 0\nGPU UUID: "+replacement+"\n")
	stale := report()
	for _, key := range []string{"leaf-group", "rail-profile", "fabric-group"} {
		if !strings.Contains(initial, "agco-"+key+"=") || strings.Contains(stale, "agco-"+key+"=") {
			t.Fatalf("expected publication then withdrawal of %s", key)
		}
	}
	for _, fact := range []string{"pci-profile=ndv5", "topology-matched=true", "gpu-nic-pairs=8", "ib-port-count=8"} {
		if !strings.Contains(stale, "agco-"+fact+"\n") {
			t.Fatalf("lost independent local fact: %s", fact)
		}
	}
	input = strings.Replace(input, "GPU-abc00000-0000-4000-8000-000000000001", replacement, 1)
	write(t, o.railInventory, input)
	if report() != initial {
		t.Fatal("refreshing GPU identity did not restore the same hints")
	}

	// Move one rail at a time to the first leaf. Only the last move gives
	// an unambiguous shared-leaf layout.
	for i := 2; i <= 8; i++ {
		input = strings.Replace(input, fmt.Sprintf("private-L%d", i), "private-L1", 1)
		write(t, o.railInventory, input)
		if got := strings.Contains(report(), "agco-leaf-group="); got != (i == 8) {
			t.Fatalf("%d of 8 rails share one leaf: hint present=%t", i, got)
		}
	}
}
