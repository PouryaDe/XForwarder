// Genuine outer-profile/checksum tests by ir_spoof; https://t.me/ir_spoof.
package ipx

import (
	"bytes"
	"encoding/binary"
	"testing"
)

func TestInternetChecksumKnownVectors(t *testing.T) {
	for _, test := range []struct {
		data     []byte
		expected uint16
	}{
		{[]byte{}, 0xffff},
		{[]byte{0, 1, 0xf2, 3, 0xf4, 0xf5, 0xf6, 0xf7}, 0x220d},
		{[]byte("123456789"), 0xf62a},
	} {
		if actual := Checksum(test.data); actual != test.expected {
			t.Fatalf("checksum=%04x, expected=%04x", actual, test.expected)
		}
	}
}

func TestSixOuterProfilesAndStrictAdmission(t *testing.T) {
	protocols := map[string]byte{"icmp": 1, "ipip": 4, "tcp": 6, "udp": 17, "gre": 47, "bip": 58}
	for profile, protocol := range protocols {
		t.Run(profile, func(t *testing.T) {
			a, b := pair(profile, "aes256")
			tx, err := NewCodec(a)
			if err != nil {
				t.Fatal(err)
			}
			rx, err := NewCodec(b)
			if err != nil {
				t.Fatal(err)
			}
			payload := bytes.Repeat([]byte{0xa5}, 100)
			packet, err := tx.Encode(payload, 37)
			if err != nil {
				t.Fatal(err)
			}
			if packet[9] != protocol || Checksum(packet[:20]) != 0 {
				t.Fatal("wrong IPv4 profile or checksum")
			}
			if len(packet) != 20+profileHeader(profile)+len(payload) {
				t.Fatal("outer subheader missing")
			}
			value, err := rx.Decode(packet)
			if err != nil || !bytes.Equal(value, payload) {
				t.Fatal("outer record roundtrip failed", err)
			}
			for _, index := range []int{0, 2, 6, 9, 10, 12, 16} {
				bad := append([]byte(nil), packet...)
				bad[index] ^= 1
				if _, err = rx.Decode(bad); err == nil {
					t.Fatalf("bad IPv4 field %d accepted", index)
				}
			}
			if profile == "tcp" || profile == "udp" || profile == "icmp" {
				bad := append([]byte(nil), packet...)
				bad[len(bad)-1] ^= 1
				if _, err = rx.Decode(bad); err == nil {
					t.Fatal("bad transport checksum accepted")
				}
			}
			if profile == "gre" && binary.BigEndian.Uint32(packet[20:24]) != 0x00000800 {
				t.Fatal("GRE header not real version-zero IPv4 encapsulation")
			}
		})
	}
}

func TestPairedSpoofUsesRealDestinationAndExpectedPeerSource(t *testing.T) {
	a, b := pair("tcp", "aes256")
	a.SpoofSrcIP = "198.51.100.9"
	b.SpoofDstIP = a.SpoofSrcIP
	b.SpoofSrcIP = "203.0.113.9"
	a.SpoofDstIP = b.SpoofSrcIP
	tx, _ := NewCodec(a)
	rx, _ := NewCodec(b)
	p, _ := tx.Encode(bytes.Repeat([]byte{7}, 100), 3)
	if !bytes.Equal(p[12:16], []byte{198, 51, 100, 9}) || !bytes.Equal(p[16:20], []byte{192, 0, 2, 2}) {
		t.Fatal("spoof changed real destination")
	}
	if _, err := rx.Decode(p); err != nil {
		t.Fatal("paired expected spoof was not admitted", err)
	}
	b.SpoofDstIP = ""
	wrong, _ := NewCodec(b)
	if _, err := wrong.Decode(p); err == nil {
		t.Fatal("unconfigured spoof source admitted")
	}
}

func TestBIPProtocolAndConfigurationValidation(t *testing.T) {
	a, _ := pair("bip", "aes256")
	a.Protocol = 99
	c, err := NewCodec(a)
	if err != nil {
		t.Fatal(err)
	}
	p, _ := c.Encode(bytes.Repeat([]byte{1}, 80), 1)
	if p[9] != 99 {
		t.Fatal("custom BIP protocol ignored")
	}
	a.Protocol = 17
	if err = Validate(a); err == nil {
		t.Fatal("BIP structured-protocol collision admitted")
	}
	a, _ = pair("udp", "aes256")
	a.Protocol = 99
	if err = Validate(a); err == nil {
		t.Fatal("malformed UDP protocol override admitted")
	}
	for _, change := range []func(*Config){func(c *Config) { c.LocalIP = "0.0.0.0" }, func(c *Config) { c.PeerIP = "example.com" }, func(c *Config) { c.LocalIP = c.PeerIP }, func(c *Config) { c.LocalTUN = "198.18.0.1" }, func(c *Config) { c.Role = "both" }, func(c *Config) { c.Key = "password" }, func(c *Config) { c.KDFIterations = 1 }, func(c *Config) { c.OuterMTU = 10 }, func(c *Config) { c.Algorithm = "none" }} {
		copy := a
		copy.Protocol = 0
		change(&copy)
		if Validate(copy) == nil {
			t.Fatal("invalid configuration accepted")
		}
	}
}

func TestExplicitICMPTypeCodeAndImmutablePointers(t *testing.T) {
	a, b := pair("icmp", "aes256")
	typeValue, codeValue := uint8(13), uint8(7)
	a.ICMPType, a.ICMPCode = &typeValue, &codeValue
	b.PeerICMPType, b.PeerICMPCode = &typeValue, &codeValue
	tx, err := NewCodec(a)
	if err != nil {
		t.Fatal(err)
	}
	rx, err := NewCodec(b)
	if err != nil {
		t.Fatal(err)
	}
	typeValue, codeValue = 12, 8
	packet, err := tx.Encode(bytes.Repeat([]byte{5}, 100), 1)
	if err != nil {
		t.Fatal(err)
	}
	if packet[20] != 13 || packet[21] != 7 || Checksum(packet[20:]) != 0 {
		t.Fatal("explicit ICMP header or immutable configuration failed")
	}
	if _, err = rx.Decode(packet); err != nil {
		t.Fatal("configured peer ICMP override rejected", err)
	}
	_, defaultPeer := pair("icmp", "aes256")
	defaultCodec, _ := NewCodec(defaultPeer)
	if _, err = defaultCodec.Decode(packet); err == nil {
		t.Fatal("unexpected ICMP type/code admitted")
	}
}

func TestTCPStealthFlagsAckAndHandshake(t *testing.T) {
	a, b := pair("tcp", "aes256")
	tx, err := NewCodec(a)
	if err != nil {
		t.Fatal(err)
	}
	rx, err := NewCodec(b)
	if err != nil {
		t.Fatal(err)
	}
	// 1. SYN with 40-byte Linux TCP options
	syn := tx.EncodeTCPControl(nil, TCPMeta{Seq: 1000, Ack: 0, Flags: 0x02, Window: 64240, IPID: 42}, true, 123456, 0)
	if len(syn) != 60 || syn[20+12] != 0xa0 || syn[20+13] != 0x02 {
		t.Fatalf("unexpected SYN shape: len=%d doff=0x%x flags=0x%x", len(syn), syn[20+12], syn[20+13])
	}
	payload, flags, peerSeq, peerLen, tsVal, err := rx.DecodeTCPMeta(syn)
	if err != nil || payload != nil || flags != 0x02 || peerSeq != 1000 || peerLen != 0 || tsVal != 123456 {
		t.Fatalf("SYN decode failed: err=%v flags=0x%x seq=%d len=%d ts=%d", err, flags, peerSeq, peerLen, tsVal)
	}
	// 2. SYN-ACK reply echoing peer TSval
	synAck := rx.EncodeTCPControl(nil, TCPMeta{Seq: 5000, Ack: peerSeq + 1, Flags: 0x12, Window: 65160, IPID: 7}, true, 7890, tsVal)
	payload, flags, peerSeq, _, tsVal2, err := tx.DecodeTCPMeta(synAck)
	if err != nil || payload != nil || flags != 0x12 || peerSeq != 5000 || tsVal2 != 7890 {
		t.Fatalf("SYN-ACK decode failed: err=%v flags=0x%x seq=%d ts=%d", err, flags, peerSeq, tsVal2)
	}
	// 3. Data packets with pure ACK (0x10) and PSH+ACK (0x18), advancing Ack & custom Window
	for _, f := range []byte{0x10, 0x18} {
		data := bytes.Repeat([]byte{0xab}, 120)
		pkt, perr := tx.EncodeWithMetaInto(nil, data, TCPMeta{Seq: 1001, Ack: 5001, Flags: f, Window: 502, IPID: 43})
		if perr != nil {
			t.Fatal(perr)
		}
		if pkt[20+13] != f || binary.BigEndian.Uint32(pkt[20+8:20+12]) != 5001 || binary.BigEndian.Uint16(pkt[20+14:20+16]) != 502 {
			t.Fatalf("TCP metadata mismatch for flags 0x%x", f)
		}
		out, dflags, dseq, dlen, _, derr := rx.DecodeTCPMeta(pkt)
		if derr != nil || !bytes.Equal(out, data) || dflags != f || dseq != 1001 || dlen != 120 {
			t.Fatalf("DecodeTCPMeta data failed: err=%v flags=0x%x seq=%d len=%d", derr, dflags, dseq, dlen)
		}
	}
}

func TestTCPMetaEdgeCasesAndFlagRejection(t *testing.T) {
	a, b := pair("tcp", "aes256")
	tx, _ := NewCodec(a)
	rx, _ := NewCodec(b)
	// Verify default zero-value normalization in EncodeWithMetaInto
	data := bytes.Repeat([]byte{0x5a}, 80)
	pkt, err := tx.EncodeWithMetaInto(nil, data, TCPMeta{Seq: 99})
	if err != nil {
		t.Fatal(err)
	}
	if pkt[20+13] != 0x18 || binary.BigEndian.Uint32(pkt[20+8:20+12]) != 1 || binary.BigEndian.Uint16(pkt[20+14:20+16]) != 29200 {
		t.Fatal("EncodeWithMetaInto defaults not applied")
	}
	// Reject invalid TCP flags (RST, FIN, SYN+FIN, SYN with payload)
	for _, badFlags := range []byte{0x04, 0x01, 0x03, 0x00, 0x20} {
		bad := tx.EncodeTCPControl(nil, TCPMeta{Seq: 1, Ack: 1, Flags: badFlags, Window: 1024, IPID: 1}, false, 0, 0)
		if _, _, _, _, _, err := rx.DecodeTCPMeta(bad); err == nil {
			t.Fatalf("invalid control flag 0x%x admitted", badFlags)
		}
	}
	// Reject data packet carrying SYN flag (0x02)
	badData := append([]byte(nil), pkt...)
	badData[20+13] = 0x02
	badData[20+16], badData[20+17] = 0, 0
	srcAddr := rx.s.expectedSource
	dstAddr := rx.s.local
	binary.BigEndian.PutUint16(badData[20+16:20+18], transportChecksum(srcAddr, dstAddr, 6, badData[20:]))
	if _, _, _, _, _, err := rx.DecodeTCPMeta(badData); err == nil {
		t.Fatal("SYN flag with payload admitted")
	}
	// Reject corrupted TCP data offset (< 5)
	badOff := append([]byte(nil), pkt...)
	badOff[20+12] = 0x40
	badOff[20+16], badOff[20+17] = 0, 0
	binary.BigEndian.PutUint16(badOff[20+16:20+18], transportChecksum(srcAddr, dstAddr, 6, badOff[20:]))
	if _, _, _, _, _, err := rx.DecodeTCPMeta(badOff); err == nil {
		t.Fatal("invalid TCP data offset < 20 admitted")
	}
}
