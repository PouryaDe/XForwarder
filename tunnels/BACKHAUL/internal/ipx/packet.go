// Six real IPv4 outer codecs by ir_spoof; https://t.me/ir_spoof.
package ipx

import (
	"encoding/binary"
	"net/netip"
)

// Codec emits complete IPv4 packets. TCP uses a real 20-byte (or 40-byte with
// SYN/SYN-ACK options) TCP header with advancing sequence/acknowledgement state.
type Codec struct{ s *settings }

// TCPMeta carries per-packet IPv4/TCP outer header metadata for stateful-looking
// raw TCP encapsulation (advancing sequence/acknowledgement, flags, window, IP ID).
type TCPMeta struct {
	Seq    uint32
	Ack    uint32
	Flags  byte
	Window uint16
	IPID   uint16
}

func NewCodec(c Config) (*Codec, error) {
	s, err := normalized(c)
	if err != nil {
		return nil, err
	}
	return &Codec{s: s}, nil
}

func checksumAdd(sum uint64, data []byte) uint64 {
	for len(data) > 1 {
		sum += uint64(binary.BigEndian.Uint16(data))
		data = data[2:]
	}
	if len(data) > 0 {
		sum += uint64(data[0]) << 8
	}
	return sum
}

func checksumFold(sum uint64) uint16 {
	for sum>>16 != 0 {
		sum = (sum & 65535) + (sum >> 16)
	}
	return ^uint16(sum)
}

func Checksum(data []byte) uint16 {
	return checksumFold(checksumAdd(0, data))
}

func transportChecksum(src, dst netip.Addr, protocol byte, data []byte) uint16 {
	a, b := src.As4(), dst.As4()
	var sum uint64
	sum += uint64(binary.BigEndian.Uint16(a[0:2])) + uint64(binary.BigEndian.Uint16(a[2:4]))
	sum += uint64(binary.BigEndian.Uint16(b[0:2])) + uint64(binary.BigEndian.Uint16(b[2:4]))
	sum += uint64(protocol)
	sum += uint64(len(data))
	return checksumFold(checksumAdd(sum, data))
}

func (c *Codec) Encode(payload []byte, sequence uint32) ([]byte, error) {
	header := 20 + profileHeader(c.s.Profile)
	if len(payload) < HeaderSize || len(payload)+header > c.s.OuterMTU {
		return nil, ErrPacket
	}
	return c.EncodeInto(make([]byte, 0, header+len(payload)), payload, sequence)
}

func (c *Codec) EncodeInto(dst, payload []byte, sequence uint32) ([]byte, error) {
	return c.EncodeWithMetaInto(dst, payload, TCPMeta{
		Seq:    sequence,
		Ack:    1,
		Flags:  0x18,
		Window: 14600,
		IPID:   uint16(sequence),
	})
}

// EncodeWithMetaInto builds a complete IPv4 outer packet carrying payload using
// caller-supplied TCP/IPv4 metadata (zero-allocation when dst has enough capacity).
func (c *Codec) EncodeWithMetaInto(dst, payload []byte, meta TCPMeta) ([]byte, error) {
	header := 20 + profileHeader(c.s.Profile)
	totalLen := header + len(payload)
	if len(payload) < HeaderSize || totalLen > c.s.OuterMTU {
		return nil, ErrPacket
	}
	if cap(dst) < totalLen {
		dst = make([]byte, totalLen)
	} else {
		dst = dst[:totalLen]
	}
	packet := dst
	clear(packet[:header])
	packet[0] = 0x45
	binary.BigEndian.PutUint16(packet[2:4], uint16(len(packet)))
	binary.BigEndian.PutUint16(packet[4:6], meta.IPID)
	binary.BigEndian.PutUint16(packet[6:8], 0x4000)
	packet[8] = 64
	packet[9] = c.s.protocol
	a, b := c.s.source.As4(), c.s.peer.As4()
	copy(packet[12:16], a[:])
	copy(packet[16:20], b[:])
	p := packet[20:]
	copy(packet[header:], payload)
	switch c.s.Profile {
	case "icmp":
		p[0] = 8
		if c.s.Role == "server" {
			p[0] = 0
		}
		if c.s.ICMPType != nil {
			p[0] = *c.s.ICMPType
		}
		if c.s.ICMPCode != nil {
			p[1] = *c.s.ICMPCode
		}
		binary.BigEndian.PutUint16(p[4:6], 0x4258)
		binary.BigEndian.PutUint16(p[6:8], uint16(meta.Seq))
		binary.BigEndian.PutUint16(p[2:4], Checksum(p))
	case "udp":
		binary.BigEndian.PutUint16(p[:2], uint16(c.s.LocalPort))
		binary.BigEndian.PutUint16(p[2:4], uint16(c.s.PeerPort))
		binary.BigEndian.PutUint16(p[4:6], uint16(len(p)))
		sum := transportChecksum(c.s.source, c.s.peer, 17, p)
		if sum == 0 {
			sum = 65535
		}
		binary.BigEndian.PutUint16(p[6:8], sum)
	case "tcp":
		flags := meta.Flags
		if flags == 0 {
			flags = 0x18
		}
		ack := meta.Ack
		if ack == 0 {
			ack = 1
		}
		win := meta.Window
		if win == 0 {
			win = 29200
		}
		binary.BigEndian.PutUint16(p[:2], uint16(c.s.LocalPort))
		binary.BigEndian.PutUint16(p[2:4], uint16(c.s.PeerPort))
		binary.BigEndian.PutUint32(p[4:8], meta.Seq)
		binary.BigEndian.PutUint32(p[8:12], ack)
		p[12] = 0x50
		p[13] = flags
		binary.BigEndian.PutUint16(p[14:16], win)
		binary.BigEndian.PutUint16(p[16:18], transportChecksum(c.s.source, c.s.peer, 6, p))
	case "gre":
		binary.BigEndian.PutUint16(p[2:4], 0x0800)
	}
	binary.BigEndian.PutUint16(packet[10:12], Checksum(packet[:20]))
	return packet, nil
}

// EncodeTCPControl builds a 0-payload IPv4/TCP handshake control packet (SYN, SYN-ACK, or ACK).
func (c *Codec) EncodeTCPControl(dst []byte, meta TCPMeta, withOptions bool, tsVal, tsEcr uint32) []byte {
	tcpLen := 20
	if withOptions {
		tcpLen = 40
	}
	totalLen := 20 + tcpLen
	if cap(dst) < totalLen {
		dst = make([]byte, totalLen)
	} else {
		dst = dst[:totalLen]
	}
	clear(dst)
	dst[0] = 0x45
	binary.BigEndian.PutUint16(dst[2:4], uint16(totalLen))
	binary.BigEndian.PutUint16(dst[4:6], meta.IPID)
	binary.BigEndian.PutUint16(dst[6:8], 0x4000)
	dst[8] = 64
	dst[9] = 6
	a, b := c.s.source.As4(), c.s.peer.As4()
	copy(dst[12:16], a[:])
	copy(dst[16:20], b[:])
	p := dst[20:]
	binary.BigEndian.PutUint16(p[:2], uint16(c.s.LocalPort))
	binary.BigEndian.PutUint16(p[2:4], uint16(c.s.PeerPort))
	binary.BigEndian.PutUint32(p[4:8], meta.Seq)
	binary.BigEndian.PutUint32(p[8:12], meta.Ack)
	p[12] = byte((tcpLen / 4) << 4)
	p[13] = meta.Flags
	win := meta.Window
	if win == 0 {
		win = 64240
	}
	binary.BigEndian.PutUint16(p[14:16], win)
	if withOptions {
		// Standard Linux TCP options: MSS(1460), SACK-Permitted, Timestamps, NOP, WScale(7)
		copy(p[20:26], []byte{0x02, 0x04, 0x05, 0xb4, 0x04, 0x02})
		p[26], p[27] = 0x08, 0x0a
		binary.BigEndian.PutUint32(p[28:32], tsVal)
		binary.BigEndian.PutUint32(p[32:36], tsEcr)
		copy(p[36:40], []byte{0x01, 0x03, 0x03, 0x07})
	}
	binary.BigEndian.PutUint16(p[16:18], transportChecksum(c.s.source, c.s.peer, 6, p))
	binary.BigEndian.PutUint16(dst[10:12], Checksum(dst[:20]))
	return dst
}

func (c *Codec) Decode(packet []byte) ([]byte, error) {
	payload, _, _, _, _, err := c.DecodeTCPMeta(packet)
	if err != nil {
		return nil, err
	}
	if len(payload) < HeaderSize {
		return nil, ErrPacket
	}
	return payload, nil
}

// parseTCPTimestamp extracts the 32-bit TSval from standard RFC 7323 TCP options.
func parseTCPTimestamp(opts []byte) uint32 {
	for i := 0; i < len(opts); {
		kind := opts[i]
		if kind == 0 {
			break
		}
		if kind == 1 {
			i++
			continue
		}
		if i+1 >= len(opts) {
			break
		}
		length := int(opts[i+1])
		if length < 2 || i+length > len(opts) {
			break
		}
		if kind == 8 && length == 10 {
			return binary.BigEndian.Uint32(opts[i+2 : i+6])
		}
		i += length
	}
	return 0
}

// DecodeTCPMeta decodes an IPv4 outer packet and, for the tcp profile, also
// admits 0-payload TCP handshake packets (SYN/SYN-ACK/ACK) with payload == nil
// and returns any RFC 7323 TSval present in TCP options.
func (c *Codec) DecodeTCPMeta(packet []byte) (payload []byte, tcpFlags byte, peerSeq uint32, peerLen uint32, tsVal uint32, err error) {
	if len(packet) < 20 || packet[0]>>4 != 4 {
		return nil, 0, 0, 0, 0, ErrPacket
	}
	header := int(packet[0]&15) * 4
	total := int(binary.BigEndian.Uint16(packet[2:4]))
	if header < 20 || header > 60 || header > len(packet) || total < header || total > len(packet) || total > c.s.OuterMTU || Checksum(packet[:header]) != 0 || packet[8] == 0 || binary.BigEndian.Uint16(packet[6:8])&0xbfff != 0 || packet[9] != c.s.protocol {
		return nil, 0, 0, 0, 0, ErrPacket
	}
	a, b := [4]byte{}, [4]byte{}
	copy(a[:], packet[12:16])
	copy(b[:], packet[16:20])
	src, dst := netip.AddrFrom4(a), netip.AddrFrom4(b)
	if src != c.s.expectedSource || dst != c.s.local {
		return nil, 0, 0, 0, 0, ErrPacket
	}
	p := packet[header:total]
	if c.s.Profile == "tcp" {
		if len(p) < 20 {
			return nil, 0, 0, 0, 0, ErrPacket
		}
		dataOff := int(p[12]>>4) * 4
		if dataOff < 20 || dataOff > len(p) || int(binary.BigEndian.Uint16(p[:2])) != c.s.PeerPort || int(binary.BigEndian.Uint16(p[2:4])) != c.s.LocalPort || transportChecksum(src, dst, 6, p) != 0 {
			return nil, 0, 0, 0, 0, ErrPacket
		}
		flags := p[13]
		seq := binary.BigEndian.Uint32(p[4:8])
		if dataOff > 20 {
			tsVal = parseTCPTimestamp(p[20:dataOff])
		}
		body := p[dataOff:]
		if len(body) == 0 {
			if flags != 0x02 && flags != 0x12 && flags != 0x10 {
				return nil, 0, 0, 0, 0, ErrPacket
			}
			return nil, flags, seq, 0, tsVal, nil
		}
		if len(body) < HeaderSize || (flags != 0x18 && flags != 0x10) {
			return nil, 0, 0, 0, 0, ErrPacket
		}
		return body, flags, seq, uint32(len(body)), tsVal, nil
	}
	size := profileHeader(c.s.Profile)
	if len(p) < size+HeaderSize {
		return nil, 0, 0, 0, 0, ErrPacket
	}
	switch c.s.Profile {
	case "icmp":
		expected := byte(0)
		if c.s.Role == "server" {
			expected = 8
		}
		if c.s.PeerICMPType != nil {
			expected = *c.s.PeerICMPType
		}
		code := byte(0)
		if c.s.PeerICMPCode != nil {
			code = *c.s.PeerICMPCode
		}
		if p[0] != expected || p[1] != code || binary.BigEndian.Uint16(p[4:6]) != 0x4258 || Checksum(p) != 0 {
			return nil, 0, 0, 0, 0, ErrPacket
		}
	case "udp":
		if int(binary.BigEndian.Uint16(p[:2])) != c.s.PeerPort || int(binary.BigEndian.Uint16(p[2:4])) != c.s.LocalPort || int(binary.BigEndian.Uint16(p[4:6])) != len(p) || binary.BigEndian.Uint16(p[6:8]) == 0 || transportChecksum(src, dst, 17, p) != 0 {
			return nil, 0, 0, 0, 0, ErrPacket
		}
	case "gre":
		if binary.BigEndian.Uint16(p[:2]) != 0 || binary.BigEndian.Uint16(p[2:4]) != 0x0800 {
			return nil, 0, 0, 0, 0, ErrPacket
		}
	}
	return p[size:], 0, 0, 0, 0, nil
}
