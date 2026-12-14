//go:build !linux

package relay

import "net"

func tuneTCPSocket(_ net.Conn, _ int) {}

func setTCPUserTimeout(_ net.Conn, _ int) {}

func readTCPInfo(_ net.Conn) (rttMs, rttVarMs float64, totalRetrans, segsOut uint32, ok bool) {
	return 0, 0, 0, 0, false
}

func readTCPInfoStall(_ net.Conn) (rttMs, rttVarMs float64, totalRetrans, segsOut uint32, backoff uint8, rtoMs float64, ok bool) {
	return 0, 0, 0, 0, 0, 0, false
}
