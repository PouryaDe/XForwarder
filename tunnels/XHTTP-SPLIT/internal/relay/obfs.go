package relay

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/binary"
	"io"
	"net"
	"sync"
	"sync/atomic"
)

// sha256Stream implements a zero-allocation counter-mode stream cipher using single-block SHA-256 (48B <= 55B).
type sha256Stream struct {
	seed        [48]byte
	baseCounter uint64
	blockIdx    uint64
	ks          [32]byte
	ksPos       int
}

func (s *sha256Stream) init(psk [32]byte, nonce [16]byte) {
	copy(s.seed[0:32], psk[:])
	copy(s.seed[32:40], nonce[0:8])
	s.baseCounter = binary.LittleEndian.Uint64(nonce[8:16])
	s.blockIdx = 0
	s.ksPos = len(s.ks)
}

func (s *sha256Stream) nextBlock() {
	binary.LittleEndian.PutUint64(s.seed[40:48], s.baseCounter+s.blockIdx)
	s.blockIdx++
	s.ks = sha256.Sum256(s.seed[:])
	s.ksPos = 0
}

func (s *sha256Stream) xorBytes(dst, src []byte) {
	i := 0
	n := len(src)
	for i < n {
		if s.ksPos >= len(s.ks) {
			s.nextBlock()
		}
		avail := len(s.ks) - s.ksPos
		rem := n - i
		if avail > rem {
			avail = rem
		}
		for j := 0; j < avail; j++ {
			dst[i+j] = src[i+j] ^ s.ks[s.ksPos+j]
		}
		s.ksPos += avail
		i += avail
	}
}

func deriveObfsKey(caPEM []byte) [32]byte {
	return sha256.Sum256(bytes.TrimSpace(caPEM))
}

func writeAll(w io.Writer, buf []byte) error {
	for len(buf) > 0 {
		n, err := w.Write(buf)
		if err != nil {
			return err
		}
		if n <= 0 {
			return io.ErrShortWrite
		}
		buf = buf[n:]
	}
	return nil
}

func generateNonTLSNonce() ([16]byte, error) {
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return nonce, err
	}
	// Guarantee byte 0 != 0x16 (TLS Handshake ContentType) so dual-mode listeners distinguish obfuscated streams unambiguously.
	if nonce[0] == 0x16 {
		nonce[0] ^= 0x80
	}
	return nonce, nil
}

type clientObfsConn struct {
	net.Conn
	psk      [32]byte
	rxMu     sync.Mutex
	rxInit   bool
	rxCipher sha256Stream
	txMu     sync.Mutex
	txInit   bool
	txCipher sha256Stream
	txBuf    []byte
}

// newClientObfsConn wraps an outbound net.Conn with stateful SHA-256 stream whitening so inner TLS records have random first bytes.
func newClientObfsConn(c net.Conn, psk [32]byte) net.Conn {
	return &clientObfsConn{
		Conn: c,
		psk:  psk,
	}
}

func (c *clientObfsConn) Read(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	c.rxMu.Lock()
	defer c.rxMu.Unlock()

	if !c.rxInit {
		var rxNonce [16]byte
		if _, err := io.ReadFull(c.Conn, rxNonce[:]); err != nil {
			return 0, err
		}
		c.rxCipher.init(c.psk, rxNonce)
		c.rxInit = true
	}

	n, err := c.Conn.Read(p)
	if n > 0 {
		c.rxCipher.xorBytes(p[:n], p[:n])
	}
	return n, err
}

func (c *clientObfsConn) Write(p []byte) (int, error) {
	c.txMu.Lock()
	defer c.txMu.Unlock()

	if !c.txInit {
		txNonce, err := generateNonTLSNonce()
		if err != nil {
			return 0, err
		}
		c.txCipher.init(c.psk, txNonce)
		c.txInit = true

		need := 16 + len(p)
		if cap(c.txBuf) < need {
			c.txBuf = make([]byte, need)
		}
		out := c.txBuf[:need]
		copy(out[0:16], txNonce[:])
		if len(p) > 0 {
			c.txCipher.xorBytes(out[16:], p)
		}
		if err := writeAll(c.Conn, out); err != nil {
			return 0, err
		}
		return len(p), nil
	}

	if len(p) == 0 {
		return 0, nil
	}
	if cap(c.txBuf) < len(p) {
		c.txBuf = make([]byte, len(p))
	}
	out := c.txBuf[:len(p)]
	c.txCipher.xorBytes(out, p)
	if err := writeAll(c.Conn, out); err != nil {
		return 0, err
	}
	return len(p), nil
}

type serverObfsConn struct {
	net.Conn
	psk      [32]byte
	mode     uint32 // 0 = undecided, 1 = plain TLS passthrough (byte0 == 0x16), 2 = whitened obfs
	rxMu     sync.Mutex
	rxCipher sha256Stream
	txMu     sync.Mutex
	txInit   bool
	txCipher sha256Stream
	txBuf    []byte
}

func (c *serverObfsConn) RawConn() net.Conn {
	return c.Conn
}

func (c *serverObfsConn) Read(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	c.rxMu.Lock()
	defer c.rxMu.Unlock()

	m := atomic.LoadUint32(&c.mode)
	if m == 0 {
		var b0 [1]byte
		if _, err := io.ReadFull(c.Conn, b0[:]); err != nil {
			return 0, err
		}
		if b0[0] == 0x16 {
			atomic.StoreUint32(&c.mode, 1)
			p[0] = 0x16
			return 1, nil
		}
		var rxNonce [16]byte
		rxNonce[0] = b0[0]
		if _, err := io.ReadFull(c.Conn, rxNonce[1:]); err != nil {
			return 0, err
		}
		c.rxCipher.init(c.psk, rxNonce)
		atomic.StoreUint32(&c.mode, 2)
		m = 2
	}

	if m == 1 {
		return c.Conn.Read(p)
	}

	n, err := c.Conn.Read(p)
	if n > 0 {
		c.rxCipher.xorBytes(p[:n], p[:n])
	}
	return n, err
}

func (c *serverObfsConn) Write(p []byte) (int, error) {
	c.txMu.Lock()
	defer c.txMu.Unlock()

	if atomic.LoadUint32(&c.mode) == 1 {
		return c.Conn.Write(p)
	}

	if !c.txInit {
		txNonce, err := generateNonTLSNonce()
		if err != nil {
			return 0, err
		}
		c.txCipher.init(c.psk, txNonce)
		c.txInit = true

		need := 16 + len(p)
		if cap(c.txBuf) < need {
			c.txBuf = make([]byte, need)
		}
		out := c.txBuf[:need]
		copy(out[0:16], txNonce[:])
		if len(p) > 0 {
			c.txCipher.xorBytes(out[16:], p)
		}
		if err := writeAll(c.Conn, out); err != nil {
			return 0, err
		}
		return len(p), nil
	}

	if len(p) == 0 {
		return 0, nil
	}
	if cap(c.txBuf) < len(p) {
		c.txBuf = make([]byte, len(p))
	}
	out := c.txBuf[:len(p)]
	c.txCipher.xorBytes(out, p)
	if err := writeAll(c.Conn, out); err != nil {
		return 0, err
	}
	return len(p), nil
}

type serverObfsListener struct {
	net.Listener
	psk [32]byte
}

// newServerObfsListener auto-detects whitened obfs streams vs standard TLS (0x16 ClientHello) probes.
func newServerObfsListener(ln net.Listener, psk [32]byte) net.Listener {
	return &serverObfsListener{Listener: ln, psk: psk}
}

func (l *serverObfsListener) Accept() (net.Conn, error) {
	c, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return &serverObfsConn{Conn: c, psk: l.psk}, nil
}
