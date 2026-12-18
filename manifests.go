package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"strings"
)

// Manifest generation is deliberately separate from serveNRI. No kubeconfig,
// API client, IMDS lookup, host inspection, or mutation is required here.
type manifests struct {
	claimOptions
	placement                  bool
	domain, domainKey, tierKey string
	image, queue, policy       string
	workers                    int
}

func manifestFlags(fs *flag.FlagSet) *manifests {
	m := new(manifests)
	fs.StringVar(&m.Name, "name", "agco-ib", "generated resource name (up to 40 characters)")
	fs.StringVar(&m.Mode, "claim", "", "render a DRA ResourceClaimTemplate: exact, attribute or derived (alpha)")
	fs.StringVar(&m.GPUClass, "gpu-class", "", "installed GPU DeviceClass")
	fs.StringVar(&m.NICClass, "nic-class", "", "installed InfiniBand DeviceClass")
	fs.BoolVar(&m.DRANETProfile, "dranet-profile", false, "opt NIC requests into the agco-observe profile on an already configured dra.net driver")
	fs.StringVar(&m.GPUKey, "gpu-pci-attribute", "resource.kubernetes.io/pciBusID", "DRA GPU PCI address attribute")
	fs.StringVar(&m.NICKey, "nic-pci-attribute", "dra.net/pciAddress", "DRA NIC PCI address attribute")
	fs.StringVar(&m.GroupKey, "locality-attribute", "", "driver-published locality key for --claim attribute")
	fs.StringVar(&m.Groups, "groups", "", "comma-separated NDv5 group IDs for --claim exact")
	fs.IntVar(&m.Pairs, "pairs", 0, "number of independently matched pairs for flexible DRA modes")
	fs.BoolVar(&m.placement, "placement", false, "render Kueue topology and flavor from a NodeList on stdin")
	fs.StringVar(&m.domain, "domain", "", "operator-assigned IB domain label value")
	fs.StringVar(&m.domainKey, "domain-key", "ib/fabric", "operator-owned IB domain label key")
	fs.StringVar(&m.tierKey, "tier-key", "", "optional switch tier label from NFD or Topograph")
	fs.StringVar(&m.image, "worker-image", "", "include a sample Job referencing the claim template")
	fs.IntVar(&m.workers, "workers", 1, "number of workers on separate hosts for the sample Job")
	fs.StringVar(&m.queue, "queue", "", "suspend sample Job for admission by this Kueue LocalQueue")
	fs.StringVar(&m.policy, "tier-policy", "preferred", "preferred or required Kueue switch tier for the sample Job")
	return m
}

// Never start the agent if an operator mistypes a rendering command.
func (m *manifests) requested(fs *flag.FlagSet) (bool, error) {
	var selected, claimOnly, jobOnly, domainFlag, tierFlag, policyFlag, other bool
	fs.Visit(func(f *flag.Flag) {
		switch f.Name {
		case "sku":
		case "name", "placement", "claim":
			selected = true
		case "domain", "domain-key":
			domainFlag = true
		case "tier-key":
			tierFlag = true
		case "gpu-class", "nic-class", "gpu-pci-attribute", "nic-pci-attribute", "groups", "pairs", "locality-attribute", "dranet-profile":
			claimOnly = true
		case "tier-policy":
			jobOnly, policyFlag = true, true
		case "worker-image", "workers", "queue":
			jobOnly = true
		default:
			other = true
		}
	})
	if !selected && !claimOnly && !jobOnly && !domainFlag && !tierFlag {
		return false, nil
	}
	if m.placement == (m.Mode != "") || other || fs.NArg() != 0 {
		return true, fmt.Errorf("choose one standalone mode: --claim or --placement")
	}
	if m.placement && (claimOnly || jobOnly) {
		return true, fmt.Errorf("claim and worker flags are not placement options")
	}
	if !m.placement && m.image == "" && (jobOnly || domainFlag || tierFlag) {
		return true, fmt.Errorf("worker and placement flags with --claim require --worker-image")
	}
	if !m.placement && domainFlag && m.domain == "" {
		return true, fmt.Errorf("missing --domain value")
	}
	if policyFlag && m.tierKey == "" {
		return true, fmt.Errorf("--tier-policy requires --tier-key")
	}
	return true, nil
}

func (m *manifests) render(in io.Reader, out io.Writer) error {
	if m.placement {
		t, err := lookup(m.SKU)
		if err != nil {
			return err
		}
		if t.SKU != m.SKU {
			return fmt.Errorf("use canonical --sku spelling")
		}
		return renderPlacement(in, out, m.SKU, m.Name, m.domain, m.domainKey, m.tierKey)
	}
	claim, err := m.template()
	if err != nil {
		return err
	}
	if m.image == "" {
		return json.NewEncoder(out).Encode(claim)
	}
	job, err := m.workerJob()
	if err != nil {
		return err
	}
	return json.NewEncoder(out).Encode(map[string]any{"apiVersion": "v1", "kind": "List", "items": []any{claim, job}})
}

func (m *manifests) workerJob() (map[string]any, error) {
	if m.workers <= 0 || m.workers > 2147483647 || strings.ContainsAny(m.image, " \t\n\r") {
		return nil, fmt.Errorf("invalid worker count or image")
	}
	selectors := map[string]string{placementSKU: m.SKU, placementOS: "linux"}
	if m.domain != "" {
		if !validPlacementLevel(m.domainKey) || m.domainKey == nfdSwitchHint || !knownDomain(m.domain) {
			return nil, fmt.Errorf("invalid fabric domain")
		}
		selectors[m.domainKey] = m.domain
	}
	if m.tierKey != "" && (m.queue == "" || !validPlacementLevel(m.tierKey) || m.tierKey == m.domainKey) {
		return nil, fmt.Errorf("a distinct --tier-key needs --queue")
	}
	if m.policy != "preferred" && m.policy != "required" {
		return nil, fmt.Errorf("unknown --tier-policy")
	}
	if m.tierKey == nfdSwitchHint && m.policy == "required" {
		return nil, fmt.Errorf("the optional NFD switch hint is only a preference")
	}
	metadata := map[string]any{"name": m.Name}
	podMeta := map[string]any{}
	spec := map[string]any{"parallelism": m.workers, "completions": m.workers, "backoffLimit": 0}
	if m.queue != "" {
		if !dnsLabel.MatchString(m.queue) || m.domain == "" {
			return nil, fmt.Errorf("a valid --queue and --domain are required for Kueue")
		}
		metadata["labels"] = map[string]string{"kueue.x-k8s.io/queue-name": m.queue}
		spec["suspend"] = true
		key, policy := m.tierKey, m.policy
		if key == "" {
			key, policy = m.domainKey, "required"
		}
		podMeta["annotations"] = map[string]string{"kueue.x-k8s.io/podset-" + policy + "-topology": key}
	}
	pod := map[string]any{
		"nodeSelector": selectors, "restartPolicy": "Never", "automountServiceAccountToken": false,
		"resourceClaims": []map[string]string{{"name": "pair", "resourceClaimTemplateName": m.Name}},
		"containers":     []any{map[string]any{"name": "worker", "image": m.image, "resources": map[string]any{"claims": []map[string]string{{"name": "pair"}}}}},
	}
	if m.workers > 1 {
		term := map[string]any{"topologyKey": placementHost, "labelSelector": map[string]any{"matchLabels": map[string]string{"batch.kubernetes.io/job-name": m.Name}}}
		pod["affinity"] = map[string]any{"podAntiAffinity": map[string]any{"requiredDuringSchedulingIgnoredDuringExecution": []any{term}}}
	}
	spec["template"] = map[string]any{"metadata": podMeta, "spec": pod}
	return map[string]any{"apiVersion": "batch/v1", "kind": "Job", "metadata": metadata, "spec": spec}, nil
}
