package relay

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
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

const (
	muxALPN            = "xfwd-mux1"
	muxHeaderLen       = 17
	muxChunkSize       = 8 * 1024
	maxMuxFramePayload = 64 * 1024
	muxStreamIdle      = 75 * time.Second
	muxMaxReorder      = 128

	muxOpen      byte = 1
	muxData      byte = 2
	muxHalfClose byte = 3
	muxRespHead  byte = 4
	muxRespData  byte = 5
	muxClose     byte = 6
	muxPing      byte = 7
	muxPong      byte = 8
	muxTCPOpen   byte = 9
	muxRetire    byte = 10
)

type muxOpenMeta struct {
	Method        string              `json:"m"`
	URI           string              `json:"u"`
	Host          string              `json:"h"`
	Header        map[string][]string `json:"hdr,omitempty"`
	Chunked       bool                `json:"chk,omitempty"`
	ContentLength int64               `json:"cl,omitempty"`
}

type muxRespMeta struct {
	Status int                 `json:"s"`
	Header map[string][]string `json:"hdr,omitempty"`
}

func encodeMuxFrame(typ byte, streamID uint64, seq uint32, payload []byte) []byte {
	buf := make([]byte, muxHeaderLen+len(payload))
	buf[0] = typ
	binary.BigEndian.PutUint64(buf[1:9], streamID)
	binary.BigEndian.PutUint32(buf[9:13], seq)
	binary.BigEndian.PutUint32(buf[13:17], uint32(len(payload)))
	if len(payload) > 0 {
		copy(buf[muxHeaderLen:], payload)
	}
	return buf
}

func readMuxFrame(r io.Reader) (typ byte, streamID uint64, seq uint32, payload []byte, err error) {
	var hdr [muxHeaderLen]byte
	if _, err = io.ReadFull(r, hdr[:]); err != nil {
		return 0, 0, 0, nil, err
	}
	typ = hdr[0]
	streamID = binary.BigEndian.Uint64(hdr[1:9])
	seq = binary.BigEndian.Uint32(hdr[9:13])
	n := binary.BigEndian.Uint32(hdr[13:17])
	if n > maxMuxFramePayload {
		return 0, 0, 0, nil, fmt.Errorf("mux frame payload too large: %d", n)
	}
	if n > 0 {
		payload = make([]byte, n)
		if _, err = io.ReadFull(r, payload); err != nil {
			return 0, 0, 0, nil, err
		}
	}
	return typ, streamID, seq, payload, nil
}

func cloneFilteredHeaders(r *http.Request) map[string][]string {
	out := make(map[string][]string, len(r.Header)+2)
	for k, vals := range r.Header {
		ck := http.CanonicalHeaderKey(k)
		if hopByHopHeaders[ck] || ck == "Host" || ck == "Content-Length" {
			continue
		}
		cp := make([]string, len(vals))
		copy(cp, vals)
		out[k] = cp
	}
	if clientIP, _, err := net.SplitHostPort(r.RemoteAddr); err == nil && clientIP != "" {
		if prior := r.Header.Get("X-Forwarded-For"); prior != "" {
			out["X-Forwarded-For"] = []string{prior + ", " + clientIP}
		} else {
			out["X-Forwarded-For"] = []string{clientIP}
		}
		if r.Header.Get("X-Real-IP") == "" {
			out["X-Real-IP"] = []string{clientIP}
		}
	}
	return out
}

func encodeOpenPayload(r *http.Request) ([]byte, error) {
	reqURI := r.URL.RequestURI()
	if reqURI == "" {
		reqURI = "/"
	}
	host := r.Host
	if host == "" {
		host = r.URL.Host
	}
	meta := muxOpenMeta{
		Method:        r.Method,
		URI:           reqURI,
		Host:          host,
		Header:        cloneFilteredHeaders(r),
		Chunked:       r.Body != nil && r.ContentLength < 0,
		ContentLength: r.ContentLength,
	}
	return json.Marshal(meta)
}

func encodeRespHeadPayload(status int, hdr http.Header) ([]byte, error) {
	filtered := make(map[string][]string, len(hdr))
	for k, vals := range hdr {
		ck := http.CanonicalHeaderKey(k)
		if hopByHopHeaders[ck] || ck == "Content-Length" {
			continue
		}
		cp := make([]string, len(vals))
		copy(cp, vals)
		filtered[k] = cp
	}
	return json.Marshal(muxRespMeta{Status: status, Header: filtered})
}

func writeRawHTTPHead(conn net.Conn, meta muxOpenMeta) error {
	var sb strings.Builder
	fmt.Fprintf(&sb, "%s %s HTTP/1.1\r\n", meta.Method, meta.URI)
	fmt.Fprintf(&sb, "Host: %s\r\n", meta.Host)
	for k, vals := range meta.Header {
		ck := http.CanonicalHeaderKey(k)
		if hopByHopHeaders[ck] || ck == "Host" || ck == "Content-Length" {
			continue
		}
		for _, v := range vals {
			fmt.Fprintf(&sb, "%s: %s\r\n", k, v)
		}
	}
	if meta.Chunked {
		sb.WriteString("Transfer-Encoding: chunked\r\n")
	} else if meta.ContentLength > 0 {
		fmt.Fprintf(&sb, "Content-Length: %d\r\n", meta.ContentLength)
	} else if meta.Method == http.MethodPost || meta.Method == http.MethodPut || meta.Method == http.MethodPatch {
		sb.WriteString("Content-Length: 0\r\n")
	}
	sb.WriteString("Connection: close\r\n\r\n")
	return writeAll(conn, []byte(sb.String()))
}

// ---------- Upload-Side Striped 1+1 Raced Multiplexer Pool ----------

type muxLane struct {
	mu          sync.RWMutex
	idx         int
	conn        net.Conn
	rawConn     net.Conn
	priCh       chan []byte
	dupCh       chan []byte
	stopCh      chan struct{}
	stopOnce    sync.Once
	dead        uint32
	retiring    uint32
	throttled   bool
	rotating    uint32
	createdAt   time.Time
	maxAge      time.Duration
	ewmaMs      float64
	slowStreak  int
	lastRetrans uint32
	lastSegsOut uint32
	lastRxNs    int64
}

func (l *muxLane) markDead() {
	if atomic.CompareAndSwapUint32(&l.dead, 0, 1) {
		l.stopOnce.Do(func() { close(l.stopCh) })
		if l.conn != nil {
			_ = l.conn.Close()
		}
	}
}

func (l *muxLane) writerLoop(onErr func(*muxLane)) {
	for {
		var frame []byte
		// Always drain primary frames before secondary redundant duplicates.
		select {
		case <-l.stopCh:
			return
		case frame = <-l.priCh:
		default:
			select {
			case <-l.stopCh:
				return
			case frame = <-l.priCh:
			case frame = <-l.dupCh:
			}
		}
		if atomic.LoadUint32(&l.dead) != 0 || l.conn == nil {
			return
		}
		_ = l.conn.SetWriteDeadline(time.Now().Add(4 * time.Second))
		if err := writeAll(l.conn, frame); err != nil {
			l.markDead()
			if onErr != nil {
				onErr(l)
			}
			return
		}
		_ = l.conn.SetWriteDeadline(time.Time{})
	}
}

type uploadStream struct {
	id             uint64
	mu             sync.Mutex
	rxHead         *muxRespMeta
	rxHeadWritten  bool
	rxReorder      map[uint32][]byte
	rxNextSeq      uint32
	remoteClosed   bool
	remoteHadHead  bool
	remoteClosedAt int64
	remoteCloseSeq uint32
	notifyCh       chan struct{}
	doneCh         chan struct{}
	lastActive     int64
}

func (s *uploadStream) signal() {
	select {
	case s.notifyCh <- struct{}{}:
	default:
	}
}

// MuxPool manages striped + 1+1 raced backhaul lanes from Iran upload to Kharej exit.
type MuxPool struct {
	reverse      bool
	backhaulAddr string
	tlsCfg       *tls.Config
	obfsKey      [32]byte
	maxAgeBase   time.Duration
	lanes        []*muxLane
	nextIdx      uint64
	nextStreamID uint64
	prewarms     *uint64
	rotations    *uint64
	stats        *Stats
	dialer       *net.Dialer
	rngMu        sync.Mutex
	rng          *rand.Rand
	streamsMu    sync.RWMutex
	streams      map[uint64]*uploadStream
	ctx          context.Context
	cancel       context.CancelFunc
	onPeerStats  func(active int64, upBytes, dlBytes uint64, ok bool)
}

// NewMuxPool builds a whitened mTLS striped multiplexer pool targeting backhaulAddr.
func NewMuxPool(
	backhaulAddr, caFile, certFile, keyFile, serverName string,
	poolLanes, maxAgeSec int,
	prewarms, rotations *uint64,
	stats *Stats,
) (*MuxPool, error) {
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
	if poolLanes <= 0 {
		poolLanes = 8
	}
	effMaxAge := time.Duration(0)
	if maxAgeSec > 0 {
		effMaxAge = time.Duration(maxAgeSec) * time.Second
	}

	tlsCfg := &tls.Config{
		MinVersion:   tls.VersionTLS12,
		NextProtos:   []string{muxALPN},
		ServerName:   serverName,
		RootCAs:      caPool,
		Certificates: []tls.Certificate{clientCert},
	}

	pctx, cancel := context.WithCancel(context.Background())
	p := &MuxPool{
		backhaulAddr: backhaulAddr,
		tlsCfg:       tlsCfg,
		obfsKey:      deriveObfsKey(caPEM),
		maxAgeBase:   effMaxAge,
		lanes:        make([]*muxLane, poolLanes),
		nextStreamID: uint64(time.Now().Unix()&0xFFFFFFFF) << 32,
		prewarms:     prewarms,
		rotations:    rotations,
		stats:        stats,
		dialer: &net.Dialer{
			Timeout:   8 * time.Second,
			KeepAlive: 25 * time.Second,
		},
		rng:     rand.New(rand.NewSource(time.Now().UnixNano())),
		streams: make(map[uint64]*uploadStream),
		ctx:     pctx,
		cancel:  cancel,
	}
	for i := 0; i < poolLanes; i++ {
		p.lanes[i] = &muxLane{
			idx:    i,
			stopCh: make(chan struct{}),
			dead:   1,
			priCh:  make(chan []byte, 256),
			dupCh:  make(chan []byte, 128),
		}
	}
	return p, nil
}

func (p *MuxPool) SetPeerStatsCallback(cb func(active int64, upBytes, dlBytes uint64, ok bool)) {
	p.onPeerStats = cb
}

func (p *MuxPool) jitteredMaxAge() time.Duration {
	if p.maxAgeBase <= 0 {
		return 0
	}
	span := int64(p.maxAgeBase) * 30 / 100
	if span <= 0 {
		return p.maxAgeBase
	}
	p.rngMu.Lock()
	off := p.rng.Int63n(span) - span/2
	p.rngMu.Unlock()
	return p.maxAgeBase + time.Duration(off)
}

func (p *MuxPool) dialLane(ctx context.Context, idx int, ageOffset time.Duration) (*muxLane, error) {
	dialCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
	defer cancel()

	rawConn, err := p.dialer.DialContext(dialCtx, "tcp", p.backhaulAddr)
	if err != nil {
		return nil, err
	}
	if tc, ok := rawConn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}
	tuneTCPSocket(rawConn, 64*1024)

	obfs := newClientObfsConn(rawConn, p.obfsKey)
	tlsConn := tls.Client(obfs, p.tlsCfg.Clone())
	t0 := time.Now()
	_ = tlsConn.SetDeadline(time.Now().Add(8 * time.Second))
	if err := tlsConn.Handshake(); err != nil {
		_ = tlsConn.Close()
		return nil, err
	}
	_ = tlsConn.SetDeadline(time.Time{})

	hsRtt := float64(time.Since(t0).Microseconds()) / 1000.0
	if hsRtt < 1.0 {
		hsRtt = 1.0
	}
	if rttK, _, _, _, ok := readTCPInfo(rawConn); ok && rttK >= 0.5 {
		hsRtt = rttK
	}

	now := time.Now()
	if ageOffset > 0 {
		now = now.Add(-ageOffset)
	}
	lane := &muxLane{
		idx:       idx,
		conn:      tlsConn,
		rawConn:   rawConn,
		priCh:     make(chan []byte, 256),
		dupCh:     make(chan []byte, 128),
		stopCh:    make(chan struct{}),
		createdAt: now,
		maxAge:    p.jitteredMaxAge(),
		ewmaMs:    hsRtt,
		lastRxNs:  time.Now().UnixNano(),
	}
	if p.prewarms != nil {
		atomic.AddUint64(p.prewarms, 1)
	}
	go lane.writerLoop(func(deadLane *muxLane) {
		if p.ctx.Err() == nil && !p.reverse {
			go p.rotateIfCurrent(deadLane, false)
		}
	})
	go p.readerLoop(lane)
	return lane, nil
}

// NewReverseMuxPool creates an empty reverse-mode MuxPool populated dynamically by AddAcceptedLane.
func NewReverseMuxPool(poolLanes int, stats *Stats) *MuxPool {
	if poolLanes <= 0 {
		poolLanes = 8
	}
	pctx, cancel := context.WithCancel(context.Background())
	return &MuxPool{
		reverse:      true,
		lanes:        make([]*muxLane, 0, poolLanes*2),
		nextStreamID: uint64(time.Now().Unix()&0xFFFFFFFF) << 32,
		stats:        stats,
		rng:          rand.New(rand.NewSource(time.Now().UnixNano())),
		streams:      make(map[uint64]*uploadStream),
		ctx:          pctx,
		cancel:       cancel,
	}
}

// AddAcceptedLane registers a newly accepted reverse-dialed mTLS connection from Kharej into MuxPool.
func (p *MuxPool) AddAcceptedLane(tlsConn net.Conn, rawConn net.Conn) {
	if tlsConn == nil || p.ctx.Err() != nil {
		if tlsConn != nil {
			_ = tlsConn.Close()
		}
		return
	}
	if rawConn != nil {
		if tc, ok := rawConn.(*net.TCPConn); ok {
			_ = tc.SetNoDelay(true)
		}
		tuneTCPSocket(rawConn, 64*1024)
	}
	now := time.Now()
	lane := &muxLane{
		conn:      tlsConn,
		rawConn:   rawConn,
		priCh:     make(chan []byte, 256),
		dupCh:     make(chan []byte, 128),
		stopCh:    make(chan struct{}),
		createdAt: now,
		ewmaMs:    0,
		lastRxNs:  now.UnixNano(),
	}

	p.streamsMu.Lock()
	replaced := false
	for i, existing := range p.lanes {
		if existing == nil || atomic.LoadUint32(&existing.dead) != 0 {
			lane.idx = i
			p.lanes[i] = lane
			replaced = true
			break
		}
	}
	if !replaced {
		maxCap := cap(p.lanes)
		if maxCap < 16 {
			maxCap = 16
		}
		if len(p.lanes) < maxCap {
			lane.idx = len(p.lanes)
			p.lanes = append(p.lanes, lane)
		} else {
			oldestIdx := 0
			for i := 1; i < len(p.lanes); i++ {
				if p.lanes[i].createdAt.Before(p.lanes[oldestIdx].createdAt) {
					oldestIdx = i
				}
			}
			old := p.lanes[oldestIdx]
			lane.idx = oldestIdx
			p.lanes[oldestIdx] = lane
			if old != nil {
				atomic.StoreUint32(&old.retiring, 1)
				time.AfterFunc(12*time.Second, old.markDead)
			}
		}
	}
	p.streamsMu.Unlock()

	if p.stats != nil {
		atomic.AddUint64(&p.stats.BackhaulPrewarms, 1)
	}
	go lane.writerLoop(nil)
	go p.readerLoop(lane)

	var ts [8]byte
	binary.BigEndian.PutUint64(ts[:], uint64(now.UnixNano()))
	select {
	case lane.priCh <- encodeMuxFrame(muxPing, 0, 0, ts[:]):
	default:
	}
}

// StartReverse runs the 5s ping heartbeat and dead-lane eviction loop for passive reverse mode.
func (p *MuxPool) StartReverse(ctx context.Context) {
	go func() {
		tick := time.NewTicker(5 * time.Second)
		defer tick.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-p.ctx.Done():
				return
			case <-tick.C:
				now := time.Now()
				p.streamsMu.RLock()
				snap := make([]*muxLane, len(p.lanes))
				copy(snap, p.lanes)
				p.streamsMu.RUnlock()

				for _, lane := range snap {
					if lane == nil || atomic.LoadUint32(&lane.dead) != 0 {
						continue
					}
					lastRx := atomic.LoadInt64(&lane.lastRxNs)
					if now.Sub(time.Unix(0, lastRx)) > 12*time.Second {
						lane.markDead()
						continue
					}
					if lane.rawConn != nil {
						rttMs, _, totRetrans, segsOut, backoff, rtoMs, ok := readTCPInfoStall(lane.rawConn)
						if ok {
							lane.mu.Lock()
							prevRet := lane.lastRetrans
							prevSeg := lane.lastSegsOut
							var retransDelta, segsDelta uint32
							if totRetrans >= prevRet {
								retransDelta = totRetrans - prevRet
							}
							if segsOut >= prevSeg {
								segsDelta = segsOut - prevSeg
							}
							lane.lastRetrans = totRetrans
							lane.lastSegsOut = segsOut
							if rttMs >= 0.5 {
								if lane.ewmaMs <= 0 {
									lane.ewmaMs = rttMs
								} else {
									lane.ewmaMs = 0.25*rttMs + 0.75*lane.ewmaMs
								}
							}
							stalled := backoff >= 2 || rtoMs >= 2000.0 ||
								(time.Since(lane.createdAt) >= 5*time.Second &&
									((segsDelta >= 12 && retransDelta >= 2 && float64(retransDelta)/float64(segsDelta) >= 0.04) || retransDelta >= 10))
							if stalled {
								lane.throttled = true
							}
							lane.mu.Unlock()
							if stalled {
								time.AfterFunc(2*time.Second, lane.markDead)
							}
						}
					}
				}
				p.sendAllPings()
			}
		}
	}()
}

func (p *MuxPool) readerLoop(lane *muxLane) {
	defer func() {
		lane.markDead()
		if p.ctx.Err() == nil && !p.reverse {
			go p.rotateIfCurrent(lane, false)
		}
	}()
	br := bufio.NewReaderSize(lane.conn, 64*1024)
	for {
		_ = lane.conn.SetReadDeadline(time.Now().Add(15 * time.Second))
		typ, sid, seq, payload, err := readMuxFrame(br)
		if err != nil {
			return
		}
		atomic.StoreInt64(&lane.lastRxNs, time.Now().UnixNano())
		switch typ {
		case muxPong:
			if len(payload) >= 8 {
				sentNs := int64(binary.BigEndian.Uint64(payload[0:8]))
				rttMs := float64(time.Now().UnixNano()-sentNs) / 1e6
				if rttMs >= 0.5 && rttMs < 10000 {
					lane.mu.Lock()
					if lane.ewmaMs <= 0 {
						lane.ewmaMs = rttMs
					} else {
						lane.ewmaMs = 0.25*rttMs + 0.75*lane.ewmaMs
					}
					lane.mu.Unlock()
				}
			}
			if len(payload) > 8 && p.onPeerStats != nil {
				var snap StatusSnapshot
				if json.Unmarshal(payload[8:], &snap) == nil && snap.OK {
					p.onPeerStats(snap.ActiveStreams, snap.UploadBytes, snap.DownloadBytes, true)
				}
			}

		case muxRespHead:
			var meta muxRespMeta
			if json.Unmarshal(payload, &meta) != nil {
				continue
			}
			p.streamsMu.RLock()
			us := p.streams[sid]
			p.streamsMu.RUnlock()
			if us == nil {
				continue
			}
			us.mu.Lock()
			if us.rxHead == nil {
				us.rxHead = &meta
				atomic.StoreInt64(&us.lastActive, time.Now().UnixNano())
				us.signal()
			}
			us.mu.Unlock()

		case muxRespData:
			p.streamsMu.RLock()
			us := p.streams[sid]
			p.streamsMu.RUnlock()
			if us == nil {
				continue
			}
			us.mu.Lock()
			if seq >= us.rxNextSeq {
				if _, dup := us.rxReorder[seq]; !dup && len(us.rxReorder) < muxMaxReorder {
					us.rxReorder[seq] = payload
					atomic.StoreInt64(&us.lastActive, time.Now().UnixNano())
					us.signal()
				}
			}
			us.mu.Unlock()

		case muxClose:
			p.streamsMu.RLock()
			us := p.streams[sid]
			p.streamsMu.RUnlock()
			if us == nil {
				continue
			}
			hadHeadFlag := len(payload) > 0 && payload[0] == 1
			us.mu.Lock()
			updated := false
			if hadHeadFlag && !us.remoteHadHead {
				us.remoteHadHead = true
				updated = true
			}
			if !us.remoteClosed || seq < us.remoteCloseSeq {
				us.remoteClosed = true
				us.remoteCloseSeq = seq
				if us.remoteClosedAt == 0 {
					us.remoteClosedAt = time.Now().UnixNano()
				}
				updated = true
			}
			if updated {
				atomic.StoreInt64(&us.lastActive, time.Now().UnixNano())
				us.signal()
			}
			us.mu.Unlock()

		case muxRetire:
			atomic.StoreUint32(&lane.retiring, 1)
		}
	}
}

func (p *MuxPool) rotateIfCurrent(lane *muxLane, countRotation bool) {
	if lane == nil || p.ctx.Err() != nil {
		return
	}
	idx := lane.idx
	if idx < 0 || idx >= len(p.lanes) {
		return
	}
	p.streamsMu.RLock()
	cur := p.lanes[idx]
	p.streamsMu.RUnlock()
	if cur != lane {
		return
	}
	p.rotateLaneIdx(idx, countRotation)
}

func (p *MuxPool) rotateLaneIdx(idx int, countRotation bool) {
	if idx < 0 || idx >= len(p.lanes) || p.ctx.Err() != nil {
		return
	}
	p.streamsMu.RLock()
	cur := p.lanes[idx]
	p.streamsMu.RUnlock()
	if cur == nil || !atomic.CompareAndSwapUint32(&cur.rotating, 0, 1) {
		return
	}

	fresh, err := p.dialLane(p.ctx, idx, 0)
	if err != nil {
		atomic.StoreUint32(&cur.rotating, 0)
		return
	}

	p.streamsMu.Lock()
	old := p.lanes[idx]
	p.lanes[idx] = fresh
	p.streamsMu.Unlock()

	if countRotation && p.rotations != nil {
		atomic.AddUint64(p.rotations, 1)
	}
	if old != nil && old != fresh {
		// Retire immediately so new frames shift to fresh, then wait for in-flight flush.
		atomic.StoreUint32(&old.retiring, 1)
		time.AfterFunc(8*time.Second, old.markDead)
	}
}

func (p *MuxPool) Start(ctx context.Context) {
	n := len(p.lanes)
	for i := 0; i < n; i++ {
		if ctx.Err() != nil {
			break
		}
		var offset time.Duration
		if p.maxAgeBase > 0 && n > 1 {
			offset = time.Duration(i) * (p.maxAgeBase / time.Duration(n))
		}
		if fresh, err := p.dialLane(ctx, i, offset); err == nil {
			p.streamsMu.Lock()
			p.lanes[i] = fresh
			p.streamsMu.Unlock()
		}
		if i+1 < n {
			time.Sleep(100 * time.Millisecond)
		}
	}

	// 5s TCP_INFO watchdog: detects egress loss immediately & rotates degraded sockets.
	go func() {
		tcpiTick := time.NewTicker(5 * time.Second)
		defer tcpiTick.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-p.ctx.Done():
				return
			case <-tcpiTick.C:
				for i := 0; i < len(p.lanes); i++ {
					p.streamsMu.RLock()
					lane := p.lanes[i]
					p.streamsMu.RUnlock()
					if lane == nil || atomic.LoadUint32(&lane.dead) != 0 {
						go p.rotateLaneIdx(i, false)
						continue
					}
					rttMs, _, totRetrans, segsOut, backoff, rtoMs, ok := readTCPInfoStall(lane.rawConn)
					lastRx := atomic.LoadInt64(&lane.lastRxNs)
					rxStale := time.Since(time.Unix(0, lastRx)) > 12*time.Second
					if !ok && !rxStale {
						continue
					}
					lane.mu.Lock()
					shouldRotate := rxStale
					if ok {
						prevRet := lane.lastRetrans
						prevSeg := lane.lastSegsOut
						var retransDelta, segsDelta uint32
						if totRetrans >= prevRet {
							retransDelta = totRetrans - prevRet
						}
						if segsOut >= prevSeg {
							segsDelta = segsOut - prevSeg
						}
						lane.lastRetrans = totRetrans
						lane.lastSegsOut = segsOut
						if rttMs >= 0.5 {
							if lane.ewmaMs <= 0 {
								lane.ewmaMs = rttMs
							} else {
								lane.ewmaMs = 0.25*rttMs + 0.75*lane.ewmaMs
							}
						}
						age := time.Since(lane.createdAt)
						if backoff >= 2 || rtoMs >= 2000.0 ||
							(age >= 5*time.Second &&
								((segsDelta >= 12 && retransDelta >= 2 && float64(retransDelta)/float64(segsDelta) >= 0.04) || retransDelta >= 10)) {
							lane.throttled = true
							shouldRotate = true
						}
						if !shouldRotate && lane.maxAge > 0 && age >= lane.maxAge {
							shouldRotate = true
						}
					} else if rxStale {
						lane.throttled = true
					}
					lane.mu.Unlock()
					if shouldRotate {
						go p.rotateLaneIdx(i, true)
					}
				}
			}
		}
	}()

	// 5s Ping + Peer Stats heartbeat across every active lane (keeps 15s read deadlines fresh).
	go func() {
		pingTick := time.NewTicker(5 * time.Second)
		defer pingTick.Stop()
		p.sendAllPings()
		for {
			select {
			case <-ctx.Done():
				return
			case <-p.ctx.Done():
				return
			case <-pingTick.C:
				p.sendAllPings()
			}
		}
	}()
}

func (p *MuxPool) sendAllPings() {
	var ts [8]byte
	binary.BigEndian.PutUint64(ts[:], uint64(time.Now().UnixNano()))
	frame := encodeMuxFrame(muxPing, 0, 0, ts[:])
	p.streamsMu.RLock()
	snap := make([]*muxLane, len(p.lanes))
	copy(snap, p.lanes)
	p.streamsMu.RUnlock()
	for _, lane := range snap {
		if lane == nil || atomic.LoadUint32(&lane.dead) != 0 {
			continue
		}
		select {
		case lane.priCh <- frame:
		default:
		}
	}
}

func (p *MuxPool) selectPair() (*muxLane, *muxLane) {
	p.streamsMu.RLock()
	snap := make([]*muxLane, len(p.lanes))
	copy(snap, p.lanes)
	p.streamsMu.RUnlock()

	n := len(snap)
	if n == 0 {
		return nil, nil
	}

	nowNs := time.Now().UnixNano()
	bestEwma := 0.0
	for _, l := range snap {
		if l == nil || atomic.LoadUint32(&l.dead) != 0 || atomic.LoadUint32(&l.retiring) != 0 {
			continue
		}
		if nowNs-atomic.LoadInt64(&l.lastRxNs) > int64(10*time.Second) {
			continue
		}
		l.mu.RLock()
		thr := l.throttled
		ewma := l.ewmaMs
		l.mu.RUnlock()
		if !thr && ewma > 0 && (bestEwma == 0 || ewma < bestEwma) {
			bestEwma = ewma
		}
	}

	start := int(atomic.AddUint64(&p.nextIdx, 1) % uint64(n))
	var first, second *muxLane

	// Pass 1: fresh, unthrottled & within 1.35*bestEwma + 15ms (or unmeasured ewma == 0).
	for off := 0; off < n; off++ {
		l := snap[(start+off)%n]
		if l == nil || atomic.LoadUint32(&l.dead) != 0 || atomic.LoadUint32(&l.retiring) != 0 {
			continue
		}
		if nowNs-atomic.LoadInt64(&l.lastRxNs) > int64(10*time.Second) {
			continue
		}
		l.mu.RLock()
		thr := l.throttled
		ewma := l.ewmaMs
		l.mu.RUnlock()
		if !thr && (bestEwma <= 0 || ewma <= 0 || ewma <= bestEwma*1.35+15.0) {
			if first == nil {
				first = l
			} else if second == nil {
				second = l
				break
			}
		}
	}
	// Pass 2: fallback to any non-retiring connected lane.
	if first == nil || second == nil {
		for off := 0; off < n; off++ {
			l := snap[(start+off)%n]
			if l == nil || atomic.LoadUint32(&l.dead) != 0 || atomic.LoadUint32(&l.retiring) != 0 {
				continue
			}
			if first == nil {
				first = l
			} else if second == nil && l != first {
				second = l
				break
			}
		}
	}
	// Pass 3: last-resort fallback to any live lane even if retiring.
	if first == nil {
		for off := 0; off < n; off++ {
			l := snap[(start+off)%n]
			if l == nil || atomic.LoadUint32(&l.dead) != 0 {
				continue
			}
			if first == nil {
				first = l
			} else if second == nil && l != first {
				second = l
				break
			}
		}
	}
	return first, second
}

func (p *MuxPool) sendStreamFrame(ctx context.Context, frame []byte, allowDup bool) error {
	l1, l2 := p.selectPair()
	if l1 == nil {
		if !p.reverse {
			// Emergency synchronous dial if all lanes were disconnected in direct mode.
			p.rotateLaneIdx(0, false)
			l1, l2 = p.selectPair()
		}
		if l1 == nil {
			return errors.New("no active mux backhaul lanes")
		}
	}

	if allowDup && l2 != nil && l2 != l1 && len(frame) <= muxChunkSize+64 && len(l2.priCh) < cap(l2.priCh)/2 {
		select {
		case l2.dupCh <- frame:
		default:
		}
	}

	timer := time.NewTimer(3 * time.Second)
	defer timer.Stop()
	select {
	case l1.priCh <- frame:
		return nil
	case <-l1.stopCh:
		if l2 != nil && atomic.LoadUint32(&l2.dead) == 0 {
			select {
			case l2.priCh <- frame:
				return nil
			case <-ctx.Done():
				return ctx.Err()
			case <-timer.C:
				return errors.New("mux lane enqueue timeout")
			}
		}
		return errors.New("mux lane closed during send")
	case <-ctx.Done():
		return ctx.Err()
	case <-p.ctx.Done():
		return errors.New("mux pool closed")
	case <-timer.C:
		if l2 != nil && atomic.LoadUint32(&l2.dead) == 0 {
			select {
			case l2.priCh <- frame:
				return nil
			default:
			}
		}
		return errors.New("mux lane enqueue timeout")
	}
}

// ServeHTTP transports an HTTP request/response stream over striped 1+1 raced backhaul lanes.
func (p *MuxPool) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	openPayload, err := encodeOpenPayload(r)
	if err != nil {
		if p.stats != nil {
			atomic.AddUint64(&p.stats.UpstreamErrors, 1)
		}
		http.Error(w, "invalid request", http.StatusBadRequest)
		return
	}

	sid := atomic.AddUint64(&p.nextStreamID, 1)
	us := &uploadStream{
		id:         sid,
		rxReorder:  make(map[uint32][]byte),
		notifyCh:   make(chan struct{}, 1),
		doneCh:     make(chan struct{}),
		lastActive: time.Now().UnixNano(),
	}

	p.streamsMu.Lock()
	p.streams[sid] = us
	p.streamsMu.Unlock()

	defer func() {
		close(us.doneCh)
		p.streamsMu.Lock()
		delete(p.streams, sid)
		p.streamsMu.Unlock()

		us.mu.Lock()
		remClosed := us.remoteClosed
		us.mu.Unlock()
		if !remClosed && p.ctx.Err() == nil {
			_ = p.sendStreamFrame(p.ctx, encodeMuxFrame(muxClose, sid, 0, nil), true)
		}
		if r.Body != nil {
			_ = r.Body.Close()
		}
	}()

	if err := p.sendStreamFrame(r.Context(), encodeMuxFrame(muxOpen, sid, 0, openPayload), true); err != nil {
		if p.stats != nil {
			atomic.AddUint64(&p.stats.UpstreamErrors, 1)
		}
		http.Error(w, "backhaul unavailable", http.StatusBadGateway)
		return
	}

	if r.Body != nil && r.ContentLength != 0 {
		go func() {
			buf := make([]byte, muxChunkSize)
			var seq uint32
			for {
				select {
				case <-us.doneCh:
					return
				case <-r.Context().Done():
					return
				default:
				}
				n, rerr := r.Body.Read(buf)
				if n > 0 {
					if p.stats != nil {
						atomic.AddUint64(&p.stats.UploadBytes, uint64(n))
					}
					atomic.StoreInt64(&us.lastActive, time.Now().UnixNano())
					chunk := make([]byte, n)
					copy(chunk, buf[:n])
					if err := p.sendStreamFrame(r.Context(), encodeMuxFrame(muxData, sid, seq, chunk), true); err != nil {
						return
					}
					seq++
				}
				if rerr != nil {
					if rerr == io.EOF {
						_ = p.sendStreamFrame(p.ctx, encodeMuxFrame(muxHalfClose, sid, seq, nil), true)
					} else if r.Context().Err() == nil {
						_ = p.sendStreamFrame(p.ctx, encodeMuxFrame(muxClose, sid, 0, nil), false)
					}
					return
				}
			}
		}()
	}

	fl, _ := w.(http.Flusher)
	watchdog := time.NewTicker(15 * time.Second)
	defer watchdog.Stop()

	for {
		us.mu.Lock()
		if !us.rxHeadWritten && us.rxHead != nil {
			for k, vals := range us.rxHead.Header {
				for _, v := range vals {
					w.Header().Add(k, v)
				}
			}
			status := us.rxHead.Status
			if status <= 0 {
				status = http.StatusOK
			}
			w.WriteHeader(status)
			us.rxHeadWritten = true
			if fl != nil {
				fl.Flush()
			}
		}

		wrote := false
		var toWrite [][]byte
		if us.rxHeadWritten {
			for {
				chunk, ok := us.rxReorder[us.rxNextSeq]
				if !ok {
					break
				}
				delete(us.rxReorder, us.rxNextSeq)
				us.rxNextSeq++
				toWrite = append(toWrite, chunk)
			}
		}
		closeTimedOut := us.remoteClosed && us.remoteClosedAt > 0 && (time.Now().UnixNano()-us.remoteClosedAt > int64(5*time.Second))
		var done bool
		if us.remoteClosed {
			if us.rxHeadWritten {
				done = us.rxNextSeq >= us.remoteCloseSeq || closeTimedOut
			} else if !us.remoteHadHead {
				done = true
			} else {
				done = closeTimedOut
			}
		}
		waitingClose := us.remoteClosed && !done
		hadHead := us.rxHeadWritten
		us.mu.Unlock()

		for _, chunk := range toWrite {
			if _, werr := w.Write(chunk); werr != nil {
				return
			}
			if p.stats != nil {
				atomic.AddUint64(&p.stats.DownloadBytes, uint64(len(chunk)))
			}
			atomic.StoreInt64(&us.lastActive, time.Now().UnixNano())
			wrote = true
		}
		if wrote && fl != nil {
			fl.Flush()
		}
		if done {
			if !hadHead {
				if p.stats != nil {
					atomic.AddUint64(&p.stats.UpstreamErrors, 1)
				}
				http.Error(w, "upstream closed without response", http.StatusBadGateway)
			}
			return
		}

		var closeTimer *time.Timer
		var closeWaitCh <-chan time.Time
		if waitingClose {
			closeTimer = time.NewTimer(200 * time.Millisecond)
			closeWaitCh = closeTimer.C
		}

		select {
		case <-us.notifyCh:
		case <-closeWaitCh:
		case <-r.Context().Done():
			if closeTimer != nil {
				closeTimer.Stop()
			}
			return
		case <-p.ctx.Done():
			if closeTimer != nil {
				closeTimer.Stop()
			}
			return
		case <-watchdog.C:
			if time.Now().UnixNano()-atomic.LoadInt64(&us.lastActive) > int64(muxStreamIdle) {
				if closeTimer != nil {
					closeTimer.Stop()
				}
				return
			}
		}
		if closeTimer != nil {
			closeTimer.Stop()
		}
	}
}

// ServeTCP transports a raw Layer-4 TCP connection (used for end-to-end REALITY passthrough)
// over the striped 1+1 raced backhaul lanes without terminating TLS on Iran.
func (p *MuxPool) ServeTCP(ctx context.Context, clientConn net.Conn) {
	if clientConn == nil {
		return
	}
	if tc, ok := clientConn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}

	sid := atomic.AddUint64(&p.nextStreamID, 1)
	us := &uploadStream{
		id:            sid,
		rxHeadWritten: true,
		rxReorder:     make(map[uint32][]byte),
		notifyCh:      make(chan struct{}, 1),
		doneCh:        make(chan struct{}),
		lastActive:    time.Now().UnixNano(),
	}

	p.streamsMu.Lock()
	p.streams[sid] = us
	p.streamsMu.Unlock()

	defer func() {
		close(us.doneCh)
		p.streamsMu.Lock()
		delete(p.streams, sid)
		p.streamsMu.Unlock()

		us.mu.Lock()
		remClosed := us.remoteClosed
		us.mu.Unlock()
		if !remClosed && p.ctx.Err() == nil {
			_ = p.sendStreamFrame(p.ctx, encodeMuxFrame(muxClose, sid, 0, nil), true)
		}
		_ = clientConn.Close()
	}()

	if err := p.sendStreamFrame(ctx, encodeMuxFrame(muxTCPOpen, sid, 0, nil), true); err != nil {
		if p.stats != nil {
			atomic.AddUint64(&p.stats.UpstreamErrors, 1)
		}
		return
	}

	go func() {
		buf := make([]byte, muxChunkSize)
		var seq uint32
		for {
			select {
			case <-us.doneCh:
				return
			case <-ctx.Done():
				return
			case <-p.ctx.Done():
				return
			default:
			}
			_ = clientConn.SetReadDeadline(time.Now().Add(muxStreamIdle + 5*time.Second))
			n, rerr := clientConn.Read(buf)
			if n > 0 {
				if p.stats != nil {
					atomic.AddUint64(&p.stats.UploadBytes, uint64(n))
				}
				atomic.StoreInt64(&us.lastActive, time.Now().UnixNano())
				chunk := make([]byte, n)
				copy(chunk, buf[:n])
				if err := p.sendStreamFrame(ctx, encodeMuxFrame(muxData, sid, seq, chunk), true); err != nil {
					return
				}
				seq++
			}
			if rerr != nil {
				if rerr == io.EOF {
					_ = p.sendStreamFrame(p.ctx, encodeMuxFrame(muxHalfClose, sid, seq, nil), true)
				} else {
					us.mu.Lock()
					if !us.remoteClosed {
						us.remoteClosed = true
						us.remoteCloseSeq = us.rxNextSeq
						us.signal()
					}
					us.mu.Unlock()
					if ctx.Err() == nil {
						_ = p.sendStreamFrame(p.ctx, encodeMuxFrame(muxClose, sid, 0, nil), false)
					}
				}
				return
			}
		}
	}()

	watchdog := time.NewTicker(15 * time.Second)
	defer watchdog.Stop()

	for {
		us.mu.Lock()
		var toWrite [][]byte
		for {
			chunk, ok := us.rxReorder[us.rxNextSeq]
			if !ok {
				break
			}
			delete(us.rxReorder, us.rxNextSeq)
			us.rxNextSeq++
			toWrite = append(toWrite, chunk)
		}
		done := us.remoteClosed && us.rxNextSeq >= us.remoteCloseSeq
		us.mu.Unlock()

		for _, chunk := range toWrite {
			_ = clientConn.SetWriteDeadline(time.Now().Add(15 * time.Second))
			if err := writeAll(clientConn, chunk); err != nil {
				_ = clientConn.SetWriteDeadline(time.Time{})
				return
			}
			_ = clientConn.SetWriteDeadline(time.Time{})
			if p.stats != nil {
				atomic.AddUint64(&p.stats.DownloadBytes, uint64(len(chunk)))
			}
			atomic.StoreInt64(&us.lastActive, time.Now().UnixNano())
		}
		if done {
			if tc, ok := clientConn.(*net.TCPConn); ok {
				_ = tc.CloseWrite()
			}
			return
		}

		select {
		case <-us.notifyCh:
		case <-ctx.Done():
			return
		case <-p.ctx.Done():
			return
		case <-watchdog.C:
			if time.Now().UnixNano()-atomic.LoadInt64(&us.lastActive) > int64(muxStreamIdle) {
				return
			}
		}
	}
}

func (p *MuxPool) Close() {
	p.cancel()
	p.streamsMu.RLock()
	for _, l := range p.lanes {
		if l != nil {
			l.markDead()
		}
	}
	p.streamsMu.RUnlock()
}

// ---------- Exit-Side Striped 1+1 Raced Multiplexer Server ----------

type exitPeerConn struct {
	conn     net.Conn
	priCh    chan []byte
	dupCh    chan []byte
	stopCh   chan struct{}
	stopOnce sync.Once
	dead     uint32
	retiring uint32
}

func (ep *exitPeerConn) close() {
	if atomic.CompareAndSwapUint32(&ep.dead, 0, 1) {
		ep.stopOnce.Do(func() { close(ep.stopCh) })
		if ep.conn != nil {
			_ = ep.conn.Close()
		}
	}
}

func (ep *exitPeerConn) writerLoop(onErr func(*exitPeerConn)) {
	for {
		var frame []byte
		select {
		case <-ep.stopCh:
			return
		case frame = <-ep.priCh:
		default:
			select {
			case <-ep.stopCh:
				return
			case frame = <-ep.priCh:
			case frame = <-ep.dupCh:
			}
		}
		if atomic.LoadUint32(&ep.dead) != 0 {
			return
		}
		_ = ep.conn.SetWriteDeadline(time.Now().Add(4 * time.Second))
		if err := writeAll(ep.conn, frame); err != nil {
			ep.close()
			if onErr != nil {
				onErr(ep)
			}
			return
		}
		_ = ep.conn.SetWriteDeadline(time.Time{})
	}
}

type exitEarlyItem struct {
	typ byte
	seq uint32
	dat []byte
}

type exitStream struct {
	srv          *ExitMuxServer
	id           uint64
	mu           sync.Mutex
	upConn       net.Conn
	reorder      map[uint32][]byte
	nextSeq      uint32
	halfClosed   bool
	halfCloseSeq uint32
	respSeq      uint32
	sentHead     bool
	notifyCh     chan struct{}
	doneCh       chan struct{}
	closeOnce    sync.Once
	lastActive   int64
}

func (es *exitStream) signal() {
	select {
	case es.notifyCh <- struct{}{}:
	default:
	}
}

func (es *exitStream) close() {
	es.closeOnce.Do(func() {
		close(es.doneCh)
		if es.upConn != nil {
			_ = es.upConn.Close()
		}
		es.srv.mu.Lock()
		delete(es.srv.streams, es.id)
		es.srv.closedStreams[es.id] = time.Now().Unix()
		es.srv.mu.Unlock()
		if es.srv.stats != nil {
			atomic.AddInt64(&es.srv.stats.ActiveStreams, -1)
		}
	})
}

func (es *exitStream) run(targetHostPort string, meta muxOpenMeta) {
	defer func() {
		es.mu.Lock()
		finalSeq := es.respSeq
		hadHead := es.sentHead
		es.mu.Unlock()
		var closePayload []byte
		if hadHead {
			closePayload = []byte{1}
		}
		_ = es.srv.sendToPeers(encodeMuxFrame(muxClose, es.id, finalSeq, closePayload), true)
		es.close()
	}()

	// Fast pooled path for bodyless GET/HEAD requests (preserves loopback connection reuse).
	if !meta.Chunked && meta.ContentLength == 0 && es.srv.localTr != nil {
		reqCtx, cancel := context.WithCancel(context.Background())
		defer cancel()
		go func() {
			wd := time.NewTicker(15 * time.Second)
			defer wd.Stop()
			for {
				select {
				case <-es.doneCh:
					cancel()
					return
				case <-wd.C:
					if time.Now().UnixNano()-atomic.LoadInt64(&es.lastActive) > int64(muxStreamIdle) {
						cancel()
						return
					}
				}
			}
		}()

		req, err := http.NewRequestWithContext(reqCtx, meta.Method, "http://"+targetHostPort+meta.URI, nil)
		if err != nil {
			return
		}
		if meta.Host != "" {
			req.Host = meta.Host
		}
		for k, vals := range meta.Header {
			for _, v := range vals {
				req.Header.Add(k, v)
			}
		}
		resp, err := es.srv.localTr.RoundTrip(req)
		if err != nil {
			if es.srv.stats != nil {
				atomic.AddUint64(&es.srv.stats.UpstreamErrors, 1)
			}
			if headBytes, jerr := encodeRespHeadPayload(http.StatusBadGateway, nil); jerr == nil {
				es.mu.Lock()
				es.sentHead = true
				es.mu.Unlock()
				_ = es.srv.sendToPeers(encodeMuxFrame(muxRespHead, es.id, 0, headBytes), true)
			}
			return
		}
		defer resp.Body.Close()
		atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
		if headBytes, jerr := encodeRespHeadPayload(resp.StatusCode, resp.Header); jerr == nil {
			es.mu.Lock()
			es.sentHead = true
			es.mu.Unlock()
			_ = es.srv.sendToPeers(encodeMuxFrame(muxRespHead, es.id, 0, headBytes), true)
		}
		buf := make([]byte, muxChunkSize)
		for {
			n, rerr := resp.Body.Read(buf)
			if n > 0 {
				if es.srv.stats != nil {
					atomic.AddUint64(&es.srv.stats.DownloadBytes, uint64(n))
				}
				atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
				chunk := make([]byte, n)
				copy(chunk, buf[:n])
				es.mu.Lock()
				seq := es.respSeq
				es.respSeq++
				es.mu.Unlock()
				if err := es.srv.sendToPeers(encodeMuxFrame(muxRespData, es.id, seq, chunk), true); err != nil {
					return
				}
			}
			if rerr != nil {
				return
			}
		}
	}

	// Unbuffered streaming TCP path for chunked/upload POST bodies (127.0.0.1:19101 XHTTP stream-up).
	upConn, err := es.srv.dialer.Dial("tcp", targetHostPort)
	if err != nil {
		if es.srv.stats != nil {
			atomic.AddUint64(&es.srv.stats.UpstreamErrors, 1)
		}
		if headBytes, jerr := encodeRespHeadPayload(http.StatusBadGateway, nil); jerr == nil {
			es.mu.Lock()
			es.sentHead = true
			es.mu.Unlock()
			_ = es.srv.sendToPeers(encodeMuxFrame(muxRespHead, es.id, 0, headBytes), true)
		}
		return
	}
	if tc, ok := upConn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}
	es.mu.Lock()
	es.upConn = upConn
	es.mu.Unlock()

	if err := writeRawHTTPHead(upConn, meta); err != nil {
		return
	}

	// Goroutine draining ordered muxData chunks to upConn.
	go func() {
		wd := time.NewTicker(15 * time.Second)
		defer wd.Stop()
		for {
			es.mu.Lock()
			var chunks [][]byte
			for {
				c, ok := es.reorder[es.nextSeq]
				if !ok {
					break
				}
				delete(es.reorder, es.nextSeq)
				es.nextSeq++
				chunks = append(chunks, c)
			}
			fin := es.halfClosed && es.nextSeq >= es.halfCloseSeq
			es.mu.Unlock()

			for _, chunk := range chunks {
				if meta.Chunked {
					hdr := fmt.Sprintf("%x\r\n", len(chunk))
					if err := writeAll(upConn, []byte(hdr)); err != nil {
						es.close()
						return
					}
					if err := writeAll(upConn, chunk); err != nil {
						es.close()
						return
					}
					if err := writeAll(upConn, []byte("\r\n")); err != nil {
						es.close()
						return
					}
				} else if err := writeAll(upConn, chunk); err != nil {
					es.close()
					return
				}
				if es.srv.stats != nil {
					atomic.AddUint64(&es.srv.stats.UploadBytes, uint64(len(chunk)))
				}
				atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
			}

			if fin {
				if meta.Chunked {
					_ = writeAll(upConn, []byte("0\r\n\r\n"))
				}
				if tc, ok := upConn.(*net.TCPConn); ok {
					_ = tc.CloseWrite()
				}
				return
			}

			select {
			case <-es.notifyCh:
			case <-es.doneCh:
				return
			case <-wd.C:
				if time.Now().UnixNano()-atomic.LoadInt64(&es.lastActive) > int64(muxStreamIdle) {
					es.close()
					return
				}
			}
		}
	}()

	dummyReq, _ := http.NewRequest(meta.Method, "http://"+targetHostPort+meta.URI, nil)
	resp, err := http.ReadResponse(bufio.NewReaderSize(upConn, 32*1024), dummyReq)
	if err != nil {
		return
	}
	defer resp.Body.Close()

	atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
	if headBytes, jerr := encodeRespHeadPayload(resp.StatusCode, resp.Header); jerr == nil {
		es.mu.Lock()
		es.sentHead = true
		es.mu.Unlock()
		if err := es.srv.sendToPeers(encodeMuxFrame(muxRespHead, es.id, 0, headBytes), true); err != nil {
			return
		}
	}

	buf := make([]byte, muxChunkSize)
	for {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			if es.srv.stats != nil {
				atomic.AddUint64(&es.srv.stats.DownloadBytes, uint64(n))
			}
			atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
			chunk := make([]byte, n)
			copy(chunk, buf[:n])
			es.mu.Lock()
			seq := es.respSeq
			es.respSeq++
			es.mu.Unlock()
			if err := es.srv.sendToPeers(encodeMuxFrame(muxRespData, es.id, seq, chunk), true); err != nil {
				return
			}
		}
		if rerr != nil {
			return
		}
	}
}

func (es *exitStream) runTCP(targetHostPort string) {
	defer func() {
		es.mu.Lock()
		finalSeq := es.respSeq
		es.mu.Unlock()
		_ = es.srv.sendToPeers(encodeMuxFrame(muxClose, es.id, finalSeq, nil), true)
		es.close()
	}()

	upConn, err := es.srv.dialer.Dial("tcp", targetHostPort)
	if err != nil {
		if es.srv.stats != nil {
			atomic.AddUint64(&es.srv.stats.UpstreamErrors, 1)
		}
		return
	}
	if tc, ok := upConn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}
	es.mu.Lock()
	es.upConn = upConn
	es.mu.Unlock()

	go func() {
		wd := time.NewTicker(15 * time.Second)
		defer wd.Stop()
		for {
			es.mu.Lock()
			var chunks [][]byte
			for {
				c, ok := es.reorder[es.nextSeq]
				if !ok {
					break
				}
				delete(es.reorder, es.nextSeq)
				es.nextSeq++
				chunks = append(chunks, c)
			}
			fin := es.halfClosed && es.nextSeq >= es.halfCloseSeq
			es.mu.Unlock()

			for _, chunk := range chunks {
				_ = upConn.SetWriteDeadline(time.Now().Add(15 * time.Second))
				if err := writeAll(upConn, chunk); err != nil {
					_ = upConn.SetWriteDeadline(time.Time{})
					es.close()
					return
				}
				_ = upConn.SetWriteDeadline(time.Time{})
				if es.srv.stats != nil {
					atomic.AddUint64(&es.srv.stats.UploadBytes, uint64(len(chunk)))
				}
				atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
			}

			if fin {
				if tc, ok := upConn.(*net.TCPConn); ok {
					_ = tc.CloseWrite()
				}
				return
			}

			select {
			case <-es.notifyCh:
			case <-es.doneCh:
				return
			case <-wd.C:
				if time.Now().UnixNano()-atomic.LoadInt64(&es.lastActive) > int64(muxStreamIdle) {
					es.close()
					return
				}
			}
		}
	}()

	buf := make([]byte, muxChunkSize)
	for {
		n, rerr := upConn.Read(buf)
		if n > 0 {
			if es.srv.stats != nil {
				atomic.AddUint64(&es.srv.stats.DownloadBytes, uint64(n))
			}
			atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
			chunk := make([]byte, n)
			copy(chunk, buf[:n])
			es.mu.Lock()
			seq := es.respSeq
			es.respSeq++
			es.mu.Unlock()
			if err := es.srv.sendToPeers(encodeMuxFrame(muxRespData, es.id, seq, chunk), true); err != nil {
				return
			}
		}
		if rerr != nil {
			return
		}
	}
}

type ExitMuxServer struct {
	routes        map[string]string
	defaultTarget string
	maxStreams    int
	sem           chan struct{}
	stats         *Stats
	localTr       *localStreamTransport
	dialer        *net.Dialer
	mu            sync.RWMutex
	peers         []*exitPeerConn
	nextPeerIdx   uint64
	streams       map[uint64]*exitStream
	closedStreams map[uint64]int64
	pendingEarly  map[uint64][]exitEarlyItem
}

func newExitMuxServer(ctx context.Context, routes map[string]string, defaultTarget string, maxStreams int, sem chan struct{}, localTr *localStreamTransport, stats *Stats) *ExitMuxServer {
	s := &ExitMuxServer{
		routes:        routes,
		defaultTarget: strings.TrimSpace(defaultTarget),
		maxStreams:    maxStreams,
		sem:           sem,
		stats:         stats,
		localTr:       localTr,
		dialer:        &net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second},
		streams:       make(map[uint64]*exitStream),
		closedStreams: make(map[uint64]int64),
		pendingEarly:  make(map[uint64][]exitEarlyItem),
	}
	// Periodically prune closed stream tombstones older than 60s.
	go func() {
		tick := time.NewTicker(30 * time.Second)
		defer tick.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-tick.C:
				cutoff := time.Now().Unix() - 60
				s.mu.Lock()
				for id, ts := range s.closedStreams {
					if ts < cutoff {
						delete(s.closedStreams, id)
					}
				}
				if len(s.pendingEarly) > 2048 {
					s.pendingEarly = make(map[uint64][]exitEarlyItem)
				}
				s.mu.Unlock()
			}
		}
	}()
	return s
}

func (s *ExitMuxServer) addPeer(conn net.Conn) *exitPeerConn {
	ep := &exitPeerConn{
		conn:   conn,
		priCh:  make(chan []byte, 512),
		dupCh:  make(chan []byte, 128),
		stopCh: make(chan struct{}),
	}
	s.mu.Lock()
	s.peers = append(s.peers, ep)
	s.mu.Unlock()
	go ep.writerLoop(s.removePeer)
	return ep
}

func (s *ExitMuxServer) removePeer(ep *exitPeerConn) {
	ep.close()
	s.mu.Lock()
	for i, p := range s.peers {
		if p == ep {
			s.peers = append(s.peers[:i], s.peers[i+1:]...)
			break
		}
	}
	s.mu.Unlock()
}

func (s *ExitMuxServer) retireConn(conn net.Conn) {
	if conn == nil {
		return
	}
	s.mu.RLock()
	var target *exitPeerConn
	for _, p := range s.peers {
		if p != nil && p.conn == conn {
			target = p
			break
		}
	}
	s.mu.RUnlock()
	if target == nil || atomic.LoadUint32(&target.dead) != 0 {
		return
	}
	atomic.StoreUint32(&target.retiring, 1)
	select {
	case target.priCh <- encodeMuxFrame(muxRetire, 0, 0, nil):
	default:
	}
}

func (s *ExitMuxServer) sendToPeers(frame []byte, allowDup bool) error {
	s.mu.RLock()
	n := len(s.peers)
	if n == 0 {
		s.mu.RUnlock()
		return errors.New("no active mux peers")
	}
	start := int(atomic.AddUint64(&s.nextPeerIdx, 1) % uint64(n))
	var p1, p2 *exitPeerConn
	for off := 0; off < n; off++ {
		p := s.peers[(start+off)%n]
		if p != nil && atomic.LoadUint32(&p.dead) == 0 && atomic.LoadUint32(&p.retiring) == 0 {
			if p1 == nil {
				p1 = p
			} else if p2 == nil {
				p2 = p
				break
			}
		}
	}
	if p1 == nil {
		for off := 0; off < n; off++ {
			p := s.peers[(start+off)%n]
			if p != nil && atomic.LoadUint32(&p.dead) == 0 {
				if p1 == nil {
					p1 = p
				} else if p2 == nil && p != p1 {
					p2 = p
					break
				}
			}
		}
	}
	s.mu.RUnlock()
	if p1 == nil {
		return errors.New("no live mux peers")
	}
	if allowDup && p2 != nil && p2 != p1 && len(frame) <= muxChunkSize+64 && len(p2.priCh) < cap(p2.priCh)/2 {
		select {
		case p2.dupCh <- frame:
		default:
		}
	}
	timer := time.NewTimer(3 * time.Second)
	defer timer.Stop()
	select {
	case p1.priCh <- frame:
		return nil
	case <-p1.stopCh:
		if p2 != nil && atomic.LoadUint32(&p2.dead) == 0 {
			select {
			case p2.priCh <- frame:
				return nil
			default:
			}
		}
		return errors.New("peer closed")
	case <-timer.C:
		return errors.New("peer send timeout")
	}
}

func (s *ExitMuxServer) applyFrameToStream(es *exitStream, typ byte, seq uint32, payload []byte) {
	switch typ {
	case muxData:
		es.mu.Lock()
		if seq >= es.nextSeq {
			if _, dup := es.reorder[seq]; !dup && len(es.reorder) < muxMaxReorder {
				es.reorder[seq] = payload
				atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
				es.signal()
			}
		}
		es.mu.Unlock()
	case muxHalfClose:
		es.mu.Lock()
		if !es.halfClosed {
			es.halfClosed = true
			es.halfCloseSeq = seq
			atomic.StoreInt64(&es.lastActive, time.Now().UnixNano())
			es.signal()
		}
		es.mu.Unlock()
	}
}

func (s *ExitMuxServer) ServeConn(conn net.Conn) {
	ep := s.addPeer(conn)
	defer s.removePeer(ep)

	br := bufio.NewReaderSize(conn, 64*1024)
	for {
		_ = conn.SetReadDeadline(time.Now().Add(18 * time.Second))
		typ, sid, seq, payload, err := readMuxFrame(br)
		if err != nil {
			return
		}
		switch typ {
		case muxPing:
			snap := buildSnapshot(s.stats, "exit", s.maxStreams)
			snapJSON, _ := json.Marshal(snap)
			pongPayload := make([]byte, len(payload)+len(snapJSON))
			copy(pongPayload, payload)
			copy(pongPayload[len(payload):], snapJSON)
			select {
			case ep.priCh <- encodeMuxFrame(muxPong, 0, 0, pongPayload):
			default:
			}

		case muxOpen:
			var meta muxOpenMeta
			if json.Unmarshal(payload, &meta) != nil {
				continue
			}
			_, targetHostPort, routeOK := matchRoute(strings.SplitN(meta.URI, "?", 2)[0], s.routes)
			s.mu.Lock()
			if s.streams[sid] != nil || s.closedStreams[sid] != 0 {
				s.mu.Unlock()
				continue // duplicate muxOpen from 1+1 secondary lane
			}
			if !routeOK {
				s.closedStreams[sid] = time.Now().Unix()
				delete(s.pendingEarly, sid)
				s.mu.Unlock()
				if headBytes, jerr := encodeRespHeadPayload(http.StatusNotFound, nil); jerr == nil {
					_ = s.sendToPeers(encodeMuxFrame(muxRespHead, sid, 0, headBytes), true)
				}
				_ = s.sendToPeers(encodeMuxFrame(muxClose, sid, 0, []byte{1}), true)
				continue
			}
			if s.sem != nil {
				select {
				case s.sem <- struct{}{}:
				default:
					if s.stats != nil {
						atomic.AddUint64(&s.stats.BusyRejections, 1)
					}
					s.closedStreams[sid] = time.Now().Unix()
					delete(s.pendingEarly, sid)
					s.mu.Unlock()
					if headBytes, jerr := encodeRespHeadPayload(http.StatusServiceUnavailable, nil); jerr == nil {
						_ = s.sendToPeers(encodeMuxFrame(muxRespHead, sid, 0, headBytes), true)
					}
					_ = s.sendToPeers(encodeMuxFrame(muxClose, sid, 0, []byte{1}), true)
					continue
				}
			}
			es := &exitStream{
				srv:        s,
				id:         sid,
				reorder:    make(map[uint32][]byte),
				notifyCh:   make(chan struct{}, 1),
				doneCh:     make(chan struct{}),
				lastActive: time.Now().UnixNano(),
			}
			early := s.pendingEarly[sid]
			delete(s.pendingEarly, sid)
			s.streams[sid] = es
			s.mu.Unlock()

			if s.stats != nil {
				atomic.AddUint64(&s.stats.AcceptedStreams, 1)
				atomic.AddInt64(&s.stats.ActiveStreams, 1)
			}
			for _, item := range early {
				s.applyFrameToStream(es, item.typ, item.seq, item.dat)
			}
			go func(stream *exitStream, target string, openMeta muxOpenMeta) {
				if s.sem != nil {
					defer func() { <-s.sem }()
				}
				stream.run(target, openMeta)
			}(es, targetHostPort, meta)

		case muxTCPOpen:
			s.mu.Lock()
			if s.streams[sid] != nil || s.closedStreams[sid] != 0 {
				s.mu.Unlock()
				continue // duplicate muxTCPOpen from 1+1 secondary lane
			}
			if s.defaultTarget == "" {
				s.closedStreams[sid] = time.Now().Unix()
				delete(s.pendingEarly, sid)
				s.mu.Unlock()
				_ = s.sendToPeers(encodeMuxFrame(muxClose, sid, 0, nil), false)
				continue
			}
			if s.sem != nil {
				select {
				case s.sem <- struct{}{}:
				default:
					if s.stats != nil {
						atomic.AddUint64(&s.stats.BusyRejections, 1)
					}
					s.closedStreams[sid] = time.Now().Unix()
					delete(s.pendingEarly, sid)
					s.mu.Unlock()
					_ = s.sendToPeers(encodeMuxFrame(muxClose, sid, 0, nil), false)
					continue
				}
			}
			es := &exitStream{
				srv:        s,
				id:         sid,
				reorder:    make(map[uint32][]byte),
				notifyCh:   make(chan struct{}, 1),
				doneCh:     make(chan struct{}),
				lastActive: time.Now().UnixNano(),
			}
			early := s.pendingEarly[sid]
			delete(s.pendingEarly, sid)
			s.streams[sid] = es
			s.mu.Unlock()

			if s.stats != nil {
				atomic.AddUint64(&s.stats.AcceptedStreams, 1)
				atomic.AddInt64(&s.stats.ActiveStreams, 1)
			}
			for _, item := range early {
				s.applyFrameToStream(es, item.typ, item.seq, item.dat)
			}
			go func(stream *exitStream, target string) {
				if s.sem != nil {
					defer func() { <-s.sem }()
				}
				stream.runTCP(target)
			}(es, s.defaultTarget)

		case muxData, muxHalfClose:
			s.mu.Lock()
			if s.closedStreams[sid] != 0 {
				s.mu.Unlock()
				continue
			}
			es := s.streams[sid]
			if es == nil {
				if len(s.pendingEarly) < 2048 && len(s.pendingEarly[sid]) < 128 {
					s.pendingEarly[sid] = append(s.pendingEarly[sid], exitEarlyItem{typ: typ, seq: seq, dat: payload})
				}
				s.mu.Unlock()
				continue
			}
			s.mu.Unlock()
			s.applyFrameToStream(es, typ, seq, payload)

		case muxClose:
			s.mu.Lock()
			es := s.streams[sid]
			if es == nil {
				s.closedStreams[sid] = time.Now().Unix()
				delete(s.pendingEarly, sid)
			}
			s.mu.Unlock()
			if es != nil {
				es.close()
			}
		}
	}
}

// ---------- Non-Blocking ALPN Dispatcher on Exit :9443 ----------

type muxInterceptListener struct {
	net.Listener
	exitMux *ExitMuxServer
	conns   chan net.Conn
	errs    chan error
	done    chan struct{}
	once    sync.Once
}

func newMuxInterceptListener(tlsLn net.Listener, exitMux *ExitMuxServer) net.Listener {
	ml := &muxInterceptListener{
		Listener: tlsLn,
		exitMux:  exitMux,
		conns:    make(chan net.Conn, 128),
		errs:     make(chan error, 1),
		done:     make(chan struct{}),
	}
	go ml.acceptLoop()
	return ml
}

func (m *muxInterceptListener) acceptLoop() {
	for {
		c, err := m.Listener.Accept()
		if err != nil {
			select {
			case m.errs <- err:
			case <-m.done:
			}
			return
		}
		go func(conn net.Conn) {
			if tc, ok := conn.(*tls.Conn); ok {
				_ = tc.SetDeadline(time.Now().Add(8 * time.Second))
				if err := tc.Handshake(); err != nil {
					_ = tc.Close()
					return
				}
				_ = tc.SetDeadline(time.Time{})
				if tc.ConnectionState().NegotiatedProtocol == muxALPN {
					m.exitMux.ServeConn(tc)
					return
				}
			}
			select {
			case m.conns <- conn:
			case <-m.done:
				_ = conn.Close()
			default:
				_ = conn.Close()
			}
		}(c)
	}
}

func (m *muxInterceptListener) Accept() (net.Conn, error) {
	select {
	case c := <-m.conns:
		return c, nil
	case err := <-m.errs:
		return nil, err
	case <-m.done:
		return nil, errors.New("listener closed")
	}
}

func (m *muxInterceptListener) Close() error {
	m.once.Do(func() { close(m.done) })
	return m.Listener.Close()
}

// ---------- Reverse Exit-to-Iran Dialer (Bypasses Iran Outbound TCP DPI) ----------

type reverseExitSlot struct {
	idx         int
	conn        net.Conn
	rawConn     net.Conn
	createdAt   time.Time
	maxAge      time.Duration
	lastRetrans uint32
	lastSegsOut uint32
	rotating    uint32
}

// StartReverseDialer dials poolLanes whitened mTLS xfwd-mux1 connections from Kharej to Iran
// and maintains healthy, rotated backhaul sessions so Iran does not initiate TCP flows toward Kharej.
func (s *ExitMuxServer) StartReverseDialer(
	ctx context.Context,
	backhaulAddr, caFile, certFile, keyFile, serverName string,
	poolLanes, maxAgeSec int,
	prewarms, rotations *uint64,
) error {
	caPEM, err := os.ReadFile(caFile)
	if err != nil {
		return fmt.Errorf("read link_ca_file: %w", err)
	}
	caPool := x509.NewCertPool()
	if !caPool.AppendCertsFromPEM(caPEM) {
		return errors.New("invalid PEM in link_ca_file")
	}
	clientCert, err := tls.LoadX509KeyPair(certFile, keyFile)
	if err != nil {
		return fmt.Errorf("load exit reverse client keypair: %w", err)
	}
	if poolLanes <= 0 {
		poolLanes = 8
	}
	effMaxAge := time.Duration(0)
	if maxAgeSec > 0 {
		effMaxAge = time.Duration(maxAgeSec) * time.Second
	}
	obfsKey := deriveObfsKey(caPEM)
	dialer := &net.Dialer{Timeout: 8 * time.Second, KeepAlive: 25 * time.Second}
	tlsCfg := &tls.Config{
		MinVersion:   tls.VersionTLS12,
		NextProtos:   []string{muxALPN},
		ServerName:   serverName,
		RootCAs:      caPool,
		Certificates: []tls.Certificate{clientCert},
	}

	var mu sync.Mutex
	slots := make([]*reverseExitSlot, poolLanes)
	var rngMu sync.Mutex
	rng := rand.New(rand.NewSource(time.Now().UnixNano()))

	jitterMaxAge := func() time.Duration {
		if effMaxAge <= 0 {
			return 0
		}
		span := int64(effMaxAge) * 30 / 100
		if span <= 0 {
			return effMaxAge
		}
		rngMu.Lock()
		off := rng.Int63n(span) - span/2
		rngMu.Unlock()
		return effMaxAge + time.Duration(off)
	}

	dialSlot := func(idx int, ageOffset time.Duration) (*reverseExitSlot, error) {
		dialCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
		defer cancel()
		rawConn, err := dialer.DialContext(dialCtx, "tcp", backhaulAddr)
		if err != nil {
			return nil, err
		}
		if tc, ok := rawConn.(*net.TCPConn); ok {
			_ = tc.SetNoDelay(true)
		}
		tuneTCPSocket(rawConn, 64*1024)

		obfs := newClientObfsConn(rawConn, obfsKey)
		tlsConn := tls.Client(obfs, tlsCfg.Clone())
		_ = tlsConn.SetDeadline(time.Now().Add(8 * time.Second))
		if err := tlsConn.Handshake(); err != nil {
			_ = tlsConn.Close()
			return nil, err
		}
		_ = tlsConn.SetDeadline(time.Time{})

		now := time.Now()
		if ageOffset > 0 {
			now = now.Add(-ageOffset)
		}
		sl := &reverseExitSlot{
			idx:       idx,
			conn:      tlsConn,
			rawConn:   rawConn,
			createdAt: now,
			maxAge:    jitterMaxAge(),
		}
		if prewarms != nil {
			atomic.AddUint64(prewarms, 1)
		}
		return sl, nil
	}

	var rotateSlot func(idx int, expect *reverseExitSlot, countRotation bool)
	spawnServe := func(sl *reverseExitSlot) {
		go func(cur *reverseExitSlot) {
			s.ServeConn(cur.conn)
			_ = cur.conn.Close()
			if ctx.Err() == nil {
				time.Sleep(350 * time.Millisecond)
				rotateSlot(cur.idx, cur, false)
			}
		}(sl)
	}

	rotateSlot = func(idx int, expect *reverseExitSlot, countRotation bool) {
		if ctx.Err() != nil {
			return
		}
		mu.Lock()
		cur := slots[idx]
		if expect != nil && cur != expect {
			mu.Unlock()
			return
		}
		if cur != nil && !atomic.CompareAndSwapUint32(&cur.rotating, 0, 1) {
			mu.Unlock()
			return
		}
		mu.Unlock()

		fresh, err := dialSlot(idx, 0)
		if err != nil {
			if cur != nil {
				atomic.StoreUint32(&cur.rotating, 0)
			}
			return
		}
		mu.Lock()
		old := slots[idx]
		slots[idx] = fresh
		mu.Unlock()
		if countRotation && rotations != nil {
			atomic.AddUint64(rotations, 1)
		}
		spawnServe(fresh)
		if old != nil && old != fresh && old.conn != nil {
			s.retireConn(old.conn)
			time.AfterFunc(12*time.Second, func() { _ = old.conn.Close() })
		}
	}

	for i := 0; i < poolLanes; i++ {
		if ctx.Err() != nil {
			break
		}
		var off time.Duration
		if effMaxAge > 0 && poolLanes > 1 {
			off = time.Duration(i) * (effMaxAge / time.Duration(poolLanes))
		}
		if sl, err := dialSlot(i, off); err == nil {
			mu.Lock()
			slots[i] = sl
			mu.Unlock()
			spawnServe(sl)
		}
		if i+1 < poolLanes {
			time.Sleep(100 * time.Millisecond)
		}
	}

	go func() {
		defer func() {
			mu.Lock()
			for _, sl := range slots {
				if sl != nil && sl.conn != nil {
					_ = sl.conn.Close()
				}
			}
			mu.Unlock()
		}()
		tick := time.NewTicker(5 * time.Second)
		defer tick.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-tick.C:
				for i := 0; i < poolLanes; i++ {
					mu.Lock()
					sl := slots[i]
					mu.Unlock()
					if sl == nil {
						go rotateSlot(i, nil, false)
						continue
					}
					_, _, totRetrans, segsOut, backoff, rtoMs, ok := readTCPInfoStall(sl.rawConn)
					shouldRotate := false
					age := time.Since(sl.createdAt)
					if ok {
						prevRet := sl.lastRetrans
						prevSeg := sl.lastSegsOut
						var retransDelta, segsDelta uint32
						if totRetrans >= prevRet {
							retransDelta = totRetrans - prevRet
						}
						if segsOut >= prevSeg {
							segsDelta = segsOut - prevSeg
						}
						sl.lastRetrans = totRetrans
						sl.lastSegsOut = segsOut
						if backoff >= 2 || rtoMs >= 2000.0 ||
							(age >= 5*time.Second &&
								((segsDelta >= 12 && retransDelta >= 2 && float64(retransDelta)/float64(segsDelta) >= 0.04) || retransDelta >= 10)) {
							shouldRotate = true
						}
					}
					if !shouldRotate && sl.maxAge > 0 && age >= sl.maxAge {
						shouldRotate = true
					}
					if shouldRotate {
						go rotateSlot(i, sl, true)
					}
				}
			}
		}
	}()

	return nil
}
