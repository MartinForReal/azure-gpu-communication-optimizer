package main

import (
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/netip"
	"os"
	"regexp"
	"strconv"
	"strings"
)

var guestBDF = regexp.MustCompile(`^[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]$`)

type pciObservation struct {
	Vendor          string   `json:"vendor"`
	Class           string   `json:"class"`
	NUMA            *int     `json:"numa,omitempty"`
	UUID            string   `json:"uuid,omitempty"`
	Verbs           []string `json:"verbs,omitempty"`
	Ports           []ibPort `json:"ports,omitempty"`
	IncompletePorts bool     `json:"incompletePorts,omitempty"`
}

type ibPort struct {
	Rail           string   `json:"rail,omitempty"`
	TxBytes        *uint64  `json:"txBytes,omitempty"`
	RxBytes        *uint64  `json:"rxBytes,omitempty"`
	CountersAbsent bool     `json:"countersAbsent,omitempty"`
	Adapter        string   `json:"adapter"`
	Number         int      `json:"number"`
	GUID           string   `json:"guid,omitempty"`
	Layer          string   `json:"layer"`
	State          string   `json:"state"`
	Rate           string   `json:"rate,omitempty"`
	PKeys          []string `json:"pkeys,omitempty"`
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

// Only a missing file qualifies for operator-side sampling. Errors reading
// an existing counter and invalid four-octet values are not proof of absence.
func (s deviceTree) portBytes(file string) (value *uint64, absent bool) {
	f, err := s.Open(file)
	if err != nil {
		return nil, errors.Is(err, fs.ErrNotExist)
	}
	defer f.Close()
	raw, err := io.ReadAll(f)
	if err != nil {
		return nil, false
	}
	v, err := strconv.ParseUint(strings.TrimSpace(string(raw)), 10, 62)
	if err != nil {
		return nil, false
	}
	bytes := v * 4
	return &bytes, false
}

func (s deviceTree) readPort(dir, adapter string, number int) ibPort {
	p := ibPort{Adapter: adapter, Number: number, Layer: s.read(dir + "/link_layer"), State: s.read(dir + "/state"), Rate: s.read(dir + "/rate")}
	if p.Layer == "InfiniBand" {
		var txAbsent, rxAbsent bool
		p.TxBytes, txAbsent = s.portBytes(dir + "/counters/port_xmit_data")
		p.RxBytes, rxAbsent = s.portBytes(dir + "/counters/port_rcv_data")
		p.CountersAbsent = txAbsent && rxAbsent
	}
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

// Read only the guest inventory needed for local diagnostics.
func capturePCI(o options) (map[string]pciObservation, error) {
	n := make(map[string]pciObservation)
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
		return nil, fmt.Errorf("read PCI inventory: %w", err)
	}
	for _, entry := range devices {
		bdf := entry.Name()
		if !guestBDF.MatchString(bdf) {
			continue
		}
		dir := base + "/" + bdf
		d := pciObservation{Vendor: s.read(dir + "/vendor"), Class: s.read(dir + "/class")}
		switch {
		case d.Vendor == "0x10de" && strings.HasPrefix(d.Class, "0x03"):
			hasGPU = true
			if proc != nil {
				info := (deviceTree{proc.FS()}).read(bdf + "/information")
				for line := range strings.SplitSeq(info, "\n") {
					if v, ok := strings.CutPrefix(line, "GPU UUID:"); ok {
						d.UUID = strings.TrimSpace(v)
					}
				}
			}
		case d.Vendor == "0x15b3" && strings.HasPrefix(d.Class, "0x02"):
			d.Verbs = s.entries(dir + "/infiniband_verbs")
			s.observePorts(dir, &d)
		default:
			continue
		}
		if v, e := strconv.Atoi(s.read(dir + "/numa_node")); e == nil && v >= 0 {
			d.NUMA = &v
		}
		n[bdf] = d
	}
	if !hasGPU {
		return nil, fmt.Errorf("no NVIDIA GPU visible in PCI inventory")
	}
	return n, nil
}
