package relay

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"xforwarder.local/xhttp-split/internal/config"
)

// Stats tracks live atomic telemetry counters for /status.
type Stats struct {
	ActiveStreams     int64
	AcceptedStreams   uint64
	BusyRejections    uint64
	UpstreamErrors    uint64
	UploadBytes       uint64
	DownloadBytes     uint64
	PeerActiveStreams int64
	PeerUploadBytes   uint64
	PeerDownloadBytes uint64
	PeerOK            uint32
	BackhaulRotations uint64
	BackhaulPrewarms  uint64
	StartUnix         int64
}

// StatusSnapshot is the JSON payload returned on the loopback status endpoint.
type StatusSnapshot struct {
	OK                bool   `json:"ok"`
	Role              string `json:"role"`
	ActiveStreams     int64  `json:"active_streams"`
	AcceptedStreams   uint64 `json:"accepted_streams"`
	BusyRejections    uint64 `json:"busy_rejections"`
	UpstreamErrors    uint64 `json:"upstream_errors"`
	UploadBytes       uint64 `json:"upload_bytes"`
	DownloadBytes     uint64 `json:"download_bytes"`
	PeerActiveStreams int64  `json:"peer_active_streams,omitempty"`
	PeerUploadBytes   uint64 `json:"peer_upload_bytes,omitempty"`
	PeerDownloadBytes uint64 `json:"peer_download_bytes,omitempty"`
	PeerOK            bool   `json:"peer_ok,omitempty"`
	BackhaulRotations uint64 `json:"backhaul_rotations"`
	BackhaulPrewarms  uint64 `json:"backhaul_prewarms"`
	UptimeSeconds     int64  `json:"uptime_seconds"`
	MaxStreams        int    `json:"max_streams"`
}

const (
	streamIdleTimeout = 90 * time.Second
)

type countedReadCloser struct {
	io.ReadCloser
	counter    *uint64
	lastActive *int64
}

func (c *countedReadCloser) Read(p []byte) (int, error) {
	n, err := c.ReadCloser.Read(p)
	if n > 0 {
		if c.counter != nil {
			atomic.AddUint64(c.counter, uint64(n))
		}
		if c.lastActive != nil {
			atomic.StoreInt64(c.lastActive, time.Now().UnixNano())
		}
	}
	return n, err
}

type countedResponseWriter struct {
	http.ResponseWriter
	counter    *uint64
	lastActive *int64
}

func (c *countedResponseWriter) Write(p []byte) (int, error) {
	n, err := c.ResponseWriter.Write(p)
	if n > 0 {
		if c.counter != nil {
			atomic.AddUint64(c.counter, uint64(n))
		}
		if c.lastActive != nil {
			atomic.StoreInt64(c.lastActive, time.Now().UnixNano())
		}
	}
	return n, err
}

func serveTrackedStream(w http.ResponseWriter, r *http.Request, stats *Stats, h http.Handler) {
	reqCopy := r
	if r.Body != nil {
		reqCopy = r.Clone(r.Context())
		reqCopy.Body = &countedReadCloser{
			ReadCloser: r.Body,
			counter:    &stats.UploadBytes,
		}
	}
	cw := &countedResponseWriter{
		ResponseWriter: w,
		counter:        &stats.DownloadBytes,
	}
	h.ServeHTTP(cw, reqCopy)
}

// Flush preserves unbuffered streaming when ReverseProxy runs with FlushInterval: -1.
func (c *countedResponseWriter) Flush() {
	if fl, ok := c.ResponseWriter.(http.Flusher); ok {
		fl.Flush()
	}
}

// Unwrap exposes the underlying ResponseWriter for http.ResponseController.
func (c *countedResponseWriter) Unwrap() http.ResponseWriter {
	return c.ResponseWriter
}

func matchRoute(reqPath string, routes map[string]string) (string, string, bool) {
	bestPrefix := ""
	bestTarget := ""
	for prefix, target := range routes {
		if strings.HasPrefix(reqPath, prefix) && len(prefix) > len(bestPrefix) {
			bestPrefix = prefix
			bestTarget = target
		}
	}
	if bestPrefix == "" {
		return "", "", false
	}
	return bestPrefix, bestTarget, true
}

func newStreamingProxy(target *url.URL, tr http.RoundTripper, stats *Stats) *httputil.ReverseProxy {
	return &httputil.ReverseProxy{
		Transport:     tr,
		FlushInterval: -1,
		ErrorLog:      log.New(io.Discard, "", 0),
		Director: func(req *http.Request) {
			req.URL.Scheme = target.Scheme
			req.URL.Host = target.Host
			if clientIP, _, err := net.SplitHostPort(req.RemoteAddr); err == nil && clientIP != "" {
				if prior := req.Header.Get("X-Forwarded-For"); prior != "" {
					req.Header.Set("X-Forwarded-For", prior+", "+clientIP)
				} else {
					req.Header.Set("X-Forwarded-For", clientIP)
				}
				if req.Header.Get("X-Real-IP") == "" {
					req.Header.Set("X-Real-IP", clientIP)
				}
			}
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			if errors.Is(err, context.Canceled) || r.Context().Err() != nil {
				return
			}
			log.Printf("[upstream-err] %s %s: %v", r.Method, r.URL.Path, err)
			atomic.AddUint64(&stats.UpstreamErrors, 1)
			http.Error(w, "upstream unavailable", http.StatusBadGateway)
		},
	}
}

func buildSnapshot(stats *Stats, role string, maxStreams int) StatusSnapshot {
	return StatusSnapshot{
		OK:                true,
		Role:              role,
		ActiveStreams:     atomic.LoadInt64(&stats.ActiveStreams),
		AcceptedStreams:   atomic.LoadUint64(&stats.AcceptedStreams),
		BusyRejections:    atomic.LoadUint64(&stats.BusyRejections),
		UpstreamErrors:    atomic.LoadUint64(&stats.UpstreamErrors),
		UploadBytes:       atomic.LoadUint64(&stats.UploadBytes),
		DownloadBytes:     atomic.LoadUint64(&stats.DownloadBytes),
		PeerActiveStreams: atomic.LoadInt64(&stats.PeerActiveStreams),
		PeerUploadBytes:   atomic.LoadUint64(&stats.PeerUploadBytes),
		PeerDownloadBytes: atomic.LoadUint64(&stats.PeerDownloadBytes),
		PeerOK:            atomic.LoadUint32(&stats.PeerOK) != 0,
		BackhaulRotations: atomic.LoadUint64(&stats.BackhaulRotations),
		BackhaulPrewarms:  atomic.LoadUint64(&stats.BackhaulPrewarms),
		UptimeSeconds:     time.Now().Unix() - stats.StartUnix,
		MaxStreams:        maxStreams,
	}
}

func startStatusServer(ctx context.Context, addr string, role string, maxStreams int, stats *Stats) error {
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return fmt.Errorf("status_listen %s: %w", addr, err)
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/status", func(w http.ResponseWriter, _ *http.Request) {
		snap := buildSnapshot(stats, role, maxStreams)
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("Cache-Control", "no-store")
		_ = json.NewEncoder(w).Encode(snap)
	})
	srv := &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
	}
	go func() {
		<-ctx.Done()
		shutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
	}()
	go func() {
		_ = srv.Serve(ln)
	}()
	return nil
}

func runRawAcceptLoop(ctx context.Context, ln net.Listener, sem chan struct{}, stats *Stats, handle func(net.Conn)) error {
	go func() {
		<-ctx.Done()
		_ = ln.Close()
	}()
	for {
		conn, err := ln.Accept()
		if err != nil {
			if ctx.Err() != nil || errors.Is(err, net.ErrClosed) {
				return nil
			}
			return err
		}
		if sem != nil {
			select {
			case sem <- struct{}{}:
			default:
				atomic.AddUint64(&stats.BusyRejections, 1)
				_ = conn.Close()
				continue
			}
		}
		go func(c net.Conn) {
			if sem != nil {
				defer func() { <-sem }()
			}
			atomic.AddUint64(&stats.AcceptedStreams, 1)
			atomic.AddInt64(&stats.ActiveStreams, 1)
			defer atomic.AddInt64(&stats.ActiveStreams, -1)
			handle(c)
		}(conn)
	}
}

func serveRawUploadAcceptLoop(ctx context.Context, ln net.Listener, muxPool *MuxPool, sem chan struct{}, stats *Stats) error {
	return runRawAcceptLoop(ctx, ln, sem, stats, func(c net.Conn) {
		muxPool.ServeTCP(ctx, c)
	})
}

func relayBidirectionalConns(clientConn, upConn net.Conn, stats *Stats) {
	defer clientConn.Close()
	defer upConn.Close()
	if tc, ok := clientConn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}
	if tc, ok := upConn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}

	copyHalf := func(dst, src net.Conn, counter *uint64) {
		buf := make([]byte, 32*1024)
		for {
			_ = src.SetReadDeadline(time.Now().Add(streamIdleTimeout))
			n, rerr := src.Read(buf)
			if n > 0 {
				if counter != nil {
					atomic.AddUint64(counter, uint64(n))
				}
				_ = dst.SetWriteDeadline(time.Now().Add(15 * time.Second))
				if werr := writeAll(dst, buf[:n]); werr != nil {
					_ = dst.Close()
					return
				}
				_ = dst.SetWriteDeadline(time.Time{})
			}
			if rerr != nil {
				if cw, ok := dst.(interface{ CloseWrite() error }); ok {
					_ = cw.CloseWrite()
				} else {
					_ = dst.Close()
				}
				return
			}
		}
	}

	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		copyHalf(upConn, clientConn, &stats.UploadBytes)
	}()
	go func() {
		defer wg.Done()
		copyHalf(clientConn, upConn, &stats.DownloadBytes)
	}()
	wg.Wait()
}

func relayBidirectionalTCP(clientConn net.Conn, targetHostPort string, stats *Stats) {
	dialer := net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}
	upConn, err := dialer.Dial("tcp", targetHostPort)
	if err != nil {
		_ = clientConn.Close()
		if stats != nil {
			atomic.AddUint64(&stats.UpstreamErrors, 1)
		}
		return
	}
	relayBidirectionalConns(clientConn, upConn, stats)
}

func serveDirectRealityUpload(ctx context.Context, ln net.Listener, cfg config.Config, sem chan struct{}, stats *Stats) error {
	dialer := &net.Dialer{Timeout: 8 * time.Second, KeepAlive: 30 * time.Second}

	return runRawAcceptLoop(ctx, ln, sem, stats, func(clientConn net.Conn) {
		dialCtx, cancel := context.WithTimeout(ctx, 8*time.Second)
		rawConn, derr := dialer.DialContext(dialCtx, "tcp", cfg.BackhaulAddr)
		cancel()
		if derr != nil {
			if stats != nil {
				atomic.AddUint64(&stats.UpstreamErrors, 1)
			}
			_ = clientConn.Close()
			return
		}
		if tc, ok := rawConn.(*net.TCPConn); ok {
			_ = tc.SetNoDelay(true)
		}
		setTCPUserTimeout(rawConn, 10000)
		if stats != nil {
			atomic.StoreUint32(&stats.PeerOK, 1)
			atomic.AddUint64(&stats.BackhaulPrewarms, 1)
		}
		relayBidirectionalConns(clientConn, rawConn, stats)
	})
}

func serveDirectRealityExit(ctx context.Context, ln net.Listener, _ *tls.Config, targetHostPort string, sem chan struct{}, stats *Stats) error {
	return runRawAcceptLoop(ctx, ln, sem, stats, func(c net.Conn) {
		if tc, ok := c.(*net.TCPConn); ok {
			_ = tc.SetNoDelay(true)
		}
		setTCPUserTimeout(c, 10000)
		relayBidirectionalTCP(c, targetHostPort, stats)
	})
}

func serveRawDownloadTCPProxy(ctx context.Context, ln net.Listener, targetHostPort string, sem chan struct{}, stats *Stats) error {
	return runRawAcceptLoop(ctx, ln, sem, stats, func(c net.Conn) {
		relayBidirectionalTCP(c, targetHostPort, stats)
	})
}

func serveReverseBackhaulAcceptLoop(ctx context.Context, obfsLn net.Listener, bhTlsCfg *tls.Config, muxPool *MuxPool) {
	go func() {
		<-ctx.Done()
		_ = obfsLn.Close()
	}()
	for {
		c, err := obfsLn.Accept()
		if err != nil {
			return
		}
		go func(wrappedConn net.Conn) {
			var rawTCP net.Conn = wrappedConn
			if rc, ok := wrappedConn.(interface{ RawConn() net.Conn }); ok {
				rawTCP = rc.RawConn()
			}
			tc := tls.Server(wrappedConn, bhTlsCfg)
			_ = tc.SetDeadline(time.Now().Add(8 * time.Second))
			if err := tc.Handshake(); err != nil {
				_ = tc.Close()
				return
			}
			_ = tc.SetDeadline(time.Time{})
			if tc.ConnectionState().NegotiatedProtocol != muxALPN {
				_ = tc.Close()
				return
			}
			muxPool.AddAcceptedLane(tc, rawTCP)
		}(c)
	}
}

// Run starts the configured upload or exit relay and blocks until ctx is canceled.
func Run(ctx context.Context, cfg config.Config) error {
	stats := &Stats{StartUnix: time.Now().Unix()}
	if err := startStatusServer(ctx, cfg.StatusListen, cfg.Role, cfg.MaxStreams, stats); err != nil {
		return err
	}

	var sem chan struct{}
	if cfg.MaxStreams > 0 {
		sem = make(chan struct{}, cfg.MaxStreams)
	}

	var frontLn *FrontListener
	if cfg.Role == "upload" || cfg.Direction == "direct" || strings.TrimSpace(cfg.ListenAddr) != "" {
		rawLn, err := net.Listen("tcp", cfg.ListenAddr)
		if err != nil {
			return fmt.Errorf("listen %s: %w", cfg.ListenAddr, err)
		}
		frontLn, err = NewFrontListener(rawLn, cfg.AllowedFrontCIDRs)
		if err != nil {
			_ = rawLn.Close()
			return fmt.Errorf("front listener: %w", err)
		}
	}
	closeFront := func() {
		if frontLn != nil {
			_ = frontLn.Close()
		}
	}

	useDirectH2 := cfg.SecurityMode == "tls" && cfg.Direction == "direct"
	useDirectReality := cfg.SecurityMode == "reality" && cfg.Direction == "direct"

	var tlsCfg *tls.Config
	var handler http.Handler
	var backhaulPool *BackhaulPool
	var uploadProxy *httputil.ReverseProxy
	var muxPool *MuxPool
	var exitMux *ExitMuxServer
	var dlSrv *http.Server
	var dlFrontLn *FrontListener
	var dlTlsCfg *tls.Config
	var bhAcceptLn net.Listener

	if cfg.Role == "upload" {
		if useDirectReality {
			return serveDirectRealityUpload(ctx, frontLn, cfg, sem, stats)
		}
		if useDirectH2 {
			var err error
			backhaulPool, err = NewBackhaulPool(
				cfg.BackhaulAddr,
				cfg.LinkCAFile,
				cfg.LinkCertFile,
				cfg.LinkKeyFile,
				cfg.LinkServerName,
				cfg.PoolLanes,
				cfg.BackhaulMaxAgeSeconds,
				cfg.BackhaulPrewarm,
				&stats.BackhaulPrewarms,
				&stats.BackhaulRotations,
			)
			if err != nil {
				closeFront()
				return fmt.Errorf("init backhaul h2 pool: %w", err)
			}
			defer backhaulPool.Close()
			backhaulPool.SetPeerStatsCallback(func(active int64, upBytes, dlBytes uint64, ok bool) {
				atomic.StoreInt64(&stats.PeerActiveStreams, active)
				atomic.StoreUint64(&stats.PeerUploadBytes, upBytes)
				atomic.StoreUint64(&stats.PeerDownloadBytes, dlBytes)
				if ok {
					atomic.StoreUint32(&stats.PeerOK, 1)
				}
			})
			backhaulPool.StartWarmers(ctx)
			uploadProxy = newStreamingProxy(&url.URL{Scheme: "https", Host: cfg.BackhaulAddr}, backhaulPool, stats)
		} else if cfg.Direction == "reverse" {
			caPEM, err := os.ReadFile(cfg.LinkCAFile)
			if err != nil {
				closeFront()
				return fmt.Errorf("read link_ca_file: %w", err)
			}
			caPool := x509.NewCertPool()
			if !caPool.AppendCertsFromPEM(caPEM) {
				closeFront()
				return errors.New("invalid PEM in link_ca_file")
			}
			bhReloader, err := NewCertReloader(cfg.LinkCertFile, cfg.LinkKeyFile)
			if err != nil {
				closeFront()
				return fmt.Errorf("load upload reverse mTLS cert: %w", err)
			}
			bhRawLn, err := net.Listen("tcp", cfg.BackhaulListenAddr)
			if err != nil {
				closeFront()
				return fmt.Errorf("backhaul_listen_addr %s: %w", cfg.BackhaulListenAddr, err)
			}
			bhAcceptLn = bhRawLn
			bhTlsCfg := &tls.Config{
				MinVersion:     tls.VersionTLS12,
				NextProtos:     []string{muxALPN, "h2", "http/1.1"},
				ClientAuth:     tls.RequireAndVerifyClientCert,
				ClientCAs:      caPool,
				GetCertificate: bhReloader.GetCertificate,
			}
			muxPool = NewReverseMuxPool(cfg.PoolLanes, stats)
			defer muxPool.Close()
			muxPool.SetPeerStatsCallback(func(active int64, upBytes, dlBytes uint64, ok bool) {
				atomic.StoreInt64(&stats.PeerActiveStreams, active)
				atomic.StoreUint64(&stats.PeerUploadBytes, upBytes)
				atomic.StoreUint64(&stats.PeerDownloadBytes, dlBytes)
				if ok {
					atomic.StoreUint32(&stats.PeerOK, 1)
				}
			})
			muxPool.StartReverse(ctx)
			go serveReverseBackhaulAcceptLoop(ctx, bhAcceptLn, bhTlsCfg, muxPool)
		} else {
			var err error
			muxPool, err = NewMuxPool(
				cfg.BackhaulAddr,
				cfg.LinkCAFile,
				cfg.LinkCertFile,
				cfg.LinkKeyFile,
				cfg.LinkServerName,
				cfg.PoolLanes,
				cfg.BackhaulMaxAgeSeconds,
				&stats.BackhaulPrewarms,
				&stats.BackhaulRotations,
				stats,
			)
			if err != nil {
				closeFront()
				return fmt.Errorf("init backhaul mux pool: %w", err)
			}
			defer muxPool.Close()
			muxPool.SetPeerStatsCallback(func(active int64, upBytes, dlBytes uint64, ok bool) {
				atomic.StoreInt64(&stats.PeerActiveStreams, active)
				atomic.StoreUint64(&stats.PeerUploadBytes, upBytes)
				atomic.StoreUint64(&stats.PeerDownloadBytes, dlBytes)
				if ok {
					atomic.StoreUint32(&stats.PeerOK, 1)
				}
			})
			muxPool.Start(ctx)
		}

		if cfg.SecurityMode == "reality" {
			errRun := serveRawUploadAcceptLoop(ctx, frontLn, muxPool, sem, stats)
			if bhAcceptLn != nil {
				_ = bhAcceptLn.Close()
			}
			return errRun
		}

		reloader, err := NewCertReloader(cfg.PublicCertFile, cfg.PublicKeyFile)
		if err != nil {
			closeFront()
			if bhAcceptLn != nil {
				_ = bhAcceptLn.Close()
			}
			return fmt.Errorf("load public TLS cert: %w", err)
		}

		tlsCfg = &tls.Config{
			MinVersion:     tls.VersionTLS12,
			NextProtos:     []string{"h2", "http/1.1"},
			GetCertificate: reloader.GetCertificate,
		}
		handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if _, _, ok := matchRoute(r.URL.Path, cfg.InboundRoutes); !ok {
				http.NotFound(w, r)
				return
			}
			if sem != nil {
				select {
				case sem <- struct{}{}:
					defer func() { <-sem }()
				default:
					atomic.AddUint64(&stats.BusyRejections, 1)
					http.Error(w, "relay capacity reached", http.StatusServiceUnavailable)
					return
				}
			}
			atomic.AddUint64(&stats.AcceptedStreams, 1)
			atomic.AddInt64(&stats.ActiveStreams, 1)
			defer atomic.AddInt64(&stats.ActiveStreams, -1)

			if uploadProxy != nil {
				serveTrackedStream(w, r, stats, uploadProxy)
			} else {
				muxPool.ServeHTTP(w, r)
			}
		})
	} else {
		localTr := newLocalStreamTransport()
		if !useDirectH2 && !useDirectReality {
			exitMux = newExitMuxServer(ctx, cfg.InboundRoutes, cfg.DefaultInboundTarget(), cfg.MaxStreams, sem, localTr, stats)
		}

		proxies := make(map[string]*httputil.ReverseProxy, len(cfg.InboundRoutes))
		for prefix, targetHostPort := range cfg.InboundRoutes {
			proxies[prefix] = newStreamingProxy(&url.URL{Scheme: "http", Host: targetHostPort}, localTr, stats)
		}
		routeHandler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			prefix, _, ok := matchRoute(r.URL.Path, cfg.InboundRoutes)
			if !ok {
				http.NotFound(w, r)
				return
			}
			if sem != nil {
				select {
				case sem <- struct{}{}:
					defer func() { <-sem }()
				default:
					atomic.AddUint64(&stats.BusyRejections, 1)
					http.Error(w, "exit capacity reached", http.StatusServiceUnavailable)
					return
				}
			}
			atomic.AddUint64(&stats.AcceptedStreams, 1)
			atomic.AddInt64(&stats.ActiveStreams, 1)
			defer atomic.AddInt64(&stats.ActiveStreams, -1)

			serveTrackedStream(w, r, stats, proxies[prefix])
		})
		handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/_xfwd_health" {
				w.WriteHeader(http.StatusNoContent)
				return
			}
			// Internal mTLS-only telemetry endpoint (never exposed on public DownloadListenAddr).
			if r.URL.Path == "/_xfwd_stats" {
				snap := buildSnapshot(stats, cfg.Role, cfg.MaxStreams)
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("Cache-Control", "no-store")
				_ = json.NewEncoder(w).Encode(snap)
				return
			}
			routeHandler.ServeHTTP(w, r)
		})

		if cfg.Direction == "reverse" {
			if err := exitMux.StartReverseDialer(
				ctx,
				cfg.BackhaulAddr,
				cfg.LinkCAFile,
				cfg.LinkCertFile,
				cfg.LinkKeyFile,
				"xhttp-upload.internal",
				cfg.PoolLanes,
				cfg.BackhaulMaxAgeSeconds,
				&stats.BackhaulPrewarms,
				&stats.BackhaulRotations,
			); err != nil {
				closeFront()
				return fmt.Errorf("start reverse dialer: %w", err)
			}
		} else {
			caPEM, err := os.ReadFile(cfg.LinkCAFile)
			if err != nil {
				closeFront()
				return fmt.Errorf("read link_ca_file: %w", err)
			}
			caPool := x509.NewCertPool()
			if !caPool.AppendCertsFromPEM(caPEM) {
				closeFront()
				return errors.New("invalid PEM in link_ca_file")
			}
			reloader, err := NewCertReloader(cfg.LinkCertFile, cfg.LinkKeyFile)
			if err != nil {
				closeFront()
				return fmt.Errorf("load exit mTLS cert: %w", err)
			}
			nextProtos := []string{"h2", "http/1.1"}
			if !useDirectH2 && !useDirectReality {
				nextProtos = []string{muxALPN, "h2", "http/1.1"}
			}
			tlsCfg = &tls.Config{
				MinVersion:     tls.VersionTLS12,
				NextProtos:     nextProtos,
				ClientAuth:     tls.RequireAndVerifyClientCert,
				ClientCAs:      caPool,
				GetCertificate: reloader.GetCertificate,
			}
		}

		if cfg.DownloadListenAddr != "" {
			dlRawLn, err := net.Listen("tcp", cfg.DownloadListenAddr)
			if err != nil {
				closeFront()
				return fmt.Errorf("download_listen_addr %s: %w", cfg.DownloadListenAddr, err)
			}
			dlFrontLn, err = NewFrontListener(dlRawLn, cfg.AllowedFrontCIDRs)
			if err != nil {
				_ = dlRawLn.Close()
				closeFront()
				return fmt.Errorf("download front listener: %w", err)
			}
			if cfg.SecurityMode != "reality" {
				dlReloader, err := NewCertReloader(cfg.PublicCertFile, cfg.PublicKeyFile)
				if err != nil {
					_ = dlFrontLn.Close()
					closeFront()
					return fmt.Errorf("load download public TLS cert: %w", err)
				}
				dlTlsCfg = &tls.Config{
					MinVersion:     tls.VersionTLS12,
					NextProtos:     []string{"h2", "http/1.1"},
					GetCertificate: dlReloader.GetCertificate,
				}
				dlSrv = &http.Server{
					Handler:           routeHandler,
					TLSConfig:         dlTlsCfg,
					ReadHeaderTimeout: 15 * time.Second,
					IdleTimeout:       120 * time.Second,
				}
			}
		}
	}

	var srv *http.Server
	hasFrontRunner := false
	errCh := make(chan error, 2)
	if frontLn != nil && cfg.Role == "exit" && useDirectReality {
		hasFrontRunner = true
		go func() {
			errCh <- serveDirectRealityExit(ctx, frontLn, tlsCfg, cfg.DefaultInboundTarget(), sem, stats)
		}()
	} else if frontLn != nil && (cfg.Role == "upload" || cfg.Direction != "reverse") {
		hasFrontRunner = true
		srv = &http.Server{
			Handler:           handler,
			TLSConfig:         tlsCfg,
			ReadHeaderTimeout: 15 * time.Second,
			IdleTimeout:       120 * time.Second,
		}
		tlsLn := tls.NewListener(frontLn, tlsCfg)
		if cfg.Role == "exit" && exitMux != nil {
			tlsLn = newMuxInterceptListener(tlsLn, exitMux)
		}
		go func() {
			err := srv.Serve(tlsLn)
			if errors.Is(err, http.ErrServerClosed) {
				err = nil
			}
			errCh <- err
		}()
	} else {
		closeFront()
	}
	if dlSrv != nil && dlFrontLn != nil {
		go func() {
			err := dlSrv.Serve(tls.NewListener(dlFrontLn, dlTlsCfg))
			if errors.Is(err, http.ErrServerClosed) {
				err = nil
			}
			errCh <- err
		}()
	} else if cfg.Role == "exit" && cfg.SecurityMode == "reality" && dlFrontLn != nil {
		go func() {
			errCh <- serveRawDownloadTCPProxy(ctx, dlFrontLn, cfg.DefaultInboundTarget(), sem, stats)
		}()
	}
	if !hasFrontRunner && dlSrv == nil && dlFrontLn == nil {
		<-ctx.Done()
		return nil
	}

	select {
	case <-ctx.Done():
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if srv != nil {
			_ = srv.Shutdown(shutCtx)
		}
		if dlSrv != nil {
			_ = dlSrv.Shutdown(shutCtx)
		}
		if bhAcceptLn != nil {
			_ = bhAcceptLn.Close()
		}
		return <-errCh
	case err := <-errCh:
		shutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		if srv != nil {
			_ = srv.Shutdown(shutCtx)
		}
		if dlSrv != nil {
			_ = dlSrv.Shutdown(shutCtx)
		}
		if dlFrontLn != nil {
			_ = dlFrontLn.Close()
		}
		if bhAcceptLn != nil {
			_ = bhAcceptLn.Close()
		}
		return err
	}
}
