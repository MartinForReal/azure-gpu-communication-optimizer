package main

import (
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const featurePrefix = "feature.node.kubernetes.io/agco-"
const expiryPrefix = "# +expiry-time="
const ownerMarker = "# managed by agco"

// One trusted writer per host. NFD ignores hidden staging files.
func writeFeatures(dir, body string) error {
	if dir == "" {
		return nil
	}
	dst := filepath.Join(dir, "agco")
	if fi, err := os.Lstat(dst); err == nil {
		if !fi.Mode().IsRegular() || fi.Size() > 4096 {
			return errors.New("refusing non-AGCO feature file")
		}
		data, err := os.ReadFile(dst)
		if err != nil {
			return err
		}
		_, rest, _ := strings.Cut(string(data), "\n")
		if !strings.HasPrefix(rest, ownerMarker+"\n") {
			return errors.New("refusing foreign feature file")
		}
		if body == "" {
			return os.Remove(dst)
		}
	} else if !os.IsNotExist(err) {
		return err
	}
	if body == "" {
		return nil
	}
	f, err := os.CreateTemp(dir, ".agco-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.WriteString(body)
	if err == nil {
		err = f.Chmod(0644)
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), dst)
}

// A profile match is inventory, not link health, availability or fabric identity.
func (m pciMapReport) complete(t *topology) bool {
	if m.Source != "guest+profile" || m.IncompletePorts || len(m.Devices) != len(t.GPUs)+len(t.NICs) {
		return false
	}
	for _, gpu := range t.GPUs {
		if m.Devices[gpu].Kind != "gpu" {
			return false
		}
	}
	seen := map[string]bool{}
	for _, nic := range t.NICs {
		d := m.Devices[nic]
		if d.Kind != "ib" || len(d.Ports) != 1 {
			return false
		}
		port := d.Ports[0]
		if port.Number != 1 || !nicRE.MatchString(port.Adapter) || seen[port.Adapter] {
			return false
		}
		seen[port.Adapter] = true
	}
	return true
}

func (m pciMapReport) features(t *topology, now time.Time) string {
	if !m.ProfileMatched {
		return ""
	}
	until := now.Add(3 * time.Minute)
	if m.ExpiresAt != nil && m.ExpiresAt.Before(until) {
		until = *m.ExpiresAt
	}
	var b strings.Builder
	fmt.Fprintln(&b, expiryPrefix+until.UTC().Format(time.RFC3339))
	fmt.Fprintln(&b, ownerMarker)
	fmt.Fprintln(&b, featurePrefix+"pci-profile="+t.Family)
	fmt.Fprintln(&b, featurePrefix+"topology-matched=true")
	fmt.Fprintf(&b, "%sgpu-nic-pairs=%d\n%sib-port-count=%d\n", featurePrefix, len(t.Pairs), featurePrefix, len(t.NICs))
	if m.RailProfile != "" && now.Before(until) {
		fmt.Fprintln(&b, featurePrefix+"rail-profile="+m.RailProfile)
		fmt.Fprintln(&b, featurePrefix+"fabric-group="+m.Fabric)
		if m.LeafGroup != "" {
			fmt.Fprintln(&b, featurePrefix+"leaf-group="+m.LeafGroup)
		}
	}
	return b.String()
}

func (p *injector) report(o options, s *snapshot) {
	var body, metrics string
	if s != nil {
		o.sku = s.model.sku
		m, err := pciMapping(o, false)
		if err != nil {
			log.Printf("PCI observation: %v", err)
		}
		if m.Source == "guest+profile" {
			if o.ibMetrics {
				metrics = m.metrics(s.model)
			}
			if o.nfdDir != "" {
				body = m.features(s.model, time.Now())
			}
		}
	}
	if o.ibMetrics {
		p.portMetrics.Store(&metrics)
	}
	if err := writeFeatures(o.nfdDir, body); err != nil {
		log.Printf("NFD reporting: %v", err)
	}
}

// Never walk sysfs on an HTTP scrape or an NRI callback. Keep missing samples
// absent and group each metric family in the Prometheus text format.
func (m pciMapReport) metrics(t *topology) string {
	var out, tx, rx, active, rate strings.Builder
	for _, pci := range t.NICs {
		for _, p := range m.Devices[pci].Ports {
			if !nicRE.MatchString(p.Adapter) {
				continue
			}
			labels := fmt.Sprintf(`{pci=%q,adapter=%q,port="%d"}`, pci, p.Adapter, p.Number)
			if p.TxBytes != nil {
				fmt.Fprintf(&tx, "gpu_topology_ib_tx_bytes_total%s %d\n", labels, *p.TxBytes)
			}
			if p.RxBytes != nil {
				fmt.Fprintf(&rx, "gpu_topology_ib_rx_bytes_total%s %d\n", labels, *p.RxBytes)
			}
			if p.State != "" {
				v := 0
				if p.State == "4: ACTIVE" {
					v = 1
				}
				fmt.Fprintf(&active, "gpu_topology_ib_active%s %d\n", labels, v)
			}
			fields := strings.Fields(p.Rate)
			if len(fields) >= 2 && fields[1] == "Gb/sec" {
				if gbps, err := strconv.ParseFloat(fields[0], 64); err == nil && gbps > 0 && gbps <= 10000 {
					fmt.Fprintf(&rate, "gpu_topology_ib_link_bps%s %.0f\n", labels, gbps*1e9)
				}
			}
		}
	}
	for _, family := range []struct {
		name, kind string
		values     *strings.Builder
	}{
		{"tx_bytes_total", "counter", &tx}, {"rx_bytes_total", "counter", &rx}, {"active", "gauge", &active}, {"link_bps", "gauge", &rate},
	} {
		if family.values.Len() != 0 {
			fmt.Fprintf(&out, "# TYPE gpu_topology_ib_%s %s\n%s", family.name, family.kind, family.values.String())
		}
	}
	return out.String()
}
