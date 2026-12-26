package ipx

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"encoding/binary"
	"encoding/hex"
	"testing"
)

func sampleInnerIPv4(payload []byte) []byte {
	tot := 20 + len(payload)
	pkt := make([]byte, tot)
	pkt[0] = 0x45
	binary.BigEndian.PutUint16(pkt[2:4], uint16(tot))
	pkt[8] = 64
	pkt[9] = 17 // UDP inner
	copy(pkt[12:16], []byte{10, 93, 1, 1})
	copy(pkt[16:20], []byte{10, 93, 1, 2})
	binary.BigEndian.PutUint16(pkt[10:12], Checksum(pkt[:20]))
	copy(pkt[20:], payload)
	return pkt
}

func TestPBKDF2SHA256VectorAndBifrostSalt(t *testing.T) {
	// RFC 6070 / PBKDF2-HMAC-SHA256 sanity vector: password="password", salt="salt", c=2 -> 32B
	got := pbkdf2SHA256([]byte("password"), []byte("salt"), 2, 32)
	want := []byte{
		0xae, 0x4d, 0x0c, 0x95, 0xaf, 0x6b, 0x46, 0xd3,
		0x2d, 0x0a, 0xdf, 0xf9, 0x28, 0xf0, 0x6d, 0xd0,
		0x2a, 0x30, 0x3f, 0x8e, 0xf3, 0xc2, 0x51, 0xdf,
		0xd6, 0xe2, 0xd8, 0x5a, 0x95, 0x47, 0x4c, 0x43,
	}
	if !bytes.Equal(got, want) {
		t.Fatalf("PBKDF2 mismatch: got %x want %x", got, want)
	}
}

func TestRFC8439ChaCha20Poly1305Vector(t *testing.T) {
	// Official RFC 8439 Section 2.8.2 AEAD test vector.
	key, _ := hex.DecodeString("808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f")
	nonce, _ := hex.DecodeString("070000004041424344454647")
	aad, _ := hex.DecodeString("50515253c0c1c2c3c4c5c6c7")
	plaintext := []byte("Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it.")
	wantCT, _ := hex.DecodeString(
		"d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d6" +
			"3dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b36" +
			"92ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc" +
			"3ff4def08e4b7a9de576d26586cec64b6116",
	)
	wantTag, _ := hex.DecodeString("1ae10b594f09e26a7e902ecbd0600691")

	aead, err := newChaCha20Poly1305(key)
	if err != nil {
		t.Fatal(err)
	}
	sealed := aead.Seal(nil, nonce, plaintext, aad)
	wantFull := append(append([]byte{}, wantCT...), wantTag...)
	if !bytes.Equal(sealed, wantFull) {
		t.Fatalf("RFC 8439 Seal mismatch:\n got: %x\nwant: %x", sealed, wantFull)
	}
	opened, err := aead.Open(nil, nonce, sealed, aad)
	if err != nil || !bytes.Equal(opened, plaintext) {
		t.Fatalf("RFC 8439 Open failed: err=%v", err)
	}
	// Flip a byte in AAD and confirm authentication fails.
	badAAD := append([]byte{}, aad...)
	badAAD[0] ^= 0x01
	if _, err := aead.Open(nil, nonce, sealed, badAAD); err == nil {
		t.Fatal("expected authentication failure on modified AAD")
	}
}

func TestAllProfilesRawAndEncryptedRoundTrip(t *testing.T) {
	inner := sampleInnerIPv4([]byte("hello-nonetun-ipx-payload"))
	profiles := []string{"tcp", "udp", "icmp", "ipip", "gre", "bip"}

	for _, prof := range profiles {
		for _, enc := range []bool{false, true} {
			alg := "aes-256-gcm"
			if enc && prof == "gre" {
				alg = "aes-128-gcm"
			} else if enc && prof == "udp" {
				alg = "chacha20-poly1305"
			}
			cli, err := NewCodec(CodecOptions{
				Mode:          "client",
				Profile:       prof,
				ListenIP:      "198.51.100.10",
				DstIP:         "203.0.113.20",
				SpoofSrcIP:    "192.0.2.10",
				SpoofDstIP:    "192.0.2.20",
				LocalPort:     443,
				PeerPort:      443,
				OuterMTU:      1500,
				Encrypted:     enc,
				PSK:           "shared_secret_999",
				Algorithm:     alg,
				KDFIterations: 1000,
			})
			if err != nil {
				t.Fatalf("client codec(%s, enc=%v): %v", prof, enc, err)
			}
			srv, err := NewCodec(CodecOptions{
				Mode:          "server",
				Profile:       prof,
				ListenIP:      "203.0.113.20",
				DstIP:         "198.51.100.10",
				SpoofSrcIP:    "192.0.2.20",
				SpoofDstIP:    "192.0.2.10",
				LocalPort:     443,
				PeerPort:      443,
				OuterMTU:      1500,
				Encrypted:     enc,
				PSK:           "shared_secret_999",
				Algorithm:     alg,
				KDFIterations: 1000,
			})
			if err != nil {
				t.Fatalf("server codec(%s, enc=%v): %v", prof, enc, err)
			}

			outer, err := cli.EncodeInto(nil, inner)
			if err != nil {
				t.Fatalf("EncodeInto(%s, enc=%v): %v", prof, enc, err)
			}

			// Simulate network delivery rewriting destination IP from dstIP to spoofed-or-real match:
			// srv expects DstAddr == srv.listenIP (203.0.113.20), Src == srv.spoofDstIP (192.0.2.10).
			dec, err := srv.DecodeInto(nil, outer)
			if err != nil {
				t.Fatalf("DecodeInto(%s, enc=%v): %v", prof, enc, err)
			}
			if !bytes.Equal(dec, inner) {
				t.Fatalf("payload mismatch for %s enc=%v", prof, enc)
			}

			if enc {
				// Verify exact nonetunnel wire interop: PBKDF2("bifrost-udp-crypto-v1") + 8B counter AAD || AEAD.
				body := outer[cli.HeaderLen():]
				keyLen := 32
				if alg == "aes-128-gcm" {
					keyLen = 16
				}
				rawKey := pbkdf2SHA256([]byte("shared_secret_999"), []byte("bifrost-udp-crypto-v1"), 1000, keyLen)
				var aead cipher.AEAD
				if alg == "chacha20-poly1305" {
					aead, _ = newChaCha20Poly1305(rawKey)
				} else {
					blk, _ := aes.NewCipher(rawKey)
					aead, _ = cipher.NewGCM(blk)
				}
				var nonce [12]byte
				copy(nonce[4:12], body[0:8])
				plain, err := aead.Open(nil, nonce[:], body[8:], body[0:8])
				if err != nil || !bytes.Equal(plain, inner) {
					t.Fatalf("wire format interop check failed for %s/%s: %v", prof, alg, err)
				}
			}
		}
	}
}

func TestCustomPacketZeroChecksum(t *testing.T) {
	inner := sampleInnerIPv4([]byte("custom-pkt-body"))
	cli, err := NewCodec(CodecOptions{
		Mode: "client", Profile: "tcp", CustomPacket: true,
		ListenIP: "198.51.100.10", DstIP: "203.0.113.20",
	})
	if err != nil {
		t.Fatal(err)
	}
	srv, err := NewCodec(CodecOptions{
		Mode: "server", Profile: "tcp", CustomPacket: true,
		ListenIP: "203.0.113.20", DstIP: "198.51.100.10",
	})
	if err != nil {
		t.Fatal(err)
	}
	outer, err := cli.EncodeInto(nil, inner)
	if err != nil {
		t.Fatal(err)
	}
	if binary.BigEndian.Uint16(outer[36:38]) != 0 {
		t.Fatalf("expected omitted TCP checksum (0), got %x", outer[36:38])
	}
	dec, err := srv.DecodeInto(nil, outer)
	if err != nil || !bytes.Equal(dec, inner) {
		t.Fatalf("customPacket decode failed: %v", err)
	}

	// Verify ICMP non-0x4E54 arbitrary ID compatibility (matches original nonetunnel sender).
	icli, err := NewCodec(CodecOptions{
		Mode: "client", Profile: "icmp", Encrypted: true, PSK: "icmp_psk_test",
		KDFIterations: 100, ListenIP: "198.51.100.10", DstIP: "203.0.113.20",
	})
	if err != nil {
		t.Fatal(err)
	}
	isrv, err := NewCodec(CodecOptions{
		Mode: "server", Profile: "icmp", Encrypted: true, PSK: "icmp_psk_test",
		KDFIterations: 100, ListenIP: "203.0.113.20", DstIP: "198.51.100.10",
	})
	if err != nil {
		t.Fatal(err)
	}
	iout, err := icli.EncodeInto(nil, inner)
	if err != nil {
		t.Fatal(err)
	}
	// Replace ICMP Identifier (bytes 24..26) with arbitrary PID-like ID and recompute ICMP checksum.
	iout[24], iout[25] = 0x12, 0x34
	iout[22], iout[23] = 0, 0
	binary.BigEndian.PutUint16(iout[22:24], Checksum(iout[20:]))
	idec, err := isrv.DecodeInto(nil, iout)
	if err != nil || !bytes.Equal(idec, inner) {
		t.Fatalf("ICMP non-0x4E54 identifier interop failed: %v", err)
	}
}

func TestTPacketProfilesAndFallbacks(t *testing.T) {
	p := ResolveTPacketProfile("high_throughput")
	if p.Version != 2 || p.BlockSize != 4194304 || p.BlockNr != 256 {
		t.Fatalf("unexpected HighThroughput preset: %+v", p)
	}
	capSpec := ResolveTPacketProfile("capture")
	if capSpec.Version != 3 || capSpec.BlockSize != 8388608 || capSpec.BlockNr != 512 {
		t.Fatalf("unexpected Capture preset: %+v", capSpec)
	}
	fb := TPacketFallbacks(p)
	if len(fb) < 3 {
		t.Fatalf("expected step-down fallbacks, got %d", len(fb))
	}
}
