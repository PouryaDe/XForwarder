//go:build linux

package relay

import (
	"encoding/binary"
	"net"
	"syscall"
	"unsafe"
)

// readTCPInfo inspects Linux kernel TCP_INFO for an active socket without sending network probes.
func readTCPInfo(conn net.Conn) (rttMs, rttVarMs float64, totalRetrans, segsOut uint32, ok bool) {
	if conn == nil {
		return 0, 0, 0, 0, false
	}
	sc, hasSys := conn.(syscall.Conn)
	if !hasSys {
		return 0, 0, 0, 0, false
	}
	rc, err := sc.SyscallConn()
	if err != nil {
		return 0, 0, 0, 0, false
	}

	var buf [256]byte
	bufLen := uint32(len(buf))
	var sockErr syscall.Errno
	ctrlErr := rc.Control(func(fd uintptr) {
		_, _, errno := syscall.Syscall6(
			syscall.SYS_GETSOCKOPT,
			fd,
			uintptr(syscall.IPPROTO_TCP),
			uintptr(syscall.TCP_INFO),
			uintptr(unsafe.Pointer(&buf[0])),
			uintptr(unsafe.Pointer(&bufLen)),
			0,
		)
		sockErr = errno
	})
	if ctrlErr != nil || sockErr != 0 || bufLen < 104 {
		return 0, 0, 0, 0, false
	}

	rttUs := binary.LittleEndian.Uint32(buf[68:72])
	rttVarUs := binary.LittleEndian.Uint32(buf[72:76])
	totalRetrans = binary.LittleEndian.Uint32(buf[100:104])
	if bufLen >= 140 {
		segsOut = binary.LittleEndian.Uint32(buf[136:140])
	}
	return float64(rttUs) / 1000.0, float64(rttVarUs) / 1000.0, totalRetrans, segsOut, true
}
