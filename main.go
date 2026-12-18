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
	"strings"
	"syscall"
	"time"

	"github.com/containerd/nri/pkg/api"
	"github.com/containerd/nri/pkg/stub"
)

// Set by scripts/build-release.ps1. Local development builds remain identifiable.
var version, revision = "dev", "unknown"

type options struct {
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
	exclude := flag.String("exclude", "", "additional comma-separated excluded namespaces")
	listen := flag.String("listen", ":9090", "readiness and metrics address")
	plan := flag.Bool("plan", false, "read one NRI CreateContainerRequest JSON from stdin; print decision, do not connect to NRI")
	show := flag.Bool("profile", false, "show selected topology inventory without writing files or connecting")
	showVersion := flag.Bool("version", false, "print build version and revision, then exit")
	pciMap := flag.Bool("pci-map", false, "map guest GPU and IB PCI addresses to SKU groups; add --profile for the offline reference")
	capture := flag.Bool("inventory", false, "report the local GPU and IB inventory without NRI, IMDS or writes")
	uid := flag.String("node-uid", "", "node UID for --inventory")
	name := flag.String("node-name", "", "optional Kubernetes node name for --inventory")
	report := flag.Bool("topology-report", false, "evaluate offline inventory and peer evidence from stdin")
	asOf := flag.String("as-of", "", "RFC3339 replay clock for --topology-report (default: now)")
	maxAge := flag.Duration("max-age", time.Hour, "inventory and test lifetime for --topology-report")
	provider := flag.Bool("topology-provider", false, "serve fresh topology and IB counters locally without NRI")
	dranetDir := flag.String("dranet-webhook-dir", "", "opt-in private directory for the DRANET agco-observe profile socket; requires --topology-provider")
	dir := flag.String("provider-dir", "/run/agco/provider", "private directory for the local topology file and Unix socket")
	railFile := flag.String("rail-file", "", "optional trusted IB switch and rail inventory for --topology-provider")
	checkPath := flag.Bool("check-path", false, "compare one assigned GPU and NIC and optional runtime port on stdin with live local topology")
	m := manifestFlags(flag.CommandLine)
	flag.Parse()
	if requested, err := localMode(flag.CommandLine, *provider, *checkPath); err != nil {
		log.Fatal(err)
	} else if requested {
		ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer cancel()
		if *provider {
			err = serveLocal(ctx, o, *dir, *railFile, *dranetDir)
		} else {
			err = checkLocalPath(ctx, *dir, os.Stdin, os.Stdout)
		}
		if err != nil {
			log.Fatal(err)
		}
		return
	}
	if requested, err := m.requested(flag.CommandLine); err != nil {
		log.Fatal(err)
	} else if requested {
		m.SKU = o.sku
		if err := m.render(os.Stdin, os.Stdout); err != nil {
			log.Fatal(err)
		}
		return
	}
	flag.Visit(func(f *flag.Flag) {
		switch f.Name {
		case "node-name", "node-uid":
			if !*capture {
				log.Fatalf("--%s requires --inventory", f.Name)
			}
		case "as-of", "max-age":
			if !*report {
				log.Fatalf("--%s requires --topology-report", f.Name)
			}
		}
	})
	if *pciMap {
		if *capture || *report || *plan || *showVersion || flag.NArg() != 0 {
			log.Fatal("--pci-map is a standalone mode; only --profile can be combined with it")
		}
		m, err := pciMapping(o, *show)
		if err != nil {
			log.Fatal(err)
		}
		if err = json.NewEncoder(os.Stdout).Encode(m); err != nil {
			log.Fatal(err)
		}
		return
	}
	if *capture || *report {
		if *capture && *report || *plan || *show || *showVersion || flag.NArg() != 0 {
			log.Fatal("choose exactly one reporting mode")
		}
		now := time.Now().UTC()
		if *capture {
			n, err := captureNode(o, *uid, now)
			if err != nil {
				log.Fatal(err)
			}
			n.Name = *name
			if err = json.NewEncoder(os.Stdout).Encode(n); err != nil {
				log.Fatal(err)
			}
			return
		}
		if *asOf != "" {
			var err error
			now, err = time.Parse(time.RFC3339, *asOf)
			if err != nil {
				log.Fatal(err)
			}
		}
		if err := replay(os.Stdin, os.Stdout, now, *maxAge); err != nil {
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
	go refresh(ctx, o, p)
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
