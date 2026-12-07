package relay

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"xforwarder.local/xhttp-split/internal/certs"
	"xforwarder.local/xhttp-split/internal/config"
)

func pickFreeAddr(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen :0 failed: %v", err)
	}
	addr := ln.Addr().String()
	_ = ln.Close()
	return addr
}

func waitTCPReady(t *testing.T, addr string, timeout time.Duration) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		c, err := net.DialTimeout("tcp", addr, 200*time.Millisecond)
		if err == nil {
			_ = c.Close()
			return
		}
		time.Sleep(30 * time.Millisecond)
	}
	t.Fatalf("timeout waiting for TCP listener %s", addr)
}

func TestRealityRawTCPPassthrough(t *testing.T) {
	t.Parallel()

	// Mock local Xray inbound echoing payloads cleanly until client closes write side.
	echoLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("echo listen: %v", err)
	}
	defer echoLn.Close()
	go func() {
		for {
			c, err := echoLn.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				_, _ = io.Copy(conn, conn)
			}(c)
		}
	}()

	tmpDir := t.TempDir()
	if err := certs.GenerateLinkBundle(tmpDir, "xhttp-exit.internal", "127.0.0.1"); err != nil {
		t.Fatalf("GenerateLinkBundle: %v", err)
	}

	backhaulAddr := pickFreeAddr(t)
	dlAddr := pickFreeAddr(t)
	exitStatusAddr := pickFreeAddr(t)
	uploadListenAddr := pickFreeAddr(t)
	uploadStatusAddr := pickFreeAddr(t)

	exitCfg := config.Config{
		Role:               "exit",
		SecurityMode:       "reality",
		ListenAddr:         backhaulAddr,
		DownloadListenAddr: dlAddr,
		StatusListen:       exitStatusAddr,
		LinkCAFile:         filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:       filepath.Join(tmpDir, "exit-cert.pem"),
		LinkKeyFile:        filepath.Join(tmpDir, "exit-key.pem"),
		LinkServerName:     "xhttp-exit.internal",
		InboundRoutes:      map[string]string{"/connect/test": echoLn.Addr().String()},
		PoolLanes:          4,
	}
	exitCfg.Defaults()
	if err := exitCfg.Validate(); err != nil {
		t.Fatalf("exitCfg.Validate: %v", err)
	}

	uploadCfg := config.Config{
		Role:                  "upload",
		SecurityMode:          "reality",
		ListenAddr:            uploadListenAddr,
		BackhaulAddr:          backhaulAddr,
		StatusListen:          uploadStatusAddr,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "upload-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "upload-key.pem"),
		LinkServerName:        "xhttp-exit.internal",
		InboundRoutes:         map[string]string{"/connect/test": ""},
		PoolLanes:             4,
		BackhaulMaxAgeSeconds: 300,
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
	waitTCPReady(t, backhaulAddr, 5*time.Second)
	waitTCPReady(t, dlAddr, 5*time.Second)

	go func() {
		_ = Run(ctx, uploadCfg)
	}()
	waitTCPReady(t, uploadListenAddr, 5*time.Second)

	// Wait until all 4 mTLS lanes are prewarmed before blasting streams.
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		resp, err := http.Get("http://" + uploadStatusAddr + "/status")
		if err == nil {
			var snap StatusSnapshot
			_ = json.NewDecoder(resp.Body).Decode(&snap)
			_ = resp.Body.Close()
			if snap.BackhaulPrewarms >= 2 {
				break
			}
		}
		time.Sleep(50 * time.Millisecond)
	}

	// Verify both upload-mux path and direct download TCP proxy path with concurrent multi-chunk payloads.
	var wg sync.WaitGroup
	errCh := make(chan error, 12)
	for _, target := range []string{uploadListenAddr, dlAddr} {
		for worker := 0; worker < 4; worker++ {
			wg.Add(1)
			go func(addr string, id int) {
				defer wg.Done()
				conn, err := net.DialTimeout("tcp", addr, 3*time.Second)
				if err != nil {
					errCh <- fmt.Errorf("%s dial: %w", addr, err)
					return
				}
				payload := bytes.Repeat([]byte{byte('A' + id)}, 40*1024)
				if err := writeAll(conn, payload); err != nil {
					_ = conn.Close()
					errCh <- fmt.Errorf("%s write: %w", addr, err)
					return
				}
				if tc, ok := conn.(*net.TCPConn); ok {
					_ = tc.CloseWrite()
				}
				got, err := io.ReadAll(conn)
				_ = conn.Close()
				if err != nil {
					errCh <- fmt.Errorf("%s read: %w", addr, err)
					return
				}
				if !bytes.Equal(got, payload) {
					errCh <- fmt.Errorf("%s mismatch: got %d bytes, want %d", addr, len(got), len(payload))
				}
			}(target, worker)
		}
	}
	wg.Wait()
	close(errCh)
	for e := range errCh {
		t.Fatal(e)
	}

	// Verify zero active streams leaked after all client sockets closed.
	time.Sleep(150 * time.Millisecond)
	for _, stAddr := range []string{uploadStatusAddr, exitStatusAddr} {
		resp, err := http.Get("http://" + stAddr + "/status")
		if err != nil {
			t.Fatalf("GET %s/status: %v", stAddr, err)
		}
		var snap StatusSnapshot
		_ = json.NewDecoder(resp.Body).Decode(&snap)
		_ = resp.Body.Close()
		if snap.ActiveStreams != 0 {
			t.Fatalf("leaked streams on %s: ActiveStreams=%d", stAddr, snap.ActiveStreams)
		}
	}
}

func TestRealityReverseDirectionPassthrough(t *testing.T) {
	t.Parallel()

	echoLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("echo listen: %v", err)
	}
	defer echoLn.Close()
	go func() {
		for {
			c, err := echoLn.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				_, _ = io.Copy(conn, conn)
			}(c)
		}
	}()

	tmpDir := t.TempDir()
	if err := certs.GenerateLinkBundle(tmpDir, "xhttp-exit.internal", "127.0.0.1"); err != nil {
		t.Fatalf("GenerateLinkBundle: %v", err)
	}

	backhaulListenAddr := pickFreeAddr(t)
	dlAddr := pickFreeAddr(t)
	exitStatusAddr := pickFreeAddr(t)
	uploadListenAddr := pickFreeAddr(t)
	uploadStatusAddr := pickFreeAddr(t)

	uploadCfg := config.Config{
		Role:                  "upload",
		Direction:             "reverse",
		SecurityMode:          "reality",
		ListenAddr:            uploadListenAddr,
		BackhaulListenAddr:    backhaulListenAddr,
		StatusListen:          uploadStatusAddr,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "upload-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "upload-key.pem"),
		InboundRoutes:         map[string]string{"/connect/test": ""},
		PoolLanes:             4,
		BackhaulMaxAgeSeconds: 300,
	}
	uploadCfg.Defaults()
	if err := uploadCfg.Validate(); err != nil {
		t.Fatalf("uploadCfg.Validate: %v", err)
	}

	exitCfg := config.Config{
		Role:                  "exit",
		Direction:             "reverse",
		SecurityMode:          "reality",
		BackhaulAddr:          backhaulListenAddr,
		DownloadListenAddr:    dlAddr,
		StatusListen:          exitStatusAddr,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "exit-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "exit-key.pem"),
		InboundRoutes:         map[string]string{"/connect/test": echoLn.Addr().String()},
		PoolLanes:             4,
		BackhaulMaxAgeSeconds: 300,
	}
	exitCfg.Defaults()
	if err := exitCfg.Validate(); err != nil {
		t.Fatalf("exitCfg.Validate: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	// Start passive Iran listener first, then active Kharej reverse dialer.
	go func() {
		_ = Run(ctx, uploadCfg)
	}()
	waitTCPReady(t, uploadListenAddr, 5*time.Second)
	waitTCPReady(t, backhaulListenAddr, 5*time.Second)

	go func() {
		_ = Run(ctx, exitCfg)
	}()
	waitTCPReady(t, dlAddr, 5*time.Second)

	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		resp, err := http.Get("http://" + uploadStatusAddr + "/status")
		if err == nil {
			var snap StatusSnapshot
			_ = json.NewDecoder(resp.Body).Decode(&snap)
			_ = resp.Body.Close()
			if snap.BackhaulPrewarms >= 2 && snap.PeerOK {
				break
			}
		}
		time.Sleep(50 * time.Millisecond)
	}

	var wg sync.WaitGroup
	errCh := make(chan error, 12)
	for _, target := range []string{uploadListenAddr, dlAddr} {
		for worker := 0; worker < 4; worker++ {
			wg.Add(1)
			go func(addr string, id int) {
				defer wg.Done()
				conn, err := net.DialTimeout("tcp", addr, 3*time.Second)
				if err != nil {
					errCh <- fmt.Errorf("%s dial: %w", addr, err)
					return
				}
				payload := bytes.Repeat([]byte{byte('a' + id)}, 40*1024)
				if err := writeAll(conn, payload); err != nil {
					_ = conn.Close()
					errCh <- fmt.Errorf("%s write: %w", addr, err)
					return
				}
				if tc, ok := conn.(*net.TCPConn); ok {
					_ = tc.CloseWrite()
				}
				got, err := io.ReadAll(conn)
				_ = conn.Close()
				if err != nil {
					errCh <- fmt.Errorf("%s read: %w", addr, err)
					return
				}
				if !bytes.Equal(got, payload) {
					errCh <- fmt.Errorf("%s mismatch: got %d bytes, want %d", addr, len(got), len(payload))
				}
			}(target, worker)
		}
	}
	wg.Wait()
	close(errCh)
	for e := range errCh {
		t.Fatal(e)
	}

	time.Sleep(150 * time.Millisecond)
	for _, stAddr := range []string{uploadStatusAddr, exitStatusAddr} {
		resp, err := http.Get("http://" + stAddr + "/status")
		if err != nil {
			t.Fatalf("GET %s/status: %v", stAddr, err)
		}
		var snap StatusSnapshot
		_ = json.NewDecoder(resp.Body).Decode(&snap)
		_ = resp.Body.Close()
		if snap.ActiveStreams != 0 {
			t.Fatalf("leaked streams on %s: ActiveStreams=%d", stAddr, snap.ActiveStreams)
		}
	}
}

func TestReverseLaneRotationZeroDrop(t *testing.T) {
	t.Parallel()

	echoLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("echo listen: %v", err)
	}
	defer echoLn.Close()
	go func() {
		for {
			c, err := echoLn.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				_, _ = io.Copy(conn, conn)
			}(c)
		}
	}()

	tmpDir := t.TempDir()
	if err := certs.GenerateLinkBundle(tmpDir, "xhttp-exit.internal", "127.0.0.1"); err != nil {
		t.Fatalf("GenerateLinkBundle: %v", err)
	}

	backhaulListenAddr := pickFreeAddr(t)
	dlAddr := pickFreeAddr(t)
	exitStatusAddr := pickFreeAddr(t)
	uploadListenAddr := pickFreeAddr(t)
	uploadStatusAddr := pickFreeAddr(t)

	uploadCfg := config.Config{
		Role:                  "upload",
		Direction:             "reverse",
		SecurityMode:          "reality",
		ListenAddr:            uploadListenAddr,
		BackhaulListenAddr:    backhaulListenAddr,
		StatusListen:          uploadStatusAddr,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "upload-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "upload-key.pem"),
		InboundRoutes:         map[string]string{"/connect/test": ""},
		PoolLanes:             4,
		BackhaulMaxAgeSeconds: 30,
	}
	uploadCfg.Defaults()
	if err := uploadCfg.Validate(); err != nil {
		t.Fatalf("uploadCfg.Validate: %v", err)
	}
	uploadCfg.BackhaulMaxAgeSeconds = 1

	exitCfg := config.Config{
		Role:                  "exit",
		Direction:             "reverse",
		SecurityMode:          "reality",
		BackhaulAddr:          backhaulListenAddr,
		DownloadListenAddr:    dlAddr,
		StatusListen:          exitStatusAddr,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "exit-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "exit-key.pem"),
		InboundRoutes:         map[string]string{"/connect/test": echoLn.Addr().String()},
		PoolLanes:             4,
		BackhaulMaxAgeSeconds: 30,
	}
	exitCfg.Defaults()
	if err := exitCfg.Validate(); err != nil {
		t.Fatalf("exitCfg.Validate: %v", err)
	}
	exitCfg.BackhaulMaxAgeSeconds = 1

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	go func() {
		_ = Run(ctx, uploadCfg)
	}()
	waitTCPReady(t, uploadListenAddr, 5*time.Second)
	waitTCPReady(t, backhaulListenAddr, 5*time.Second)

	go func() {
		_ = Run(ctx, exitCfg)
	}()
	waitTCPReady(t, dlAddr, 5*time.Second)

	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		resp, err := http.Get("http://" + uploadStatusAddr + "/status")
		if err == nil {
			var snap StatusSnapshot
			_ = json.NewDecoder(resp.Body).Decode(&snap)
			_ = resp.Body.Close()
			if snap.BackhaulPrewarms >= 2 && snap.PeerOK {
				break
			}
		}
		time.Sleep(50 * time.Millisecond)
	}

	// Stream 32 x 4KB chunks per worker across the 5s reverse lane rotation boundary.
	var wg sync.WaitGroup
	errCh := make(chan error, 8)
	for worker := 0; worker < 4; worker++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			conn, err := net.DialTimeout("tcp", uploadListenAddr, 3*time.Second)
			if err != nil {
				errCh <- fmt.Errorf("worker %d dial: %w", id, err)
				return
			}
			defer conn.Close()

			const chunks = 32
			const chunkSize = 4 * 1024
			expected := make([]byte, 0, chunks*chunkSize)
			readErr := make(chan error, 1)
			var gotBuf bytes.Buffer
			go func() {
				_, rerr := io.Copy(&gotBuf, conn)
				readErr <- rerr
			}()

			for c := 0; c < chunks; c++ {
				blk := bytes.Repeat([]byte{byte('0' + ((id + c) % 10))}, chunkSize)
				expected = append(expected, blk...)
				if err := writeAll(conn, blk); err != nil {
					errCh <- fmt.Errorf("worker %d chunk %d write: %w", id, c, err)
					return
				}
				time.Sleep(180 * time.Millisecond)
			}
			if tc, ok := conn.(*net.TCPConn); ok {
				_ = tc.CloseWrite()
			}
			if rerr := <-readErr; rerr != nil {
				errCh <- fmt.Errorf("worker %d read: %w", id, rerr)
				return
			}
			if !bytes.Equal(gotBuf.Bytes(), expected) {
				errCh <- fmt.Errorf("worker %d mismatch: got %d bytes, want %d", id, gotBuf.Len(), len(expected))
			}
		}(worker)
	}
	wg.Wait()
	close(errCh)
	for e := range errCh {
		t.Fatal(e)
	}

	resp, err := http.Get("http://" + exitStatusAddr + "/status")
	if err != nil {
		t.Fatalf("GET exit status: %v", err)
	}
	var exitSnap StatusSnapshot
	_ = json.NewDecoder(resp.Body).Decode(&exitSnap)
	_ = resp.Body.Close()
	if exitSnap.BackhaulRotations < 2 {
		t.Fatalf("expected >= 2 reverse lane rotations, got %d", exitSnap.BackhaulRotations)
	}
}

func TestHTTPBodylessPostOutOfOrderCloseZero502(t *testing.T) {
	t.Parallel()

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()
	upstreamHostPort := upstream.Listener.Addr().String()

	tmpDir := t.TempDir()
	if err := certs.GenerateLinkBundle(tmpDir, "xhttp-exit.internal", "127.0.0.1"); err != nil {
		t.Fatalf("GenerateLinkBundle: %v", err)
	}

	backhaulListenAddr := pickFreeAddr(t)
	exitStatusAddr := pickFreeAddr(t)
	uploadListenAddr := pickFreeAddr(t)
	uploadStatusAddr := pickFreeAddr(t)

	uploadCfg := config.Config{
		Role:                  "upload",
		Direction:             "reverse",
		SecurityMode:          "tls",
		ListenAddr:            uploadListenAddr,
		BackhaulListenAddr:    backhaulListenAddr,
		StatusListen:          uploadStatusAddr,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "upload-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "upload-key.pem"),
		PublicCertFile:        filepath.Join(tmpDir, "upload-cert.pem"),
		PublicKeyFile:         filepath.Join(tmpDir, "upload-key.pem"),
		InboundRoutes:         map[string]string{"/connect/test": ""},
		PoolLanes:             8,
		BackhaulMaxAgeSeconds: 300,
	}
	uploadCfg.Defaults()
	if err := uploadCfg.Validate(); err != nil {
		t.Fatalf("uploadCfg.Validate: %v", err)
	}

	exitCfg := config.Config{
		Role:                  "exit",
		Direction:             "reverse",
		SecurityMode:          "tls",
		BackhaulAddr:          backhaulListenAddr,
		StatusListen:          exitStatusAddr,
		LinkCAFile:            filepath.Join(tmpDir, "link-ca.pem"),
		LinkCertFile:          filepath.Join(tmpDir, "exit-cert.pem"),
		LinkKeyFile:           filepath.Join(tmpDir, "exit-key.pem"),
		InboundRoutes:         map[string]string{"/connect/test": upstreamHostPort},
		PoolLanes:             8,
		BackhaulMaxAgeSeconds: 300,
	}
	exitCfg.Defaults()
	if err := exitCfg.Validate(); err != nil {
		t.Fatalf("exitCfg.Validate: %v", err)
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	go func() {
		_ = Run(ctx, uploadCfg)
	}()
	waitTCPReady(t, uploadListenAddr, 5*time.Second)
	waitTCPReady(t, backhaulListenAddr, 5*time.Second)

	go func() {
		_ = Run(ctx, exitCfg)
	}()

	deadline := time.Now().Add(5 * time.Second)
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

	var wg sync.WaitGroup
	errCh := make(chan error, 80)
	payload := bytes.Repeat([]byte("X"), 1024)
	for cIdx := 0; cIdx < 10; cIdx++ {
		wg.Add(1)
		go func(cid int) {
			defer wg.Done()
			tr := &http.Transport{
				ForceAttemptHTTP2: true,
				TLSClientConfig:   &tls.Config{InsecureSkipVerify: true},
			}
			defer tr.CloseIdleConnections()
			client := &http.Client{Transport: tr, Timeout: 8 * time.Second}
			for seq := 0; seq < 8; seq++ {
				url := fmt.Sprintf("https://%s/connect/test/sess-%d/%d", uploadListenAddr, cid, seq)
				req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(payload))
				if err != nil {
					errCh <- err
					return
				}
				r, err := client.Do(req)
				if err != nil {
					errCh <- fmt.Errorf("client %d seq %d do: %w", cid, seq, err)
					return
				}
				_, _ = io.Copy(io.Discard, r.Body)
				_ = r.Body.Close()
				if r.StatusCode != http.StatusOK {
					errCh <- fmt.Errorf("client %d seq %d status=%d, want 200", cid, seq, r.StatusCode)
					return
				}
			}
		}(cIdx)
	}
	wg.Wait()
	close(errCh)
	for e := range errCh {
		t.Fatal(e)
	}

	resp, err := http.Get("http://" + uploadStatusAddr + "/status")
	if err != nil {
		t.Fatalf("GET upload status: %v", err)
	}
	var upSnap StatusSnapshot
	_ = json.NewDecoder(resp.Body).Decode(&upSnap)
	_ = resp.Body.Close()
	if upSnap.UpstreamErrors != 0 {
		t.Fatalf("expected 0 upload upstream errors, got %d", upSnap.UpstreamErrors)
	}
}
