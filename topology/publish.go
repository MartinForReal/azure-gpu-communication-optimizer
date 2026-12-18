package topology

import (
	"bytes"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// Publisher owns one private directory and its read-only local HTTP service.
type Publisher struct {
	mu     sync.Mutex
	lock   *os.File
	server http.Server
	done   chan struct{}
	file   string
	sock   string
	cache  publication
}

type publication struct {
	observed, expires time.Time
	body, metrics     []byte
}

// OpenPublisher creates only the final directory beneath a trusted state path.
func OpenPublisher(dir string) (_ *Publisher, err error) {
	lock, err := lockDirectory(dir)
	if err != nil {
		return nil, err
	}
	defer func() {
		if err != nil {
			lock.Close()
		}
	}()
	// Pin operations to the locked inode even if the host renames the directory.
	dir = fmt.Sprintf("/proc/self/fd/%d", lock.Fd())
	p := &Publisher{
		lock: lock, done: make(chan struct{}),
		file: filepath.Join(dir, "topology.json"), sock: filepath.Join(dir, "topology.sock"),
	}
	if err := errors.Join(retire(p.file, 0600), retire(p.sock, os.ModeSocket|0600)); err != nil {
		return nil, err
	}
	ln, err := bindSocket(p.sock)
	if err != nil {
		return nil, err
	}
	p.server = http.Server{Handler: http.HandlerFunc(p.serve), ReadHeaderTimeout: 5 * time.Second}
	go func() {
		defer close(p.done)
		p.server.Serve(ln)
	}()
	return p, nil
}

// Current returns a validated copy. The webhook never reads host files in
// the driver's preparation path, even if inventory refresh is failing.
func (p *Publisher) Current() (Snapshot, error) {
	p.mu.Lock()
	body := p.cache.body
	p.mu.Unlock()
	return decodeSnapshot(bytes.NewReader(body))
}

func bindSocket(path string) (*net.UnixListener, error) {
	dir := filepath.Dir(path)
	// Bind privately, then expose only the permissioned socket. Never let
	// UnixListener.Close unlink a path that may since have been replaced.
	stage := filepath.Join(dir, ".socket-"+rand.Text())
	ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: stage, Net: "unix"})
	if err != nil {
		return nil, err
	}
	ln.SetUnlinkOnClose(false)
	defer os.Remove(stage)
	if err := os.Chmod(stage, 0600); err != nil {
		ln.Close()
		return nil, err
	}
	if err := install(stage, path, os.ModeSocket|0600); err != nil {
		ln.Close()
		return nil, err
	}
	return ln, nil
}

// ListenDRANET isolates the driver-facing socket from the inventory and
// the publisher's socket. Only this directory needs to be shared with DRANET.
func ListenDRANET(dir string) (net.Listener, error) {
	lock, err := lockDirectory(dir)
	if err != nil {
		return nil, err
	}
	path := fmt.Sprintf("/proc/self/fd/%d/dranet.sock", lock.Fd())
	if err := retire(path, os.ModeSocket|0600); err != nil {
		lock.Close()
		return nil, err
	}
	ln, err := bindSocket(path)
	if err != nil {
		lock.Close()
		return nil, err
	}
	return &profileListener{Listener: ln, close: sync.OnceValue(func() error {
		return errors.Join(ln.Close(), retire(path, os.ModeSocket|0600), lock.Close())
	})}, nil
}

type profileListener struct {
	net.Listener
	close func() error
}

func (l *profileListener) Close() error { return l.close() }

// A private hard link identifies the snapshot across process death. A second
// socket link would expose another endpoint, so record its inode and mtime
// with an empty, exclusively created marker in the trusted directory instead.
func owned(path string, mode os.FileMode) (string, error) {
	fi, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	marker := ownerMarker(filepath.Dir(path), fi)
	other, err := os.Lstat(marker)
	if fi.Mode() != mode || err != nil || other.Mode() != 0600 ||
		(mode.IsRegular() && !os.SameFile(fi, other)) || (!mode.IsRegular() && other.Size() != 0) {
		return "", fmt.Errorf("refusing to replace unowned %s", filepath.Base(path))
	}
	return marker, nil
}

func retire(path string, mode os.FileMode) error {
	marker, err := owned(path, mode)
	if err != nil || marker == "" {
		return err
	}
	if err := os.Remove(path); err != nil {
		return err
	}
	return os.Remove(marker)
}

func install(stage, path string, mode os.FileMode) error {
	fi, err := os.Lstat(stage)
	if err != nil {
		return err
	}
	marker := ownerMarker(filepath.Dir(path), fi)
	if mode.IsRegular() {
		err = os.Link(stage, marker)
	} else {
		f, err := os.OpenFile(marker, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return err
		}
		if err := f.Close(); err != nil {
			return errors.Join(err, os.Remove(marker))
		}
	}
	if err != nil {
		return err
	}
	old, err := owned(path, mode)
	if err == nil && old == "" {
		err = os.Link(stage, path) // atomic create, no overwrite
	} else if err == nil {
		err = os.Rename(stage, path)
	}
	if err != nil {
		return errors.Join(err, os.Remove(marker))
	}
	if old != "" {
		return os.Remove(old)
	}
	return nil
}

// Publish atomically replaces the file and serves the same immutable bytes.
func (p *Publisher) Publish(s Snapshot, metrics string) error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.lock == nil {
		return os.ErrClosed
	}
	if err := s.Validate(time.Now()); err != nil {
		return errors.Join(err, p.withdraw())
	}
	body, err := json.Marshal(s)
	if err != nil {
		return errors.Join(err, p.withdraw())
	}
	f, err := os.CreateTemp(filepath.Dir(p.file), ".snapshot-*")
	if err != nil {
		return errors.Join(err, p.withdraw())
	}
	defer os.Remove(f.Name())
	_, err = f.Write(body)
	if err := errors.Join(err, f.Close()); err != nil {
		return errors.Join(err, p.withdraw())
	}
	if err := install(f.Name(), p.file, 0600); err != nil {
		return errors.Join(err, p.withdraw())
	}
	p.cache = publication{s.ObservedAt, s.ExpiresAt, body, []byte(metrics)}
	return nil
}

// Withdraw makes both endpoints unavailable and retires the published file.
func (p *Publisher) Withdraw() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.lock == nil {
		return os.ErrClosed
	}
	return p.withdraw()
}

func (p *Publisher) withdraw() error {
	p.cache = publication{}
	return retire(p.file, 0600)
}

func (p *Publisher) serve(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	if r.URL.Path != "/v1/topology" && r.URL.Path != "/metrics" {
		http.NotFound(w, r)
		return
	}
	if r.Method != http.MethodGet {
		w.Header().Set("Allow", "GET")
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	p.mu.Lock()
	c := p.cache
	p.mu.Unlock()
	now := time.Now()
	if !now.Before(c.observed) && now.Before(c.expires) {
		if r.URL.Path == "/metrics" {
			w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
			w.Write(c.metrics)
		} else {
			w.Write(c.body)
		}
		return
	}
	w.WriteHeader(http.StatusServiceUnavailable)
	w.Write([]byte(`{"error":"topology unavailable"}`))
}

// Close stops the server before releasing the writer lock.
func (p *Publisher) Close() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.lock == nil {
		return nil
	}
	err := errors.Join(p.withdraw(), p.server.Close())
	<-p.done
	err = errors.Join(err, retire(p.sock, os.ModeSocket|0600), p.lock.Close())
	p.lock = nil
	return err
}
