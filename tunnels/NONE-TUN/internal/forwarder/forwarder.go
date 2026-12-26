// Optional [ports] forwarder matching original nonetunnel ("nonet"/"backhaul"/"iptables").
// Zero overhead (returns immediately) when ports.mapping is empty.
package forwarder

import (
	"context"
	"fmt"
	"io"
	"log"
	"net"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"time"

	"xforwarder.local/none-tun/internal/config"
)

// Rule describes a parsed local-to-remote port forwarding mapping.
type Rule struct {
	ListenIP        string
	ListenPortStart int
	ListenPortEnd   int
	Proto           string // "tcp", "udp", or "both"
	TargetIP        string
	TargetPortStart int
}

var copyBufPool = sync.Pool{
	New: func() any {
		b := make([]byte, 32*1024)
		return &b
	},
}

func parsePortRange(s string) (int, int, error) {
	s = strings.TrimSpace(s)
	if idx := strings.IndexByte(s, '-'); idx >= 0 {
		a, err1 := strconv.Atoi(strings.TrimSpace(s[:idx]))
		b, err2 := strconv.Atoi(strings.TrimSpace(s[idx+1:]))
		if err1 != nil || err2 != nil || a < 1 || b > 65535 || a > b {
			return 0, 0, fmt.Errorf("invalid port range %q", s)
		}
		return a, b, nil
	}
	p, err := strconv.Atoi(s)
	if err != nil || p < 1 || p > 65535 {
		return 0, 0, fmt.Errorf("invalid port %q", s)
	}
	return p, p, nil
}

// ParseMappings parses mapping entries such as:
//   - "8080=10.93.1.2:8080"
//   - "443:tcp=10.93.1.2:8443"
//   - "0.0.0.0:1000-1005:udp=10.93.1.2:2000-2005"
//   - "8080=8080" (uses defaultTargetIP)
func ParseMappings(raw []string, defaultTargetIP string) ([]Rule, error) {
	rules := make([]Rule, 0, len(raw))
	for _, entry := range raw {
		item := strings.TrimSpace(entry)
		if item == "" {
			continue
		}
		parts := strings.SplitN(item, "=", 2)
		if len(parts) != 2 {
			return nil, fmt.Errorf("invalid ports.mapping entry %q (expected listen=target)", entry)
		}
		lhs := strings.TrimSpace(parts[0])
		rhs := strings.TrimSpace(parts[1])

		proto := "both"
		if idx := strings.LastIndexByte(lhs, ':'); idx >= 0 {
			cand := strings.ToLower(strings.TrimSpace(lhs[idx+1:]))
			if cand == "tcp" || cand == "udp" || cand == "both" {
				proto = cand
				lhs = strings.TrimSpace(lhs[:idx])
			}
		}

		listenIP := "0.0.0.0"
		listenPorts := lhs
		if host, portPart, err := net.SplitHostPort(lhs); err == nil {
			listenIP = host
			listenPorts = portPart
		}
		lpStart, lpEnd, err := parsePortRange(listenPorts)
		if err != nil {
			return nil, fmt.Errorf("mapping %q: %w", entry, err)
		}

		targetIP := strings.TrimSpace(defaultTargetIP)
		tpStart := lpStart
		if host, portPart, err := net.SplitHostPort(rhs); err == nil {
			if host != "" {
				targetIP = host
			}
			tStart, tEnd, perr := parsePortRange(portPart)
			if perr != nil {
				return nil, fmt.Errorf("mapping %q target: %w", entry, perr)
			}
			if tEnd != tStart && (tEnd-tStart) != (lpEnd-lpStart) {
				return nil, fmt.Errorf("mapping %q target port range size mismatch", entry)
			}
			tpStart = tStart
		} else if _, err := netip.ParseAddr(rhs); err == nil {
			targetIP = rhs
		} else {
			tStart, tEnd, perr := parsePortRange(rhs)
			if perr != nil {
				return nil, fmt.Errorf("mapping %q target %q invalid", entry, rhs)
			}
			if tEnd != tStart && (tEnd-tStart) != (lpEnd-lpStart) {
				return nil, fmt.Errorf("mapping %q target port range size mismatch", entry)
			}
			tpStart = tStart
		}
		if _, err := netip.ParseAddr(targetIP); err != nil {
			return nil, fmt.Errorf("mapping %q invalid target IP %q", entry, targetIP)
		}

		rules = append(rules, Rule{
			ListenIP:        listenIP,
			ListenPortStart: lpStart,
			ListenPortEnd:   lpEnd,
			Proto:           proto,
			TargetIP:        targetIP,
			TargetPortStart: tpStart,
		})
	}
	return rules, nil
}

// Start runs configured [ports] forwarders until ctx is cancelled.
func Start(ctx context.Context, cfg config.Ports, defaultTargetIP string) error {
	if len(cfg.Mapping) == 0 {
		return nil
	}
	rules, err := ParseMappings(cfg.Mapping, defaultTargetIP)
	if err != nil {
		return err
	}
	if len(rules) == 0 {
		return nil
	}

	mode := strings.ToLower(strings.TrimSpace(cfg.Forwarder))
	if mode == "iptables" {
		return runIPTablesForwarder(ctx, rules)
	}

	var wg sync.WaitGroup
	for _, r := range rules {
		span := r.ListenPortEnd - r.ListenPortStart
		for off := 0; off <= span; off++ {
			lp := r.ListenPortStart + off
			tp := r.TargetPortStart + off
			listenAddr := net.JoinHostPort(r.ListenIP, strconv.Itoa(lp))
			targetAddr := net.JoinHostPort(r.TargetIP, strconv.Itoa(tp))
			if r.Proto == "tcp" || r.Proto == "both" {
				wg.Add(1)
				go func(l, t string) {
					defer wg.Done()
					runTCPForward(ctx, l, t)
				}(listenAddr, targetAddr)
			}
			if r.Proto == "udp" || r.Proto == "both" {
				wg.Add(1)
				go func(l, t string) {
					defer wg.Done()
					runUDPForward(ctx, l, t)
				}(listenAddr, targetAddr)
			}
		}
	}
	<-ctx.Done()
	wg.Wait()
	return nil
}

func runTCPForward(ctx context.Context, listenAddr, targetAddr string) {
	ln, err := net.Listen("tcp4", listenAddr)
	if err != nil {
		log.Printf("[WARN] ports tcp listen failed on %s: %v", listenAddr, err)
		return
	}
	defer ln.Close()
	go func() {
		<-ctx.Done()
		_ = ln.Close()
	}()
	log.Printf("[INFO] ports forward tcp %s -> %s", listenAddr, targetAddr)

	dialer := &net.Dialer{Timeout: 5 * time.Second}
	for ctx.Err() == nil {
		src, err := ln.Accept()
		if err != nil {
			return
		}
		go handleTCPConn(ctx, dialer, src, targetAddr)
	}
}

func handleTCPConn(ctx context.Context, dialer *net.Dialer, src net.Conn, targetAddr string) {
	defer src.Close()
	dst, err := dialer.DialContext(ctx, "tcp4", targetAddr)
	if err != nil {
		return
	}
	defer dst.Close()

	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		copyPooled(dst, src)
		if tc, ok := dst.(*net.TCPConn); ok {
			_ = tc.CloseWrite()
		}
	}()
	copyPooled(src, dst)
	if tc, ok := src.(*net.TCPConn); ok {
		_ = tc.CloseWrite()
	}
	wg.Wait()
}

func copyPooled(dst io.Writer, src io.Reader) {
	bp := copyBufPool.Get().(*[]byte)
	defer copyBufPool.Put(bp)
	_, _ = io.CopyBuffer(dst, src, *bp)
}

type udpSession struct {
	conn     *net.UDPConn
	lastSeen time.Time
}

func runUDPForward(ctx context.Context, listenAddr, targetAddr string) {
	pc, err := net.ListenPacket("udp4", listenAddr)
	if err != nil {
		log.Printf("[WARN] ports udp listen failed on %s: %v", listenAddr, err)
		return
	}
	defer pc.Close()
	raddr, err := net.ResolveUDPAddr("udp4", targetAddr)
	if err != nil {
		return
	}
	go func() {
		<-ctx.Done()
		_ = pc.Close()
	}()
	log.Printf("[INFO] ports forward udp %s -> %s", listenAddr, targetAddr)

	var mu sync.Mutex
	sessions := make(map[string]*udpSession)

	go func() {
		ticker := time.NewTicker(30 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				mu.Lock()
				for k, s := range sessions {
					_ = s.conn.Close()
					delete(sessions, k)
				}
				mu.Unlock()
				return
			case now := <-ticker.C:
				mu.Lock()
				for k, s := range sessions {
					if now.Sub(s.lastSeen) > 60*time.Second {
						_ = s.conn.Close()
						delete(sessions, k)
					}
				}
				mu.Unlock()
			}
		}
	}()

	buf := make([]byte, 64*1024)
	for ctx.Err() == nil {
		n, clientAddr, err := pc.ReadFrom(buf)
		if err != nil {
			return
		}
		key := clientAddr.String()
		mu.Lock()
		sess := sessions[key]
		if sess == nil {
			uc, derr := net.DialUDP("udp4", nil, raddr)
			if derr != nil {
				mu.Unlock()
				continue
			}
			sess = &udpSession{conn: uc, lastSeen: time.Now()}
			sessions[key] = sess
			go func(cAddr net.Addr, s *udpSession, sKey string) {
				rbuf := make([]byte, 64*1024)
				for ctx.Err() == nil {
					_ = s.conn.SetReadDeadline(time.Now().Add(65 * time.Second))
					rn, _, rerr := s.conn.ReadFromUDP(rbuf)
					if rerr != nil {
						break
					}
					mu.Lock()
					s.lastSeen = time.Now()
					mu.Unlock()
					_, _ = pc.WriteTo(rbuf[:rn], cAddr)
				}
				mu.Lock()
				if cur := sessions[sKey]; cur == s {
					delete(sessions, sKey)
				}
				mu.Unlock()
				_ = s.conn.Close()
			}(clientAddr, sess, key)
		} else {
			sess.lastSeen = time.Now()
		}
		mu.Unlock()
		_, _ = sess.conn.Write(buf[:n])
	}
}
