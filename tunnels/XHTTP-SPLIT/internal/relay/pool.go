package relay

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net"
	"net/http"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type transportConnTracker struct {
	mu     sync.Mutex
	conns  []net.Conn
	latest net.Conn
}

func (t *transportConnTracker) add(c net.Conn) {
	if t == nil || c == nil {
		return
	}
	t.mu.Lock()
	t.latest = c
	t.conns = append(t.conns, c)
	t.mu.Unlock()
}

func (t *transportConnTracker) latestConn() net.Conn {
	if t == nil {
		return nil
	}
	t.mu.Lock()
	c := t.latest
	t.mu.Unlock()
	return c
}

func (t *transportConnTracker) closeAll() {
	if t == nil {
		return
	}
	t.mu.Lock()
	conns := t.conns
	t.conns = nil
	t.latest = nil
	t.mu.Unlock()
	for _, c := range conns {
		if c != nil {
			_ = c.Close()
		}
	}
}

type laneEntry struct {
	mu        sync.RWMutex
	transport *http.Transport
	conns     *transportConnTracker
	conn      net.Conn
	createdAt time.Time
	maxAge    time.Duration
	rotating  uint32
	ewmaMs    float64
	failCount int
	active    int64
	lastProbe time.Time
}

// BackhaulPool manages multiple mTLS HTTP/2 transport lanes with pack-first reuse and max-age rotation.
type BackhaulPool struct {
	backhaulAddr string
	tlsCfg       *tls.Config
	maxAgeBase   time.Duration
	prewarm      bool
	lanes        []*laneEntry
	nextLane     uint64
	prewarms     *uint64
	rotations    *uint64
	dialer       *net.Dialer
	rngMu        sync.Mutex
	rng          *rand.Rand
	ctxMu        sync.RWMutex
	ctx          context.Context
	onPeerStats  func(active int64, upBytes, dlBytes uint64, ok bool)
}

// SetPeerStatsCallback registers a handler updated periodically from the exit mTLS /_xfwd_stats endpoint.
func (p *BackhaulPool) SetPeerStatsCallback(cb func(active int64, upBytes, dlBytes uint64, ok bool)) {
	p.onPeerStats = cb
}

func (p *BackhaulPool) poolCtx() context.Context {
	p.ctxMu.RLock()
	ctx := p.ctx
	p.ctxMu.RUnlock()
	if ctx == nil {
		return context.Background()
	}
	return ctx
}

func buildBackhaulTLSConfig(backhaulAddr, serverName string, caPool *x509.CertPool, clientCert tls.Certificate) *tls.Config {
	host, _, _ := net.SplitHostPort(backhaulAddr)
	host = strings.TrimSpace(host)
	sn := strings.TrimSpace(serverName)

	isRealDNS := func(s string) bool {
		if s == "" || net.ParseIP(s) != nil {
			return false
		}
		return !strings.HasSuffix(strings.ToLower(s), ".internal")
	}

	if isRealDNS(sn) {
		return &tls.Config{
			MinVersion:   tls.VersionTLS12,
			NextProtos:   []string{"h2"},
			ServerName:   sn,
			RootCAs:      caPool,
			Certificates: []tls.Certificate{clientCert},
		}
	}

	// Keep wire SNI empty when using an internal mTLS identity (or empty serverName)
	// so public domain SNIs are never leaked in plaintext ClientHello over backhaul.
	wireSNI := ""
	if sn == "" && isRealDNS(host) {
		wireSNI = host
	}

	return &tls.Config{
		MinVersion:         tls.VersionTLS12,
		NextProtos:         []string{"h2"},
		ServerName:         wireSNI,
		Certificates:       []tls.Certificate{clientCert},
		InsecureSkipVerify: true,
		VerifyConnection: func(cs tls.ConnectionState) error {
			if len(cs.PeerCertificates) == 0 {
				return errors.New("exit node presented no TLS certificate")
			}
			intermediates := x509.NewCertPool()
			for _, cert := range cs.PeerCertificates[1:] {
				intermediates.AddCert(cert)
			}
			opts := x509.VerifyOptions{
				Roots:         caPool,
				Intermediates: intermediates,
				KeyUsages:     []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
			}
			if host != "" {
				opts.DNSName = host
				if _, err := cs.PeerCertificates[0].Verify(opts); err == nil {
					return nil
				}
			}
			if sn != "" && sn != host {
				opts.DNSName = sn
				if _, err := cs.PeerCertificates[0].Verify(opts); err == nil {
					return nil
				}
			}
			if host == "" && sn == "" {
				if _, err := cs.PeerCertificates[0].Verify(opts); err == nil {
					return nil
				}
			}
			return fmt.Errorf("exit mTLS certificate verification failed for host=%q sni=%q", host, sn)
		},
	}
}

// NewBackhaulPool builds a pool of independent mTLS HTTP/2 lanes targeting backhaulAddr.
func NewBackhaulPool(
	backhaulAddr, caFile, certFile, keyFile, serverName string,
	poolLanes, maxAgeSec int,
	prewarm bool,
	prewarms, rotations *uint64,
) (*BackhaulPool, error) {
	caPEM, err := os.ReadFile(caFile)
	if err != nil {
		return nil, fmt.Errorf("read link_ca_file: %w", err)
	}
	caPool := x509.NewCertPool()
	if !caPool.AppendCertsFromPEM(caPEM) {
		return nil, errors.New("invalid PEM in link_ca_file")
	}
	clientCert, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		return nil, fmt.Errorf("load upload mTLS keypair: %w", err)
	}

	tlsCfg := buildBackhaulTLSConfig(backhaulAddr, serverName, caPool, clientCert)

	p := &BackhaulPool{
		backhaulAddr: backhaulAddr,
		tlsCfg:       tlsCfg,
		maxAgeBase:   time.Duration(maxAgeSec) * time.Second,
		prewarm:      prewarm,
		lanes:        make([]*laneEntry, poolLanes),
		prewarms:     prewarms,
		rotations:    rotations,
		dialer: &net.Dialer{
			Timeout:   10 * time.Second,
			KeepAlive: 30 * time.Second,
		},
		rng: rand.New(rand.NewSource(time.Now().UnixNano())),
		ctx: context.Background(),
	}

	now := time.Now()
	for i := range p.lanes {
		created := now
		if p.maxAgeBase > 0 && len(p.lanes) > 1 {
			created = now.Add(-time.Duration(i) * (p.maxAgeBase / time.Duration(len(p.lanes))))
		}
		entry := &laneEntry{
			createdAt: created,
			maxAge:    p.jitteredMaxAge(),
		}
		entry.transport, entry.conns = p.newTransport(entry)
		p.lanes[i] = entry
	}
	return p, nil
}

func (p *BackhaulPool) jitteredMaxAge() time.Duration {
	if p.maxAgeBase <= 0 {
		return 0
	}
	// Uniformly jitter in [0.75 * maxAgeBase, 1.0 * maxAgeBase] (e.g. 120s -> 90s..120s).
	span := int64(p.maxAgeBase) / 4
	if span <= 0 {
		return p.maxAgeBase
	}
	p.rngMu.Lock()
	offset := p.rng.Int63n(span + 1)
	p.rngMu.Unlock()
	return time.Duration(int64(p.maxAgeBase)*3/4 + offset)
}

func (p *BackhaulPool) newTransport(entry *laneEntry) (*http.Transport, *transportConnTracker) {
	tracker := &transportConnTracker{}
	dialFn := func(ctx context.Context, network, addr string) (net.Conn, error) {
		rawConn, err := p.dialer.DialContext(ctx, network, addr)
		if err != nil {
			return nil, err
		}
		if tc, ok := rawConn.(*net.TCPConn); ok {
			_ = tc.SetNoDelay(true)
		}
		setTCPUserTimeout(rawConn, 5000)
		tracker.add(rawConn)
		if entry != nil {
			entry.mu.Lock()
			if entry.conns == tracker {
				entry.conn = rawConn
			}
			entry.mu.Unlock()
		}
		return rawConn, nil
	}
	tr := &http.Transport{
		DialContext:           dialFn,
		TLSClientConfig:       p.tlsCfg.Clone(),
		ForceAttemptHTTP2:     true,
		DisableCompression:    true,
		MaxIdleConns:          4,
		MaxIdleConnsPerHost:   2,
		IdleConnTimeout:       30 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ResponseHeaderTimeout: 6 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
		ReadBufferSize:        64 * 1024,
		WriteBufferSize:       64 * 1024,
	}
	return tr, tracker
}

func (p *BackhaulPool) probeTransport(ctx context.Context, tr *http.Transport) (float64, bool) {
	reqCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, "https://"+p.backhaulAddr+"/_xfwd_health", nil)
	if err != nil {
		return 0, false
	}
	start := time.Now()
	resp, err := tr.RoundTrip(req)
	if err != nil {
		return 0, false
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	_ = resp.Body.Close()

	rttMs := float64(time.Since(start).Microseconds()) / 1000.0
	if rttMs < 0.1 {
		rttMs = 0.1
	}
	return rttMs, resp.StatusCode >= 200 && resp.StatusCode < 300
}

func (p *BackhaulPool) warmTransport(ctx context.Context, entry *laneEntry, tr *http.Transport) {
	isCold := false
	if entry != nil {
		entry.mu.RLock()
		isCold = entry.ewmaMs <= 0
		entry.mu.RUnlock()
	}

	rttMs, ok := p.probeTransport(ctx, tr)
	// Discard cold TCP+mTLS handshake latency by running one immediate second request on the warm H2 conn.
	if ok && isCold {
		if warmMs, wok := p.probeTransport(ctx, tr); wok {
			rttMs = warmMs
		}
	}

	if entry != nil {
		entry.mu.Lock()
		if entry.transport == tr {
			if ok {
				entry.failCount = 0
				if entry.ewmaMs <= 0 {
					entry.ewmaMs = rttMs
				} else {
					entry.ewmaMs = 0.3*rttMs + 0.7*entry.ewmaMs
				}
			} else {
				entry.failCount++
			}
			entry.lastProbe = time.Now()
		}
		entry.mu.Unlock()
	}
	if ok && p.prewarms != nil {
		atomic.AddUint64(p.prewarms, 1)
	}
}

func (p *BackhaulPool) rotateLane(ctx context.Context, entry *laneEntry) {
	if !atomic.CompareAndSwapUint32(&entry.rotating, 0, 1) {
		return
	}
	defer atomic.StoreUint32(&entry.rotating, 0)

	fresh, freshTracker := p.newTransport(entry)
	var freshEwma float64
	if p.prewarm {
		if _, ok := p.probeTransport(ctx, fresh); ok {
			if warmMs, wok := p.probeTransport(ctx, fresh); wok {
				freshEwma = warmMs
			}
			if p.prewarms != nil {
				atomic.AddUint64(p.prewarms, 1)
			}
		}
	}

	entry.mu.Lock()
	old := entry.transport
	entry.transport = fresh
	entry.conns = freshTracker
	entry.conn = freshTracker.latestConn()
	entry.createdAt = time.Now()
	entry.maxAge = p.jitteredMaxAge()
	entry.ewmaMs = freshEwma
	entry.failCount = 0
	entry.lastProbe = time.Now()
	entry.mu.Unlock()

	if p.rotations != nil {
		atomic.AddUint64(p.rotations, 1)
	}
	if old != nil {
		// True make-before-break: close only idle connections so active streams finish naturally.
		time.AfterFunc(15*time.Second, old.CloseIdleConnections)
		time.AfterFunc(60*time.Second, old.CloseIdleConnections)
		time.AfterFunc(300*time.Second, old.CloseIdleConnections)
	}
}

func (p *BackhaulPool) pollPeerStats(ctx context.Context) {
	if p.onPeerStats == nil {
		return
	}
	entry := p.selectLane()
	entry.mu.RLock()
	tr := entry.transport
	entry.mu.RUnlock()
	if tr == nil {
		return
	}
	reqCtx, cancel := context.WithTimeout(ctx, 4*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, "https://"+p.backhaulAddr+"/_xfwd_stats", nil)
	if err != nil {
		return
	}
	resp, err := tr.RoundTrip(req)
	if err != nil {
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return
	}
	var snap StatusSnapshot
	if err := json.NewDecoder(io.LimitReader(resp.Body, 16*1024)).Decode(&snap); err != nil {
		return
	}
	p.onPeerStats(snap.ActiveStreams, snap.UploadBytes, snap.DownloadBytes, true)
}

// StartWarmers warms lanes sequentially (if prewarm enabled) and runs 30s health/max-age maintenance.
func (p *BackhaulPool) StartWarmers(ctx context.Context) {
	p.ctxMu.Lock()
	p.ctx = ctx
	p.ctxMu.Unlock()

	if p.prewarm {
		go func() {
			for i, lane := range p.lanes {
				if ctx.Err() != nil {
					return
				}
				lane.mu.RLock()
				tr := lane.transport
				lane.mu.RUnlock()
				p.warmTransport(ctx, lane, tr)
				if i+1 < len(p.lanes) {
					select {
					case <-ctx.Done():
						return
					case <-time.After(150 * time.Millisecond):
					}
				}
			}
			p.pollPeerStats(ctx)
		}()
	}

	if p.onPeerStats != nil {
		// Sync Kharej direct download_bytes every 45s so idle lanes can expire at 30s.
		go func() {
			stTicker := time.NewTicker(45 * time.Second)
			defer stTicker.Stop()
			for {
				select {
				case <-ctx.Done():
					return
				case <-stTicker.C:
					p.pollPeerStats(ctx)
				}
			}
		}()
	}

	// 2s blackhole watchdog: closes & rotates sockets stalled on any retransmission RTO (backoff >= 1).
	go func() {
		bhTicker := time.NewTicker(2 * time.Second)
		defer bhTicker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-bhTicker.C:
				for _, lane := range p.lanes {
					if ctx.Err() != nil {
						return
					}
					lane.mu.RLock()
					c := lane.conn
					lane.mu.RUnlock()
					if c == nil {
						continue
					}
					if _, _, _, _, backoff, _, ok := readTCPInfoStall(c); ok && backoff >= 1 {
						var oldConn net.Conn
						lane.mu.Lock()
						if lane.conn == c {
							lane.failCount = 3
							oldConn = c
						}
						lane.mu.Unlock()
						if oldConn != nil {
							_ = oldConn.Close()
						}
						go p.rotateLane(ctx, lane)
					}
				}
			}
		}
	}()

	go func() {
		ticker := time.NewTicker(30 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				now := time.Now()
				for i, lane := range p.lanes {
					if ctx.Err() != nil {
						return
					}
					lane.mu.RLock()
					age := now.Sub(lane.createdAt)
					maxAge := lane.maxAge
					fails := lane.failCount
					tr := lane.transport
					lastProbe := lane.lastProbe
					lane.mu.RUnlock()

					if fails >= 3 || (maxAge > 0 && age >= maxAge) {
						go p.rotateLane(ctx, lane)
					} else if p.prewarm && time.Since(lastProbe) >= 45*time.Second {
						p.warmTransport(ctx, lane, tr)
					}

					if i+1 < len(p.lanes) {
						select {
						case <-ctx.Done():
							return
						case <-time.After(200 * time.Millisecond):
						}
					}
				}
			}
		}
	}()
}

const backhaulMaxActivePerLane = 32

// selectLane packs requests onto the primary healthy HTTP/2 lane and spills to additional lanes only under load or failure.
func (p *BackhaulPool) selectLane() *laneEntry {
	return p.selectLaneExcluding(nil)
}

func (p *BackhaulPool) selectLaneExcluding(exclude *laneEntry) *laneEntry {
	n := len(p.lanes)
	if n == 1 {
		return p.lanes[0]
	}

	start := int(atomic.AddUint64(&p.nextLane, 1)-1) % n

	// Pass 1: round-robin / least-active across all healthy lanes (fails == 0) so
	// concurrent requests spread across distinct TCP/H2 connections like CP-Tunnel.
	var bestHealthy *laneEntry
	bestHealthyActive := int64(1 << 62)
	for offset := 0; offset < n; offset++ {
		lane := p.lanes[(start+offset)%n]
		if lane == exclude {
			continue
		}
		lane.mu.RLock()
		fails := lane.failCount
		lane.mu.RUnlock()
		if fails == 0 {
			act := atomic.LoadInt64(&lane.active)
			if act < bestHealthyActive {
				bestHealthy = lane
				bestHealthyActive = act
			}
		}
	}
	if bestHealthy != nil {
		return bestHealthy
	}

	// Pass 2: fallback to lowest failCount (breaking ties by lowest active starting from start).
	var best *laneEntry
	bestFails := int(1 << 30)
	bestAct := int64(1 << 62)
	for offset := 0; offset < n; offset++ {
		lane := p.lanes[(start+offset)%n]
		if lane == exclude {
			continue
		}
		lane.mu.RLock()
		fails := lane.failCount
		lane.mu.RUnlock()
		act := atomic.LoadInt64(&lane.active)
		if fails < bestFails || (fails == bestFails && act < bestAct) {
			best = lane
			bestFails = fails
			bestAct = act
		}
	}
	if best == nil {
		return p.lanes[0]
	}
	return best
}

// RoundTrip dispatches a request across a packed healthy HTTP/2 lane, retrying bounded requests once on a fresh lane on failure.
func (p *BackhaulPool) RoundTrip(req *http.Request) (*http.Response, error) {
	canRetry := false
	var bodyBytes []byte
	if req.Body == nil || req.ContentLength == 0 {
		canRetry = true
	} else if req.ContentLength > 0 && req.ContentLength <= 256*1024 {
		b, rerr := io.ReadAll(io.LimitReader(req.Body, 256*1024+1))
		_ = req.Body.Close()
		if rerr != nil {
			return nil, rerr
		}
		bodyBytes = b
		canRetry = int64(len(bodyBytes)) == req.ContentLength
		req.Body = io.NopCloser(bytes.NewReader(bodyBytes))
		req.GetBody = func() (io.ReadCloser, error) {
			return io.NopCloser(bytes.NewReader(bodyBytes)), nil
		}
	}

	entry := p.selectLane()

	entry.mu.RLock()
	tr := entry.transport
	aged := entry.maxAge > 0 && time.Since(entry.createdAt) >= entry.maxAge
	entry.mu.RUnlock()

	if aged {
		go p.rotateLane(p.poolCtx(), entry)
	}
	start := time.Now()
	atomic.AddInt64(&entry.active, 1)
	resp, err := tr.RoundTrip(req)
	atomic.AddInt64(&entry.active, -1)
	if err == nil {
		entry.mu.Lock()
		if entry.transport == tr && entry.failCount != 0 {
			entry.failCount = 0
		}
		entry.mu.Unlock()
		return resp, nil
	}
	if req.Context().Err() == nil {
		entry.mu.Lock()
		if entry.transport == tr {
			entry.failCount++
		}
		entry.mu.Unlock()
		if canRetry {
			retryEntry := p.selectLaneExcluding(entry)
			if retryEntry == entry {
				p.rotateLane(p.poolCtx(), entry)
			} else {
				go p.rotateLane(p.poolCtx(), entry)
			}
			retryEntry.mu.RLock()
			retryTr := retryEntry.transport
			retryEntry.mu.RUnlock()

			retryReq := req.Clone(req.Context())
			retryReq.ContentLength = req.ContentLength
			if len(bodyBytes) > 0 {
				retryReq.Body = io.NopCloser(bytes.NewReader(bodyBytes))
				retryReq.GetBody = func() (io.ReadCloser, error) {
					return io.NopCloser(bytes.NewReader(bodyBytes)), nil
				}
			} else if req.Body != nil {
				retryReq.Body = http.NoBody
			}
			atomic.AddInt64(&retryEntry.active, 1)
			resp2, err2 := retryTr.RoundTrip(retryReq)
			atomic.AddInt64(&retryEntry.active, -1)
			if err2 == nil {
				retryEntry.mu.Lock()
				if retryEntry.transport == retryTr && retryEntry.failCount != 0 {
					retryEntry.failCount = 0
				}
				retryEntry.mu.Unlock()
			}
			return resp2, err2
		}
		go p.rotateLane(p.poolCtx(), entry)
	} else if time.Since(start) >= 3*time.Second {
		entry.mu.RLock()
		c := entry.conn
		sameTr := entry.transport == tr
		entry.mu.RUnlock()
		if sameTr && c != nil {
			if _, _, _, _, backoff, _, ok := readTCPInfoStall(c); ok && backoff >= 1 {
				go p.rotateLane(p.poolCtx(), entry)
			}
		}
	}
	return resp, err
}

// Close closes idle and tracked connections on all transports in the pool.
func (p *BackhaulPool) Close() {
	for _, entry := range p.lanes {
		entry.mu.RLock()
		tr := entry.transport
		tracker := entry.conns
		entry.mu.RUnlock()
		if tr != nil {
			tr.CloseIdleConnections()
		}
		if tracker != nil {
			tracker.closeAll()
		}
	}
}
