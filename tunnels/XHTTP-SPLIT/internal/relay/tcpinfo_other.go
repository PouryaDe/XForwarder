//go:build !linux

package relay

import "net"

func readTCPInfo(_ net.Conn) (rttMs, rttVarMs float64, totalRetrans, segsOut uint32, ok bool) {
	return 0, 0, 0, 0, false
}
