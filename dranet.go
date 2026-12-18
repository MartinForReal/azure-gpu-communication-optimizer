package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	sdk "github.com/MartinForReal/azure-gpu-communication-optimizer/topology"
)

// DRANET v1.6 ProfileProvider. Only consume the allocation fields we need;
// never log the claim, return network changes, or allocate state on behalf of IPAM.
type profileRequest struct {
	Device struct {
		PCI string `json:"pci_address"`
	} `json:"device"`
	Config struct {
		Profile string `json:"profile"`
	} `json:"config"`
	Claim struct {
		Metadata struct {
			UID string `json:"uid"`
		} `json:"metadata"`
		Status struct {
			Allocation struct {
				Devices struct {
					Results []allocatedDevice `json:"results"`
				} `json:"devices"`
			} `json:"allocation"`
		} `json:"status"`
	} `json:"claim"`
}

type allocatedDevice struct {
	Request, Driver, Pool, Device string
	AdminAccess                   bool
	ShareID                       *string
	ConsumedCapacity              map[string]json.RawMessage
}

type dranetObserver struct {
	pub                        *sdk.Publisher
	matched, mismatch, unknown atomic.Uint64
}

func startDRANET(pub *sdk.Publisher, dir string) (*http.Server, error) {
	ln, err := sdk.ListenDRANET(dir)
	if err != nil {
		return nil, err
	}
	server := &http.Server{
		Handler:     &dranetObserver{pub: pub},
		ReadTimeout: 4 * time.Second, WriteTimeout: 5 * time.Second,
		IdleTimeout: 30 * time.Second, MaxHeaderBytes: 16 << 10,
	}
	go func() {
		if err := server.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Print("DRANET profile listener stopped")
		}
	}()
	return server, nil
}

func (h *dranetObserver) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json")
	var method string
	switch r.URL.Path {
	case "/health", "/metrics":
		method = http.MethodGet
	case "/GetProfileConfig", "/ReleaseProfileConfig":
		method = http.MethodPost
	default:
		http.NotFound(w, r)
		return
	}
	if r.Method != method {
		w.Header().Set("Allow", method)
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	switch r.URL.Path {
	case "/health":
		// This handshake advertises capabilities, not hardware readiness.
		io.WriteString(w, `{"cloudProvider":false,"profileProvider":true}`)
		return
	case "/metrics":
		w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
		const name = "agco_dranet_profile_observations_total"
		fmt.Fprintf(w, "# TYPE %s counter\n", name)
		for _, item := range []struct {
			result string
			value  uint64
		}{{"matched", h.matched.Load()}, {"mismatch", h.mismatch.Load()}, {"unknown", h.unknown.Load()}} {
			fmt.Fprintf(w, "%s{result=%q} %d\n", name, item.result, item.value)
		}
		return
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 2<<20))
	if err != nil {
		var limit *http.MaxBytesError
		if errors.As(err, &limit) {
			w.WriteHeader(http.StatusRequestEntityTooLarge)
		} else {
			w.WriteHeader(http.StatusBadRequest)
		}
		return
	}
	if r.URL.Path == "/ReleaseProfileConfig" {
		var release struct {
			UID string `json:"claim_uid"`
		}
		if json.Unmarshal(body, &release) != nil || release.UID == "" {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		// Stateless and idempotent, even after a restart or inventory withdrawal.
		io.WriteString(w, "{}")
		return
	}
	var req profileRequest
	if json.Unmarshal(body, &req) != nil || req.Claim.Metadata.UID == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if req.Config.Profile != dranetProfile {
		http.Error(w, "unsupported DRANET profile", http.StatusUnprocessableEntity)
		return
	}
	switch h.classify(req) {
	case "matched":
		h.matched.Add(1)
	case "mismatch":
		h.mismatch.Add(1)
	default:
		h.unknown.Add(1)
	}
	io.WriteString(w, "{}")
}

// Resolve this NIC by its guest PCI identity, not by position in the claim.
// AGCO names the associated requests nic-N and gpu-N. N is a pair slot;
// the independently allocated NVIDIA device gpu-M uses Linux minor M.
func (req *profileRequest) allocatedGPU(nic string) string {
	target := "pci-" + strings.NewReplacer(":", "-", ".", "-").Replace(nic)
	requests := map[string]string{}
	used := map[string]bool{}
	slot, pool := "", ""
	for _, dev := range req.Claim.Status.Allocation.Devices.Results {
		if dev.AdminAccess || dev.ShareID != nil || len(dev.ConsumedCapacity) != 0 {
			return ""
		}
		if dev.Pool == "" || pool != "" && pool != dev.Pool || dev.Device == "" || used[dev.Device] || requests[dev.Request] != "" {
			return ""
		}
		pool = dev.Pool
		role, index, ok := strings.Cut(dev.Request, "-")
		if !ok || len(index) != 1 || index[0] < '0' || index[0] > '7' {
			return ""
		}
		switch {
		case role == "nic" && dev.Driver == "dra.net":
			if dev.Device == target {
				slot = index
			}
		case role == "gpu" && dev.Driver == "gpu.nvidia.com":
		default:
			return ""
		}
		used[dev.Device] = true
		requests[dev.Request] = dev.Device
	}
	return requests["gpu-"+slot]
}

func (h *dranetObserver) classify(req profileRequest) string {
	s, err := h.pub.Current()
	nic := sdk.CanonicalBDF(req.Device.PCI)
	if err != nil || s.Devices[nic].Kind != "ib" {
		return "unknown"
	}
	name := req.allocatedGPU(nic)
	if name == "" {
		return "unknown"
	}
	gpu := ""
	for addr, d := range s.Devices {
		if d.Kind == "gpu" && d.GPUMinor != nil && "gpu-"+strconv.Itoa(*d.GPUMinor) == name {
			if gpu != "" {
				return "unknown"
			}
			gpu = addr
		}
	}
	_, expected, err := s.Pair(gpu, time.Now())
	if err != nil {
		return "unknown"
	}
	if expected == nic {
		return "matched"
	}
	return "mismatch"
}
