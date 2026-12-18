//go:build !linux

package topology

import (
	"errors"
	"os"
)

func lockDirectory(string) (*os.File, error) {
	return nil, errors.New("topology publishing requires Linux")
}

func ownerMarker(string, os.FileInfo) string { return "" }
