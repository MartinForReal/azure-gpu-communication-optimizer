package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"path/filepath"
	"time"

	sdk "github.com/MartinForReal/azure-gpu-communication-optimizer/topology"
)

// Keep publication independent of the privileged NRI runtime. No kubeconfig,
// NRI socket, node-label permissions or additional TCP listener is needed.
func serveLocal(ctx context.Context, o options, dir, railFile, dranetDir string) error {
	if railFile != "" && !filepath.IsAbs(railFile) {
		return errors.New("--rail-file must be absolute")
	}
	pub, err := sdk.OpenPublisher(dir)
	if err != nil {
		return err
	}
	defer pub.Close()
	if dranetDir != "" {
		server, err := startDRANET(pub, dranetDir)
		if err != nil {
			return err
		}
		defer server.Close()
	}
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for ctx.Err() == nil {
		if err := publishLocal(ctx, o, pub, railFile); err != nil {
			log.Printf("local topology unavailable: %v", err)
		}
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
		}
	}
	return nil
}

func publishLocal(ctx context.Context, o options, pub *sdk.Publisher, railFile string) error {
	s, err := localSnapshot(ctx, o)
	if err == nil {
		metrics, warning := enrichTraffic(o.sys, railFile, &s, time.Now().UTC())
		if warning != nil {
			log.Print("rail inventory rejected; publishing without rail hints")
		}
		err = pub.Publish(s, metrics)
	}
	if err != nil {
		return errors.Join(err, pub.Withdraw())
	}
	return nil
}

func localSnapshot(ctx context.Context, o options) (sdk.Snapshot, error) {
	sku, err := o.discover(ctx)
	if err != nil {
		return sdk.Snapshot{}, err
	}
	o.sku = sku
	now := time.Now().UTC()
	m, err := pciMapping(o, false)
	if err != nil {
		return sdk.Snapshot{}, err
	}
	if m.IncompletePorts {
		return sdk.Snapshot{}, errors.New("incomplete IB port discovery")
	}
	// Count all native ports before projection. An off-profile device can
	// invalidate a GUID without changing any BDF-based locality decision.
	counts := map[string]int{}
	for _, d := range m.Devices {
		for _, p := range d.Ports {
			counts[p.GUID]++
		}
	}
	s := sdk.Snapshot{Version: sdk.Version, SKU: m.SKU, ProfileSHA256: m.Digest, ObservedAt: now, ExpiresAt: now.Add(45 * time.Second), Devices: make(map[string]sdk.Device)}
	for bdf, d := range m.Devices {
		if d.Group == "" {
			continue
		}
		dev := sdk.Device{Kind: d.Kind, Group: d.Group, GPUMinor: d.GPUMinor}
		for _, p := range d.Ports {
			if counts[p.GUID] != 1 {
				p.GUID = ""
			}
			dev.Ports = append(dev.Ports, sdk.Port{Adapter: p.Adapter, Number: p.Number, GUID: p.GUID, State: p.State})
		}
		s.Devices[bdf] = dev
	}
	return s, s.Validate(time.Now())
}

// Reject mixed modes before opening a socket or touching the host filesystem.
func localMode(fs *flag.FlagSet, provider, check bool) (bool, error) {
	requested := provider || check
	var invalid string
	fs.Visit(func(f *flag.Flag) {
		switch f.Name {
		case "topology-provider", "check-path", "provider-dir":
			requested = true
		case "rail-file", "dranet-webhook-dir":
			requested = true
			if !provider {
				invalid = f.Name
			}
		case "sku", "sysfs", "gpu-proc":
			if !provider {
				invalid = f.Name
			}
		default:
			invalid = f.Name
		}
	})
	if !requested {
		return false, nil
	}
	if provider == check || fs.NArg() != 0 {
		return false, errors.New("choose --topology-provider or --check-path alone")
	}
	if invalid != "" {
		return false, fmt.Errorf("unexpected --%s in local topology mode", invalid)
	}
	return true, nil
}

// Compare one exclusive grant and an optional independently resolved NCCL
// adapter:port. Port counters cover the whole port, not just this workload.
func checkLocalPath(ctx context.Context, dir string, in io.Reader, out io.Writer) error {
	var req struct {
		GPU      string `json:"gpuPCI"`
		NIC      string `json:"nicPCI"`
		Observed string `json:"observedPort"`
	}
	r := &io.LimitedReader{R: in, N: 4097}
	dec := json.NewDecoder(r)
	dec.DisallowUnknownFields()
	if dec.Decode(&req) != nil || dec.Decode(new(json.RawMessage)) != io.EOF || r.N == 0 {
		return errors.New("expected one path observation up to 4 KiB")
	}
	s, err := sdk.Fetch(ctx, dir)
	if err != nil {
		return err
	}
	gpu, nic := sdk.CanonicalBDF(req.GPU), sdk.CanonicalBDF(req.NIC)
	if s.Devices[gpu].Kind != "gpu" || s.Devices[nic].Kind != "ib" {
		return errors.New("expected assigned GPU and IB guest PCI addresses")
	}
	allocation, runtime, reason := "mismatch", "unknown", ""
	_, expected, err := s.Pair(gpu, time.Now())
	if err != nil {
		allocation, reason = "unknown", err.Error()
	} else if nic == expected {
		allocation = "matched"
	}
	if req.Observed != "" {
		runtime = "mismatch"
		for _, p := range s.Devices[nic].Ports {
			if fmt.Sprintf("%s:%d", p.Adapter, p.Number) == req.Observed {
				runtime = "matched"
			}
		}
	}
	return json.NewEncoder(out).Encode(map[string]any{
		"observedAt": s.ObservedAt, "gpuPCI": gpu, "nicPCI": nic, "expectedNIC": expected,
		"localityGroup": s.Devices[gpu].Group, "allocation": allocation, "runtime": runtime,
		"observedPort": req.Observed, "assignedPorts": s.Devices[nic].Ports, "reason": reason,
	})
}
