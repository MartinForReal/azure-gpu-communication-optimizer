package main

import (
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"regexp"
	"slices"
	"strings"
	"time"
)

// One small candidate group per replay. A path name describes a test, not
// a physical rail. Its endpoints are supplied, never inferred from ordinals.
type evidence struct {
	PreviewDomain string                       `json:"previewDomain,omitempty"`
	Nodes         []nodeCapture                `json:"nodes"`
	Paths         map[string]map[string]string `json:"paths"` // path -> node UID -> port GUID
	Tests         []peerTest                   `json:"tests"`
}

type peerTest struct {
	From     string    `json:"from"`
	To       string    `json:"to"`
	FromGUID string    `json:"fromGUID"`
	ToGUID   string    `json:"toGUID"`
	At       time.Time `json:"at"`
	Passed   bool      `json:"passed"`
}

type groupReport struct {
	Preview  []map[string]any             `json:"nfdPreview,omitempty"`
	AsOf     time.Time                    `json:"asOf"`
	Nodes    []nodeReport                 `json:"nodes"`
	Paths    map[string]map[string]string `json:"paths"`
	Complete bool                         `json:"evidenceComplete"`
	Passed   int                          `json:"passedDirections"`
	Required int                          `json:"requiredDirections"`
	Issues   []string                     `json:"issues"`
}

var dnsLabel = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`)

// A preview is nested in a diagnostic report. Never submit it, even for
// current data: NFD labels alone cannot enforce expiry or UID preconditions.
func preview(n nodeCapture, domain string) map[string]any {
	return map[string]any{
		"apiVersion": "nfd.k8s-sigs.io/v1alpha1", "kind": "NodeFeature",
		"metadata": map[string]any{"name": "ib-validation-" + n.Name, "namespace": "ib-topology",
			"labels": map[string]string{"nfd.node.kubernetes.io/node-name": n.Name}},
		"spec": map[string]any{"labels": map[string]string{"feature.node.kubernetes.io/ib-validated-domain": domain}},
	}
}

func evaluate(e evidence, at time.Time, maxAge time.Duration) (groupReport, error) {
	r := groupReport{AsOf: at, Paths: e.Paths, Issues: []string{}}
	if len(e.Nodes) < 1 || len(e.Nodes) > 32 || len(e.Paths) > 16 || maxAge <= 0 {
		return r, fmt.Errorf("expected 1..32 nodes, at most 16 paths and positive max-age")
	}
	byUID := map[string]nodeReport{}
	if e.PreviewDomain != "" && !dnsLabel.MatchString(e.PreviewDomain) {
		return r, fmt.Errorf("previewDomain must be a DNS label")
	}
	names := map[string]bool{}
	for _, n := range e.Nodes {
		if e.PreviewDomain != "" && !dnsLabel.MatchString(n.Name) {
			return r, fmt.Errorf("preview requires a short DNS node name")
		}
		if n.Name != "" && names[n.Name] {
			return r, fmt.Errorf("duplicate node name %q", n.Name)
		}
		names[n.Name] = true
		if strings.TrimSpace(n.UID) == "" || len(n.UID) > 128 || n.ObservedAt.IsZero() {
			return r, fmt.Errorf("each node needs uid (1..128 bytes) and observedAt")
		}
		if _, ok := byUID[n.UID]; ok {
			return r, fmt.Errorf("duplicate node UID %q", n.UID)
		}
		nr, err := inspect(n)
		if err != nil {
			return r, err
		}
		if n.ObservedAt.After(at) || at.Sub(n.ObservedAt) >= maxAge {
			nr.Issues = append(nr.Issues, "stale or future inventory")
		}
		if len(nr.Issues) > 0 {
			r.Issues = append(r.Issues, "check inventory for "+n.UID)
		}
		r.Nodes = append(r.Nodes, nr)
		byUID[n.UID] = nr
	}
	if len(e.Nodes) < 2 || len(e.Paths) == 0 {
		r.Issues = append(r.Issues, "connectivity not evaluated: need peers and explicit paths")
	}
	type direction struct{ from, to, sourceGUID, destGUID string }
	results := map[direction]peerTest{}
	for _, test := range e.Tests {
		d := direction{test.From, test.To, test.FromGUID, test.ToGUID}
		if _, ok := results[d]; ok {
			return r, fmt.Errorf("duplicate test direction; use one run per report")
		}
		results[d] = test
	}
	used := map[string]bool{}
	for _, name := range slices.Sorted(maps.Keys(e.Paths)) {
		ports := e.Paths[name]
		if strings.TrimSpace(name) == "" || len(name) > 128 || len(ports) != len(e.Nodes) {
			return r, fmt.Errorf("each named path must map every node UID to one GUID")
		}
		ready := map[string]bool{}
		for _, n := range e.Nodes {
			id := ports[n.UID]
			if byUID[n.UID].Active[id] == "" || used[id] {
				r.Issues = append(r.Issues, fmt.Sprintf("%s: %s needs a distinct active IB port", name, n.UID))
			} else {
				ready[n.UID] = true
			}
			used[id] = true
		}
		for _, from := range e.Nodes {
			for _, to := range e.Nodes {
				if from.UID == to.UID {
					continue
				}
				r.Required++
				d := direction{from.UID, to.UID, ports[from.UID], ports[to.UID]}
				test, ok := results[d]
				delete(results, d)
				reason := ""
				switch {
				case !ready[from.UID] || !ready[to.UID]:
					reason = "unusable endpoint"
				case !ok:
					reason = "missing"
				case test.At.Before(from.ObservedAt) || test.At.Before(to.ObservedAt) || test.At.After(at) || at.Sub(test.At) >= maxAge:
					reason = "stale or outside snapshot window"
				case !test.Passed:
					reason = "failed"
				default:
					r.Passed++
					continue
				}
				r.Issues = append(r.Issues, fmt.Sprintf("%s: %s -> %s: %s", name, from.UID, to.UID, reason))
			}
		}
	}
	if len(results) != 0 {
		r.Issues = append(r.Issues, "unmatched test UID or port GUID")
	}
	r.Complete = len(r.Issues) == 0 && r.Required > 0 && r.Passed == r.Required
	if r.Complete && e.PreviewDomain != "" {
		for _, n := range e.Nodes {
			r.Preview = append(r.Preview, preview(n, e.PreviewDomain))
		}
	}
	return r, nil
}

func replay(in io.Reader, out io.Writer, asOf time.Time, maxAge time.Duration) error {
	limit := &io.LimitedReader{R: in, N: 8<<20 + 1}
	decoder := json.NewDecoder(limit)
	decoder.DisallowUnknownFields()
	var input evidence
	if err := decoder.Decode(&input); err != nil {
		return fmt.Errorf("read topology evidence: %w", err)
	}
	if decoder.Decode(new(any)) != io.EOF || limit.N == 0 {
		return fmt.Errorf("expected a single evidence document up to 8 MiB")
	}
	r, err := evaluate(input, asOf, maxAge)
	if err != nil {
		return err
	}
	return json.NewEncoder(out).Encode(r)
}
