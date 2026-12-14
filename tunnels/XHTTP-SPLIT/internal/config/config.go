// Package config loads and validates XHTTP Split-Upload Relay configuration.
package config

import (
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"runtime"
	"sort"
	"strings"
)

// Config defines the runtime parameters for one xhttp-split relay endpoint.
type Config struct {
	Role                  string            `json:"role"`
	Direction             string            `json:"direction,omitempty"`
	SecurityMode          string            `json:"security_mode,omitempty"`
	ListenAddr            string            `json:"listen_addr,omitempty"`
	DownloadListenAddr    string            `json:"download_listen_addr,omitempty"`
	BackhaulAddr          string            `json:"backhaul_addr,omitempty"`
	BackhaulListenAddr    string            `json:"backhaul_listen_addr,omitempty"`
	StatusListen          string            `json:"status_listen"`
	PublicCertFile        string            `json:"public_cert_file,omitempty"`
	PublicKeyFile         string            `json:"public_key_file,omitempty"`
	LinkCAFile            string            `json:"link_ca_file"`
	LinkCertFile          string            `json:"link_cert_file"`
	LinkKeyFile           string            `json:"link_key_file"`
	LinkServerName        string            `json:"link_server_name,omitempty"`
	AllowedFrontCIDRs     []string          `json:"allowed_front_cidrs,omitempty"`
	InboundRoutes         map[string]string `json:"inbound_routes"`
	PoolLanes             int               `json:"pool_lanes,omitempty"`
	BackhaulMaxAgeSeconds int               `json:"backhaul_max_age_seconds"`
	BackhaulPrewarm       bool              `json:"backhaul_prewarm"`
	MaxStreams            int               `json:"max_streams"`
}

// Defaults fills sensible defaults for optional configuration fields.
func (c *Config) Defaults() {
	c.Role = strings.ToLower(strings.TrimSpace(c.Role))
	c.Direction = strings.ToLower(strings.TrimSpace(c.Direction))
	if c.Direction == "" {
		c.Direction = "direct"
	}
	c.SecurityMode = strings.ToLower(strings.TrimSpace(c.SecurityMode))
	if c.SecurityMode == "" {
		c.SecurityMode = "tls"
	}
	if c.LinkServerName == "" {
		c.LinkServerName = "xhttp-exit.internal"
	}
	if c.PoolLanes <= 0 {
		lanes := runtime.NumCPU() * 2
		if lanes < 4 {
			lanes = 4
		}
		if lanes > 16 {
			lanes = 16
		}
		c.PoolLanes = lanes
	}
	if c.StatusListen == "" {
		c.StatusListen = "127.0.0.1:19181"
	}
}

// DefaultInboundTarget returns the primary local target for raw L4 passthrough modes.
func (c Config) DefaultInboundTarget() string {
	if len(c.InboundRoutes) == 0 {
		return ""
	}
	if t := strings.TrimSpace(c.InboundRoutes["/"]); t != "" {
		return t
	}
	keys := make([]string, 0, len(c.InboundRoutes))
	for k := range c.InboundRoutes {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		if t := strings.TrimSpace(c.InboundRoutes[k]); t != "" {
			return t
		}
	}
	return ""
}

// Validate verifies required fields and bounds for the configured role.
func (c *Config) Validate() error {
	if c.Role != "upload" && c.Role != "exit" {
		return errors.New("role must be 'upload' or 'exit'")
	}
	if c.Direction != "direct" && c.Direction != "reverse" {
		return errors.New("direction must be 'direct' or 'reverse'")
	}
	if c.SecurityMode != "tls" && c.SecurityMode != "reality" {
		return errors.New("security_mode must be 'tls' or 'reality'")
	}
	if c.Role == "upload" || c.Direction == "direct" || strings.TrimSpace(c.ListenAddr) != "" {
		if _, _, err := net.SplitHostPort(c.ListenAddr); err != nil {
			return fmt.Errorf("invalid listen_addr %q: %w", c.ListenAddr, err)
		}
	}
	if _, _, err := net.SplitHostPort(c.StatusListen); err != nil {
		return fmt.Errorf("invalid status_listen %q: %w", c.StatusListen, err)
	}
	if c.LinkCAFile == "" || c.LinkCertFile == "" || c.LinkKeyFile == "" {
		return errors.New("link_ca_file, link_cert_file, and link_key_file are required")
	}
	if len(c.InboundRoutes) == 0 {
		return errors.New("at least one inbound_routes entry is required")
	}
	for prefix, target := range c.InboundRoutes {
		if !strings.HasPrefix(prefix, "/") {
			return fmt.Errorf("route prefix %q must start with '/'", prefix)
		}
		if c.Role == "exit" {
			if _, _, err := net.SplitHostPort(target); err != nil {
				return fmt.Errorf("invalid exit target %q for route %q: %w", target, prefix, err)
			}
		}
	}
	for _, rawCIDR := range c.AllowedFrontCIDRs {
		cidr := strings.TrimSpace(rawCIDR)
		if cidr == "" {
			continue
		}
		if !strings.Contains(cidr, "/") {
			if ip := net.ParseIP(cidr); ip == nil {
				return fmt.Errorf("invalid front IP/CIDR %q", rawCIDR)
			}
			continue
		}
		if _, _, err := net.ParseCIDR(cidr); err != nil {
			return fmt.Errorf("invalid front CIDR %q: %w", rawCIDR, err)
		}
	}
	if c.BackhaulMaxAgeSeconds != 0 && (c.BackhaulMaxAgeSeconds < 30 || c.BackhaulMaxAgeSeconds > 86400) {
		return errors.New("backhaul_max_age_seconds must be 0 or between 30 and 86400")
	}
	if c.MaxStreams < 0 {
		return errors.New("max_streams must be >= 0")
	}
	if c.PoolLanes < 1 || c.PoolLanes > 64 {
		return errors.New("pool_lanes must be between 1 and 64")
	}
	if c.Role == "upload" {
		if c.Direction == "reverse" {
			if _, _, err := net.SplitHostPort(c.BackhaulListenAddr); err != nil {
				return fmt.Errorf("invalid backhaul_listen_addr %q: %w", c.BackhaulListenAddr, err)
			}
		} else {
			if _, _, err := net.SplitHostPort(c.BackhaulAddr); err != nil {
				return fmt.Errorf("invalid backhaul_addr %q: %w", c.BackhaulAddr, err)
			}
		}
		if c.SecurityMode == "tls" && (c.PublicCertFile == "" || c.PublicKeyFile == "") {
			return errors.New("public_cert_file and public_key_file are required for upload role in tls mode")
		}
	} else {
		if c.Direction == "reverse" {
			if _, _, err := net.SplitHostPort(c.BackhaulAddr); err != nil {
				return fmt.Errorf("invalid backhaul_addr %q for exit reverse mode: %w", c.BackhaulAddr, err)
			}
		}
		if c.DownloadListenAddr != "" {
			if _, _, err := net.SplitHostPort(c.DownloadListenAddr); err != nil {
				return fmt.Errorf("invalid download_listen_addr %q: %w", c.DownloadListenAddr, err)
			}
			if c.SecurityMode == "tls" && (c.PublicCertFile == "" || c.PublicKeyFile == "") {
				return errors.New("public_cert_file and public_key_file are required when download_listen_addr is set in tls mode")
			}
		}
	}
	return nil
}

// Load reads, defaults, and validates a JSON config file.
func Load(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, err
	}
	var cfg Config
	if err := json.Unmarshal(data, &cfg); err != nil {
		return Config{}, err
	}
	cfg.Defaults()
	if err := cfg.Validate(); err != nil {
		return Config{}, err
	}
	return cfg, nil
}
