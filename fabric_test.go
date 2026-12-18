package main

import (
	"cmp"
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

const placementNode = `{
	"metadata":{"name":"worker-a","labels":{
		"node.kubernetes.io/instance-type":"Example_GPU",
		"kubernetes.io/os":"linux",
		"kubernetes.io/hostname":"host-a",
		"feature.node.kubernetes.io/ib-validated-domain":"blue",
		"ib/torset":"leaf-a"
	}},
	"spec":{},
	"status":{"conditions":[{"type":"MemoryPressure","status":"False"},{"type":"Ready","status":"True"}]}
}`

func placementSnapshot(nodes ...string) string {
	return `{"apiVersion":"v1","kind":"NodeList","items":[` + strings.Join(nodes, ",") + `]}`
}

const testPlacementDomain = "feature.node.kubernetes.io/ib-validated-domain"

func TestPlacementManifest(t *testing.T) {
	var out strings.Builder
	err := renderPlacement(strings.NewReader(placementSnapshot(placementNode)), &out, "Example_GPU", "trial", "blue", testPlacementDomain, "ib/torset")
	if err != nil {
		t.Fatal(err)
	}
	const expected = `{"apiVersion":"v1","kind":"List","items":[
		{"apiVersion":"kueue.x-k8s.io/v1beta2","kind":"Topology","metadata":{"name":"trial"},
		 "spec":{"levels":[{"nodeLabel":"feature.node.kubernetes.io/ib-validated-domain"},
		                   {"nodeLabel":"ib/torset"},{"nodeLabel":"kubernetes.io/hostname"}]}},
		{"apiVersion":"kueue.x-k8s.io/v1beta2","kind":"ResourceFlavor","metadata":{"name":"trial"},
		 "spec":{"topologyName":"trial","nodeLabels":{"node.kubernetes.io/instance-type":"Example_GPU",
		         "kubernetes.io/os":"linux","feature.node.kubernetes.io/ib-validated-domain":"blue"}}}
	]}`
	var got, want any
	if err := json.Unmarshal([]byte(out.String()), &got); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(expected), &want); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("unexpected placement: %s", out.String())
	}
}

func TestPlacementRequiresEligibleNode(t *testing.T) {
	for _, tc := range []struct{ name, from, to string }{
		{"missing domain", testPlacementDomain, "ib/other"},
		{"other domain", "blue", "blue2"},
		{"different SKU case", "Example_GPU", "example_gpu"},
		{"not Linux", "linux", "windows"},
		{"cordoned", `"spec":{}`, `"spec":{"unschedulable":true}`},
		{"no Ready condition", `"Ready"`, `"DiskPressure"`},
		{"not ready", `"True"`, `"False"`},
		{"unknown readiness", `"True"`, `"Unknown"`},
		{"missing hostname", "kubernetes.io/hostname", "ib/host"},
		{"missing tier", "ib/torset", "ib/tier"},
		{"empty tier", "leaf-a", ""},
		{"unknown tier", "leaf-a", "Unknown"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			node := strings.Replace(placementNode, tc.from, tc.to, 1)
			var out strings.Builder
			err := renderPlacement(strings.NewReader(placementSnapshot(node)), &out, "Example_GPU", "trial", "blue", testPlacementDomain, "ib/torset")
			if err == nil || out.Len() != 0 {
				t.Fatalf("expected failure without output, got %v, %s", err, out.String())
			}
		})
	}
}

func TestPlacementDoesNotGroupUnknownTiers(t *testing.T) {
	other := strings.NewReplacer("worker-a", "worker-b", "host-a", "host-b", "leaf-a", "unknown").Replace(placementNode)
	var out strings.Builder
	err := renderPlacement(strings.NewReader(placementSnapshot(placementNode, other)), &out, "Example_GPU", "trial", "blue", testPlacementDomain, "ib/torset")
	if err == nil || out.Len() != 0 {
		t.Fatalf("selector also matches an unknown tier: %v, %s", err, out.String())
	}
}

func TestPlacementRejectsInvalidOptions(t *testing.T) {
	// A maximal Kubernetes label key is one character too long for Kueue.
	prefix := strings.Repeat(strings.Repeat("a", 63)+".", 3) + strings.Repeat("b", 61)
	for _, tc := range []struct{ name, sku, domain, domainKey, tierKey string }{
		{"", "Example_GPU", "blue", "ib/fabric", ""},
		{"Bad.name", "Example_GPU", "blue", "ib/fabric", ""},
		{strings.Repeat("a", 41), "Example_GPU", "blue", "ib/fabric", ""},
		{"trial", "", "blue", "ib/fabric", ""},
		{"trial", "gpu/1", "blue", "ib/fabric", ""},
		{"trial", "Example_GPU", "", "ib/fabric", ""},
		{"trial", "Example_GPU", "unknown", "ib/fabric", ""},
		{"trial", "Example_GPU", "blue-", "ib/fabric", ""},
		{"trial", "Example_GPU", "blue", "", ""},
		{"trial", "Example_GPU", "blue", "Bad.io/label", ""},
		{"trial", "Example_GPU", "blue", "ib/fabric", "ib//tier"},
		{"trial", "Example_GPU", "blue", "ib/fabric", prefix + "/" + strings.Repeat("c", 63)},
		{"trial", "Example_GPU", "blue", "ib/fabric", "ib/fabric"},
		{"trial", "Example_GPU", "blue", "kubernetes.io/os", ""},
		{"trial", "Example_GPU", "blue", "ib/fabric", "node.kubernetes.io/instance-type"},
		{"trial", "Example_GPU", "blue", "ib/fabric", "kubernetes.io/hostname"},
	} {
		var out strings.Builder
		err := renderPlacement(strings.NewReader(""), &out, tc.sku, tc.name, tc.domain, tc.domainKey, tc.tierKey)
		if err == nil || !strings.Contains(err.Error(), "--") || out.Len() != 0 {
			t.Errorf("expected flag error before reading input for %+v, got %v", tc, err)
		}
	}
}

func TestPlacementKubectlList(t *testing.T) {
	for _, tier := range []string{"", "feature.node.kubernetes.io/ib-switch-group", "fabric.topograph.run/tier-0"} {
		t.Run(tier, func(t *testing.T) {
			node := strings.NewReplacer(testPlacementDomain, "ib/fabric", "ib/torset", cmp.Or(tier, "other"),
				`"metadata":`, `"apiVersion":"v1","kind":"Node","metadata":`).Replace(placementNode)
			other := strings.NewReplacer("worker-a", "worker-b", "host-a", "host-b", "blue", "green", "leaf-a", "unknown").Replace(node)
			input := strings.Replace(placementSnapshot(other, node), "NodeList", "List", 1)
			var out strings.Builder
			if err := renderPlacement(strings.NewReader(input), &out, "Example_GPU", strings.Repeat("a", 40), "blue", "ib/fabric", tier); err != nil {
				t.Fatal(err)
			}
			levels := 2
			if tier != "" {
				levels++
				if !strings.Contains(out.String(), `"nodeLabel":"`+tier+`"`) {
					t.Fatalf("missing requested tier: %s", out.String())
				}
			}
			if strings.Count(out.String(), `"nodeLabel"`) != levels || !strings.Contains(out.String(), `"ib/fabric":"blue"`) {
				t.Fatalf("unexpected levels or scope: %s", out.String())
			}
		})
	}
}

func TestPlacementRejectsInvalidSnapshot(t *testing.T) {
	valid := placementSnapshot(placementNode)
	for _, input := range []string{
		"", "{", placementSnapshot(), valid + "{}", valid + " garbage",
		strings.Replace(valid, "v1", "v2", 1),
		strings.Replace(valid, "NodeList", "PodList", 1),
		strings.Replace(valid, `"metadata":`, `"kind":"Pod","metadata":`, 1),
		strings.Replace(valid, `"items":`, `"metadata":{"continue":"next"},"items":`, 1),
	} {
		var out strings.Builder
		err := renderPlacement(strings.NewReader(input), &out, "Example_GPU", "trial", "blue", testPlacementDomain, "")
		if err == nil || out.Len() != 0 {
			t.Errorf("expected rejection without output for %q", input)
		}
	}
}
