//go:build linux

package relay

import (
	"encoding/binary"
	"net"
	"syscall"
	"unsafe"
)

const (
	linuxTCPNotsentLowat = 25
	linuxTCPUserTimeout  = 18
)

// setTCPUserTimeout bounds kernel TCP retransmission stalls (TCP_USER_TIMEOUT) so blackholed flows abort promptly.
func setTCPUserTimeout(conn net.Conn, timeoutMs int) {
	if conn == nil || timeoutMs <= 0 {
		return
	}
	sc, ok := conn.(syscall.Conn)
	if !ok {
		return
	}
	rc, err := sc.SyscallConn()
	if err != nil {
		return
	}
	_ = rc.Control(func(fd uintptr) {
		_ = syscall.SetsockoptInt(int(fd), syscall.IPPROTO_TCP, linuxTCPUserTimeout, timeoutMs)
	})
}

// tuneTCPSocket bounds kernel unsent TX queues (TCP_NOTSENT_LOWAT) to prevent TCP bufferbloat.
func tuneTCPSocket(conn net.Conn, lowatBytes int) {
	if conn == nil || lowatBytes <= 0 {
		return
	}
	sc, ok := conn.(syscall.Conn)
	if !ok {
		return
	}
	rc, err := sc.SyscallConn()
	if err != nil {
		return
	}
	_ = rc.Control(func(fd uintptr) {
		_ = syscall.SetsockoptInt(int(fd), syscall.IPPROTO_TCP, linuxTCPNotsentLowat, lowatBytes)
	})
}

// readTCPInfo inspects Linux kernel TCP_INFO for an active socket without sending network probes.
func readTCPInfo(conn net.Conn) (rttMs, rttVarMs float64, totalRetrans, segsOut uint32, ok bool) {
	rttMs, rttVarMs, totalRetrans, segsOut, _, _, ok = readTCPInfoStall(conn)
	return
}

// readTCPInfoStall also extracts tcpi_backoff and tcpi_rto (ms) to catch stalled/blackholed TCP flows.
func readTCPInfoStall(conn net.Conn) (rttMs, rttVarMs float64, totalRetrans, segsOut uint32, backoff uint8, rtoMs float64, ok bool) {
	if conn == nil {
		return 0, 0, 0, 0, 0, 0, false
	}
	sc, hasSys := conn.(syscall.Conn)
	if !hasSys {
		return 0, 0, 0, 0, 0, 0, false
	}
	rc, err := sc.SyscallConn()
	if err != nil {
		return 0, 0, 0, 0, 0, 0, false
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
		return 0, 0, 0, 0, 0, 0, false
	}

	backoff = buf[3]
	rtoUs := binary.LittleEndian.Uint32(buf[40:44])
	rttUs := binary.LittleEndian.Uint32(buf[68:72])
	rttVarUs := binary.LittleEndian.Uint32(buf[72:76])
	totalRetrans = binary.LittleEndian.Uint32(buf[100:104])
	if bufLen >= 140 {
		segsOut = binary.LittleEndian.Uint32(buf[136:140])
	}
	return float64(rttUs) / 1000.0, float64(rttVarUs) / 1000.0, totalRetrans, segsOut, backoff, float64(rtoUs) / 1000.0, true
}
