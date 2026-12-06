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

type countedReadCloser struct {
	io.ReadCloser
	counter *uint64
}

func (c *countedReadCloser) Read(p []byte) (int, error) {
	n, err := c.ReadCloser.Read(p)
	if n > 0 && c.counter != nil {
		atomic.AddUint64(c.counter, uint64(n))
	}
	return n, err
}

type countedResponseWriter struct {
	http.ResponseWriter
	counter *uint64
}

func (c *countedResponseWriter) Write(p []byte) (int, error) {
	n, err := c.ResponseWriter.Write(p)
	if n > 0 && c.counter != nil {
		atomic.AddUint64(c.counter, uint64(n))
	}
	return n, err
}

// Flush preserves unbuffered streaming when ReverseProxy runs with FlushInterval: -1.
func (c *countedResponseWriter) Flush() {
	if fl, ok := c.ResponseWriter.(http.Flusher); ok {
		fl.Flush()
	}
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

	rawLn, err := net.Listen("tcp", cfg.ListenAddr)
	if err != nil {
		return fmt.Errorf("listen %s: %w", cfg.ListenAddr, err)
	}
	frontLn, err := NewFrontListener(rawLn, cfg.AllowedFrontCIDRs)
	if err != nil {
		_ = rawLn.Close()
		return fmt.Errorf("front listener: %w", err)
	}

	var tlsCfg *tls.Config
	var handler http.Handler
	var pool *BackhaulPool
	var dlSrv *http.Server
	var dlFrontLn *FrontListener
	var dlTlsCfg *tls.Config

	if cfg.Role == "upload" {
		reloader, err := NewCertReloader(cfg.PublicCertFile, cfg.PublicKeyFile)
		if err != nil {
			_ = frontLn.Close()
			return fmt.Errorf("load public TLS cert: %w", err)
		}
		pool, err = NewBackhaulPool(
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
			_ = frontLn.Close()
			return fmt.Errorf("init backhaul pool: %w", err)
		}
		defer pool.Close()
		pool.SetPeerStatsCallback(func(active int64, upBytes, dlBytes uint64, ok bool) {
			atomic.StoreInt64(&stats.PeerActiveStreams, active)
			atomic.StoreUint64(&stats.PeerUploadBytes, upBytes)
			atomic.StoreUint64(&stats.PeerDownloadBytes, dlBytes)
			if ok {
				atomic.StoreUint32(&stats.PeerOK, 1)
			}
		})
		pool.StartWarmers(ctx)

		backhaulURL := &url.URL{Scheme: "https", Host: cfg.BackhaulAddr}
		proxy := newStreamingProxy(backhaulURL, pool, stats)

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

			if r.Body != nil {
				r.Body = &countedReadCloser{ReadCloser: r.Body, counter: &stats.UploadBytes}
			}
			cw := &countedResponseWriter{ResponseWriter: w, counter: &stats.DownloadBytes}
			proxy.ServeHTTP(cw, r)
		})
	} else {
		caPEM, err := os.ReadFile(cfg.LinkCAFile)
		if err != nil {
			_ = frontLn.Close()
			return fmt.Errorf("read link_ca_file: %w", err)
		}
		caPool := x509.NewCertPool()
		if !caPool.AppendCertsFromPEM(caPEM) {
			_ = frontLn.Close()
			return errors.New("invalid PEM in link_ca_file")
		}
		reloader, err := NewCertReloader(cfg.LinkCertFile, cfg.LinkKeyFile)
		if err != nil {
			_ = frontLn.Close()
			return fmt.Errorf("load exit mTLS cert: %w", err)
		}
		localTr := newLocalStreamTransport()

		proxies := make(map[string]*httputil.ReverseProxy, len(cfg.InboundRoutes))
		for prefix, targetHostPort := range cfg.InboundRoutes {
			proxies[prefix] = newStreamingProxy(&url.URL{Scheme: "http", Host: targetHostPort}, localTr, stats)
		}

		tlsCfg = &tls.Config{
			MinVersion:     tls.VersionTLS12,
			NextProtos:     []string{"h2", "http/1.1"},
			ClientAuth:     tls.RequireAndVerifyClientCert,
			ClientCAs:      caPool,
			GetCertificate: reloader.GetCertificate,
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

			if r.Body != nil {
				r.Body = &countedReadCloser{ReadCloser: r.Body, counter: &stats.UploadBytes}
			}
			cw := &countedResponseWriter{ResponseWriter: w, counter: &stats.DownloadBytes}
			proxies[prefix].ServeHTTP(cw, r)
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

		if cfg.DownloadListenAddr != "" {
			dlReloader, err := NewCertReloader(cfg.PublicCertFile, cfg.PublicKeyFile)
			if err != nil {
				_ = frontLn.Close()
				return fmt.Errorf("load download public TLS cert: %w", err)
			}
			dlRawLn, err := net.Listen("tcp", cfg.DownloadListenAddr)
			if err != nil {
				_ = frontLn.Close()
				return fmt.Errorf("download_listen_addr %s: %w", cfg.DownloadListenAddr, err)
			}
			dlFrontLn, err = NewFrontListener(dlRawLn, cfg.AllowedFrontCIDRs)
			if err != nil {
				_ = dlRawLn.Close()
				_ = frontLn.Close()
				return fmt.Errorf("download front listener: %w", err)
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
			}
		}
	}

	srv := &http.Server{
		Handler:           handler,
		TLSConfig:         tlsCfg,
		ReadHeaderTimeout: 15 * time.Second,
	}

	errCh := make(chan error, 2)
	go func() {
		err := srv.Serve(tls.NewListener(frontLn, tlsCfg))
		if errors.Is(err, http.ErrServerClosed) {
			err = nil
		}
		errCh <- err
	}()
	if dlSrv != nil && dlFrontLn != nil {
		go func() {
			err := dlSrv.Serve(tls.NewListener(dlFrontLn, dlTlsCfg))
			if errors.Is(err, http.ErrServerClosed) {
				err = nil
			}
			errCh <- err
		}()
	}

	select {
	case <-ctx.Done():
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
		if dlSrv != nil {
			_ = dlSrv.Shutdown(shutCtx)
		}
		return <-errCh
	case err := <-errCh:
		shutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutCtx)
		if dlSrv != nil {
			_ = dlSrv.Shutdown(shutCtx)
		}
		return err
	}
}
