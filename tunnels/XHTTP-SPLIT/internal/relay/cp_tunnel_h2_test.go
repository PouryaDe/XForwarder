package relay

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"xforwarder.local/xhttp-split/internal/certs"
	"xforwarder.local/xhttp-split/internal/config"
)

func TestCPTunnelDirectH2BackhaulAndWireTLS(t *testing.T) {
	t.Parallel()

	// Mock local Xray XHTTP inbound: supports both streaming full-duplex echo and bodyless POST/GET.
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			w.Header().Set("Content-Type", "application/octet-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("direct-download-ok"))
			return
		}
		if r.ContentLength == 0 {
			_, _ = io.Copy(io.Discard, r.Body)
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("packet-up-ok"))
			return
		}
		w.WriteHeader(http.StatusOK)
		fl, _ := w.(http.Flusher)
		if fl != nil {
			fl.Flush()
		}
		buf := make([]byte, 8*1024)
		for {
			n, err := r.Body.Read(buf)
			if n > 0 {
				if _, werr := w.Write(buf[:n]); werr != nil {
					return
				}
				if fl != nil {
					fl.Flush()
				}
			}
			if err != nil {
				return
			}
		}
	}))
	defer upstream.Close()
	upstreamHostPort := upstream.Listener.Addr().String()

	tmpDir := t.TempDir()
	if err := certs.GenerateLinkBundle(tmpDir, "xhttp-exit.internal", "127.0.0.1"); err != nil {
		t.Fatalf("GenerateLinkBundle: %v", err)
	}
	pubCert := filepath.Join(tmpDir, "public.pem")
	pubKey := filepath.Join(tmpDir, "public.key")
	if err := certs.GenerateSelfSignedPublic(pubCert, pubKey, "127.0.0.1"); err != nil {
		t.Fatalf("GenerateSelfSignedPublic: %v", err)
	}

	exitBackhaulAddr := pickFreeAddr(t)
	exitDownloadAddr := pickFreeAddr(t)
	exitStatusAddr := pickFreeAddr(t)
	uploadListenAddr := pickFreeAddr(t)
	uploadStatusAddr := pickFreeAddr(t)

	// Sniffer TCP proxy between upload -> exit backhaul to inspect exact ClientHello wire bytes.
	snifferLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("sniffer listen: %v", err)
	}
	defer snifferLn.Close()
	snifferAddr := snifferLn.Addr().String()

	var wireMu sync.Mutex
	var firstRecords [][]byte
	go func() {
		for {
			cli, err := snifferLn.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				srv, err := net.DialTimeout("tcp", exitBackhaulAddr, 3*time.Second)
				if err != nil {
					return
				}
				defer srv.Close()

				buf := make([]byte, 4096)
				n, rerr := c.Read(buf)
				if n > 0 {
					cp := make([]byte, n)
					copy(cp, buf[:n])
					wireMu.Lock()
					firstRecords = append(firstRecords, cp)
					wireMu.Unlock()
					if _, werr := srv.Write(buf[:n]); werr != nil {
						return
					}
				}
				if rerr != nil {
					return
				}
				var wg sync.WaitGroup
				wg.Add(2)
				go func() {
					defer wg.Done()
					_, _ = io.Copy(srv, c)
				}()
				go func() {
					defer wg.Done()
					_, _ = io.Copy(c, srv)
				}()
				wg.Wait()
			}(cli)
		}
	}()

	exitCfg := config.Config{
		Role:                  "exit",
		Direction:             "direct",
		SecurityMode:          "tls",
		ListenAddr:            exitBackhaulAddr,
		DownloadListenAddr:    exitDownloadAddr,
		StatusListen:          exitStatusAddr,
		PublicCertFile:        pubCert,
		PublicKeyFile:         pubKey,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "exit-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "exit-key.pem"),
		LinkServerName:        "xhttp-exit.internal",
		InboundRoutes:         map[string]string{"/connect/test": upstreamHostPort},
		PoolLanes:             4,
		BackhaulMaxAgeSeconds: 300,
	}
	exitCfg.Defaults()
	if err := exitCfg.Validate(); err != nil {
		t.Fatalf("exitCfg.Validate: %v", err)
	}

	uploadCfg := config.Config{
		Role:                  "upload",
		Direction:             "direct",
		SecurityMode:          "tls",
		ListenAddr:            uploadListenAddr,
		BackhaulAddr:          snifferAddr,
		StatusListen:          uploadStatusAddr,
		PublicCertFile:        pubCert,
		PublicKeyFile:         pubKey,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "upload-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "upload-key.pem"),
		LinkServerName:        "xhttp-exit.internal",
		InboundRoutes:         map[string]string{"/connect/test": ""},
		PoolLanes:             4,
		BackhaulMaxAgeSeconds: 300,
		BackhaulPrewarm:       true,
	}
	uploadCfg.Defaults()
	if err := uploadCfg.Validate(); err != nil {
		t.Fatalf("uploadCfg.Validate: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	go func() {
		_ = Run(ctx, exitCfg)
	}()
	waitTCPReady(t, exitBackhaulAddr, 5*time.Second)
	waitTCPReady(t, exitDownloadAddr, 5*time.Second)

	go func() {
		_ = Run(ctx, uploadCfg)
	}()
	waitTCPReady(t, uploadListenAddr, 5*time.Second)

	// Wait until all 4 lanes are prewarmed.
	deadline := time.Now().Add(8 * time.Second)
	for time.Now().Before(deadline) {
		resp, err := http.Get("http://" + uploadStatusAddr + "/status")
		if err == nil {
			var snap StatusSnapshot
			_ = json.NewDecoder(resp.Body).Decode(&snap)
			_ = resp.Body.Close()
			if snap.BackhaulPrewarms >= 4 && snap.PeerOK {
				break
			}
		}
		time.Sleep(50 * time.Millisecond)
	}

	// Verify wire bytes: genuine TLS ClientHello (0x16) and zero '.internal' SNI leak.
	wireMu.Lock()
	captured := append([][]byte(nil), firstRecords...)
	wireMu.Unlock()
	if len(captured) == 0 {
		t.Fatalf("expected sniffer to capture backhaul ClientHello")
	}
	for i, rec := range captured {
		if rec[0] != 0x16 {
			t.Fatalf("lane %d wire first byte = 0x%02x, want 0x16 (genuine TLS ClientHello, no obfs)", i, rec[0])
		}
		if bytes.Contains(rec, []byte("xhttp-exit.internal")) {
			t.Fatalf("lane %d leaked '.internal' SNI in ClientHello", i)
		}
	}

	client := &http.Client{
		Transport: &http.Transport{
			ForceAttemptHTTP2: true,
			TLSClientConfig:   &tls.Config{InsecureSkipVerify: true},
		},
		Timeout: 10 * time.Second,
	}
	defer client.CloseIdleConnections()

	// 1) Bodyless POSTs (packet-up)
	for i := 0; i < 8; i++ {
		req, _ := http.NewRequest(http.MethodPost, fmt.Sprintf("https://%s/connect/test/pkt-%d", uploadListenAddr, i), nil)
		resp, err := client.Do(req)
		if err != nil {
			t.Fatalf("packet-up %d failed: %v", i, err)
		}
		body, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK || string(body) != "packet-up-ok" {
			t.Fatalf("packet-up %d unexpected response: status=%d body=%q", i, resp.StatusCode, string(body))
		}
	}

	// 2) Full-duplex streaming POST (stream-up)
	pr, pw := io.Pipe()
	req, _ := http.NewRequest(http.MethodPost, "https://"+uploadListenAddr+"/connect/test/stream-1", pr)
	respCh := make(chan *http.Response, 1)
	errCh := make(chan error, 1)
	go func() {
		r, err := client.Do(req)
		if err != nil {
			errCh <- err
			return
		}
		respCh <- r
	}()

	chunk1 := bytes.Repeat([]byte("A"), 16*1024)
	if _, err := pw.Write(chunk1); err != nil {
		t.Fatalf("write chunk1: %v", err)
	}

	var streamResp *http.Response
	select {
	case err := <-errCh:
		t.Fatalf("stream POST failed: %v", err)
	case streamResp = <-respCh:
	case <-time.After(5 * time.Second):
		t.Fatal("timeout waiting for stream POST response headers")
	}
	defer streamResp.Body.Close()

	got1 := make([]byte, len(chunk1))
	if _, err := io.ReadFull(streamResp.Body, got1); err != nil {
		t.Fatalf("read chunk1 echo: %v", err)
	}
	if !bytes.Equal(got1, chunk1) {
		t.Fatalf("chunk1 mismatch")
	}

	chunk2 := bytes.Repeat([]byte("B"), 16*1024)
	if _, err := pw.Write(chunk2); err != nil {
		t.Fatalf("write chunk2: %v", err)
	}
	_ = pw.Close()

	rest, err := io.ReadAll(streamResp.Body)
	if err != nil {
		t.Fatalf("read chunk2 echo: %v", err)
	}
	if !bytes.Equal(rest, chunk2) {
		t.Fatalf("chunk2 mismatch: got %d bytes, want %d", len(rest), len(chunk2))
	}

	// 3) Direct download GET from exit DownloadListenAddr
	dlResp, err := client.Get("https://" + exitDownloadAddr + "/connect/test/dl")
	if err != nil {
		t.Fatalf("direct download GET failed: %v", err)
	}
	dlBody, _ := io.ReadAll(dlResp.Body)
	_ = dlResp.Body.Close()
	if dlResp.StatusCode != http.StatusOK || string(dlBody) != "direct-download-ok" {
		t.Fatalf("direct download unexpected: status=%d body=%q", dlResp.StatusCode, string(dlBody))
	}

	// 4) Verify upload /status telemetry
	stResp, err := http.Get("http://" + uploadStatusAddr + "/status")
	if err != nil {
		t.Fatalf("upload /status failed: %v", err)
	}
	var snap StatusSnapshot
	_ = json.NewDecoder(stResp.Body).Decode(&snap)
	_ = stResp.Body.Close()
	if !snap.PeerOK || snap.UploadBytes < 32*1024 || snap.DownloadBytes < 32*1024 {
		t.Fatalf("unexpected upload status snapshot: %+v", snap)
	}
}

func TestCPTunnelDirectH2RotationPreservesActiveStream(t *testing.T) {
	t.Parallel()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		fl, _ := w.(http.Flusher)
		if fl != nil {
			fl.Flush()
		}
		buf := make([]byte, 8*1024)
		for {
			n, err := r.Body.Read(buf)
			if n > 0 {
				if _, werr := w.Write(buf[:n]); werr != nil {
					return
				}
				if fl != nil {
					fl.Flush()
				}
			}
			if err != nil {
				return
			}
		}
	}))
	defer upstream.Close()

	tmpDir := t.TempDir()
	if err := certs.GenerateLinkBundle(tmpDir, "xhttp-exit.internal", "127.0.0.1"); err != nil {
		t.Fatalf("GenerateLinkBundle: %v", err)
	}
	caPEM, err := os.ReadFile(filepath.Join(tmpDir, "link-ca.pem"))
	if err != nil {
		t.Fatalf("read ca: %v", err)
	}
	caPool := x509.NewCertPool()
	caPool.AppendCertsFromPEM(caPEM)
	exitCert, err := tls.LoadX509KeyPair(filepath.Join(tmpDir, "exit-cert.pem"), filepath.Join(tmpDir, "exit-key.pem"))
	if err != nil {
		t.Fatalf("load exit cert: %v", err)
	}

	// Stand up a standard TLS 1.3 + HTTP/2 mTLS exit listener matching server.go direct mode.
	exitLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("exit listen: %v", err)
	}
	defer exitLn.Close()
	exitAddr := exitLn.Addr().String()

	exitStats := &Stats{StartUnix: time.Now().Unix()}
	localTr := newLocalStreamTransport()
	u, _ := url.Parse(upstream.URL)
	proxyToUpstream := newStreamingProxy(u, localTr, exitStats)
	exitSrv := &http.Server{
		Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/_xfwd_health" {
				w.WriteHeader(http.StatusNoContent)
				return
			}
			serveTrackedStream(w, r, exitStats, proxyToUpstream)
		}),
		TLSConfig: &tls.Config{
			MinVersion:   tls.VersionTLS12,
			NextProtos:   []string{"h2", "http/1.1"},
			ClientAuth:   tls.RequireAndVerifyClientCert,
			ClientCAs:    caPool,
			Certificates: []tls.Certificate{exitCert},
		},
	}
	defer exitSrv.Close()
	go func() {
		_ = exitSrv.Serve(tls.NewListener(exitLn, exitSrv.TLSConfig))
	}()

	var prewarms, rotations uint64
	pool, err := NewBackhaulPool(
		exitAddr,
		filepath.Join(tmpDir, "link-ca.pem"),
		filepath.Join(tmpDir, "upload-cert.pem"),
		filepath.Join(tmpDir, "upload-key.pem"),
		"xhttp-exit.internal",
		2,
		300,
		true,
		&prewarms,
		&rotations,
	)
	if err != nil {
		t.Fatalf("NewBackhaulPool: %v", err)
	}
	defer pool.Close()

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	pool.StartWarmers(ctx)

	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if atomic.LoadUint64(&prewarms) >= 2 {
			break
		}
		time.Sleep(30 * time.Millisecond)
	}

	// Open a long-lived streaming request across the pool.
	pr, pw := io.Pipe()
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, "https://"+exitAddr+"/connect/test/long", pr)
	respCh := make(chan *http.Response, 1)
	errCh := make(chan error, 1)
	go func() {
		resp, err := pool.RoundTrip(req)
		if err != nil {
			errCh <- err
			return
		}
		respCh <- resp
	}()

	firstMsg := []byte("before-rotation-payload")
	if _, err := pw.Write(firstMsg); err != nil {
		t.Fatalf("write firstMsg: %v", err)
	}

	var resp *http.Response
	select {
	case err := <-errCh:
		t.Fatalf("stream open failed: %v", err)
	case resp = <-respCh:
	case <-time.After(5 * time.Second):
		t.Fatal("timeout waiting for stream response")
	}
	defer resp.Body.Close()

	got1 := make([]byte, len(firstMsg))
	if _, err := io.ReadFull(resp.Body, got1); err != nil {
		t.Fatalf("read firstMsg echo: %v", err)
	}
	if !bytes.Equal(got1, firstMsg) {
		t.Fatalf("firstMsg mismatch: got %q", string(got1))
	}

	// Force-rotate all lanes mid-stream (simulating BackhaulMaxAgeSeconds make-before-break).
	for _, lane := range pool.lanes {
		pool.rotateLane(ctx, lane)
	}
	if atomic.LoadUint64(&rotations) < 2 {
		t.Fatalf("expected >= 2 rotations, got %d", atomic.LoadUint64(&rotations))
	}

	// Active stream on the old connection must remain alive and finish cleanly.
	secondMsg := []byte("after-rotation-payload")
	if _, err := pw.Write(secondMsg); err != nil {
		t.Fatalf("write secondMsg after rotation: %v", err)
	}
	_ = pw.Close()

	got2, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read secondMsg after rotation: %v", err)
	}
	if !bytes.Equal(got2, secondMsg) {
		t.Fatalf("secondMsg mismatch: got %q, want %q", string(got2), string(secondMsg))
	}

	// Subsequent request on newly rotated lanes must also succeed.
	hReq, _ := http.NewRequestWithContext(ctx, http.MethodGet, "https://"+exitAddr+"/_xfwd_health", nil)
	hResp, err := pool.RoundTrip(hReq)
	if err != nil {
		t.Fatalf("post-rotation health check failed: %v", err)
	}
	_ = hResp.Body.Close()
	if hResp.StatusCode != http.StatusNoContent {
		t.Fatalf("post-rotation health status = %d, want 204", hResp.StatusCode)
	}
}
