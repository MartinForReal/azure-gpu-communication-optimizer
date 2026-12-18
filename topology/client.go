package topology

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

// ReadFile loads one atomic snapshot. Mount the trusted directory, not an
// individual inode. Do not use a cached file as a fallback for a failed Fetch.
func ReadFile(dir string) (Snapshot, error) {
	f, err := os.Open(filepath.Join(dir, "topology.json"))
	if err != nil {
		return Snapshot{}, err
	}
	defer f.Close()
	return decodeSnapshot(f)
}

// Fetch contacts only the node-local publisher. It never follows redirects,
// uses a proxy or falls back to a previously observed snapshot.
func Fetch(ctx context.Context, dir string) (Snapshot, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "http://localhost/v1/topology", nil)
	if err != nil {
		return Snapshot{}, err
	}
	client := http.Client{
		Timeout:       2 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		Transport: &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", filepath.Join(dir, "topology.sock"))
		}},
	}
	res, err := client.Do(req)
	if err != nil {
		return Snapshot{}, err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return Snapshot{}, fmt.Errorf("topology unavailable (HTTP %d)", res.StatusCode)
	}
	return decodeSnapshot(res.Body)
}

func decodeSnapshot(r io.Reader) (Snapshot, error) {
	var s Snapshot
	const size = 1 << 20
	data, err := io.ReadAll(io.LimitReader(r, size+1))
	if err != nil || len(data) > size || json.Unmarshal(data, &s) != nil {
		return Snapshot{}, errors.New("invalid topology document")
	}
	if err := s.Validate(time.Now()); err != nil {
		return Snapshot{}, err
	}
	return s, nil
}
