package main

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"net/http/httptest"
	"os"
	"os/exec"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/containerd/nri/pkg/adaptation"
	"github.com/containerd/nri/pkg/api"
)

func workload() (*api.PodSandbox, *api.Container) {
	return workloadWithVerbs("uverbs6", 6)
}

func workloadWithVerbs(verbs string, minor int64) (*api.PodSandbox, *api.Container) {
	pod := &api.PodSandbox{Id: "pod-1", Namespace: "training", Labels: map[string]string{domain + "default-inject": "true"}, Annotations: map[string]string{domain + "inference": "nixl"}}
	c := &api.Container{Id: "ctr-1", PodSandboxId: pod.Id, Name: "trainer", Linux: &api.LinuxContainer{Devices: []*api.LinuxDevice{
		{Type: "c", Major: 195, Minor: 3, Path: "/dev/nvidia3"},
		{Type: "c", Major: 231, Minor: minor, Path: "/dev/infiniband/" + verbs},
	}}}
	return pod, c
}

// A node driver can bind after PCI discovery and change names on reload.
// Advance the real refresh loop in virtual time, not the container callback.
func TestLateIBDriver(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		o := node(t)
		hca := o.sys + "/bus/pci/devices/0104:00:00.0/"
		rename := func(from, to string) {
			t.Helper()
			if err := os.Rename(hca+from, hca+to); err != nil {
				t.Fatal(err)
			}
		}
		rename("infiniband", "pending-port")
		rename("infiniband_verbs", "pending-verbs")

		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		p := &injector{mode: "native", inference: true}
		if _, err := p.Synchronize(ctx, nil, nil); err != nil {
			t.Fatal(err)
		}
		go refresh(ctx, o, p)
		checkWorker := func(stage, verbs string, minor int64, wantNIXLPort string) {
			t.Helper()
			synctest.Wait()
			w := httptest.NewRecorder()
			p.ServeHTTP(w, httptest.NewRequest("GET", "/readyz", nil))
			if w.Code != 200 {
				t.Fatalf("%s: topology not ready: %d", stage, w.Code)
			}
			pod, c := workloadWithVerbs(verbs, minor)
			c.Id = stage
			a, updates, err := p.CreateContainer(ctx, pod, c)
			if err != nil || len(updates) != 0 || len(a.GetMounts()) != 1 || a.Mounts[0].Destination != nativePath {
				t.Fatalf("%s: adjustment %v, updates %v, error %v", stage, a, updates, err)
			}
			env := a.GetEnv()
			if wantNIXLPort == "" && len(env) == 0 {
				return
			}
			if wantNIXLPort == "" || len(env) != 1 || env[0].Key != "NIXL_UCX_NET_DEVICES" || env[0].Value != wantNIXLPort {
				t.Fatalf("%s: expected port %q, got %v", stage, wantNIXLPort, env)
			}
		}

		const oldPath, newPath = "uverbs6", "uverbs9"
		checkWorker("pci-only", oldPath, 6, "")
		rename("pending-port", "infiniband")
		time.Sleep(time.Minute)
		checkWorker("active-without-verbs", oldPath, 6, "")
		rename("pending-verbs", "infiniband_verbs")
		time.Sleep(time.Minute)
		checkWorker("bound", oldPath, 6, "mlx5_7:1")
		rename("infiniband_verbs/"+oldPath, "detached")
		time.Sleep(time.Minute)
		checkWorker("unbound", oldPath, 6, "")
		rename("infiniband/mlx5_7", "infiniband/mlx5_ib2")
		write(t, hca+"infiniband_verbs/"+newPath+"/dev", "231:9\n")
		time.Sleep(time.Minute)
		checkWorker("stale-grant", oldPath, 6, "")
		checkWorker("stale-minor", newPath, 6, "")
		checkWorker("stale-path", oldPath, 9, "")
		checkWorker("rebound", newPath, 9, "mlx5_ib2:1")
	})
}

func TestDirectUCXCLI(t *testing.T) {
	// Like the installed binary, the real CLI exits on invalid flags.
	if flag.Arg(0) == "--plan" {
		os.Args = append(os.Args[:1], flag.Args()...)
		main()
		os.Exit(0)
	}
	o := node(t)
	pod, c := workload()
	pod.Annotations[domain+"inference"] = "ucx"
	request, err := json.Marshal(api.CreateContainerRequest{Pod: pod, Container: c})
	if err != nil {
		t.Fatal(err)
	}
	base := []string{"-test.run=^TestDirectUCXCLI$", "--", "--plan", "--sku", o.sku, "--sysfs", o.sys, "--gpu-proc", o.proc, "--state", o.state}
	for _, tc := range []struct {
		name    string
		flags   []string
		want    string
		errText string
	}{
		{"default off", nil, "", ""},
		{"inference alone", []string{"--inference"}, "", ""},
		{"explicitly off", []string{"--inference", "--allow-ucx=false"}, "", ""},
		{"both enabled", []string{"--inference", "--allow-ucx"}, "UCX_NET_DEVICES=mlx5_7:1", ""},
		{"ucx alone rejected", []string{"--allow-ucx"}, "", "--allow-ucx requires --inference"},
		{"false inference rejected", []string{"--inference=false", "--allow-ucx=true"}, "", "--allow-ucx requires --inference"},
		{"non-boolean rejected", []string{"--inference", "--allow-ucx=maybe"}, "", "invalid boolean value"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cmd := exec.CommandContext(t.Context(), os.Args[0], append(slices.Clone(base), tc.flags...)...)
			cmd.Stdin = bytes.NewReader(request)
			out, err := cmd.CombinedOutput()
			if tc.errText != "" {
				if err == nil || !strings.Contains(string(out), tc.errText) {
					t.Fatalf("expected %q, got %v: %s", tc.errText, err, out)
				}
				return
			}
			var plan struct {
				Decision   string
				Adjustment *api.ContainerAdjustment
			}
			if err != nil || json.Unmarshal(out, &plan) != nil || plan.Decision != "requested" || len(plan.Adjustment.GetMounts()) != 1 {
				t.Fatalf("expected normal injection, got %v: %s", err, out)
			}
			env := plan.Adjustment.GetEnv()
			if tc.want == "" {
				if len(env) != 0 {
					t.Fatalf("unexpected inference environment: %v", env)
				}
			} else if len(env) != 1 || env[0].Key+"="+env[0].Value != tc.want {
				t.Fatalf("expected only %s, got %v", tc.want, env)
			}
		})
	}
}

// The real runtime-side NRI adaptation talks to our stub over an isolated
// Linux socket. No host runtime, hardware, kubeconfig or device access needed.
func TestNRITransport(t *testing.T) {
	o := node(t)
	o.index = "80"
	o.socket = t.TempDir() + "/nri.sock"
	s, err := o.prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{mode: "native", inference: true}
	p.current.Store(s)
	var started atomic.Bool
	syncing, release := make(chan struct{}, 1), make(chan struct{})
	syncFn := func(ctx context.Context, cb adaptation.SyncCB) error {
		if started.Load() {
			syncing <- struct{}{}
			select {
			case <-release:
			case <-time.After(3 * time.Second):
				return context.DeadlineExceeded
			}
		}
		_, err := cb(ctx, nil, nil)
		return err
	}
	updateFn := func(context.Context, []*api.ContainerUpdate) ([]*api.ContainerUpdate, error) { return nil, nil }
	rt, err := adaptation.New("agco-local", "1", syncFn, updateFn, adaptation.WithPluginPath(t.TempDir()), adaptation.WithPluginConfigPath(t.TempDir()), adaptation.WithSocketPath(o.socket))
	if err != nil {
		t.Fatal(err)
	}
	if err = rt.Start(); err != nil {
		t.Fatal(err)
	}
	defer rt.Stop()
	started.Store(true)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- serveNRI(ctx, p, o) }()
	select {
	case <-syncing:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	case err := <-done:
		t.Fatalf("plugin stopped: %v", err)
	}
	w := httptest.NewRecorder()
	p.ServeHTTP(w, httptest.NewRequest("GET", "/readyz", nil))
	close(release)
	if w.Code != 503 {
		t.Errorf("ready before runtime synchronization: %d", w.Code)
	}
	// As in containerd, block plugin sync around the creation transaction.
	block := rt.BlockPluginSync()
	defer block.Unblock()
	for {
		w := httptest.NewRecorder()
		p.ServeHTTP(w, httptest.NewRequest("GET", "/readyz", nil))
		if w.Code == 200 {
			break
		}
		select {
		case err := <-done:
			t.Fatalf("NRI exited: %v", err)
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		case <-time.After(10 * time.Millisecond):
		}
	}
	pod, c := workload()
	r, err := rt.CreateContainer(ctx, &api.CreateContainerRequest{Pod: pod, Container: c})
	if err != nil {
		t.Fatal(err)
	}
	a := r.GetAdjust()
	if len(a.GetMounts()) != 1 || a.Mounts[0].Destination != "/var/run/nvidia-topologyd/virtualTopology.xml" || !slices.Contains(a.Mounts[0].Options, "ro") {
		t.Fatalf("mount: %v", a)
	}
	if _, err := os.Stat(a.Mounts[0].Source); err != nil {
		t.Fatal(err)
	}
	if len(a.Env) != 1 || a.Env[0].Key != "NIXL_UCX_NET_DEVICES" || a.Env[0].Value != "mlx5_7:1" {
		t.Fatalf("env: %v", a.Env)
	}
	pod, c = workload()
	pod.Annotations[domain+"inject"] = "false"
	r, err = rt.CreateContainer(ctx, &api.CreateContainerRequest{Pod: pod, Container: c})
	if err != nil || len(r.GetAdjust().GetMounts()) != 0 {
		t.Fatalf("opt-out: %v %v", r, err)
	}
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("plugin did not stop")
	}
}
