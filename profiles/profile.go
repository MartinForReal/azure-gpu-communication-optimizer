// Package profiles reads the pinned Azure topology catalog shared by the
// runtime agent, claim renderer and driver adapters.
package profiles

import (
	"crypto/sha256"
	"embed"
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"strings"

	"github.com/MartinForReal/azure-gpu-communication-optimizer/chart"
)

//go:embed *.xml
var data embed.FS

type profile struct {
	SKUs   []string
	SHA256 string
}

type pci struct {
	Bus      string `xml:"busid,attr"`
	Class    string `xml:"class,attr"`
	Children []pci  `xml:"pci"`
}

type Profile struct {
	SKU            string `json:"-"`
	Family, Digest string
	XML            []byte
	GPUs, NICs     []string
	Pairs          map[string]string
	Candidates     map[string][]string `json:"-"` // report only: includes ambiguous bridges
	NUMA           map[string]int      `json:"-"`
	Groups         map[string]string   `json:"-"` // XML bridge membership, not a host PCI root
}

func Lookup(sku string) (*Profile, error) {
	raw := []byte(chart.Catalog())
	var catalog map[string]profile
	if err := json.Unmarshal(raw, &catalog); err != nil {
		return nil, err
	}
	for name, p := range catalog {
		for _, candidate := range p.SKUs {
			if !strings.EqualFold(candidate, sku) {
				continue
			}
			b, err := data.ReadFile(name + "-topo.xml")
			if err != nil {
				return nil, err
			}
			if fmt.Sprintf("%x", sha256.Sum256(b)) != p.SHA256 {
				return nil, errors.New("invalid topology digest")
			}
			var doc struct {
				CPUs []struct {
					NUMA    int   `xml:"numaid,attr"`
					Bridges []pci `xml:"pci"`
				} `xml:"cpu"`
			}
			if err := xml.Unmarshal(b, &doc); err != nil {
				return nil, err
			}
			t := &Profile{Family: name, Digest: p.SHA256, XML: b, Pairs: make(map[string]string), Candidates: make(map[string][]string)}
			t.NUMA = make(map[string]int)
			t.SKU = candidate
			t.Groups = make(map[string]string)
			bridgeIndex := 0
			for _, cpu := range doc.CPUs {
				for _, bridge := range cpu.Bridges {
					bridgeIndex++
					group := fmt.Sprintf("%s-%02d", name, bridgeIndex)
					var gpus, nics []string
					for _, dev := range bridge.Children {
						t.Groups[dev.Bus] = group
						t.NUMA[dev.Bus] = cpu.NUMA
						switch dev.Class {
						case "0x030200":
							gpus = append(gpus, dev.Bus)
						case "0x020700":
							nics = append(nics, dev.Bus)
						}
					}
					t.GPUs = append(t.GPUs, gpus...)
					t.NICs = append(t.NICs, nics...)
					for _, gpu := range gpus {
						t.Candidates[gpu] = nics
					}
					// No ordinal matching: NDv4 shares bridges between two pairs.
					if len(gpus) == 1 && len(nics) == 1 {
						t.Pairs[gpus[0]] = nics[0]
					}
				}
			}
			if len(t.GPUs) != 8 || len(t.NICs) != 8 {
				return nil, errors.New("unexpected topology shape")
			}
			return t, nil
		}
	}
	return nil, errors.New("unsupported VM SKU")
}
