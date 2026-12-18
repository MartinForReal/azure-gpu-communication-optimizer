package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/MartinForReal/azure-gpu-communication-optimizer/profiles"
)

type topology = profiles.Profile

func lookup(sku string) (*topology, error) { return profiles.Lookup(sku) }

type dialFunc func(context.Context, string, string) (net.Conn, error)

func (o options) discover(ctx context.Context) (string, error) {
	if o.sku != "" {
		return o.sku, nil
	}
	const url = "http://169.254.169.254/metadata/instance/compute/vmSize?api-version=2021-02-01&format=text"
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("Metadata", "true")
	client := http.Client{
		Timeout:       2 * time.Second,
		Transport:     &http.Transport{DialContext: o.dialIMDS, DisableKeepAlives: true},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("IMDS: %d", resp.StatusCode)
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, 256))
	return strings.TrimSpace(string(b)), err
}

type port struct{ PCI, Name, Device, DevID string }
type snapshot struct {
	File string
	// Keys are NVIDIA device minors, not CUDA ordinals.
	GPUs  map[int64]string
	Local map[string]port
}

func text(parts ...string) string {
	b, err := os.ReadFile(filepath.Join(parts...))
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

var minorRE = regexp.MustCompile(`(?m)^Device Minor:\s*([0-9]+)\s*$`)
var nicRE = regexp.MustCompile(`^[a-zA-Z0-9_.-]+$`)

// Discover the verbs device via PCI sysfs, not by assuming mlx5_N == GPU N.
func activePort(base, bdf string) (port, bool) {
	nics, _ := filepath.Glob(filepath.Join(base, "infiniband", "*"))
	verbs, _ := filepath.Glob(filepath.Join(base, "infiniband_verbs", "uverbs*"))
	if len(nics) != 1 || len(verbs) != 1 {
		return port{}, false
	}
	name := filepath.Base(nics[0])
	ports, _ := filepath.Glob(filepath.Join(nics[0], "ports", "*"))
	if !nicRE.MatchString(name) || len(ports) != 1 || filepath.Base(ports[0]) != "1" {
		return port{}, false
	}
	if text(ports[0], "link_layer") != "InfiniBand" || !strings.HasPrefix(text(ports[0], "state"), "4:") {
		return port{}, false
	}
	id := text(verbs[0], "dev")
	return port{bdf, name + ":1", "/dev/infiniband/" + filepath.Base(verbs[0]), id}, id != ""
}

func inventory(t *topology, sys, proc string) (*snapshot, error) {
	s := &snapshot{GPUs: map[int64]string{}, Local: map[string]port{}}
	root := filepath.Join(sys, "bus/pci/devices")
	for _, bdf := range t.GPUs {
		base := filepath.Join(root, bdf)
		if text(base, "vendor") != "0x10de" || !strings.HasPrefix(text(base, "class"), "0x03") {
			return nil, fmt.Errorf("missing NVIDIA GPU at %s", bdf)
		}
		m := minorRE.FindStringSubmatch(text(proc, bdf, "information"))
		if m == nil {
			return nil, fmt.Errorf("GPU minor not ready at %s", bdf)
		}
		minor, err := strconv.ParseInt(m[1], 10, 64)
		if err != nil || minor >= 255 || s.GPUs[minor] != "" {
			return nil, errors.New("invalid GPU minor inventory")
		}
		s.GPUs[minor] = bdf
	}
	for _, bdf := range t.NICs {
		base := filepath.Join(root, bdf)
		if text(base, "vendor") != "0x15b3" || !strings.HasPrefix(text(base, "class"), "0x02") {
			return nil, fmt.Errorf("missing Mellanox HCA at %s", bdf)
		}
	}
	for gpu, nic := range t.Pairs {
		if p, ok := activePort(filepath.Join(root, nic), nic); ok {
			s.Local[gpu] = p
		}
	}
	return s, nil
}

// Publish by hard-linking a completed file. Never replace a mounted inode.
func publish(dir string, t *topology) (string, error) {
	if err := os.MkdirAll(dir, 0755); err != nil {
		return "", err
	}
	dst := filepath.Join(dir, t.Digest+".xml")
	check := func() (string, error) {
		fi, err := os.Lstat(dst)
		if err != nil {
			return "", err
		}
		if !fi.Mode().IsRegular() || fi.Mode().Perm() != 0444 || fi.Size() != int64(len(t.XML)) {
			return "", errors.New("invalid existing snapshot")
		}
		b, err := os.ReadFile(dst)
		if err != nil {
			return "", err
		}
		if !bytes.Equal(t.XML, b) {
			return "", errors.New("snapshot content mismatch")
		}
		return dst, nil
	}
	if path, err := check(); !errors.Is(err, os.ErrNotExist) {
		return path, err
	}
	f, err := os.CreateTemp(dir, ".topology-")
	if err != nil {
		return "", err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(t.XML)
	if err == nil {
		err = f.Chmod(0444)
	}
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return "", err
	}
	if closeErr != nil {
		return "", closeErr
	}
	if err := os.Link(f.Name(), dst); err != nil && !errors.Is(err, os.ErrExist) {
		return "", err
	}
	return check()
}
