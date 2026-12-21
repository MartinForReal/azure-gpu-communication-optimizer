package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/containerd/nri/pkg/api"
	"github.com/containerd/nri/pkg/stub"
)

// Set by scripts/build-release.ps1. Local development builds remain identifiable.
var version, revision = "dev", "unknown"

type options struct {
	railInventory                        string
	ibMetrics                            bool
	nfdDir                               string
	sku, sys, proc, state, socket, index string
	dialIMDS                             dialFunc
}

func (o options) prepare(ctx context.Context) (*snapshot, error) {
	sku, err := o.discover(ctx)
	if err != nil {
		return nil, err
	}
	t, err := lookup(sku)
	if err != nil {
		return nil, err
	}
	s, err := inventory(t, o.sys, o.proc)
	if err != nil {
		return nil, err
	}
	s.File, err = publish(o.state, t)
	if err != nil {
		return nil, err
	}
	return s, nil
}

func refresh(ctx context.Context, o options, p *injector) {
	defer func() {
		if err := writeFeatures(o.nfdDir, ""); err != nil {
			log.Printf("NFD cleanup: %v", err)
		}
	}()
	last := ""
	for ctx.Err() == nil {
		s, err := o.prepare(ctx)
		state := ""
		if err != nil {
			state = "unavailable: " + err.Error()
			s = nil
		} else {
			state = "ready: " + s.File
		}
		p.current.Store(s)
		if o.nfdDir != "" || o.ibMetrics {
			p.report(o, s)
		}
		if state != last {
			log.Print(state)
			last = state
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Minute):
		}
	}
}

func serveNRI(ctx context.Context, p *injector, o options) error {
	disconnected := make(chan struct{}, 1)
	client, err := stub.New(p, stub.WithPluginName("azure-gpu-topology"), stub.WithPluginIdx(o.index), stub.WithSocketPath(o.socket), stub.WithOnClose(func() {
		select {
		case disconnected <- struct{}{}:
		default:
		}
	}))
	if err != nil {
		return err
	}
	// Start returns after configuration, before the runtime synchronizes.
	defer p.ready.Store(false)
	if err = client.Start(ctx); err != nil {
		return err
	}
	defer client.Stop()
	select {
	case <-ctx.Done():
		return nil
	case <-disconnected:
		return fmt.Errorf("runtime disconnected")
	}
}

func (p *injector) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	switch r.URL.Path {
	case "/readyz":
		if !p.ready.Load() || p.current.Load() == nil {
			http.Error(w, "not ready", 503)
			return
		}
		fmt.Fprintln(w, "ready")
	case "/metrics":
		w.Header().Set("Content-Type", "text/plain; version=0.0.4")
		fmt.Fprintf(w, "gpu_topology_adjustments_total %d\ngpu_topology_skips_total %d\ngpu_topology_inference_adjustments_total %d\n", p.requested.Load(), p.skipped.Load(), p.tuned.Load())
		if data := p.portMetrics.Load(); data != nil {
			fmt.Fprint(w, *data)
		}
	default:
		http.NotFound(w, r)
	}
}

func main() {
	o := options{}
	p := &injector{excluded: map[string]bool{"kube-system": true, "kube-public": true, "kube-node-lease": true, "gpu-operator": true}}
	flag.StringVar(&o.sku, "sku", os.Getenv("AZURE_VM_SKU"), "VM size (otherwise use IMDS)")
	flag.StringVar(&o.sys, "sysfs", "/sys", "host sysfs root")
	flag.StringVar(&o.proc, "gpu-proc", "/proc/driver/nvidia/gpus", "NVIDIA proc inventory")
	flag.StringVar(&o.state, "state", "/var/lib/azure-gpu-topology", "shared absolute host state directory")
	flag.StringVar(&o.socket, "socket", "/var/run/nri/nri.sock", "NRI socket")
	flag.StringVar(&o.index, "index", "80", "NRI plugin index")
	flag.StringVar(&p.mode, "mode", "native", "native or explicit")
	policy := flag.String("injection-policy", "opt-in", "unmarked GPU containers: opt-in or auto")
	flag.BoolVar(&p.inference, "inference", false, "allow experimental inference bindings")
	flag.BoolVar(&p.allowUCX, "allow-ucx", false, "allow opt-in process-wide UCX_NET_DEVICES binding (requires --inference)")
	exclude := flag.String("exclude", "", "additional comma-separated excluded namespaces")
	listen := flag.String("listen", ":9090", "readiness and metrics address")
	plan := flag.Bool("plan", false, "read one NRI CreateContainerRequest JSON from stdin; print decision, do not connect to NRI")
	show := flag.Bool("profile", false, "show selected topology inventory without writing files or connecting")
	showVersion := flag.Bool("version", false, "print build version and revision, then exit")
	pciMap := flag.Bool("pci-map", false, "map guest GPU and IB PCI addresses to SKU groups; add --profile for the offline reference")
	checkPath := flag.Bool("check-path", false, "compare an assigned GPU and NIC with the guest inventory and optional observed port on stdin")
	flag.StringVar(&o.nfdDir, "nfd-dir", "", "optional existing NFD features.d directory; daemon only")
	flag.BoolVar(&o.ibMetrics, "ib-metrics", false, "export cached InfiniBand port counters and link gauges")
	flag.StringVar(&o.railInventory, "rail-inventory", "", "operator-owned per-host NDv5 port mapping JSON (NFD or --pci-map)")
	flag.Parse()
	if p.allowUCX && !p.inference {
		log.Fatal("--allow-ucx requires --inference")
	}
	if o.railInventory != "" && (!filepath.IsAbs(o.railInventory) || *show || *plan || *checkPath || *showVersion || (!*pciMap && o.nfdDir == "")) {
		log.Fatal("--rail-inventory needs an absolute path and either --nfd-dir or live --pci-map")
	}
	if o.ibMetrics && (*show || *plan || *pciMap || *checkPath || *showVersion) {
		log.Fatal("--ib-metrics requires daemon mode")
	}
	if o.nfdDir != "" && (!filepath.IsAbs(o.nfdDir) || filepath.Clean(o.nfdDir) == "/" || *show || *plan || *pciMap || *checkPath || *showVersion) {
		log.Fatal("--nfd-dir needs an absolute directory in daemon mode")
	}
	if flag.NArg() != 0 {
		log.Fatal("unexpected positional arguments")
	}
	if *pciMap || *checkPath {
		if (*pciMap && *checkPath) || (*checkPath && *show) || *plan || *showVersion {
			log.Fatal("use --pci-map [--profile] or --check-path alone")
		}
		m, err := pciMapping(o, *show)
		if err != nil {
			log.Fatal(err)
		}
		if *checkPath {
			err = checkLocalPath(m, os.Stdin, os.Stdout)
		} else {
			err = json.NewEncoder(os.Stdout).Encode(m)
		}
		if err != nil {
			log.Fatal(err)
		}
		return
	}
	if *showVersion {
		fmt.Printf("agco %s %s\n", version, revision)
		return
	}
	if p.mode != "native" && p.mode != "explicit" {
		log.Fatal("unsupported mode")
	}
	if *policy != "opt-in" && *policy != "auto" {
		log.Fatal("injection-policy must be opt-in or auto")
	}
	p.autoInject = *policy == "auto"
	if !strings.HasPrefix(o.state, "/") {
		log.Fatal("state must be absolute")
	}
	for _, ns := range strings.Split(*exclude, ",") {
		p.excluded[strings.TrimSpace(ns)] = true
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	if *show {
		sku, err := o.discover(ctx)
		if err != nil {
			log.Fatal(err)
		}
		t, err := lookup(sku)
		if err != nil {
			log.Fatal(err)
		}
		t.XML = nil
		if err = json.NewEncoder(os.Stdout).Encode(t); err != nil {
			log.Fatal(err)
		}
		return
	}
	if *plan {
		s, err := o.prepare(ctx)
		if err != nil {
			log.Fatal(err)
		}
		p.current.Store(s)
		var req api.CreateContainerRequest
		if err = json.NewDecoder(os.Stdin).Decode(&req); err != nil {
			log.Fatal(err)
		}
		a, why := p.adjust(req.GetPod(), req.GetContainer())
		if err = json.NewEncoder(os.Stdout).Encode(map[string]any{"decision": why, "adjustment": a}); err != nil {
			log.Fatal(err)
		}
		return
	}
	stopped := make(chan struct{})
	go func() { defer close(stopped); refresh(ctx, o, p) }()
	defer func() { cancel(); <-stopped }()
	srv := &http.Server{Addr: *listen, Handler: p, ReadHeaderTimeout: 3 * time.Second, WriteTimeout: 5 * time.Second}
	go func() {
		if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Fatal(err)
		}
	}()
	defer srv.Close()
	for ctx.Err() == nil {
		if err := serveNRI(ctx, p, o); err != nil {
			log.Print(err)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(5 * time.Second):
		}
	}
}
