//go:build linux

// agco-access checks one rank in the worker, not in a node agent or init container.
// It never sets training options, contacts a peer or launches the workload.
package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Private input: canonical JSON from check-pod-groups.py --access-file.
type pair struct {
	Adapter string `json:"adapter"`
	GPU     string `json:"gpuPCI"`
	UUID    string `json:"gpuUUID"`
	GUID    string `json:"guid"`
	NIC     string `json:"nicPCI"`
	Port    int    `json:"port"`
}

type grant struct {
	Expires      int64  `json:"expiresMs"`
	Instance     string `json:"instance"`
	Issued       int64  `json:"issuedMs"`
	Pairs        []pair `json:"pairs"`
	PodUID       string `json:"podUID"`
	Profile      string `json:"profileSHA256"`
	Registration string `json:"registration,omitempty"`
	Version      int    `json:"version"`
	Workload     string `json:"workload"`
}

var (
	id      = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$`)
	bdf     = regexp.MustCompile(`^[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]$`)
	uuid    = regexp.MustCompile(`^GPU-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`)
	guid    = regexp.MustCompile(`^[0-9a-f]{16}$`)
	adapter = regexp.MustCompile(`^[a-zA-Z][a-zA-Z0-9_.-]{0,14}$`)
	profile = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

func registrationMethod(s string) bool { return s == "dmabuf" || s == "cuda-pointer" }

func (g grant) valid() bool {
	basic := g.Version == 1 && g.Registration == ""
	registration := g.Version == 2 && registrationMethod(g.Registration)
	if (!basic && !registration) || len(g.Pairs) == 0 || len(g.Pairs) > 8 || !profile.MatchString(g.Profile) {
		return false
	}
	for _, target := range []string{g.Workload, g.Instance, g.PodUID} {
		if !id.MatchString(target) {
			return false
		}
		switch strings.ToLower(target) {
		case "unknown", "null", "none":
			return false
		}
	}
	seen := make(map[string]bool)
	for _, p := range g.Pairs {
		if !bdf.MatchString(p.GPU) || !bdf.MatchString(p.NIC) || !adapter.MatchString(p.Adapter) || p.Port != 1 ||
			!uuid.MatchString(p.UUID) || p.UUID == "GPU-00000000-0000-0000-0000-000000000000" ||
			!guid.MatchString(p.GUID) || p.GUID == "0000000000000000" {
			return false
		}
		for _, key := range []string{p.GPU, p.NIC, p.UUID, p.GUID, p.Adapter} {
			if seen[key] {
				return false
			}
			seen[key] = true
		}
	}
	return true
}

func readRegular(path string, limit int64) ([]byte, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil || !st.Mode().IsRegular() || st.Size() > limit {
		return nil, errors.New("expected a small regular file")
	}
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if int64(len(data)) > limit {
		return nil, errors.New("oversized file")
	}
	return data, err
}

func topologyFile(digest string) string {
	path, explicit := os.LookupEnv("NCCL_TOPO_FILE")
	if !explicit {
		path = "/var/run/nvidia-topologyd/virtualTopology.xml"
	}
	data, err := readRegular(path, 1<<20)
	if errors.Is(err, os.ErrNotExist) && !explicit {
		return "absent"
	}
	if err != nil {
		return "unreadable"
	}
	if fmt.Sprintf("%x", sha256.Sum256(data)) != digest {
		return "different"
	}
	return "matches_grant"
}

// The child protocol is a bounded success record and static error codes.
// Never relay provider diagnostics, identifiers or a driver environment dump.
type failure struct{ status, reason string }

const cleanupExit = 22

var probeErrors = map[int]failure{
	10:          {"unknown", "invalid_probe_request"},
	11:          {"unknown", "cuda_unavailable"},
	12:          {"mismatch", "gpu_count"},
	13:          {"mismatch", "gpu_identity"},
	14:          {"unknown", "cuda_access_failed"},
	15:          {"unknown", "verbs_unavailable"},
	16:          {"unknown", "adapter_not_visible"},
	17:          {"denied", "verbs_permission"},
	18:          {"unknown", "verbs_query_failed"},
	19:          {"ineligible", "not_active_ib"},
	20:          {"mismatch", "port_identity"},
	21:          {"unknown", "nic_pci_unverified"},
	cleanupExit: {"unknown", "cleanup_failed"},
	23:          {"unknown", "port_identity_unverified"},
	24:          {"mismatch", "nic_pci"},
	25:          {"unknown", "protection_domain_failed"},
	26:          {"unknown", "memory_registration_failed"},
	27:          {"unknown", "sync_memops_failed"},
	28:          {"unknown", "dmabuf_unavailable"},
	29:          {"unknown", "dmabuf_export_failed"},
	30:          {"unknown", "unverified_cleanup_policy"},
}

// Do not embed bytes.Buffer: its promoted ReadFrom would bypass Write's cap.
type reply struct {
	data  bytes.Buffer
	limit int
}

func (r *reply) Write(b []byte) (int, error) {
	if len(b) > r.limit-r.data.Len() {
		return 0, io.ErrShortWrite
	}
	return r.data.Write(b)
}

// The order-only reply contains one single-digit CUDA ordinal per granted
// pair, in intended local rank order. Never accept a prefix or partial map.
const orderPrefix = "agco-order-v1 "

func decodeOrder(data string, count int) []int {
	values, ok := strings.CutPrefix(data, orderPrefix)
	if !ok || len(values) != count+1 || values[count] != '\n' {
		return nil
	}
	order := make([]int, count)
	var used [8]bool
	for i := range order {
		ordinal := int(values[i]) - '0'
		if ordinal < 0 || ordinal >= count || used[ordinal] {
			return nil
		}
		used[ordinal] = true
		order[i] = ordinal
	}
	return order
}

func probe(g grant, ordinal int, orderOnly bool) ([]int, failure) {
	unavailable := failure{"unknown", "probe_unavailable"}
	self, err := os.Executable()
	if err != nil {
		return nil, unavailable
	}
	var input strings.Builder
	for i, p := range g.Pairs {
		if orderOnly || i == ordinal {
			fmt.Fprintf(&input, "%d %d %s %s %s %s %d %s\n", len(g.Pairs), i, p.GPU, p.UUID, p.NIC, p.Adapter, p.Port, p.GUID)
		}
	}
	deadline := time.Now().Add(20 * time.Second)
	if end := time.UnixMilli(g.Expires); end.Before(deadline) {
		deadline = end
	}
	ctx, cancel := context.WithDeadline(context.Background(), deadline)
	defer cancel()
	want := "agco-access-v1 ok\n"
	var args []string
	if g.Registration != "" {
		args = []string{"--registration", g.Registration}
		want = "agco-mr-v1 " + g.Registration + " ok\n"
	}
	output := reply{limit: len(want)}
	if orderOnly {
		args = []string{"--cuda-order"}
		output.limit = len(orderPrefix) + len(g.Pairs) + 1
	}
	cmd := exec.CommandContext(ctx, filepath.Join(filepath.Dir(self), "agco-access-probe"), args...)
	cmd.Stdin = strings.NewReader(input.String())
	cmd.Stdout = &output
	cmd.WaitDelay = time.Second
	err = cmd.Run()
	var exit *exec.ExitError
	timedOut := ctx.Err() != nil
	// If the child explicitly reported incomplete teardown, preserve it
	// even when the deadline elapsed while waiting for its output.
	if errors.As(err, &exit) && (!timedOut || (g.Registration != "" && exit.ExitCode() == cleanupExit)) {
		if reason, ok := probeErrors[exit.ExitCode()]; ok {
			return nil, reason
		}
	}
	if timedOut {
		return nil, failure{"unknown", "probe_timeout"}
	}
	if err != nil {
		return nil, unavailable
	}
	if orderOnly {
		order := decodeOrder(output.data.String(), len(g.Pairs))
		if order == nil {
			return nil, unavailable
		}
		return order, failure{}
	}
	if output.data.String() != want {
		return nil, unavailable
	}
	return nil, failure{}
}

func fail(reason string) int {
	fmt.Printf("{\"status\":\"unknown\",\"reason\":%q}\n", reason)
	return 1
}

func (g grant) targetsWorker(dir string) bool {
	// Remote MPI ranks may not inherit the container's environment. Use
	// the same independent per-worker files as the benchmark if requested.
	matches := func(variable, file, expected string) bool {
		value, present := os.LookupEnv(variable)
		if present && value != expected {
			return false
		}
		if dir == "" {
			return present
		}
		data, err := readRegular(filepath.Join(dir, file), 129) // 128-byte ID and optional LF
		return err == nil && strings.TrimSuffix(string(data), "\n") == expected
	}
	return matches("AGCO_TRIAL_WORKLOAD", "workload", g.Workload) &&
		matches("AGCO_TRIAL_INSTANCE", "instance", g.Instance) &&
		matches("AGCO_TRIAL_POD_UID", "podUID", g.PodUID)
}

// One shared CUDA view per Pod. A launcher-local rank predicts which ordinal
// the application should bind; the application's actual choice still needs logs.
func localRank(size int) int {
	ordinal := -1
	for _, keys := range [][2]string{{"OMPI_COMM_WORLD_LOCAL_RANK", "OMPI_COMM_WORLD_LOCAL_SIZE"}, {"LOCAL_RANK", "LOCAL_WORLD_SIZE"}} {
		rank, haveRank := os.LookupEnv(keys[0])
		count, haveSize := os.LookupEnv(keys[1])
		if !haveRank && !haveSize {
			continue
		}
		i, err := strconv.Atoi(rank)
		if err != nil || i < 0 || i >= size || rank != strconv.Itoa(i) || count != strconv.Itoa(size) || (ordinal >= 0 && i != ordinal) {
			return -1
		}
		ordinal = i
	}
	return ordinal
}

func run(args []string) int {
	if len(args) == 1 && args[0] == "--version" {
		fmt.Println("agco-access v1")
		return 0
	}
	var identityDir, method string
	orderOnly := len(args) >= 3 && args[len(args)-1] == "--cuda-order"
	if orderOnly {
		args = args[:len(args)-1]
	} else if n := len(args); n >= 4 && args[n-2] == "--registration" && registrationMethod(args[n-1]) {
		method = args[n-1]
		args = args[:n-2]
	}
	if len(args) == 4 && args[2] == "--identity-dir" && args[3] != "" {
		identityDir = args[3]
		args = args[:2]
	}
	if len(args) != 2 || args[0] != "--grant" {
		fmt.Fprintln(os.Stderr, "usage: agco-access --grant FILE [--identity-dir DIR] [--cuda-order | --registration dmabuf|cuda-pointer] | --version")
		return 2
	}
	var g grant
	data, err := readRegular(args[1], 16<<10)
	if err != nil || json.Unmarshal(data, &g) != nil || !g.valid() {
		return fail("invalid_grant")
	}
	// Re-encoding rejects duplicates, alternate spellings and surplus fields.
	canonical, err := json.Marshal(g)
	if err != nil || !bytes.Equal(data, canonical) {
		return fail("invalid_grant")
	}
	if !g.targetsWorker(identityDir) {
		return fail("wrong_target")
	}
	if method != g.Registration {
		return fail("registration_not_authorized")
	}
	now := time.Now().UnixMilli()
	if g.Issued > now || g.Expires <= now || g.Issued < now-180000 || g.Expires-g.Issued > 180000 {
		return fail("invalid_window")
	}
	ordinal := localRank(len(g.Pairs))
	// A benchmark override invalidates a predicted binding, not a query
	// about the full CUDA view. Never use an order report as an access pass.
	_, overridden := os.LookupEnv("NCCL_TESTS_DEVICE")
	if ordinal < 0 || (overridden && !orderOnly) {
		return fail("invalid_rank")
	}
	order, outcome := probe(g, ordinal, orderOnly)
	if outcome.status != "" {
		// A v2 timeout can interrupt registration or release. Do not mask
		// that risk as an expired input. Preserve v1 expiry precedence.
		if method == "" && time.Now().UnixMilli() >= g.Expires {
			return fail("invalid_window")
		}
		fmt.Printf("{\"status\":%q,\"reason\":%q}\n", outcome.status, outcome.reason)
		return 1
	}
	if orderOnly {
		if time.Now().UnixMilli() >= g.Expires {
			return fail("invalid_window")
		}
		encoded, _ := json.Marshal(order)
		fmt.Printf("{\"status\":\"candidate\",\"scope\":\"visible_gpu_order\",\"localRank\":%d,\"cudaOrdinals\":%s}\n", ordinal, encoded)
		return 0
	}
	topologyStatus := topologyFile(g.Profile)
	if time.Now().UnixMilli() >= g.Expires {
		return fail("invalid_window")
	}
	if method != "" {
		fmt.Printf("{\"status\":\"registered\",\"scope\":\"local_memory_region\",\"method\":%q,\"localRank\":%d,\"topologyFile\":%q}\n", method, ordinal, topologyStatus)
	} else {
		fmt.Printf("{\"status\":\"accessible\",\"scope\":\"local_devices\",\"localRank\":%d,\"topologyFile\":%q}\n", ordinal, topologyStatus)
	}
	return 0
}

func main() { os.Exit(run(os.Args[1:])) }
