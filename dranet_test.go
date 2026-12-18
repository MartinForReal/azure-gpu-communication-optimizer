//go:build linux

package main

import (
	"context"
	"io"
	"net"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestDRANETProfile(t *testing.T) {
	o, _, pub := providerNode(t)
	dir := filepath.Join(t.TempDir(), "hook")
	server, err := startDRANET(pub, dir)
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	tr := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return new(net.Dialer).DialContext(ctx, "unix", filepath.Join(dir, "dranet.sock"))
	}}
	defer tr.CloseIdleConnections()
	client := http.Client{Transport: tr, Timeout: 3 * time.Second}
	call := func(method, path, body string, want int) string {
		t.Helper()
		req, err := http.NewRequest(method, "http://local/"+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		res, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		b, err := io.ReadAll(res.Body)
		if err != nil || res.StatusCode != want {
			t.Fatalf("%s %s -> %d: %s (%v)", method, path, res.StatusCode, b, err)
		}
		return strings.TrimSpace(string(b))
	}
	if call("GET", "health", "", 200) != `{"cloudProvider":false,"profileProvider":true}` {
		t.Fatal("expected profile-only capabilities")
	}
	call("POST", "GetDeviceAttributes", `{}`, 404)
	call("GET", "GetProfileConfig", "", 405)
	const request = `{"device":{"name":"","pci_address":"0104:00:00.0"},"config":{"profile":"agco-observe","interface":{}},"claim":{"metadata":{"uid":"private-uid"},"status":{"allocation":{"devices":{"results":[
 {"request":"gpu-0","driver":"gpu.nvidia.com","pool":"node-a","device":"gpu-0"},
 {"request":"nic-1","driver":"dra.net","pool":"node-a","device":"pci-0104-00-00-0"},
 {"request":"nic-0","driver":"dra.net","pool":"node-a","device":"pci-0101-00-00-0"},
 {"request":"gpu-1","driver":"gpu.nvidia.com","pool":"node-a","device":"gpu-3"}]}}}}}`
	observe := func(data string) {
		t.Helper()
		if got := call("POST", "GetProfileConfig", data, 200); got != "{}" {
			t.Fatalf("unexpected network edit: %s", got)
		}
	}
	observe(request) // no snapshot yet; must not block a valid observation
	if err := publishLocal(t.Context(), o, pub, ""); err != nil {
		t.Fatal(err)
	}
	observe(request)
	observe(strings.Replace(request, "gpu-3", "gpu-2", 1))
	observe(strings.Replace(request, "gpu-3", "gpu-99", 1))
	observe(strings.Replace(request, "gpu-1", "gpu-0", 1))
	observe(strings.Replace(request, `"device":"gpu-3"`, `"device":"gpu-3","shareID":"shared"`, 1))
	observe(strings.Replace(request, "pci-0104", "pci-0105", 1))
	observe(strings.Replace(request, `"device":"gpu-3"`, `"device":"gpu-3","adminAccess":true`, 1))
	observe(strings.Replace(request, `"device":"gpu-3"`, `"device":"gpu-3","consumedCapacity":{"gpu.nvidia.com/memory":"1Gi"}`, 1))
	observe(strings.Replace(request, "node-a", "other-node", 1))
	write(t, o.proc+"/0001:00:00.0/information", "Device Minor: 3")
	if err := publishLocal(t.Context(), o, pub, ""); err != nil {
		t.Fatal(err)
	}
	observe(request) // conflicting device minors
	call("POST", "GetProfileConfig", strings.Replace(request, "agco-observe", "other", 1), 422)
	call("POST", "GetProfileConfig", request+`{}`, 400)
	call("POST", "GetProfileConfig", strings.Repeat(" ", 2<<20)+request, 413)
	if err := pub.Withdraw(); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		call("POST", "ReleaseProfileConfig", `{"claim_uid":"private-uid","device":{"name":""}}`, 200)
	}
	metrics := call("GET", "metrics", "", 200)
	for _, want := range []string{`result="matched"} 1`, `result="mismatch"} 1`, `result="unknown"} 9`} {
		if !strings.Contains(metrics, want) {
			t.Fatalf("missing %s in %s", want, metrics)
		}
	}
	if strings.Contains(metrics, "private-uid") || strings.Contains(metrics, "node-a") {
		t.Fatal("identifier in metrics")
	}
}
