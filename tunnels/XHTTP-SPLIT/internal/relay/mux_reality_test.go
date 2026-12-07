package relay

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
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
