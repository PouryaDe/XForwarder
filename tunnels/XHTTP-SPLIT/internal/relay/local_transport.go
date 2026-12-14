package relay

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"
)

var hopByHopHeaders = map[string]bool{
	"Connection":          true,
	"Proxy-Connection":    true,
	"Keep-Alive":          true,
	"Proxy-Authenticate":  true,
	"Proxy-Authorization": true,
	"Te":                  true,
	"Trailer":             true,
	"Transfer-Encoding":   true,
	"Upgrade":             true,
}

// localStreamTransport forwards HTTP/1.1 requests to a local loopback upstream using
// Go's pooled http.Transport for GET and finite-body packet-up POSTs (ContentLength >= 0),
// while streaming unknown-length chunked POST bodies (ContentLength < 0) unbuffered so
// long-lived XHTTP stream-up sessions flush immediately without bufio write stalls.
type localStreamTransport struct {
	dialer *net.Dialer
	pooled *http.Transport
}

func newLocalStreamTransport() *localStreamTransport {
	d := &net.Dialer{
		Timeout:   5 * time.Second,
		KeepAlive: 30 * time.Second,
	}
	return &localStreamTransport{
		dialer: d,
		pooled: &http.Transport{
			DialContext:         d.DialContext,
			DisableCompression:  true,
			MaxIdleConns:        256,
			MaxIdleConnsPerHost: 128,
			IdleConnTimeout:     90 * time.Second,
			ReadBufferSize:      64 * 1024,
			WriteBufferSize:     64 * 1024,
		},
	}
}

type connCloserBody struct {
	io.ReadCloser
	once      sync.Once
	conn      net.Conn
	closeDone func()
}

func (b *connCloserBody) Close() error {
	err := b.ReadCloser.Close()
	b.once.Do(func() {
		if b.closeDone != nil {
			b.closeDone()
		}
		_ = b.conn.Close()
	})
	return err
}

func writeRequestHead(conn net.Conn, req *http.Request, chunked bool) error {
	reqURI := req.URL.RequestURI()
	if reqURI == "" {
		reqURI = "/"
	}
	host := req.Host
	if host == "" {
		host = req.URL.Host
	}
	var sb strings.Builder
	fmt.Fprintf(&sb, "%s %s HTTP/1.1\r\n", req.Method, reqURI)
	fmt.Fprintf(&sb, "Host: %s\r\n", host)
	for k, vals := range req.Header {
		ck := http.CanonicalHeaderKey(k)
		if hopByHopHeaders[ck] || ck == "Host" || ck == "Content-Length" {
			continue
		}
		for _, v := range vals {
			fmt.Fprintf(&sb, "%s: %s\r\n", k, v)
		}
	}
	if chunked {
		sb.WriteString("Transfer-Encoding: chunked\r\n")
	} else if req.ContentLength > 0 {
		fmt.Fprintf(&sb, "Content-Length: %d\r\n", req.ContentLength)
	} else if req.Method == http.MethodPost || req.Method == http.MethodPut || req.Method == http.MethodPatch {
		sb.WriteString("Content-Length: 0\r\n")
	}
	sb.WriteString("Connection: close\r\n\r\n")
	_, err := io.WriteString(conn, sb.String())
	return err
}

func streamRequestBody(ctx context.Context, conn net.Conn, body io.ReadCloser, chunked bool) {
	defer func() { _ = body.Close() }()
	buf := make([]byte, 32*1024)
	for {
		if ctx.Err() != nil {
			_ = conn.Close()
			return
		}
		n, err := body.Read(buf)
		if n > 0 {
			if chunked {
				hdr := fmt.Sprintf("%x\r\n", n)
				if _, werr := io.WriteString(conn, hdr); werr != nil {
					_ = conn.Close()
					return
				}
				if _, werr := conn.Write(buf[:n]); werr != nil {
					_ = conn.Close()
					return
				}
				if _, werr := io.WriteString(conn, "\r\n"); werr != nil {
					_ = conn.Close()
					return
				}
			} else {
				if _, werr := conn.Write(buf[:n]); werr != nil {
					_ = conn.Close()
					return
				}
			}
		}
		if err != nil {
			if err == io.EOF {
				if chunked {
					_, _ = io.WriteString(conn, "0\r\n\r\n")
				}
				// Half-close write side so the local upstream sees clean upload EOF immediately.
				if tc, ok := conn.(*net.TCPConn); ok {
					_ = tc.CloseWrite()
				}
				return
			}
			_ = conn.Close()
			return
		}
	}
}

// RoundTrip pools GET, bodyless, and finite-body POST requests (ContentLength >= 0)
// and streams unknown-length chunked POST bodies (ContentLength < 0) unbuffered.
func (t *localStreamTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.Body == nil || req.ContentLength >= 0 {
		return t.pooled.RoundTrip(req)
	}
	conn, err := t.dialer.DialContext(req.Context(), "tcp", req.URL.Host)
	if err != nil {
		return nil, err
	}
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetNoDelay(true)
	}

	done := make(chan struct{})
	var doneOnce sync.Once
	closeDone := func() {
		doneOnce.Do(func() { close(done) })
	}
	// Close the local loopback socket immediately if the client cancels mid-stream.
	go func() {
		select {
		case <-req.Context().Done():
			_ = conn.Close()
		case <-done:
		}
	}()

	chunked := req.Body != nil && req.ContentLength < 0
	if err := writeRequestHead(conn, req, chunked); err != nil {
		closeDone()
		_ = conn.Close()
		return nil, err
	}

	if req.Body != nil && (chunked || req.ContentLength > 0) {
		go streamRequestBody(req.Context(), conn, req.Body, chunked)
	} else if req.Body != nil {
		_ = req.Body.Close()
	}

	resp, err := http.ReadResponse(bufio.NewReaderSize(conn, 32*1024), req)
	if err != nil {
		closeDone()
		_ = conn.Close()
		return nil, err
	}
	resp.Body = &connCloserBody{ReadCloser: resp.Body, conn: conn, closeDone: closeDone}
	return resp, nil
}
