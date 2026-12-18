package main

import (
	"encoding/hex"
	"fmt"
	"io/fs"
	"net/netip"
	"os"
	"path"
	"strconv"
	"strings"
	"time"

	sdk "github.com/MartinForReal/azure-gpu-communication-optimizer/topology"
)

// These are observations, not the runtime's validated, immutable mount snapshot.
type nodeCapture struct {
	Name       string                    `json:"name,omitempty"`
	UID        string                    `json:"uid"`
	SKU        string                    `json:"sku"`
	ObservedAt time.Time                 `json:"observedAt"`
	Devices    map[string]pciObservation `json:"devices"`
	Grants     []grant                   `json:"grants,omitempty"`
}

type pciObservation struct {
	GPUMinor        *int     `json:"gpuMinor,omitempty"`
	Vendor          string   `json:"vendor"`
	Class           string   `json:"class"`
	DeviceID        string   `json:"deviceID,omitempty"`
	Path            string   `json:"path,omitempty"`
	NUMA            *int     `json:"numa,omitempty"`
	UUID            string   `json:"uuid,omitempty"`
	Verbs           []string `json:"verbs,omitempty"`
	Interfaces      []string `json:"interfaces,omitempty"`
	Ports           []ibPort `json:"ports,omitempty"`
	IncompletePorts bool     `json:"incompletePorts,omitempty"`
}

type ibPort struct {
	SwitchID string   `json:"switchID,omitempty"` // optional external evidence, not inferred
	RailID   string   `json:"railID,omitempty"`
	Adapter  string   `json:"adapter"`
	Number   int      `json:"number"`
	GUID     string   `json:"guid,omitempty"`
	Layer    string   `json:"layer"`
	State    string   `json:"state"`
	Rate     string   `json:"rate,omitempty"`
	PKeys    []string `json:"pkeys,omitempty"`
}

// Optional evidence from the allocator. A shared allocation is not a NIC ID.
type grant struct {
	ID      string `json:"id"`
	PCI     string `json:"pciBusID,omitempty"`
	DRAPCI  string `json:"pciAddress,omitempty"`
	Adapter string `json:"rdmaDevice,omitempty"`
	UUID    string `json:"uuid,omitempty"`
	Shared  bool   `json:"shared,omitempty"`
}

type deviceTree struct{ fs.FS }

func (s deviceTree) read(name string) string {
	b, err := fs.ReadFile(s, name)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

func (s deviceTree) entries(name string) []string {
	list, _ := fs.ReadDir(s, name)
	var result []string
	for _, e := range list {
		result = append(result, e.Name())
	}
	return result
}

func (s deviceTree) readPort(dir, adapter string, number int) ibPort {
	p := ibPort{Adapter: adapter, Number: number, Layer: s.read(dir + "/link_layer"), State: s.read(dir + "/state"), Rate: s.read(dir + "/rate")}
	// For native IB use only the default link-local GID's interface ID. A
	// node GUID, a RoCE address or an arbitrary GID is not a port identity.
	if gid, err := netip.ParseAddr(s.read(dir + "/gids/0")); err == nil && gid.Is6() && gid.Zone() == "" && p.Layer == "InfiniBand" {
		b := gid.As16()
		if [8]byte(b[:8]) == [8]byte{0xfe, 0x80} && [8]byte(b[8:]) != [8]byte{} {
			p.GUID = hex.EncodeToString(b[8:])
		}
	}
	for _, key := range s.entries(dir + "/pkeys") {
		if v := s.read(dir + "/pkeys/" + key); v != "" && v != "0x0000" {
			p.PKeys = append(p.PKeys, v)
		}
	}
	return p
}

// An unknown link layer must not be filtered as if it were confirmed
// Ethernet: the remaining active port could falsely appear unique.
func (s deviceTree) observePorts(dir string, d *pciObservation) {
	adapters, err := fs.ReadDir(s, dir+"/infiniband")
	if err != nil {
		d.IncompletePorts = !os.IsNotExist(err)
		return
	}
	for _, a := range adapters {
		path := dir + "/infiniband/" + a.Name() + "/ports"
		ports, err := fs.ReadDir(s, path)
		if err != nil || len(ports) == 0 {
			d.IncompletePorts = true
			continue
		}
		for _, entry := range ports {
			num, err := strconv.Atoi(entry.Name())
			if err != nil || num < 1 || num > 255 {
				d.IncompletePorts = true
				continue
			}
			p := s.readPort(path+"/"+entry.Name(), a.Name(), num)
			if p.Layer != "InfiniBand" && p.Layer != "Ethernet" {
				d.IncompletePorts = true
			}
			d.Ports = append(d.Ports, p)
		}
	}
}

// captureNode never looks up metadata, contacts Kubernetes, or publishes XML.
func captureNode(o options, uid string, at time.Time) (nodeCapture, error) {
	var n nodeCapture
	if strings.TrimSpace(uid) == "" || o.sku == "" {
		return n, fmt.Errorf("inventory needs a node UID and explicit SKU")
	}
	if _, err := lookup(o.sku); err != nil {
		return n, err
	}
	return capturePCI(o, uid, at)
}

func capturePCI(o options, uid string, at time.Time) (nodeCapture, error) {
	n := nodeCapture{UID: uid, SKU: o.sku, ObservedAt: at, Devices: make(map[string]pciObservation)}
	root, err := os.OpenRoot(o.sys)
	if err != nil {
		return n, err
	}
	defer root.Close()
	proc, err := os.OpenRoot(o.proc)
	if err != nil && !os.IsNotExist(err) {
		return n, err
	}
	if proc != nil {
		defer proc.Close()
	}
	s := deviceTree{root.FS()}
	const base = "bus/pci/devices"
	hasGPU := false
	devices, err := fs.ReadDir(s, base)
	if err != nil {
		return nodeCapture{}, fmt.Errorf("read PCI inventory: %w", err)
	}
	for _, entry := range devices {
		bdf := entry.Name()
		if !sdk.ValidBDF(bdf) {
			continue
		}
		dir := base + "/" + bdf
		d := pciObservation{Vendor: s.read(dir + "/vendor"), Class: s.read(dir + "/class")}
		switch {
		case d.Vendor == "0x10de" && strings.HasPrefix(d.Class, "0x03"):
			hasGPU = true
			if proc != nil {
				info := (deviceTree{proc.FS()}).read(bdf + "/information")
				if fields := minorRE.FindAllStringSubmatch(info, 2); len(fields) == 1 {
					if minor, err := strconv.Atoi(fields[0][1]); err == nil && minor < 255 {
						d.GPUMinor = &minor
					}
				}
				for line := range strings.SplitSeq(info, "\n") {
					if v, ok := strings.CutPrefix(line, "GPU UUID:"); ok {
						d.UUID = strings.TrimSpace(v)
					}
				}
			}
		case d.Vendor == "0x15b3" && strings.HasPrefix(d.Class, "0x02"):
			d.Interfaces = s.entries(dir + "/net")
			d.Verbs = s.entries(dir + "/infiniband_verbs")
			s.observePorts(dir, &d)
		default:
			continue
		}
		if v, e := strconv.Atoi(s.read(dir + "/numa_node")); e == nil && v >= 0 {
			d.NUMA = &v
		}
		d.DeviceID = s.read(dir + "/device")
		if link, e := root.Readlink(dir); e == nil {
			d.Path = path.Join(base, link)
		}
		n.Devices[bdf] = d
	}
	if !hasGPU {
		return nodeCapture{}, fmt.Errorf("no NVIDIA GPU visible in PCI inventory")
	}
	return n, nil
}
