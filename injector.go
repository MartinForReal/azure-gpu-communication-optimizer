package main

import (
	"context"
	"fmt"
	"path"
	"sort"
	"strings"
	"sync/atomic"

	"github.com/containerd/nri/pkg/api"
)

const (
	domain       = "gpu-topology.aks.azure.com/"
	legacyDomain = "gpu-topology.example.com/" // Read only, for Pods using the alpha.4 API.
	nativePath   = "/var/run/nvidia-topologyd/virtualTopology.xml"
	explicitPath = "/run/azure-gpu-topology/topology.xml"
)

type injector struct {
	portMetrics               atomic.Pointer[string]
	current                   atomic.Pointer[snapshot]
	mode                      string
	autoInject                bool
	inference                 bool
	allowUCX                  bool
	excluded                  map[string]bool
	ready                     atomic.Bool
	requested, skipped, tuned atomic.Uint64
}

func hasEnv(c *api.Container, keys ...string) bool {
	for _, e := range c.GetEnv() {
		k, _, _ := strings.Cut(e, "=")
		for _, key := range keys {
			if key == k {
				return true
			}
		}
	}
	return false
}

func canonical(p string) string {
	p = path.Clean(p)
	if p == "/var/run" || strings.HasPrefix(p, "/var/run/") {
		return strings.TrimPrefix(p, "/var")
	}
	return p
}

func overlaps(mount, target string) bool {
	a, b := canonical(mount), canonical(target)
	return a == "/" || a == "/var" && strings.HasPrefix(target, "/var/") || a == b || strings.HasPrefix(b, a+"/") || strings.HasPrefix(a, b+"/")
}

func allocated(s *snapshot, c *api.Container) ([]string, map[string]string) {
	var gpus []string
	verbs := make(map[string]string)
	for _, d := range c.GetLinux().GetDevices() {
		if d.GetType() != "c" {
			continue
		}
		if strings.HasPrefix(d.Path, "/dev/infiniband/uverbs") {
			id := fmt.Sprintf("%d:%d", d.Major, d.Minor)
			if prior, ok := verbs[d.Path]; ok && prior != id {
				// Never choose a NIC by ordering conflicting declarations.
				id = ""
			}
			verbs[d.Path] = id
		}
		if d.Major != 195 || d.Path == "/dev/nvidiactl" || d.Path == "/dev/nvidia-modeset" {
			continue
		}
		bdf, ok := s.GPUs[d.Minor]
		if !ok || d.Path != fmt.Sprintf("/dev/nvidia%d", d.Minor) {
			return nil, nil
		}
		gpus = append(gpus, bdf)
	}
	sort.Strings(gpus)
	return gpus, verbs
}

func tune(a *api.ContainerAdjustment, s *snapshot, c *api.Container, mode string, gpus []string, verbs map[string]string) {
	if mode != "vllm" && mode != "nixl" && mode != "ucx" {
		return
	}
	if hasEnv(c, "UCX_NET_DEVICES", "NIXL_UCX_NET_DEVICES", "VLLM_GPU_NIC_PCIE_MAPPING", "VLLM_NIC_SELECTION_VARS") {
		return
	}
	var pairs []string
	for _, g := range gpus {
		p, ok := s.Local[g]
		if !ok || verbs[p.Device] != p.DevID {
			return
		}
		pairs = append(pairs, g+"="+p.PCI)
	}
	if mode == "vllm" {
		a.AddEnv("VLLM_GPU_NIC_PCIE_MAPPING", strings.Join(pairs, ","))
		a.AddEnv("VLLM_NIC_SELECTION_VARS", "UCX_NET_DEVICES:1")
	} else if len(gpus) == 1 {
		port := s.Local[gpus[0]]
		key := "NIXL_UCX_NET_DEVICES"
		if mode == "ucx" {
			// The wider setting requires a single declaration of the paired
			// verbs device, even when repeated entries have the same dev_t.
			found := false
			for _, d := range c.GetLinux().GetDevices() {
				if d.GetPath() == port.Device {
					if found {
						return
					}
					found = true
				}
			}
			key = "UCX_NET_DEVICES"
		}
		a.AddEnv(key, port.Name)
	}
}

// Conflicting keys at the same precedence must not enable injection or
// select an inference mode during a rolling upgrade.
func marker(values map[string]string, key string) (string, bool) {
	value, found := values[domain+key]
	legacy, old := values[legacyDomain+key]
	if !found {
		return legacy, old
	}
	if old && legacy != value {
		return "", true
	}
	return value, true
}

func (p *injector) adjust(pod *api.PodSandbox, c *api.Container) (*api.ContainerAdjustment, string) {
	ann := pod.GetAnnotations()
	// Auto changes only the fallback. An explicit marker (even malformed)
	// must never fall through to a broader policy.
	decision, marked := marker(ann, "inject")
	if !marked {
		decision, marked = marker(pod.GetLabels(), "default-inject")
	}
	enabled := decision == "true" || (!marked && p.autoInject)
	if !enabled || pod.GetNamespace() == "" || p.excluded[pod.GetNamespace()] {
		return nil, "policy"
	}
	s := p.current.Load()
	if s == nil {
		return nil, "not-ready"
	}
	gpus, verbs := allocated(s, c)
	if len(gpus) == 0 {
		return nil, "no-matching-gpu"
	}
	if hasEnv(c, "NCCL_TOPO_FILE", "NCCL_CONF_FILE") {
		return nil, "user-config"
	}
	for _, m := range c.GetMounts() {
		if overlaps(m.GetDestination(), nativePath) || overlaps(m.GetDestination(), explicitPath) || overlaps(m.GetDestination(), "/etc/nccl.conf") {
			return nil, "mount-conflict"
		}
	}
	a := &api.ContainerAdjustment{}
	if p.inference {
		mode, _ := marker(ann, "inference")
		// The process-wide UCX setting is separately enabled and cannot be
		// requested by the legacy annotation alone.
		if mode != "ucx" || (p.allowUCX && ann[domain+"inference"] == "ucx") {
			tune(a, s, c, mode, gpus, verbs)
		}
	}
	dest := nativePath
	if p.mode == "explicit" {
		dest = explicitPath
		a.AddEnv("NCCL_TOPO_FILE", dest)
	}
	a.AddMount(&api.Mount{Source: s.File, Destination: dest, Type: "bind", Options: []string{"bind", "ro", "nosuid", "nodev", "noexec"}})
	return a, "requested"
}

// Synchronize receives the runtime's initial inventory. We only adjust new
// containers, never ones that already exist when the plugin registers.
func (p *injector) Synchronize(context.Context, []*api.PodSandbox, []*api.Container) ([]*api.ContainerUpdate, error) {
	p.ready.Store(true)
	return nil, nil
}

func (p *injector) CreateContainer(_ context.Context, pod *api.PodSandbox, c *api.Container) (*api.ContainerAdjustment, []*api.ContainerUpdate, error) {
	a, _ := p.adjust(pod, c)
	if a == nil {
		p.skipped.Add(1)
	} else {
		p.requested.Add(1)
		for _, e := range a.Env {
			if e.Key != "NCCL_TOPO_FILE" {
				p.tuned.Add(1)
				break
			}
		}
	}
	return a, nil, nil
}
