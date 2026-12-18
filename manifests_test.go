package main

import (
	"bytes"
	"encoding/json"
	"flag"
	"strings"
	"testing"
)

func runManifest(in string, args ...string) (string, error) {
	f := flag.NewFlagSet("agco", flag.ContinueOnError)
	m := manifestFlags(f)
	f.StringVar(&m.SKU, "sku", "Standard_ND96isr_H100_v5", "")
	f.Bool("inventory", false, "")
	if err := f.Parse(args); err != nil {
		return "", err
	}
	if ok, err := m.requested(f); err != nil || !ok {
		return "", err
	}
	var buf bytes.Buffer
	err := m.render(strings.NewReader(in), &buf)
	return buf.String(), err
}

func TestDRANETProfileOnlyOnNICRequests(t *testing.T) {
	args := strings.Fields("--claim exact --gpu-class gpu.nvidia.com --nic-class dranet.net --groups ndv5-04,ndv5-01")
	plain, err := runManifest("", args...)
	if err != nil || strings.Contains(plain, `"config"`) {
		t.Fatalf("unexpected default: %v %s", err, plain)
	}
	text, err := runManifest("", append(args, "--dranet-profile")...)
	if err != nil {
		t.Fatal(err)
	}
	var got struct {
		Spec struct {
			Spec struct {
				Devices struct {
					Config []struct {
						Requests []string
						Opaque   struct {
							Driver     string
							Parameters map[string]string
						}
					}
				}
			}
		}
	}
	if err := json.Unmarshal([]byte(text), &got); err != nil {
		t.Fatal(err)
	}
	cfg := got.Spec.Spec.Devices.Config
	if len(cfg) != 1 || strings.Join(cfg[0].Requests, ",") != "nic-0,nic-1" || cfg[0].Opaque.Driver != "dra.net" || len(cfg[0].Opaque.Parameters) != 1 || cfg[0].Opaque.Parameters["profile"] != "agco-observe" {
		t.Fatalf("unexpected DRANET configuration: %+v", cfg)
	}
}

func TestRenderWorker(t *testing.T) {
	args := strings.Fields("--claim exact --gpu-class gpu.nvidia.com --nic-class dranet.net --groups ndv5-04 --name demo --domain blue --worker-image registry.k8s.io/pause:3.10 --workers 2")
	for _, extra := range []string{"", "--queue trial", "--queue trial --tier-key ib/torset", "--queue trial --tier-key ib/torset --tier-policy required"} {
		text, err := runManifest("", append(args, strings.Fields(extra)...)...)
		if err != nil {
			t.Fatal(err)
		}
		var result struct {
			Items []struct {
				Kind     string
				Metadata struct{ Name string }
				Spec     struct {
					Suspend  bool
					Template struct {
						Metadata struct{ Annotations map[string]string }
						Spec     struct {
							NodeSelector   map[string]string
							Affinity       map[string]any
							ResourceClaims []struct{ Name, ResourceClaimTemplateName string }
							Containers     []struct {
								Resources struct{ Claims []struct{ Name string } }
							}
						}
					}
				}
			}
		}
		if err = json.Unmarshal([]byte(text), &result); err != nil || len(result.Items) != 2 || result.Items[0].Kind != "ResourceClaimTemplate" || result.Items[1].Kind != "Job" {
			t.Fatal(err, text)
		}
		job := result.Items[1].Spec
		p := job.Template.Spec
		if p.NodeSelector[placementSKU] != "Standard_ND96isr_H100_v5" || p.NodeSelector["ib/fabric"] != "blue" || p.NodeSelector[placementOS] != "linux" || p.Affinity["podAntiAffinity"] == nil || p.ResourceClaims[0].ResourceClaimTemplateName != result.Items[0].Metadata.Name || p.Containers[0].Resources.Claims[0].Name != p.ResourceClaims[0].Name {
			t.Fatal(text)
		}
		ann := job.Template.Metadata.Annotations
		if extra == "" {
			if job.Suspend || len(ann) != 0 {
				t.Fatal(text)
			}
			continue
		}
		level, policy := "ib/fabric", "required"
		if strings.Contains(extra, "--tier-key") {
			level = "ib/torset"
			if !strings.Contains(extra, "required") {
				policy = "preferred"
			}
		}
		if !job.Suspend || ann["kueue.x-k8s.io/podset-"+policy+"-topology"] != level {
			t.Fatal(text)
		}
	}
}

func TestRendererModeGuards(t *testing.T) {
	base := strings.Fields("--claim exact --groups ndv5-04 --gpu-class gpu.nvidia.com --nic-class dranet.net --worker-image worker --queue trial")
	for _, args := range []string{
		"--domain blue --tier-key " + nfdSwitchHint + " --tier-policy required",
		"--domain blue --domain-key " + nfdSwitchHint,
		"--domain none",
		"--domain blue --tier-key ib/fabric",
		"--domain blue --tier-key ib/torset --tier-policy invalid",
	} {
		if out, err := runManifest("", append(base, strings.Fields(args)...)...); err == nil || out != "" {
			t.Fatalf("unsafe placement accepted: %s", args)
		}
	}
	for _, s := range []string{"--name stray", "--placement --inventory", "--claim exact --placement", "--placement --groups ndv5-04", "--claim exact --queue trial", "--claim exact --inventory", "--placement --domain blue --sku unknown", "--claim derived --pairs 2 --worker-image app --tier-policy required", "--claim exact --gpu-class gpu.nvidia.com --nic-class dranet.net --groups ndv5-04 --worker-image app --tier-key ib/torset"} {
		if out, err := runManifest("", strings.Fields(s)...); err == nil || out != "" {
			t.Fatalf("accepted %s: %s", s, out)
		}
	}
	if out, err := runManifest("", "--inventory"); err != nil || out != "" {
		t.Fatal("intercepted existing command")
	}
	nodes := strings.ReplaceAll(placementSnapshot(placementNode), "Example_GPU", "Standard_ND96isr_H100_v5")
	if out, err := runManifest(nodes, "--placement", "--domain", "blue", "--domain-key", testPlacementDomain); err != nil || !strings.Contains(out, `"kind":"Topology"`) {
		t.Fatal(out, err)
	}
}
