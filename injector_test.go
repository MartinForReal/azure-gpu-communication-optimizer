package main

import (
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/containerd/nri/pkg/api"
)

func TestAutomaticInjection(t *testing.T) {
	s, err := node(t).prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{autoInject: true, inference: true, excluded: map[string]bool{"excluded": true}}
	p.current.Store(s)
	for _, tc := range []struct {
		name   string
		change func(*api.PodSandbox, *api.Container)
		mount  bool
	}{
		{"unmarked GPU", func(*api.PodSandbox, *api.Container) {}, true},
		{"opt out", func(p *api.PodSandbox, _ *api.Container) { p.Annotations[domain+"inject"] = "false" }, false},
		{"invalid annotation", func(p *api.PodSandbox, _ *api.Container) { p.Annotations[domain+"inject"] = "" }, false},
		{"negative label", func(p *api.PodSandbox, _ *api.Container) { p.Labels[domain+"default-inject"] = "false" }, false},
		{"annotation wins", func(p *api.PodSandbox, _ *api.Container) {
			p.Labels[domain+"default-inject"] = "false"
			p.Annotations[domain+"inject"] = "true"
		}, true},
		{"excluded namespace", func(p *api.PodSandbox, _ *api.Container) { p.Namespace = "excluded" }, false},
		{"unknown namespace", func(p *api.PodSandbox, _ *api.Container) { p.Namespace = "" }, false},
		{"CPU sidecar", func(_ *api.PodSandbox, c *api.Container) { c.Linux = nil }, false},
		{"NIC only", func(_ *api.PodSandbox, c *api.Container) { c.Linux.Devices = c.Linux.Devices[1:] }, false},
		{"user config", func(_ *api.PodSandbox, c *api.Container) { c.Env = []string{"NCCL_TOPO_FILE=/mine"} }, false},
		{"existing mount", func(_ *api.PodSandbox, c *api.Container) {
			c.Mounts = []*api.Mount{{Destination: "/run"}}
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pod, c := workload()
			clear(pod.Annotations)
			clear(pod.Labels)
			tc.change(pod, c)
			a, _, err := p.CreateContainer(t.Context(), pod, c)
			if err != nil || (a != nil) != tc.mount || len(a.GetEnv()) != 0 || (tc.mount && len(a.GetMounts()) != 1) {
				t.Fatalf("unexpected adjustment: %v, %v", a, err)
			}
		})
	}
}

func TestDomainMigration(t *testing.T) {
	s, err := node(t).prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{inference: true}
	p.current.Store(s)
	const current = "gpu-topology.aks.azure.com/"
	const old = "gpu-topology.example.com/"
	for _, tc := range []struct {
		name                string
		annotations, labels map[string]string
		auto, mount, hint   bool
	}{
		{"new opt-in", map[string]string{current + "inject": "true", current + "inference": "nixl"}, nil, false, true, true},
		{"old opt-in", map[string]string{old + "inject": "true", old + "inference": "nixl"}, nil, false, true, true},
		{"old default", nil, map[string]string{old + "default-inject": "true"}, false, true, false},
		{"old opt-out", map[string]string{old + "inject": "false"}, map[string]string{current + "default-inject": "true"}, true, false, false},
		{"new opt-out", map[string]string{current + "inject": "false"}, map[string]string{old + "default-inject": "true"}, true, false, false},
		{"conflicting annotations", map[string]string{old + "inject": "false", current + "inject": "true"}, nil, true, false, false},
		{"conflicting labels", nil, map[string]string{old + "default-inject": "true", current + "default-inject": "false"}, true, false, false},
		{"matching annotations", map[string]string{old + "inject": "true", current + "inject": "true"}, nil, false, true, false},
		{"conflicting inference", map[string]string{old + "inference": "nixl", current + "inference": "vllm"}, nil, true, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pod, c := workload()
			pod.Annotations, pod.Labels = tc.annotations, tc.labels
			p.autoInject = tc.auto
			a, reason := p.adjust(pod, c)
			if (len(a.GetMounts()) == 1) != tc.mount || (len(a.GetEnv()) > 0) != tc.hint {
				t.Fatalf("unexpected adjustment: %s %v", reason, a)
			}
		})
	}
}

func TestAmbiguousDevices(t *testing.T) {
	s, err := node(t).prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{inference: true}
	p.current.Store(s)
	pod, c := workload()
	// Two different dev_t values for the same path are not proof of assignment.
	c.Linux.Devices = append([]*api.LinuxDevice{{Type: "c", Path: "/dev/infiniband/uverbs6", Major: 231, Minor: 1}}, c.Linux.Devices...)
	a, _, err := p.CreateContainer(t.Context(), pod, c)
	if err != nil {
		t.Fatal(err)
	}
	if len(a.GetEnv()) != 0 {
		t.Fatalf("conflicting devices selected %v", a.GetEnv())
	}
}

func TestPodAndContainerPolicy(t *testing.T) {
	s, err := node(t).prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{inference: true, excluded: map[string]bool{"gpu-operator": true}}
	p.current.Store(s)
	for _, tc := range []struct {
		name   string
		mutate func(*api.PodSandbox, *api.Container)
	}{
		{"opt-out", func(p *api.PodSandbox, c *api.Container) { p.Annotations[domain+"inject"] = "false" }},
		{"invalid override", func(p *api.PodSandbox, c *api.Container) { p.Annotations[domain+"inject"] = "force" }},
		{"no intent", func(p *api.PodSandbox, c *api.Container) { p.Labels = nil }},
		{"excluded", func(p *api.PodSandbox, c *api.Container) { p.Namespace = "gpu-operator" }},
		{"sidecar", func(p *api.PodSandbox, c *api.Container) { c.Linux = nil }},
		{"RDMA only", func(p *api.PodSandbox, c *api.Container) { c.Linux.Devices = c.Linux.Devices[1:] }},
		{"wrong GPU major", func(p *api.PodSandbox, c *api.Container) { c.Linux.Devices[0].Major = 200 }},
		{"mismatched GPU minor", func(p *api.PodSandbox, c *api.Container) { c.Linux.Devices[0].Minor = 5 }},
		{"unknown GPU", func(p *api.PodSandbox, c *api.Container) {
			c.Linux.Devices[0].Minor = 20
			c.Linux.Devices[0].Path = "/dev/nvidia20"
		}},
		{"topology override", func(p *api.PodSandbox, c *api.Container) { c.Env = []string{"NCCL_TOPO_FILE=/custom"} }},
		{"configuration override", func(p *api.PodSandbox, c *api.Container) { c.Env = []string{"NCCL_CONF_FILE=/custom"} }},
		{"mount alias", func(p *api.PodSandbox, c *api.Container) {
			c.Mounts = []*api.Mount{{Destination: "/run/nvidia-topologyd"}}
		}},
		{"mount ancestor", func(p *api.PodSandbox, c *api.Container) { c.Mounts = []*api.Mount{{Destination: "/var/run"}} }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pod, c := workload()
			tc.mutate(pod, c)
			a, u, err := p.CreateContainer(t.Context(), pod, c)
			if err != nil || a != nil || len(u) != 0 {
				t.Fatalf("unexpected mutation %v %v %v", a, u, err)
			}
		})
	}
	p.current.Store(nil)
	pod, c := workload()
	a, _, err := p.CreateContainer(t.Context(), pod, c)
	if err != nil || a != nil {
		t.Fatalf("unready: %v %v", a, err)
	}
	w := httptest.NewRecorder()
	p.ServeHTTP(w, httptest.NewRequest("GET", "/readyz", nil))
	if w.Code != 503 {
		t.Fatal(w.Code)
	}
}

func TestWorkerMappingAndOverrides(t *testing.T) {
	s, err := node(t).prepare(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	p := &injector{mode: "explicit", inference: true}
	p.current.Store(s)
	pod, c := workload()
	pod.Labels = nil
	pod.Annotations[domain+"inject"] = "true"
	pod.Annotations[domain+"inference"] = "vllm"
	get := func() map[string]string {
		t.Helper()
		a, _, err := p.CreateContainer(t.Context(), pod, c)
		if err != nil || len(a.GetMounts()) != 1 || a.Mounts[0].Destination != "/run/azure-gpu-topology/topology.xml" {
			t.Fatalf("%v %v", a, err)
		}
		env := map[string]string{}
		for _, e := range a.Env {
			env[e.Key] = e.Value
		}
		if env["NCCL_TOPO_FILE"] != a.Mounts[0].Destination {
			t.Fatal(env)
		}
		return env
	}
	env := get()
	if env["VLLM_GPU_NIC_PCIE_MAPPING"] != "0008:00:00.0=0104:00:00.0" || env["VLLM_NIC_SELECTION_VARS"] != "UCX_NET_DEVICES:1" {
		t.Fatal(env)
	}
	for _, key := range []string{"UCX_NET_DEVICES", "NIXL_UCX_NET_DEVICES", "VLLM_GPU_NIC_PCIE_MAPPING", "VLLM_NIC_SELECTION_VARS"} {
		c.Env = []string{key + "=custom"}
		if got := get(); len(got) != 1 {
			t.Fatal(got)
		}
	}
	c.Env = nil
	p.inference = false
	if got := get(); len(got) != 1 {
		t.Fatal(got)
	}
	p.inference = true
	pod.Annotations[domain+"inference"] = "nixl"
	c.Linux.Devices[1].Minor = 5
	if got := get(); len(got) != 1 {
		t.Fatal(got)
	}
	c.Linux.Devices[1].Minor = 6
	c.Linux.Devices = append(c.Linux.Devices, &api.LinuxDevice{Path: "/dev/nvidia1", Type: "c", Major: 195, Minor: 1})
	if got := get(); len(got) != 1 {
		t.Fatal(got)
	}
	w := httptest.NewRecorder()
	p.ServeHTTP(w, httptest.NewRequest("GET", "/metrics", nil))
	if !strings.Contains(w.Body.String(), "gpu_topology_inference_adjustments_total 1\n") {
		t.Fatal(w.Body.String())
	}
}
