// Raw IPX outer packet encoder/decoder with optional PBKDF2 + AES-GCM sealing.
package ipx

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"io"
	"net/netip"
	"strings"
	"sync/atomic"
)

var ErrMalformed = errors.New("ipx: malformed or rejected packet")

const (
	// Wire encryption overhead: 8-byte big-endian counter prefix + 16-byte AEAD tag.
	encOverhead = 8 + 16
	defaultSalt = "bifrost-udp-crypto-v1"
)

// Codec encodes inner IP packets directly inside raw IPv4 outer headers
// (TCP/UDP/ICMP/IPIP/GRE/BIP) or sealed with AES-128/256-GCM when enabled.
type Codec struct {
	mode         string
	profile      string
	protocol     byte
	customPacket bool
	icmpType     int
	icmpCode     byte
	listenIP     netip.Addr
	dstIP        netip.Addr
	spoofSrcIP   netip.Addr
	spoofDstIP   netip.Addr
	localPort    uint16
	peerPort     uint16
	outerMTU     int
	encrypted    bool
	txCipher     cipher.AEAD
	rxCipher     cipher.AEAD
	seqCounter   atomic.Uint32
	ipIDCounter  atomic.Uint32
	nonceSeq     atomic.Uint64
}

type CodecOptions struct {
	Mode          string
	Profile       string
	CustomProto   int
	CustomPacket  bool
	ICMPType      int
	ICMPCode      int
	ListenIP      string
	DstIP         string
	SpoofSrcIP    string
	SpoofDstIP    string
	LocalPort     int
	PeerPort      int
	OuterMTU      int
	Encrypted     bool
	PSK           string
	Algorithm     string
	KDFIterations int
	KDFSalt       string
}

func ProfileProtocol(profile string, customProto int) (byte, error) {
	var proto byte
	switch strings.ToLower(strings.TrimSpace(profile)) {
	case "tcp":
		proto = 6
	case "udp":
		proto = 17
	case "icmp":
		proto = 1
	case "ipip":
		proto = 4
	case "gre":
		proto = 47
	case "bip":
		proto = 58
	default:
		return 0, errors.New("ipx: unsupported profile")
	}
	if customProto > 0 && customProto <= 255 {
		proto = byte(customProto)
	}
	return proto, nil
}

// pbkdf2SHA256 implements standard PBKDF2-HMAC-SHA256 using only Go stdlib.
func pbkdf2SHA256(password, salt []byte, iter, keyLen int) []byte {
	if iter < 1 {
		iter = 100000
	}
	prf := func(key, data []byte) []byte {
		h := hmac.New(sha256.New, key)
		_, _ = h.Write(data)
		return h.Sum(nil)
	}
	const hashLen = sha256.Size
	numBlocks := (keyLen + hashLen - 1) / hashLen
	dk := make([]byte, 0, numBlocks*hashLen)
	u := make([]byte, hashLen)
	var blockSalt []byte
	blockSalt = make([]byte, len(salt)+4)
	copy(blockSalt, salt)

	for block := 1; block <= numBlocks; block++ {
		binary.BigEndian.PutUint32(blockSalt[len(salt):], uint32(block))
		h := hmac.New(sha256.New, password)
		_, _ = h.Write(blockSalt)
		u = h.Sum(u[:0])
		t := make([]byte, hashLen)
		copy(t, u)
		for i := 2; i <= iter; i++ {
			u = prf(password, u)
			for j := range t {
				t[j] ^= u[j]
			}
		}
		dk = append(dk, t...)
	}
	return dk[:keyLen]
}

func NewCodec(opts CodecOptions) (*Codec, error) {
	listenIP, err := netip.ParseAddr(opts.ListenIP)
	if err != nil || !listenIP.Is4() {
		return nil, errors.New("ipx: invalid listen_ip")
	}
	dstIP, err := netip.ParseAddr(opts.DstIP)
	if err != nil || !dstIP.Is4() {
		return nil, errors.New("ipx: invalid dst_ip")
	}
	srcIP := listenIP
	if opts.SpoofSrcIP != "" {
		srcIP, err = netip.ParseAddr(opts.SpoofSrcIP)
		if err != nil || !srcIP.Is4() {
			return nil, errors.New("ipx: invalid spoof_src_ip")
		}
	}
	expSrcIP := dstIP
	if opts.SpoofDstIP != "" {
		expSrcIP, err = netip.ParseAddr(opts.SpoofDstIP)
		if err != nil || !expSrcIP.Is4() {
			return nil, errors.New("ipx: invalid spoof_dst_ip")
		}
	}
	prof := strings.ToLower(strings.TrimSpace(opts.Profile))
	proto, err := ProfileProtocol(prof, opts.CustomProto)
	if err != nil {
		return nil, err
	}
	outerMTU := opts.OuterMTU
	if outerMTU <= 0 {
		outerMTU = 1500
	}
	lp := opts.LocalPort
	if lp <= 0 {
		lp = 443
	}
	pp := opts.PeerPort
	if pp <= 0 {
		pp = 443
	}
	icmpType := opts.ICMPType
	if icmpType < 0 {
		icmpType = -1
	}
	var seed [8]byte
	_, _ = io.ReadFull(rand.Reader, seed[:])

	c := &Codec{
		mode:         opts.Mode,
		profile:      prof,
		protocol:     proto,
		customPacket: opts.CustomPacket,
		icmpType:     icmpType,
		icmpCode:     byte(opts.ICMPCode & 0xFF),
		listenIP:     listenIP,
		dstIP:        dstIP,
		spoofSrcIP:   srcIP,
		spoofDstIP:   expSrcIP,
		localPort:    uint16(lp),
		peerPort:     uint16(pp),
		outerMTU:     outerMTU,
		encrypted:    opts.Encrypted,
	}
	c.seqCounter.Store(binary.BigEndian.Uint32(seed[0:4]))
	c.ipIDCounter.Store(binary.BigEndian.Uint32(seed[4:8]))
	c.nonceSeq.Store(uint64(binary.BigEndian.Uint32(seed[0:4])) << 32)

	if opts.Encrypted {
		salt := opts.KDFSalt
		if salt == "" {
			salt = defaultSalt
		}
		iters := opts.KDFIterations
		if iters <= 0 {
			iters = 100000
		}
		var aead cipher.AEAD
		switch strings.ToLower(strings.TrimSpace(opts.Algorithm)) {
		case "aes-128-gcm":
			blk, berr := aes.NewCipher(pbkdf2SHA256([]byte(opts.PSK), []byte(salt), iters, 16))
			if berr != nil {
				return nil, berr
			}
			aead, err = cipher.NewGCM(blk)
		case "", "aes-256-gcm":
			blk, berr := aes.NewCipher(pbkdf2SHA256([]byte(opts.PSK), []byte(salt), iters, 32))
			if berr != nil {
				return nil, berr
			}
			aead, err = cipher.NewGCM(blk)
		case "chacha20-poly1305":
			aead, err = newChaCha20Poly1305(pbkdf2SHA256([]byte(opts.PSK), []byte(salt), iters, 32))
		default:
			return nil, errors.New("ipx: unsupported encryption algorithm")
		}
		if err != nil {
			return nil, err
		}
		c.txCipher = aead
		c.rxCipher = aead
	}
	return c, nil
}

func (c *Codec) HeaderLen() int {
	switch c.profile {
	case "tcp":
		return 40 // 20 IPv4 + 20 TCP
	case "udp", "icmp":
		return 28 // 20 IPv4 + 8 UDP/ICMP
	case "gre":
		return 24 // 20 IPv4 + 4 minimal GRE (ETH_P_IP)
	case "ipip", "bip":
		return 20 // 20 IPv4 only
	default:
		return 20
	}
}

func (c *Codec) Protocol() byte          { return c.protocol }
func (c *Codec) ListenIP() netip.Addr    { return c.listenIP }
func (c *Codec) DstIP() netip.Addr       { return c.dstIP }
func (c *Codec) ExpectedSrc() netip.Addr { return c.spoofDstIP }
func (c *Codec) LocalPort() uint16       { return c.localPort }
func (c *Codec) PeerPort() uint16        { return c.peerPort }
func (c *Codec) OuterMTU() int           { return c.outerMTU }

// ValidInnerIP validates that packet is a complete, well-formed IPv4 or IPv6 packet.
func ValidInnerIP(pkt []byte) bool {
	if len(pkt) < 20 {
		return false
	}
	switch pkt[0] >> 4 {
	case 4:
		ihl := int(pkt[0]&0x0F) * 4
		tot := int(binary.BigEndian.Uint16(pkt[2:4]))
		return ihl >= 20 && ihl <= len(pkt) && tot == len(pkt)
	case 6:
		if len(pkt) < 40 {
			return false
		}
		plen := int(binary.BigEndian.Uint16(pkt[4:6]))
		return 40+plen == len(pkt)
	default:
		return false
	}
}

func checksumAdd(sum uint64, b []byte) uint64 {
	for len(b) > 1 {
		sum += uint64(binary.BigEndian.Uint16(b))
		b = b[2:]
	}
	if len(b) == 1 {
		sum += uint64(b[0]) << 8
	}
	return sum
}

func checksumFold(sum uint64) uint16 {
	for sum>>16 != 0 {
		sum = (sum & 0xFFFF) + (sum >> 16)
	}
	return ^uint16(sum)
}

func Checksum(b []byte) uint16 {
	return checksumFold(checksumAdd(0, b))
}

func pseudoChecksum(src, dst netip.Addr, proto byte, body []byte) uint16 {
	a := src.As4()
	b := dst.As4()
	var sum uint64
	sum += uint64(binary.BigEndian.Uint16(a[0:2])) + uint64(binary.BigEndian.Uint16(a[2:4]))
	sum += uint64(binary.BigEndian.Uint16(b[0:2])) + uint64(binary.BigEndian.Uint16(b[2:4]))
	sum += uint64(proto)
	sum += uint64(len(body))
	return checksumFold(checksumAdd(sum, body))
}

// EncodeInto wraps an inner IP packet into a full raw IPv4 outer packet inside dst.
func (c *Codec) EncodeInto(dst, inner []byte) ([]byte, error) {
	if !ValidInnerIP(inner) {
		return nil, ErrMalformed
	}
	hdrLen := c.HeaderLen()
	payloadLen := len(inner)
	if c.encrypted {
		payloadLen += encOverhead
	}
	totalLen := hdrLen + payloadLen
	if totalLen > c.outerMTU {
		return nil, ErrMalformed
	}
	if cap(dst) < totalLen {
		dst = make([]byte, totalLen)
	} else {
		dst = dst[:totalLen]
	}
	for i := 0; i < hdrLen; i++ {
		dst[i] = 0
	}

	// IPv4 header (20 bytes): ttl=64, flags=0 (no DF), proto=c.protocol
	ipID := uint16(c.ipIDCounter.Add(1))
	dst[0] = 0x45
	binary.BigEndian.PutUint16(dst[2:4], uint16(totalLen))
	binary.BigEndian.PutUint16(dst[4:6], ipID)
	dst[8] = 64
	dst[9] = c.protocol
	srcA := c.spoofSrcIP.As4()
	dstA := c.dstIP.As4()
	copy(dst[12:16], srcA[:])
	copy(dst[16:20], dstA[:])

	if c.encrypted {
		ctr := c.nonceSeq.Add(1)
		var nonce [12]byte
		binary.BigEndian.PutUint64(nonce[4:12], ctr)
		copy(dst[hdrLen:hdrLen+8], nonce[4:12])
		c.txCipher.Seal(dst[hdrLen+8:hdrLen+8], nonce[:], inner, nonce[4:12])
	} else {
		copy(dst[hdrLen:], inner)
	}

	l4 := dst[20:]
	seq := c.seqCounter.Add(uint32(payloadLen))
	switch c.profile {
	case "tcp":
		binary.BigEndian.PutUint16(l4[0:2], c.localPort)
		binary.BigEndian.PutUint16(l4[2:4], c.peerPort)
		binary.BigEndian.PutUint32(l4[4:8], seq)
		binary.BigEndian.PutUint32(l4[8:12], seq+1)
		l4[12] = 0x50 // 20-byte TCP header
		l4[13] = 0x18 // PSH + ACK
		binary.BigEndian.PutUint16(l4[14:16], 14600)
		if !c.customPacket {
			binary.BigEndian.PutUint16(l4[16:18], pseudoChecksum(c.spoofSrcIP, c.dstIP, 6, l4))
		}
	case "udp":
		binary.BigEndian.PutUint16(l4[0:2], c.localPort)
		binary.BigEndian.PutUint16(l4[2:4], c.peerPort)
		if !c.customPacket {
			binary.BigEndian.PutUint16(l4[4:6], uint16(len(l4)))
			sum := pseudoChecksum(c.spoofSrcIP, c.dstIP, 17, l4)
			if sum == 0 {
				sum = 0xFFFF
			}
			binary.BigEndian.PutUint16(l4[6:8], sum)
		}
	case "icmp":
		if c.icmpType >= 0 {
			l4[0] = byte(c.icmpType)
		} else if c.mode == "server" {
			l4[0] = 0 // Echo Reply
		} else {
			l4[0] = 8 // Echo Request
		}
		l4[1] = c.icmpCode
		binary.BigEndian.PutUint16(l4[4:6], 0x4E54)
		binary.BigEndian.PutUint16(l4[6:8], uint16(seq))
		if !c.customPacket {
			binary.BigEndian.PutUint16(l4[2:4], Checksum(l4))
		}
	case "gre":
		// Minimal RFC 2784 GRE header (4 bytes): C=0, protocol = 0x0800 (IPv4)
		l4[2] = 0x08
		l4[3] = 0x00
	case "ipip", "bip":
		// Payload directly follows the 20-byte IPv4 header.
	}

	binary.BigEndian.PutUint16(dst[10:12], Checksum(dst[:20]))
	return dst, nil
}

// DecodeInto verifies an incoming outer IPv4 packet and extracts the inner IP packet into dst.
func (c *Codec) DecodeInto(dst, outer []byte) ([]byte, error) {
	if len(outer) < 20 || outer[0]>>4 != 4 {
		return nil, ErrMalformed
	}
	ihl := int(outer[0]&0x0F) * 4
	tot := int(binary.BigEndian.Uint16(outer[2:4]))
	if ihl < 20 || ihl > 60 || ihl > len(outer) || tot < ihl || tot > len(outer) || tot > c.outerMTU {
		return nil, ErrMalformed
	}
	if outer[8] == 0 || binary.BigEndian.Uint16(outer[6:8])&0x3FFF != 0 || outer[9] != c.protocol {
		return nil, ErrMalformed
	}
	if Checksum(outer[:ihl]) != 0 {
		return nil, ErrMalformed
	}
	var src4, dst4 [4]byte
	copy(src4[:], outer[12:16])
	copy(dst4[:], outer[16:20])
	src := netip.AddrFrom4(src4)
	dstAddr := netip.AddrFrom4(dst4)
	if src != c.spoofDstIP || dstAddr != c.listenIP {
		return nil, ErrMalformed
	}

	l4 := outer[ihl:tot]
	var body []byte
	switch c.profile {
	case "tcp":
		if len(l4) < 20 {
			return nil, ErrMalformed
		}
		doff := int(l4[12]>>4) * 4
		if doff < 20 || doff > len(l4) {
			return nil, ErrMalformed
		}
		if binary.BigEndian.Uint16(l4[0:2]) != c.peerPort || binary.BigEndian.Uint16(l4[2:4]) != c.localPort {
			return nil, ErrMalformed
		}
		csum := binary.BigEndian.Uint16(l4[16:18])
		if !(c.customPacket && csum == 0) && pseudoChecksum(src, dstAddr, c.protocol, l4) != 0 {
			return nil, ErrMalformed
		}
		body = l4[doff:]
	case "udp":
		if len(l4) < 8 {
			return nil, ErrMalformed
		}
		if binary.BigEndian.Uint16(l4[0:2]) != c.peerPort || binary.BigEndian.Uint16(l4[2:4]) != c.localPort {
			return nil, ErrMalformed
		}
		udpLen := int(binary.BigEndian.Uint16(l4[4:6]))
		if udpLen != len(l4) && !(c.customPacket && udpLen == 0) {
			return nil, ErrMalformed
		}
		if binary.BigEndian.Uint16(l4[6:8]) != 0 && pseudoChecksum(src, dstAddr, c.protocol, l4) != 0 {
			return nil, ErrMalformed
		}
		body = l4[8:]
	case "icmp":
		if len(l4) < 8 {
			return nil, ErrMalformed
		}
		csum := binary.BigEndian.Uint16(l4[2:4])
		if !(c.customPacket && csum == 0) && Checksum(l4) != 0 {
			return nil, ErrMalformed
		}
		body = l4[8:]
	case "gre":
		if len(l4) < 4 || l4[0]&0xF0 != 0 || l4[1]&0x07 != 0 || l4[2] != 0x08 || l4[3] != 0x00 {
			return nil, ErrMalformed
		}
		body = l4[4:]
	case "ipip", "bip":
		body = l4
	default:
		return nil, ErrMalformed
	}

	var inner []byte
	if c.encrypted {
		if len(body) < encOverhead+20 {
			return nil, ErrMalformed
		}
		var nonce [12]byte
		copy(nonce[4:12], body[0:8])
		var err error
		inner, err = c.rxCipher.Open(dst[:0], nonce[:], body[8:], body[0:8])
		if err != nil {
			return nil, ErrMalformed
		}
	} else {
		if len(body) < 20 {
			return nil, ErrMalformed
		}
		inner = append(dst[:0], body...)
	}

	if !ValidInnerIP(inner) {
		return nil, ErrMalformed
	}
	return inner, nil
}
