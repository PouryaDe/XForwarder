//go:build linux && !amd64 && !arm64

package ipx

import "syscall"

type rawMmsghdr struct {
	hdr    syscall.Msghdr
	msgLen uint32
	pad    uint32
}

func sendmmsgRaw(_ int, _ []rawMmsghdr) (int, error) {
	return 0, syscall.ENOSYS
}
