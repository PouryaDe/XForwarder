// Package relay implements the XHTTP Split-Upload HTTPS/mTLS HTTP/2 relay engine.
package relay

import (
	"crypto/tls"
	"fmt"
	"net"
	"os"
	"strings"
	"sync"
	"time"
)

// FrontListener enforces optional source IP/CIDR allowlisting at TCP Accept before TLS.
type FrontListener struct {
	net.Listener
	nets []*net.IPNet
}

// NewFrontListener wraps ln with an optional CIDR allowlist.
func NewFrontListener(ln net.Listener, cidrs []string) (*FrontListener, error) {
	var parsed []*net.IPNet
	for _, raw := range cidrs {
		s := strings.TrimSpace(raw)
		if s == "" {
			continue
		}
		if !strings.Contains(s, "/") {
			ip := net.ParseIP(s)
			if ip == nil {
				return nil, fmt.Errorf("invalid IP %q", raw)
			}
			if ip4 := ip.To4(); ip4 != nil {
				s = ip4.String() + "/32"
			} else {
				s = ip.String() + "/128"
			}
		}
		_, ipn, err := net.ParseCIDR(s)
		if err != nil {
			return nil, err
		}
		parsed = append(parsed, ipn)
	}
	return &FrontListener{Listener: ln, nets: parsed}, nil
}

func (f *FrontListener) allowed(addr net.Addr) bool {
	if len(f.nets) == 0 {
		return true
	}
	tcpAddr, ok := addr.(*net.TCPAddr)
	if !ok || tcpAddr.IP == nil {
		return false
	}
	for _, ipn := range f.nets {
		if ipn.Contains(tcpAddr.IP) {
			return true
		}
	}
	return false
}

// Accept waits for the next connection, closing disallowed clients before TLS handshake.
func (f *FrontListener) Accept() (net.Conn, error) {
	for {
		conn, err := f.Listener.Accept()
		if err != nil {
			return nil, err
		}
		if !f.allowed(conn.RemoteAddr()) {
			_ = conn.Close()
			continue
		}
		if tc, ok := conn.(*net.TCPConn); ok {
			_ = tc.SetNoDelay(true)
			_ = tc.SetKeepAlive(true)
			_ = tc.SetKeepAlivePeriod(30 * time.Second)
			tuneTCPSocket(tc, 16*1024)
		}
		return conn, nil
	}
}

// CertReloader caches a TLS keypair and hot-reloads it when files change on disk.
type CertReloader struct {
	certPath  string
	keyPath   string
	mu        sync.RWMutex
	cert      *tls.Certificate
	certMtime time.Time
	keyMtime  time.Time
	lastCheck time.Time
}

// NewCertReloader loads the initial certificate pair from disk.
func NewCertReloader(certPath, keyPath string) (*CertReloader, error) {
	r := &CertReloader{certPath: certPath, keyPath: keyPath}
	if err := r.reload(); err != nil {
		return nil, err
	}
	return r, nil
}

func (r *CertReloader) reload() error {
	cert, err := tls.LoadX509KeyPair(r.certPath, r.keyPath)
	if err != nil {
		return err
	}
	var cm, km time.Time
	if st, err := os.Stat(r.certPath); err == nil {
		cm = st.ModTime()
	}
	if st, err := os.Stat(r.keyPath); err == nil {
		km = st.ModTime()
	}
	r.mu.Lock()
	r.cert = &cert
	r.certMtime = cm
	r.keyMtime = km
	r.lastCheck = time.Now()
	r.mu.Unlock()
	return nil
}

// GetCertificate satisfies tls.Config.GetCertificate and checks for renewed files every 60s.
func (r *CertReloader) GetCertificate(_ *tls.ClientHelloInfo) (*tls.Certificate, error) {
	r.mu.RLock()
	cached := r.cert
	last := r.lastCheck
	cm := r.certMtime
	km := r.keyMtime
	r.mu.RUnlock()

	if cached != nil && time.Since(last) < 60*time.Second {
		return cached, nil
	}

	var curCM, curKM time.Time
	if st, err := os.Stat(r.certPath); err == nil {
		curCM = st.ModTime()
	}
	if st, err := os.Stat(r.keyPath); err == nil {
		curKM = st.ModTime()
	}
	if cached != nil && curCM.Equal(cm) && curKM.Equal(km) {
		r.mu.Lock()
		r.lastCheck = time.Now()
		r.mu.Unlock()
		return cached, nil
	}
	if err := r.reload(); err != nil && cached != nil {
		return cached, nil
	} else if err != nil {
		return nil, err
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.cert, nil
}
