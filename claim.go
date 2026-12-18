package main

import (
	"encoding/json"
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

type claimOptions struct {
	Mode, Name, SKU, Groups  string
	GPUClass, NICClass       string
	GPUKey, NICKey, GroupKey string
	Pairs                    int
	DRANETProfile            bool
}

// Accept only qualified attribute names. Quote even validated names when
// embedding them into CEL; a flag must never become part of the program.
var attributeID = regexp.MustCompile(`^[a-zA-Z_][a-zA-Z0-9_]{0,31}$`)

func validSubdomain(value string) bool {
	if len(value) > 253 {
		return false
	}
	for _, part := range strings.Split(value, ".") {
		if !dnsLabel.MatchString(part) {
			return false
		}
	}
	return true
}

func attributeCEL(key string) (guard, value string, err error) {
	domain, attr, ok := strings.Cut(key, "/")
	if !ok || len(domain) > 63 || !validSubdomain(domain) || !attributeID.MatchString(attr) {
		return "", "", fmt.Errorf("invalid qualified attribute %q", key)
	}
	ns := "device.attributes[" + strconv.Quote(domain) + "]"
	return strconv.Quote(attr) + " in " + ns, ns + "[" + strconv.Quote(attr) + "]", nil
}

type deviceRequest struct {
	Name    string       `json:"name"`
	Exactly exactRequest `json:"exactly"`
}
type exactRequest struct {
	Class     string                         `json:"deviceClassName"`
	Count     int                            `json:"count"`
	Selectors []map[string]map[string]string `json:"selectors"`
	Derived   []map[string]string            `json:"derivedAttributes,omitempty"`
}
type deviceConstraint struct {
	Requests []string `json:"requests"`
	Match    string   `json:"matchAttribute"`
}
type deviceClaim struct {
	Requests    []deviceRequest    `json:"requests"`
	Constraints []deviceConstraint `json:"constraints,omitempty"`
	Config      []map[string]any   `json:"config,omitempty"`
}

const derivedGroup = "derived/agcoGroup"
const dranetProfile = "agco-observe"

// In flexible modes the selector narrows the candidate set before the
// derived expression runs. Missing or unknown PCI attributes never match.
func (o claimOptions) request(name, class, key, group string, addresses map[string]string) (deviceRequest, error) {
	guard, value, err := attributeCEL(key)
	if err != nil {
		return deviceRequest{}, err
	}
	req := exactRequest{Class: class, Count: 1}
	expr := guard + " && " + value + " == " + strconv.Quote(addresses[group])
	if o.Mode != "exact" {
		byPCI := make(map[string]string, len(addresses))
		for id, addr := range addresses {
			byPCI[addr] = id
		}
		raw, err := json.Marshal(byPCI)
		if err != nil {
			return deviceRequest{}, err
		}
		table := string(raw)
		expr = guard + " && " + value + " in " + table
		mapped := table + "[" + value + "]"
		if o.Mode == "derived" {
			// If the apiserver prunes the alpha field, a driver-published
			// namesake must not silently satisfy the constraint instead.
			expr += ` && !("agcoGroup" in device.attributes["derived"])`
			req.Derived = []map[string]string{{"name": derivedGroup, "expression": mapped}}
		} else {
			present, attr, err := attributeCEL(o.GroupKey)
			if err != nil {
				return deviceRequest{}, err
			}
			// A stale or mislabeled device must not join a different group.
			expr += " && " + present + " && " + attr + " == " + mapped
		}
	}
	req.Selectors = []map[string]map[string]string{{"cel": {"expression": expr}}}
	return deviceRequest{name, req}, nil
}

func (o claimOptions) template() (map[string]any, error) {
	if !dnsLabel.MatchString(o.Name) || len(o.Name) > 40 {
		return nil, fmt.Errorf("name must be a DNS label up to 40 characters")
	}
	if !validSubdomain(o.GPUClass) || !validSubdomain(o.NICClass) || o.GPUClass == o.NICClass {
		return nil, fmt.Errorf("provide distinct --gpu-class and --nic-class from the target cluster")
	}
	t, err := lookup(o.SKU)
	if err != nil {
		return nil, err
	}
	// Shared bridges express a set, not a pair. Do not silently assign by
	// GPU index or order when the profile does not imply a unique pair.
	if o.SKU != t.SKU {
		return nil, fmt.Errorf("use the canonical SKU spelling in the profile catalog")
	}
	if len(t.Pairs) != len(t.GPUs) {
		return nil, fmt.Errorf("%s does not identify unique GPU-NIC pairs", t.Family)
	}
	gpu, nic := map[string]string{}, map[string]string{}
	for g, n := range t.Pairs {
		gpu[t.Groups[g]] = g
		nic[t.Groups[n]] = n
	}
	var groups []string
	constraintKey := ""
	switch o.Mode {
	case "exact":
		if o.Pairs != 0 || o.GroupKey != "" {
			return nil, fmt.Errorf("exact needs --groups only, not --pairs or --locality-attribute")
		}
		seen := map[string]bool{}
		for _, raw := range strings.Split(o.Groups, ",") {
			id := strings.TrimSpace(raw)
			if gpu[id] == "" || seen[id] {
				return nil, fmt.Errorf("unknown or duplicate group %q for %s", id, t.Family)
			}
			seen[id] = true
			groups = append(groups, id)
		}
	case "attribute", "derived":
		if o.Groups != "" || o.Pairs < 1 || o.Pairs > len(gpu) {
			return nil, fmt.Errorf("flexible claims require --pairs 1..%d and no --groups", len(gpu))
		}
		if o.Mode == "attribute" {
			if o.GroupKey == "" || o.GroupKey == o.GPUKey || o.GroupKey == o.NICKey || strings.HasPrefix(o.GroupKey, "resource.kubernetes.io/") || strings.HasPrefix(o.GroupKey, "derived/") {
				return nil, fmt.Errorf("attribute mode needs a dedicated --locality-attribute published by both drivers")
			}
			constraintKey = o.GroupKey
		} else {
			if o.GroupKey != "" {
				return nil, fmt.Errorf("derived mode computes its own locality attribute")
			}
			constraintKey = derivedGroup
		}
		groups = make([]string, o.Pairs)
	default:
		return nil, fmt.Errorf("invalid --claim mode %q", o.Mode)
	}
	devices := deviceClaim{}
	for i, group := range groups {
		g, err := o.request(fmt.Sprintf("gpu-%d", i), o.GPUClass, o.GPUKey, group, gpu)
		if err != nil {
			return nil, err
		}
		n, err := o.request(fmt.Sprintf("nic-%d", i), o.NICClass, o.NICKey, group, nic)
		if err != nil {
			return nil, err
		}
		devices.Requests = append(devices.Requests, g, n)
		if constraintKey != "" {
			devices.Constraints = append(devices.Constraints, deviceConstraint{[]string{g.Name, n.Name}, constraintKey})
		}
	}
	if o.DRANETProfile {
		var names []string
		for _, req := range devices.Requests {
			if strings.HasPrefix(req.Name, "nic-") {
				names = append(names, req.Name)
			}
		}
		devices.Config = []map[string]any{{"requests": names, "opaque": map[string]any{
			"driver": "dra.net", "parameters": map[string]string{"profile": dranetProfile},
		}}}
	}
	return map[string]any{"apiVersion": "resource.k8s.io/v1", "kind": "ResourceClaimTemplate",
		"metadata": map[string]any{"name": o.Name, "annotations": map[string]string{"gpu-topology.aks.azure.com/profile-sha256": t.Digest, "gpu-topology.aks.azure.com/sku": o.SKU}},
		"spec":     map[string]any{"spec": map[string]any{"devices": devices}},
	}, nil
}
