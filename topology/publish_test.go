//go:build linux

package topology

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func publisherRequest(t *testing.T, dir, method, path string, want int) string {
	t.Helper()
	tr := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return new(net.Dialer).DialContext(ctx, "unix", filepath.Join(dir, "topology.sock"))
	}}
	defer tr.CloseIdleConnections()
	client := http.Client{Transport: tr, Timeout: 2 * time.Second}
	req, err := http.NewRequest(method, "http://local"+path, nil)
	if err != nil {
		t.Fatal(err)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil || resp.StatusCode != want {
		t.Fatalf("%s %s: %s, %v", method, path, resp.Status, err)
	}
	if want == 503 && (!json.Valid(body) || resp.Header.Get("Content-Type") != "application/json") {
		t.Fatalf("expected JSON unavailable, got %q", body)
	}
	return string(body)
}

func TestPublisherSocket(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pub")
	p, err := OpenPublisher(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	sock := filepath.Join(dir, "topology.sock")
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		if entry.Type()&os.ModeSocket != 0 && entry.Name() != "topology.sock" {
			t.Fatalf("unexpected socket alias %s", entry.Name())
		}
	}
	for path, mode := range map[string]os.FileMode{dir: os.ModeDir | 0700, sock: os.ModeSocket | 0600} {
		if fi, err := os.Lstat(path); err != nil || fi.Mode() != mode {
			t.Fatalf("expected %s mode %v, got %v (%v)", path, mode, fi, err)
		}
	}
	if other, err := OpenPublisher(dir); err == nil {
		other.Close()
		t.Fatal("accepted second writer")
	}
	for _, path := range []string{"/v1/topology", "/metrics"} {
		publisherRequest(t, dir, "GET", path, 503)
		publisherRequest(t, dir, "POST", path, 405)
		publisherRequest(t, dir, "HEAD", path, 405)
	}
	publisherRequest(t, dir, "GET", "/", 404)
	if err := p.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(sock); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("socket after close: %v", err)
	}
	if entries, err := os.ReadDir(dir); err != nil || len(entries) != 0 {
		t.Fatalf("after close: %v %v", entries, err)
	}
	other, err := OpenPublisher(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer other.Close()
}

func TestPublisherLifecycle(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pub")
	p, err := OpenPublisher(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	s := testSnapshot(time.Now())
	const metrics = "sample 1\n"
	if err := p.Publish(s, metrics); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "topology.json")
	old, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer old.Close()
	if fi, err := old.Stat(); err != nil || fi.Mode() != 0600 {
		t.Fatalf("snapshot mode: %v %v", fi, err)
	}
	clear(s.Devices)
	first := publisherRequest(t, dir, "GET", "/v1/topology", 200)
	var got Snapshot
	if json.Unmarshal([]byte(first), &got) != nil || got.Validate(time.Now()) != nil || !got.ObservedAt.Equal(s.ObservedAt) {
		t.Fatal("cached topology changed with caller's map")
	}
	if publisherRequest(t, dir, "GET", "/metrics", 200) != metrics {
		t.Fatal("wrong metrics")
	}
	if err := p.Publish(testSnapshot(time.Now()), "sample 2\n"); err != nil {
		t.Fatal(err)
	}
	if b, err := io.ReadAll(old); err != nil || string(b) != first {
		t.Fatal("refresh changed an already open snapshot")
	}
	if b, err := os.ReadFile(path); err != nil || string(b) == first || string(b) != publisherRequest(t, dir, "GET", "/v1/topology", 200) {
		t.Fatal("file and API did not refresh together")
	}
	if err := p.Withdraw(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("snapshot after withdrawal: %v", err)
	}
	publisherRequest(t, dir, "GET", "/v1/topology", 503)
	publisherRequest(t, dir, "GET", "/metrics", 503)
	if err := p.Publish(testSnapshot(time.Now()), metrics); err != nil {
		t.Fatal(err)
	}
	if err := p.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("snapshot after close: %v", err)
	}
	if p.Publish(testSnapshot(time.Now()), metrics) == nil {
		t.Fatal("published after close")
	}
}

func TestPublisherExpiry(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pub")
	p, err := OpenPublisher(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	s := testSnapshot(time.Now())
	s.ExpiresAt = s.ObservedAt.Add(500 * time.Millisecond)
	if err := p.Publish(s, "sample 1\n"); err != nil {
		t.Fatal(err)
	}
	publisherRequest(t, dir, "GET", "/metrics", 200)
	time.Sleep(time.Until(s.ExpiresAt))
	publisherRequest(t, dir, "GET", "/metrics", 503)
	publisherRequest(t, dir, "GET", "/v1/topology", 503)
	if p.Publish(s, "sample 2\n") == nil {
		t.Fatal("published expired snapshot")
	}
	s = testSnapshot(time.Now())
	s.ProfileSHA256 = "invalid"
	if p.Publish(s, "sample 3\n") == nil {
		t.Fatal("published invalid snapshot")
	}
	publisherRequest(t, dir, "GET", "/metrics", 503)
}

func TestPublisherIsolation(t *testing.T) {
	base := t.TempDir()
	refuse := func(dir string) {
		t.Helper()
		if p, err := OpenPublisher(dir); err == nil {
			p.Close()
			t.Fatalf("accepted unsafe directory %q", dir)
		}
	}
	t.Chdir(base)
	refuse("relative")
	refuse(filepath.Join(base, "missing", "pub"))
	if err := os.Symlink(base, filepath.Join(base, "alias")); err != nil {
		t.Fatal(err)
	}
	refuse(filepath.Join(base, "alias", "pub"))
	if _, err := os.Lstat(filepath.Join(base, "pub")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("followed symlinked ancestor")
	}
	dir := filepath.Join(base, "pub")
	if err := os.Mkdir(dir, 0755); err != nil {
		t.Fatal(err)
	}
	refuse(dir)
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(base, 0777); err != nil {
		t.Fatal(err)
	}
	refuse(dir)
	if err := os.Chmod(base, 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"topology.sock", "topology.json"} {
		path := filepath.Join(dir, name)
		if err := os.Symlink("missing", path); err != nil {
			t.Fatal(err)
		}
		refuse(dir)
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("unrelated"), 0600); err != nil {
			t.Fatal(err)
		}
		refuse(dir)
		if b, err := os.ReadFile(path); err != nil || string(b) != "unrelated" {
			t.Fatal("modified unrelated file")
		}
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
	}
}

func TestPublisherReplacedPaths(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "pub")
	p, err := OpenPublisher(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	if err := p.Publish(testSnapshot(time.Now()), ""); err != nil {
		t.Fatal(err)
	}
	paths := []string{filepath.Join(dir, "topology.json"), filepath.Join(dir, "topology.sock")}
	for _, path := range paths {
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, []byte("replacement"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if p.Publish(testSnapshot(time.Now()), "") == nil {
		t.Fatal("published over replacement")
	}
	p.Withdraw()
	p.Close()
	for _, path := range paths {
		if b, err := os.ReadFile(path); err != nil || string(b) != "replacement" {
			t.Fatalf("lost replacement: %s", path)
		}
	}
}

func TestPublisherCrashRecovery(t *testing.T) {
	if dir := os.Getenv("AGCO_TEST_PUBLISHER_CHILD"); dir != "" {
		p, err := OpenPublisher(dir)
		if err != nil {
			t.Fatal(err)
		}
		if err := p.Publish(testSnapshot(time.Now()), "sample 1\n"); err != nil {
			t.Fatal(err)
		}
		return // process exits without Close
	}
	dir := filepath.Join(t.TempDir(), "pub")
	cmd := exec.Command(os.Args[0], "-test.run=^TestPublisherCrashRecovery$")
	cmd.Env = append(os.Environ(), "AGCO_TEST_PUBLISHER_CHILD="+dir)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("child: %v %s", err, out)
	}
	file := filepath.Join(dir, "topology.json")
	if _, err := os.Stat(file); err != nil {
		t.Fatal(err)
	}
	p, err := OpenPublisher(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	if _, err := os.Lstat(file); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("previous snapshot still present: %v", err)
	}
	publisherRequest(t, dir, "GET", "/v1/topology", 503)
	publisherRequest(t, dir, "GET", "/metrics", 503)
}
