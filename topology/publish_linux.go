package topology

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

func lockDirectory(dir string) (*os.File, error) {
	if !filepath.IsAbs(dir) || filepath.Clean(dir) != dir || filepath.Dir(dir) == "/" {
		return nil, errors.New("expected absolute provider directory under a trusted state directory")
	}
	// Check from the root down, never traversing a symlink. A sticky ancestor
	// (e.g. /tmp) is acceptable, but the state directory must not be shared.
	parent, path := filepath.Dir(dir), "/"
	for _, part := range strings.Split(parent[1:], "/") {
		path = filepath.Join(path, part)
		fi, err := os.Lstat(path)
		if err != nil {
			return nil, err
		}
		uid := int(fi.Sys().(*syscall.Stat_t).Uid)
		shared := fi.Mode()&0022 != 0 && (path == parent || fi.Mode()&os.ModeSticky == 0)
		if !fi.IsDir() || (uid != 0 && uid != os.Geteuid()) || shared {
			return nil, fmt.Errorf("untrusted state path: %s", path)
		}
	}
	if err := os.Mkdir(dir, 0700); err != nil && !errors.Is(err, os.ErrExist) {
		return nil, err
	}
	f, err := os.OpenFile(dir, os.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	fi, err := f.Stat()
	if err == nil && (fi.Mode() != os.ModeDir|0700 || int(fi.Sys().(*syscall.Stat_t).Uid) != os.Geteuid()) {
		err = errors.New("provider directory must be owned by the current user with mode 0700")
	}
	if err == nil {
		err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
	}
	if err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

func ownerMarker(dir string, fi os.FileInfo) string {
	ino := fi.Sys().(*syscall.Stat_t).Ino
	if fi.Mode()&os.ModeSocket != 0 {
		return filepath.Join(dir, fmt.Sprintf(".socket-%d-%d", ino, fi.ModTime().UnixNano()))
	}
	return filepath.Join(dir, fmt.Sprintf(".snapshot-%d.owner", ino))
}
