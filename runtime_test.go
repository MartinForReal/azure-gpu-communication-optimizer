package main

import (
	"context"
	"net/http/httptest"
	"os"
	"slices"
	"sync/atomic"
	"testing"
	"time"

	"github.com/containerd/nri/pkg/adaptation"
	"github.com/containerd/nri/pkg/api"
)

func workload() (*api.PodSandbox, *api.Container) {
	pod := &api.PodSandbox{Id: "pod-1", Namespace: "training", Labels: map[string]string{domain + "default-inject": "true"}, Annotations: map[string]string{domain + "inference": "nixl"}}
	c := &api.Container{Id: "ctr-1", PodSandboxId: pod.Id, Name: "trainer", Linux: &api.LinuxContainer{Devices: []*api.LinuxDevice{
		{Type: "c", Major: 195, Minor: 3, Path: "/dev/nvidia3"},
		{Type: "c", Major: 231, Minor: 6, Path: "/dev/infiniband/uverbs6"},
	}}}
	return pod, c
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
