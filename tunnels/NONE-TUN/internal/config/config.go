// Zero-dependency configuration loader and validator for NONE-TUN (Raw IPX TUN).
package config

import (
	"errors"
	"fmt"
	"net/netip"
	"os"
	"strconv"
	"strings"
)

const (
	DefaultMTU               = 1320
	DefaultOuterMTU          = 1500
	DefaultPort              = 443
	DefaultHealthPort        = 53
	DefaultHeartbeatInterval = 10
	DefaultHeartbeatTimeout  = 25
	DefaultChannelSize       = 2048
	DefaultBatchSize         = 64
	DefaultBatchTimeoutMs    = 2
	DefaultAlgorithm         = "aes-256-gcm"
	DefaultKDFIterations     = 100000
	DefaultKDFSalt           = "bifrost-udp-crypto-v1"
)

type Transport struct {
	Type              string
	HeartbeatInterval int
	HeartbeatTimeout  int
}

type TUN struct {
	Encapsulation string
	Name          string
	LocalAddr     string
	RemoteAddr    string
	HealthPort    int
	MTU           int
	Routes        []string
}

type IPX struct {
	Mode         string
	Profile      string
	ListenIP     string
	DstIP        string
	SpoofSrcIP   string
	SpoofDstIP   string
	Interface    string
	LocalPort    int
	PeerPort     int
	OuterMTU     int
	CustomPacket bool
	CustomProto  int
	ICMPType     int
	ICMPCode     int
	TCPMSS       int
}

type Security struct {
	EnableEncryption bool
	PSK              string
	Algorithm        string
	KDFIterations    int
	KDFSalt          string
}

type Tuning struct {
	AutoTuning     bool
	TuningProfile  string
	TPacketProfile string
	BufferProfile  string
	Workers        int
	ChannelSize    int
	SendBuffer     int
	RecvBuffer     int
	RingSize       int
	FrameSize      int
	WriteTimeoutMs int
	ReadTimeout    int
	BatchSize      int
	BatchTimeoutMs int
}

type Logging struct {
	Level string
}

type Ports struct {
	Forwarder string
	Mapping   []string
}

type Config struct {
	Transport Transport
	TUN       TUN
	IPX       IPX
	Security  Security
	Tuning    Tuning
	Logging   Logging
	Ports     Ports
	hasType   bool
	hasICMP   bool
}

// Defaults fills unset configuration fields with production-safe defaults.
func (c *Config) Defaults() {
	if c.Transport.Type == "" {
		c.Transport.Type = "tun"
	}
	if c.Transport.HeartbeatInterval <= 0 {
		c.Transport.HeartbeatInterval = DefaultHeartbeatInterval
	}
	if c.Transport.HeartbeatTimeout <= 0 {
		c.Transport.HeartbeatTimeout = DefaultHeartbeatTimeout
	}
	if c.TUN.Encapsulation == "" {
		c.TUN.Encapsulation = "ipx"
	}
	if c.TUN.Name == "" {
		c.TUN.Name = "NONET"
	}
	if c.TUN.MTU == 0 {
		c.TUN.MTU = DefaultMTU
	}
	if c.IPX.Profile == "" {
		c.IPX.Profile = "tcp"
	}
	if c.IPX.LocalPort == 0 {
		c.IPX.LocalPort = DefaultPort
	}
	if c.IPX.PeerPort == 0 {
		c.IPX.PeerPort = DefaultPort
	}
	if c.IPX.OuterMTU == 0 {
		c.IPX.OuterMTU = DefaultOuterMTU
	}
	if !c.hasType {
		c.IPX.ICMPType = -1
	}
	if c.Security.Algorithm == "" {
		c.Security.Algorithm = DefaultAlgorithm
	}
	if c.Security.KDFIterations <= 0 {
		c.Security.KDFIterations = DefaultKDFIterations
	}
	if c.Security.KDFSalt == "" {
		c.Security.KDFSalt = DefaultKDFSalt
	}
	if c.Tuning.TuningProfile == "" {
		c.Tuning.TuningProfile = "fast"
	}
	if c.Tuning.TPacketProfile == "" {
		c.Tuning.TPacketProfile = "balanced"
	}
	if c.Tuning.BufferProfile == "" {
		c.Tuning.BufferProfile = "balanced"
	}
	if c.Tuning.ChannelSize <= 0 {
		c.Tuning.ChannelSize = DefaultChannelSize
	}
	if c.Tuning.BatchSize <= 0 {
		c.Tuning.BatchSize = DefaultBatchSize
	}
	if c.Tuning.BatchTimeoutMs <= 0 {
		c.Tuning.BatchTimeoutMs = DefaultBatchTimeoutMs
	}
	if c.Logging.Level == "" {
		c.Logging.Level = "info"
	}
	if c.Ports.Forwarder == "" {
		c.Ports.Forwarder = "nonet"
	}
}

func validIfaceName(s string) bool {
	if len(s) < 1 || len(s) > 15 {
		return false
	}
	for i := 0; i < len(s); i++ {
		ch := s[i]
		if (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') {
			continue
		}
		if i > 0 && ((ch >= '0' && ch <= '9') || ch == '_' || ch == '-' || ch == '.') {
			continue
		}
		return false
	}
	return true
}

func validOuterIPv4(s string) error {
	ip, err := netip.ParseAddr(strings.TrimSpace(s))
	if err != nil || !ip.Is4() || ip.IsUnspecified() || ip.IsMulticast() || ip == netip.AddrFrom4([4]byte{255, 255, 255, 255}) {
		return fmt.Errorf("invalid unicast IPv4 address: %q", s)
	}
	return nil
}

// Validate verifies all transport, TUN, IPX, spoof, and security invariants.
func (c Config) Validate() error {
	if strings.ToLower(c.Transport.Type) != "tun" {
		return fmt.Errorf("unsupported transport.type %q (expected 'tun')", c.Transport.Type)
	}
	if strings.ToLower(c.TUN.Encapsulation) != "ipx" {
		return fmt.Errorf("unsupported tun.encapsulation %q (expected 'ipx')", c.TUN.Encapsulation)
	}
	if !validIfaceName(c.TUN.Name) {
		return fmt.Errorf("invalid tun.name %q", c.TUN.Name)
	}
	if c.TUN.MTU < 576 || c.TUN.MTU > 65535 {
		return fmt.Errorf("invalid tun.mtu %d (expected 576..65535)", c.TUN.MTU)
	}
	if c.TUN.HealthPort < 0 || c.TUN.HealthPort > 65535 {
		return fmt.Errorf("invalid tun.health_port %d", c.TUN.HealthPort)
	}
	localPfx, err := netip.ParsePrefix(strings.TrimSpace(c.TUN.LocalAddr))
	if err != nil || !localPfx.Addr().Is4() {
		return fmt.Errorf("invalid tun.local_addr CIDR %q", c.TUN.LocalAddr)
	}
	remoteAddrStr := strings.TrimSpace(c.TUN.RemoteAddr)
	var remoteIP netip.Addr
	if pfx, perr := netip.ParsePrefix(remoteAddrStr); perr == nil {
		remoteIP = pfx.Addr()
	} else if addr, aerr := netip.ParseAddr(remoteAddrStr); aerr == nil {
		remoteIP = addr
	} else {
		return fmt.Errorf("invalid tun.remote_addr %q", c.TUN.RemoteAddr)
	}
	if !remoteIP.Is4() || remoteIP == localPfx.Addr() {
		return errors.New("tun.remote_addr must be a distinct IPv4 address")
	}

	mode := strings.ToLower(strings.TrimSpace(c.IPX.Mode))
	if mode != "client" && mode != "server" {
		return fmt.Errorf("ipx.mode must be 'client' or 'server', got %q", c.IPX.Mode)
	}
	prof := strings.ToLower(strings.TrimSpace(c.IPX.Profile))
	switch prof {
	case "tcp", "udp", "icmp", "ipip", "gre", "bip":
	default:
		return fmt.Errorf("ipx.profile must be 'tcp', 'udp', 'icmp', 'ipip', 'gre', or 'bip', got %q", c.IPX.Profile)
	}
	if c.IPX.CustomProto < 0 || c.IPX.CustomProto > 255 {
		return errors.New("ipx.custom_proto must be in 0..255")
	}
	if c.IPX.ICMPType < -1 || c.IPX.ICMPType > 255 {
		return errors.New("ipx.icmp_type must be in -1..255")
	}
	if c.IPX.ICMPCode < 0 || c.IPX.ICMPCode > 255 {
		return errors.New("ipx.icmp_code must be in 0..255")
	}
	if err := validOuterIPv4(c.IPX.ListenIP); err != nil {
		return fmt.Errorf("ipx.listen_ip: %w", err)
	}
	if err := validOuterIPv4(c.IPX.DstIP); err != nil {
		return fmt.Errorf("ipx.dst_ip: %w", err)
	}
	if c.IPX.ListenIP == c.IPX.DstIP {
		return errors.New("ipx.listen_ip and ipx.dst_ip must differ")
	}
	if strings.TrimSpace(c.IPX.SpoofSrcIP) != "" {
		if err := validOuterIPv4(c.IPX.SpoofSrcIP); err != nil {
			return fmt.Errorf("ipx.spoof_src_ip: %w", err)
		}
	}
	if strings.TrimSpace(c.IPX.SpoofDstIP) != "" {
		if err := validOuterIPv4(c.IPX.SpoofDstIP); err != nil {
			return fmt.Errorf("ipx.spoof_dst_ip: %w", err)
		}
	}
	if c.IPX.Interface != "" && !validIfaceName(c.IPX.Interface) {
		return fmt.Errorf("invalid ipx.interface %q", c.IPX.Interface)
	}
	if c.IPX.LocalPort < 1 || c.IPX.LocalPort > 65535 || c.IPX.PeerPort < 1 || c.IPX.PeerPort > 65535 {
		return errors.New("ipx ports must be in 1..65535")
	}
	if c.IPX.OuterMTU < 576 || c.IPX.OuterMTU > 9000 {
		return errors.New("ipx.outer_mtu must be in 576..9000")
	}
	if c.Security.EnableEncryption {
		if len(strings.TrimSpace(c.Security.PSK)) < 4 {
			return errors.New("security.psk (min 4 chars) is required when enable_encryption = true")
		}
		switch strings.ToLower(strings.TrimSpace(c.Security.Algorithm)) {
		case "aes-128-gcm", "aes-256-gcm", "chacha20-poly1305":
		default:
			return fmt.Errorf("security.algorithm must be 'aes-128-gcm', 'aes-256-gcm', or 'chacha20-poly1305', got %q", c.Security.Algorithm)
		}
		if c.Security.KDFIterations < 1 {
			return errors.New("security.kdf_iterations must be >= 1")
		}
	}
	if c.Tuning.Workers < 0 || c.Tuning.Workers > 256 {
		return errors.New("tuning.workers must be in 0..256")
	}
	if c.Tuning.RingSize < 0 || (c.Tuning.RingSize > 0 && (c.Tuning.RingSize&(c.Tuning.RingSize-1)) != 0) {
		return errors.New("tuning.ring_size must be a power of two when > 0")
	}
	if c.Tuning.BatchSize < 1 || c.Tuning.BatchSize > 8192 {
		return errors.New("tuning.batch_size must be in 1..8192")
	}
	switch strings.ToLower(strings.TrimSpace(c.Ports.Forwarder)) {
	case "", "nonet", "backhaul", "iptables":
	default:
		return fmt.Errorf("ports.forwarder must be 'nonet', 'backhaul', or 'iptables', got %q", c.Ports.Forwarder)
	}
	return nil
}

// Load reads and parses a TOML configuration file without external dependencies.
func Load(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, err
	}
	return ParseTOML(string(data))
}

// ParseTOML parses the subset of TOML used by NONE-TUN config files.
func ParseTOML(src string) (Config, error) {
	var c Config
	lines := strings.Split(strings.ReplaceAll(src, "\r\n", "\n"), "\n")
	section := ""
	var arrayBuf strings.Builder
	arrayKey := ""
	inArray := false

	for lineNo := 0; lineNo < len(lines); lineNo++ {
		raw := stripTOMLComment(lines[lineNo])
		line := strings.TrimSpace(raw)
		if line == "" {
			continue
		}
		if inArray {
			arrayBuf.WriteByte(' ')
			arrayBuf.WriteString(line)
			if strings.Contains(line, "]") {
				inArray = false
				if err := applyTOMLField(&c, section, arrayKey, arrayBuf.String()); err != nil {
					return Config{}, fmt.Errorf("line %d: %w", lineNo+1, err)
				}
				arrayBuf.Reset()
				arrayKey = ""
			}
			continue
		}
		if strings.HasPrefix(line, "[") && strings.HasSuffix(line, "]") {
			section = strings.ToLower(strings.TrimSpace(line[1 : len(line)-1]))
			continue
		}
		eq := strings.IndexByte(line, '=')
		if eq < 0 {
			return Config{}, fmt.Errorf("line %d: expected key = value", lineNo+1)
		}
		key := strings.ToLower(strings.TrimSpace(line[:eq]))
		val := strings.TrimSpace(line[eq+1:])
		if strings.HasPrefix(val, "[") && !strings.Contains(val, "]") {
			inArray = true
			arrayKey = key
			arrayBuf.Reset()
			arrayBuf.WriteString(val)
			continue
		}
		if err := applyTOMLField(&c, section, key, val); err != nil {
			return Config{}, fmt.Errorf("line %d: %w", lineNo+1, err)
		}
	}
	if inArray {
		return Config{}, errors.New("unterminated array in TOML config")
	}
	c.Defaults()
	if err := c.Validate(); err != nil {
		return Config{}, err
	}
	return c, nil
}

func stripTOMLComment(line string) string {
	inQuotes := false
	escaped := false
	for i := 0; i < len(line); i++ {
		ch := line[i]
		if escaped {
			escaped = false
			continue
		}
		if ch == '\\' && inQuotes {
			escaped = true
			continue
		}
		if ch == '"' {
			inQuotes = !inQuotes
			continue
		}
		if ch == '#' && !inQuotes {
			return line[:i]
		}
	}
	return line
}

func parseTOMLString(val string) (string, error) {
	val = strings.TrimSpace(val)
	if len(val) >= 2 && val[0] == '"' && val[len(val)-1] == '"' {
		u, err := strconv.Unquote(val)
		if err != nil {
			return "", err
		}
		return u, nil
	}
	if len(val) >= 2 && val[0] == '\'' && val[len(val)-1] == '\'' {
		return val[1 : len(val)-1], nil
	}
	return val, nil
}

func parseTOMLInt(val string) (int, error) {
	clean := strings.ReplaceAll(strings.TrimSpace(val), "_", "")
	return strconv.Atoi(clean)
}

func parseTOMLBool(val string) (bool, error) {
	switch strings.ToLower(strings.TrimSpace(val)) {
	case "true", "1", "yes":
		return true, nil
	case "false", "0", "no":
		return false, nil
	default:
		return false, fmt.Errorf("invalid boolean %q", val)
	}
}

func parseTOMLStringList(val string) ([]string, error) {
	val = strings.TrimSpace(val)
	if !strings.HasPrefix(val, "[") || !strings.HasSuffix(val, "]") {
		return nil, fmt.Errorf("expected array, got %q", val)
	}
	inner := strings.TrimSpace(val[1 : len(val)-1])
	if inner == "" {
		return nil, nil
	}
	parts := strings.Split(inner, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		s, err := parseTOMLString(p)
		if err != nil {
			return nil, err
		}
		out = append(out, s)
	}
	return out, nil
}

func applyTOMLField(c *Config, section, key, val string) error {
	switch section + "." + key {
	case "transport.type":
		s, err := parseTOMLString(val)
		c.Transport.Type = strings.ToLower(s)
		return err
	case "transport.heartbeat_interval":
		n, err := parseTOMLInt(val)
		c.Transport.HeartbeatInterval = n
		return err
	case "transport.heartbeat_timeout":
		n, err := parseTOMLInt(val)
		c.Transport.HeartbeatTimeout = n
		return err
	case "tun.encapsulation":
		s, err := parseTOMLString(val)
		c.TUN.Encapsulation = strings.ToLower(s)
		return err
	case "tun.name":
		s, err := parseTOMLString(val)
		c.TUN.Name = s
		return err
	case "tun.local_addr":
		s, err := parseTOMLString(val)
		c.TUN.LocalAddr = s
		return err
	case "tun.remote_addr":
		s, err := parseTOMLString(val)
		c.TUN.RemoteAddr = s
		return err
	case "tun.health_port":
		n, err := parseTOMLInt(val)
		c.TUN.HealthPort = n
		return err
	case "tun.mtu":
		n, err := parseTOMLInt(val)
		c.TUN.MTU = n
		return err
	case "tun.routes":
		list, err := parseTOMLStringList(val)
		c.TUN.Routes = list
		return err
	case "ipx.mode":
		s, err := parseTOMLString(val)
		c.IPX.Mode = strings.ToLower(s)
		return err
	case "ipx.profile":
		s, err := parseTOMLString(val)
		c.IPX.Profile = strings.ToLower(s)
		return err
	case "ipx.listen_ip":
		s, err := parseTOMLString(val)
		c.IPX.ListenIP = s
		return err
	case "ipx.dst_ip":
		s, err := parseTOMLString(val)
		c.IPX.DstIP = s
		return err
	case "ipx.spoof_src_ip":
		s, err := parseTOMLString(val)
		c.IPX.SpoofSrcIP = s
		return err
	case "ipx.spoof_dst_ip":
		s, err := parseTOMLString(val)
		c.IPX.SpoofDstIP = s
		return err
	case "ipx.interface":
		s, err := parseTOMLString(val)
		c.IPX.Interface = s
		return err
	case "ipx.local_port":
		n, err := parseTOMLInt(val)
		c.IPX.LocalPort = n
		return err
	case "ipx.peer_port":
		n, err := parseTOMLInt(val)
		c.IPX.PeerPort = n
		return err
	case "ipx.outer_mtu":
		n, err := parseTOMLInt(val)
		c.IPX.OuterMTU = n
		return err
	case "ipx.custom_packet":
		b, err := parseTOMLBool(val)
		c.IPX.CustomPacket = b
		return err
	case "ipx.custom_proto":
		n, err := parseTOMLInt(val)
		c.IPX.CustomProto = n
		return err
	case "ipx.icmp_type":
		n, err := parseTOMLInt(val)
		c.IPX.ICMPType = n
		c.hasType = true
		return err
	case "ipx.icmp_code":
		n, err := parseTOMLInt(val)
		c.IPX.ICMPCode = n
		c.hasICMP = true
		return err
	case "ipx.tcp_mss":
		n, err := parseTOMLInt(val)
		c.IPX.TCPMSS = n
		return err
	case "security.enable_encryption":
		b, err := parseTOMLBool(val)
		c.Security.EnableEncryption = b
		return err
	case "security.psk":
		s, err := parseTOMLString(val)
		c.Security.PSK = s
		return err
	case "security.algorithm":
		s, err := parseTOMLString(val)
		c.Security.Algorithm = strings.ToLower(s)
		return err
	case "security.kdf_iterations":
		n, err := parseTOMLInt(val)
		c.Security.KDFIterations = n
		return err
	case "security.kdf_salt":
		s, err := parseTOMLString(val)
		c.Security.KDFSalt = s
		return err
	case "tuning.auto_tuning":
		b, err := parseTOMLBool(val)
		c.Tuning.AutoTuning = b
		return err
	case "tuning.tuning_profile":
		s, err := parseTOMLString(val)
		c.Tuning.TuningProfile = strings.ToLower(s)
		return err
	case "tuning.tpacket_profile":
		s, err := parseTOMLString(val)
		c.Tuning.TPacketProfile = strings.ToLower(s)
		return err
	case "tuning.buffer_profile":
		s, err := parseTOMLString(val)
		c.Tuning.BufferProfile = strings.ToLower(s)
		return err
	case "tuning.workers":
		n, err := parseTOMLInt(val)
		c.Tuning.Workers = n
		return err
	case "tuning.channel_size":
		n, err := parseTOMLInt(val)
		c.Tuning.ChannelSize = n
		return err
	case "tuning.so_sndbuf":
		n, err := parseTOMLInt(val)
		c.Tuning.SendBuffer = n
		return err
	case "tuning.so_rcvbuf":
		n, err := parseTOMLInt(val)
		c.Tuning.RecvBuffer = n
		return err
	case "tuning.ring_size":
		n, err := parseTOMLInt(val)
		c.Tuning.RingSize = n
		return err
	case "tuning.frame_size":
		n, err := parseTOMLInt(val)
		c.Tuning.FrameSize = n
		return err
	case "tuning.write_timeout_ms":
		n, err := parseTOMLInt(val)
		c.Tuning.WriteTimeoutMs = n
		return err
	case "tuning.read_timeout":
		n, err := parseTOMLInt(val)
		c.Tuning.ReadTimeout = n
		return err
	case "tuning.batch_size":
		n, err := parseTOMLInt(val)
		c.Tuning.BatchSize = n
		return err
	case "tuning.batch_timeout_ms":
		n, err := parseTOMLInt(val)
		c.Tuning.BatchTimeoutMs = n
		return err
	case "logging.log_level":
		s, err := parseTOMLString(val)
		c.Logging.Level = strings.ToLower(s)
		return err
	case "ports.forwarder":
		s, err := parseTOMLString(val)
		c.Ports.Forwarder = s
		return err
	case "ports.mapping":
		list, err := parseTOMLStringList(val)
		c.Ports.Mapping = list
		return err
	default:
		// Ignore unknown future keys cleanly so forward/backward compatibility holds.
		return nil
	}
}
