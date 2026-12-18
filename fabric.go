package main

import (
	"encoding/json"
	"fmt"
	"io"
	"regexp"
	"strings"
)

const (
	placementSKU  = "node.kubernetes.io/instance-type"
	placementOS   = "kubernetes.io/os"
	placementHost = "kubernetes.io/hostname"
	nfdSwitchHint = "feature.node.kubernetes.io/ib-switch-group"
)

var (
	placementValue = regexp.MustCompile(`^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$`)
)

// Placement never accepts empty values: a missing label must not match.
func validPlacementLabelValue(value string) bool {
	return placementValue.MatchString(value)
}

func validPlacementLabelKey(key string) bool {
	prefix, name, qualified := strings.Cut(key, "/")
	if !qualified {
		return validPlacementLabelValue(key)
	}
	return validSubdomain(prefix) && validPlacementLabelValue(name)
}

func knownDomain(s string) bool {
	switch strings.ToLower(s) {
	case "unknown", "none", "no-topology", "null", "unset", "unavailable":
		return false
	}
	return validPlacementLabelValue(s)
}

func validPlacementLevel(key string) bool {
	// Kueue v1beta2 caps TopologyLevel.nodeLabel at 316 characters.
	return len(key) <= 316 && validPlacementLabelKey(key) && key != placementSKU && key != placementOS && key != placementHost
}

// Decode only the scheduling fields; a Node may contain unrelated inventory.
type placementNodeInfo struct {
	APIVersion string `json:"apiVersion"`
	Kind       string `json:"kind"`
	Metadata   struct {
		Labels map[string]string `json:"labels"`
	} `json:"metadata"`
	Spec struct {
		Unschedulable bool `json:"unschedulable"`
	} `json:"spec"`
	Status struct {
		Conditions []struct{ Type, Status string } `json:"conditions"`
	} `json:"status"`
}

func (n placementNodeInfo) matches(selectors map[string]string) bool {
	if n.Spec.Unschedulable {
		return false
	}
	for key, value := range selectors {
		if n.Metadata.Labels[key] != value {
			return false
		}
	}
	ready := false
	for _, condition := range n.Status.Conditions {
		if condition.Type == "Ready" {
			if condition.Status != "True" {
				return false
			}
			ready = true
		}
	}
	return ready
}

func checkPlacementNodes(in io.Reader, selectors map[string]string, tierKey string) error {
	var list struct {
		APIVersion string `json:"apiVersion"`
		Kind       string `json:"kind"`
		Metadata   struct {
			Continue string `json:"continue"`
		} `json:"metadata"`
		Items []placementNodeInfo `json:"items"`
	}
	limit := &io.LimitedReader{R: in, N: 64<<20 + 1}
	decoder := json.NewDecoder(limit)
	if err := decoder.Decode(&list); err != nil {
		return fmt.Errorf("read NodeList: %w", err)
	}
	if decoder.Decode(new(json.RawMessage)) != io.EOF || limit.N == 0 {
		return fmt.Errorf("expected one node snapshot up to 64 MiB")
	}
	if list.APIVersion != "v1" || (list.Kind != "NodeList" && list.Kind != "List") || list.Metadata.Continue != "" {
		return fmt.Errorf("expected a complete v1 NodeList or List of Nodes")
	}
	found := false
	for _, node := range list.Items {
		// Typed NodeList responses can omit per-item type metadata.
		if (node.Kind != "" && node.Kind != "Node") || (node.APIVersion != "" && node.APIVersion != "v1") {
			return fmt.Errorf("expected only v1 Nodes in the snapshot")
		}
		if !node.matches(selectors) {
			continue
		}
		// The flavor selects labels, not a list of accepted node names. A
		// placeholder could otherwise become a real shared topology domain.
		for _, key := range []string{tierKey, placementHost} {
			value := node.Metadata.Labels[key]
			if key != "" && !knownDomain(value) {
				return fmt.Errorf("matching node has missing, invalid or unknown %s label", key)
			}
		}
		found = true
	}
	if !found {
		return fmt.Errorf("no eligible Ready, schedulable Linux nodes match the SKU and domain")
	}
	return nil
}

func renderPlacement(in io.Reader, out io.Writer, sku, name, domain, domainKey, tierKey string) error {
	switch {
	case len(name) > 40 || !dnsLabel.MatchString(name):
		return fmt.Errorf("--name must be a DNS label of at most 40 characters")
	case !validPlacementLabelValue(sku):
		return fmt.Errorf("--sku must be a nonempty Kubernetes label value")
	case !knownDomain(domain):
		return fmt.Errorf("--domain must be a known, nonempty Kubernetes label value")
	case !validPlacementLevel(domainKey) || domainKey == nfdSwitchHint:
		return fmt.Errorf("--domain-key must be a valid label key distinct from instance type, OS and hostname")
	case tierKey != "" && (tierKey == domainKey || !validPlacementLevel(tierKey)):
		return fmt.Errorf("--tier-key must be a valid label key distinct from the domain, instance type, OS and hostname")
	}
	selectors := map[string]string{placementSKU: sku, placementOS: "linux", domainKey: domain}
	if err := checkPlacementNodes(in, selectors, tierKey); err != nil {
		return err
	}
	var levels []map[string]string
	for _, key := range []string{domainKey, tierKey, placementHost} {
		if key != "" {
			levels = append(levels, map[string]string{"nodeLabel": key})
		}
	}

	const api = "kueue.x-k8s.io/v1beta2"
	metadata := map[string]string{"name": name}
	return json.NewEncoder(out).Encode(map[string]any{
		"apiVersion": "v1", "kind": "List",
		"items": []map[string]any{
			{"apiVersion": api, "kind": "Topology", "metadata": metadata,
				"spec": map[string]any{"levels": levels}},
			{"apiVersion": api, "kind": "ResourceFlavor", "metadata": metadata,
				"spec": map[string]any{"topologyName": name, "nodeLabels": selectors}},
		},
	})
}
