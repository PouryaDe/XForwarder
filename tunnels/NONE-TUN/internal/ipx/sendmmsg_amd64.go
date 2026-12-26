//go:build linux && amd64

package ipx

import (
	"syscall"
	"unsafe"
)

const sysSendmmsg = 307

type rawMmsghdr struct {
	hdr    syscall.Msghdr
	msgLen uint32
	pad    uint32
}

func sendmmsgRaw(fd int, msgs []rawMmsghdr) (int, error) {
	if len(msgs) == 0 {
		return 0, nil
	}
	n, _, errno := syscall.Syscall6(
		uintptr(sysSendmmsg),
		uintptr(fd),
		uintptr(unsafe.Pointer(&msgs[0])),
		uintptr(len(msgs)),
		0,
		0,
		0,
	)
	if errno != 0 {
		return int(n), errno
	}
	return int(n), nil
}
