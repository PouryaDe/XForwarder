package relay

import (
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
	"sync"
	"sync/atomic"
	"time"
)

type laneEntry struct {
	mu          sync.RWMutex
	transport   *http.Transport
	conn        net.Conn
	createdAt   time.Time
	maxAge      time.Duration
	rotating    uint32
	ewmaMs      float64
	failCount   int
	slowStreak  int
	throttled   bool
	lastRetrans uint32
	lastSegsOut uint32
	lastProbe   time.Time
}

// BackhaulPool manages multiple mTLS HTTP/2 transport lanes with pre-warming and max-age rotation.
type BackhaulPool struct {
	backhaulAddr string
	tlsCfg       *tls.Config
	maxAgeBase   time.Duration
	prewarm      bool
	lanes        []*laneEntry
	nextIdx      uint64
	prewarms     *uint64
	rotations    *uint64
	dialer       *net.Dialer
	onPeerStats  func(active int64, upBytes, dlBytes uint64, ok bool)
}

// SetPeerStatsCallback registers a handler updated periodically from the exit mTLS /_xfwd_stats endpoint.
func (p *BackhaulPool) SetPeerStatsCallback(cb func(active int64, upBytes, dlBytes uint64, ok bool)) {
	p.onPeerStats = cb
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

	tlsCfg := &tls.Config{
		MinVersion:   tls.VersionTLS12,
		NextProtos:   []string{"h2", "http/1.1"},
		ServerName:   serverName,
		RootCAs:      caPool,
		Certificates: []tls.Certificate{clientCert},
	}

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
	}

	now := time.Now()
	for i := range p.lanes {
		entry := &laneEntry{
			createdAt: now,
			maxAge:    p.jitteredMaxAge(),
		}
		entry.transport = p.newTransport(entry)
		p.lanes[i] = entry
	}
	return p, nil
}

func (p *BackhaulPool) jitteredMaxAge() time.Duration {
	if p.maxAgeBase <= 0 {
		return 0
	}
	// Apply +/-15% jitter so lanes rotate smoothly instead of all at once.
	jitterSpan := int64(p.maxAgeBase) * 30 / 100
	if jitterSpan <= 0 {
		return p.maxAgeBase
	}
	offset := rand.Int63n(jitterSpan) - jitterSpan/2
	return p.maxAgeBase + time.Duration(offset)
}

func (p *BackhaulPool) newTransport(entry *laneEntry) *http.Transport {
	dialFn := func(ctx context.Context, network, addr string) (net.Conn, error) {
		c, err := p.dialer.DialContext(ctx, network, addr)
		if err == nil && entry != nil {
			if tc, ok := c.(*net.TCPConn); ok {
				_ = tc.SetNoDelay(true)
			}
			entry.mu.Lock()
			entry.conn = c
			entry.lastRetrans = 0
			entry.lastSegsOut = 0
			entry.throttled = false
			entry.mu.Unlock()
		}
		return c, err
	}
	return &http.Transport{
		DialContext:           dialFn,
		TLSClientConfig:       p.tlsCfg.Clone(),
		ForceAttemptHTTP2:     true,
		DisableCompression:    true,
		MaxIdleConns:          4,
		MaxIdleConnsPerHost:   1,
		IdleConnTimeout:       120 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
		ReadBufferSize:        64 * 1024,
		WriteBufferSize:       64 * 1024,
	}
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

	fresh := p.newTransport(entry)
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
	entry.createdAt = time.Now()
	entry.maxAge = p.jitteredMaxAge()
	entry.ewmaMs = freshEwma
	entry.failCount = 0
	entry.slowStreak = 0
	entry.throttled = false
	entry.lastRetrans = 0
	entry.lastSegsOut = 0
	entry.lastProbe = time.Now()
	entry.mu.Unlock()

	if p.rotations != nil {
		atomic.AddUint64(p.rotations, 1)
	}
	if old != nil {
		// Make-before-break: close idle connections in stages while active streams finish.
		time.AfterFunc(15*time.Second, old.CloseIdleConnections)
		time.AfterFunc(60*time.Second, old.CloseIdleConnections)
	}
}

func (p *BackhaulPool) bestHealthyEwma() float64 {
	best := 0.0
	for _, lane := range p.lanes {
		lane.mu.RLock()
		fails := lane.failCount
		ewma := lane.ewmaMs
		lane.mu.RUnlock()
		if fails == 0 && ewma > 0 && (best == 0 || ewma < best) {
			best = ewma
		}
	}
	return best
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

// StartWarmers warms lanes sequentially (if prewarm enabled) and runs staggered 30s health maintenance.
func (p *BackhaulPool) StartWarmers(ctx context.Context) {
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
		// Sync Kharej direct download_bytes every 10s over the already-open warm H2 lane.
		go func() {
			stTicker := time.NewTicker(10 * time.Second)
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

	// 5s kernel TCP_INFO watchdog: rotates lanes showing DPI-induced egress packet loss.
	go func() {
		tcpiTicker := time.NewTicker(5 * time.Second)
		defer tcpiTicker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-tcpiTicker.C:
				for _, lane := range p.lanes {
					lane.mu.RLock()
					c := lane.conn
					prevRetrans := lane.lastRetrans
					prevSegs := lane.lastSegsOut
					alreadyThrottled := lane.throttled
					lane.mu.RUnlock()

					if c == nil || alreadyThrottled {
						continue
					}
					_, _, totRetrans, segsOut, ok := readTCPInfo(c)
					if !ok {
						continue
					}
					lane.mu.Lock()
					if lane.conn == c {
						var retransDelta, segsDelta uint32
						if totRetrans >= prevRetrans {
							retransDelta = totRetrans - prevRetrans
						}
						if segsOut >= prevSegs {
							segsDelta = segsOut - prevSegs
						}
						lane.lastRetrans = totRetrans
						lane.lastSegsOut = segsOut
						throttledNow := (retransDelta >= 4 && segsDelta >= 10 && float64(retransDelta)/float64(segsDelta) >= 0.03) || retransDelta >= 10
						if throttledNow {
							lane.throttled = true
						}
						lane.mu.Unlock()
						if throttledNow {
							go p.rotateLane(ctx, lane)
						}
					} else {
						lane.mu.Unlock()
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
				bestEwma := p.bestHealthyEwma()
				for i, lane := range p.lanes {
					if ctx.Err() != nil {
						return
					}
					lane.mu.Lock()
					age := now.Sub(lane.createdAt)
					maxAge := lane.maxAge
					fails := lane.failCount
					ewma := lane.ewmaMs
					tr := lane.transport
					if bestEwma > 0 && ewma > bestEwma*2.5 && ewma > 300.0 {
						lane.slowStreak++
					} else {
						lane.slowStreak = 0
					}
					slowHits := lane.slowStreak
					lane.mu.Unlock()

					if fails >= 2 || slowHits >= 2 || (maxAge > 0 && age >= maxAge) {
						go p.rotateLane(ctx, lane)
					} else if p.prewarm {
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

// selectLane distributes streams across all healthy, unthrottled lanes to avoid single-TCP HoL blocking.
func (p *BackhaulPool) selectLane() *laneEntry {
	n := len(p.lanes)
	if n == 1 {
		return p.lanes[0]
	}
	startIdx := int(atomic.AddUint64(&p.nextIdx, 1) % uint64(n))
	bestEwma := p.bestHealthyEwma()

	// Tier 1: round-robin among healthy, unthrottled lanes within 1.6x of best RTT.
	for off := 0; off < n; off++ {
		lane := p.lanes[(startIdx+off)%n]
		lane.mu.RLock()
		fails := lane.failCount
		throttled := lane.throttled
		ewma := lane.ewmaMs
		lane.mu.RUnlock()
		withinCeiling := bestEwma <= 0 || ewma <= 0 || ewma <= bestEwma*1.6
		if fails == 0 && !throttled && withinCeiling {
			return lane
		}
	}

	// Tier 2: fallback to lowest failCount (unthrottled preferred) then lowest EWMA.
	var best *laneEntry
	bestFails := int(1 << 30)
	bestScore := 1e12
	for off := 0; off < n; off++ {
		lane := p.lanes[(startIdx+off)%n]
		lane.mu.RLock()
		fails := lane.failCount
		throttled := lane.throttled
		ewma := lane.ewmaMs
		lane.mu.RUnlock()
		penalty := 0
		if throttled {
			penalty = 100
		}
		effFails := fails + penalty
		score := ewma
		if score <= 0 {
			score = 999999.0 + float64(off)
		}
		if effFails < bestFails || (effFails == bestFails && score < bestScore) {
			best = lane
			bestFails = effFails
			bestScore = score
		}
	}
	if best == nil {
		return p.lanes[startIdx]
	}
	return best
}

// RoundTrip dispatches a request across the healthiest low-RTT lane, triggering rotation if aged.
func (p *BackhaulPool) RoundTrip(req *http.Request) (*http.Response, error) {
	entry := p.selectLane()

	entry.mu.RLock()
	tr := entry.transport
	aged := entry.maxAge > 0 && time.Since(entry.createdAt) >= entry.maxAge
	entry.mu.RUnlock()

	if aged {
		go p.rotateLane(context.Background(), entry)
	}
	resp, err := tr.RoundTrip(req)
	if err != nil && req.Context().Err() == nil {
		entry.mu.Lock()
		if entry.transport == tr {
			entry.failCount++
		}
		entry.mu.Unlock()
	}
	return resp, err
}

// Close closes idle connections on all transports in the pool.
func (p *BackhaulPool) Close() {
	for _, entry := range p.lanes {
		entry.mu.RLock()
		tr := entry.transport
		entry.mu.RUnlock()
		if tr != nil {
			tr.CloseIdleConnections()
		}
	}
}
