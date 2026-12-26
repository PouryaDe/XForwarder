package config

import "testing"

func TestParseTOMLAllProfilesAndDefaults(t *testing.T) {
	for _, prof := range []string{"tcp", "udp", "icmp", "ipip", "gre", "bip"} {
		src := `
[transport]
type = "tun"

[tun]
encapsulation = "ipx"
name = "nonet1"
local_addr = "10.93.1.1/30"
remote_addr = "10.93.1.2"

[ipx]
mode = "client"
profile = "` + prof + `"
listen_ip = "198.51.100.10"
dst_ip = "203.0.113.20"

[security]
enable_encryption = true
psk = "secret_psk_123"
algorithm = "aes-128-gcm"
`
		cfg, err := ParseTOML(src)
		if err != nil {
			t.Fatalf("ParseTOML(%s) failed: %v", prof, err)
		}
		if cfg.IPX.Profile != prof {
			t.Fatalf("profile mismatch: got %q want %q", cfg.IPX.Profile, prof)
		}
		if cfg.Security.Algorithm != "aes-128-gcm" || cfg.Security.KDFIterations != DefaultKDFIterations {
			t.Fatalf("unexpected security defaults: %+v", cfg.Security)
		}
		if cfg.Tuning.BatchSize != DefaultBatchSize || cfg.Tuning.BatchTimeoutMs != DefaultBatchTimeoutMs {
			t.Fatalf("unexpected tuning defaults: %+v", cfg.Tuning)
		}
		if cfg.IPX.ICMPType != -1 {
			t.Fatalf("expected unset ICMPType=-1, got %d", cfg.IPX.ICMPType)
		}
	}
}

func TestParseTOMLRejectsInvalidProfileAndAlgo(t *testing.T) {
	_, err := ParseTOML(`
[tun]
local_addr = "10.93.1.1/30"
remote_addr = "10.93.1.2"
[ipx]
mode = "server"
profile = "sctp"
listen_ip = "198.51.100.10"
dst_ip = "203.0.113.20"
`)
	if err == nil {
		t.Fatal("expected unsupported profile error")
	}

	_, err = ParseTOML(`
[tun]
local_addr = "10.93.1.1/30"
remote_addr = "10.93.1.2"
[ipx]
mode = "server"
profile = "ipip"
listen_ip = "198.51.100.10"
dst_ip = "203.0.113.20"
[security]
enable_encryption = true
psk = "secret_psk_123"
algorithm = "des-cbc"
`)
	if err == nil {
		t.Fatal("expected unsupported algorithm error")
	}
}

func TestParseTOMLParityFieldsAndChaCha20(t *testing.T) {
	if DefaultKDFSalt != "bifrost-udp-crypto-v1" {
		t.Fatalf("DefaultKDFSalt mismatch: got %q", DefaultKDFSalt)
	}
	cfg, err := ParseTOML(`
[tun]
local_addr = "10.93.1.1/30"
remote_addr = "10.93.1.2"
[ipx]
mode = "client"
profile = "bip"
listen_ip = "198.51.100.10"
dst_ip = "203.0.113.20"
tcp_mss = 1360
[security]
enable_encryption = true
psk = "secret_psk_123"
algorithm = "chacha20-poly1305"
[tuning]
buffer_profile = "ultra_low_cpu"
ring_size = 64
frame_size = 2048
write_timeout_ms = 5
read_timeout = 10
[ports]
forwarder = "backhaul"
mapping = ["8080=10.93.1.2:8080", "443:tcp=10.93.1.2:8443"]
`)
	if err != nil {
		t.Fatalf("ParseTOML parity fields failed: %v", err)
	}
	if cfg.Security.Algorithm != "chacha20-poly1305" || cfg.Security.KDFSalt != "bifrost-udp-crypto-v1" {
		t.Fatalf("unexpected security config: %+v", cfg.Security)
	}
	if cfg.Tuning.BufferProfile != "ultra_low_cpu" || cfg.Tuning.RingSize != 64 || cfg.IPX.TCPMSS != 1360 {
		t.Fatalf("unexpected tuning/ipx fields: %+v %+v", cfg.Tuning, cfg.IPX)
	}
	if cfg.Ports.Forwarder != "backhaul" || len(cfg.Ports.Mapping) != 2 {
		t.Fatalf("unexpected ports config: %+v", cfg.Ports)
	}

	_, err = ParseTOML(`
[tun]
local_addr = "10.93.1.1/30"
remote_addr = "10.93.1.2"
[ipx]
mode = "server"
profile = "tcp"
listen_ip = "198.51.100.10"
dst_ip = "203.0.113.20"
[tuning]
ring_size = 50
`)
	if err == nil {
		t.Fatal("expected non-power-of-two ring_size error")
	}
}
