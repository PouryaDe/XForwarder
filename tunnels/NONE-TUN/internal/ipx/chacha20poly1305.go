// Pure Go standard-library RFC 8439 ChaCha20-Poly1305 AEAD cipher.
// Zero third-party dependencies so NONE-TUN remains 100% stdlib-only.
package ipx

import (
	"crypto/cipher"
	"crypto/subtle"
	"encoding/binary"
	"errors"
	"math/bits"
)

const (
	chachaKeySize   = 32
	chachaNonceSize = 12
	chachaTagSize   = 16
)

type chacha20Poly1305 struct {
	key [8]uint32
}

func newChaCha20Poly1305(key []byte) (cipher.AEAD, error) {
	if len(key) != chachaKeySize {
		return nil, errors.New("ipx: chacha20poly1305 bad key length")
	}
	c := &chacha20Poly1305{}
	for i := 0; i < 8; i++ {
		c.key[i] = binary.LittleEndian.Uint32(key[i*4 : (i+1)*4])
	}
	return c, nil
}

func (c *chacha20Poly1305) NonceSize() int { return chachaNonceSize }
func (c *chacha20Poly1305) Overhead() int  { return chachaTagSize }

func quarterRound(a, b, c, d uint32) (uint32, uint32, uint32, uint32) {
	a += b
	d = bits.RotateLeft32(d^a, 16)
	c += d
	b = bits.RotateLeft32(b^c, 12)
	a += b
	d = bits.RotateLeft32(d^a, 8)
	c += d
	b = bits.RotateLeft32(b^c, 7)
	return a, b, c, d
}

func chacha20Block(key [8]uint32, counter uint32, nonce [12]byte, out *[64]byte) {
	var j [16]uint32
	j[0] = 0x61707865
	j[1] = 0x3320646e
	j[2] = 0x79622d32
	j[3] = 0x6b206574
	copy(j[4:12], key[:])
	j[12] = counter
	j[13] = binary.LittleEndian.Uint32(nonce[0:4])
	j[14] = binary.LittleEndian.Uint32(nonce[4:8])
	j[15] = binary.LittleEndian.Uint32(nonce[8:12])

	x := j
	for i := 0; i < 10; i++ {
		x[0], x[4], x[8], x[12] = quarterRound(x[0], x[4], x[8], x[12])
		x[1], x[5], x[9], x[13] = quarterRound(x[1], x[5], x[9], x[13])
		x[2], x[6], x[10], x[14] = quarterRound(x[2], x[6], x[10], x[14])
		x[3], x[7], x[11], x[15] = quarterRound(x[3], x[7], x[11], x[15])

		x[0], x[5], x[10], x[15] = quarterRound(x[0], x[5], x[10], x[15])
		x[1], x[6], x[11], x[12] = quarterRound(x[1], x[6], x[11], x[12])
		x[2], x[7], x[8], x[13] = quarterRound(x[2], x[7], x[8], x[13])
		x[3], x[4], x[9], x[14] = quarterRound(x[3], x[4], x[9], x[14])
	}
	for i := 0; i < 16; i++ {
		binary.LittleEndian.PutUint32(out[i*4:(i+1)*4], x[i]+j[i])
	}
}

func chacha20XORKeyStream(dst, src []byte, key [8]uint32, counter uint32, nonce [12]byte) {
	var block [64]byte
	for len(src) > 0 {
		chacha20Block(key, counter, nonce, &block)
		n := len(src)
		if n > 64 {
			n = 64
		}
		for i := 0; i < n; i++ {
			dst[i] = src[i] ^ block[i]
		}
		dst = dst[n:]
		src = src[n:]
		counter++
	}
}

// poly1305State implements constant-time RFC 8439 Poly1305 using base-2^26 limbs
// (Floodyberry ref26), avoiding 128-bit arithmetic so 32-bit targets compile identically.
type poly1305State struct {
	r   [5]uint64
	h   [5]uint64
	pad [4]uint32
}

func newPoly1305(otk [32]byte) *poly1305State {
	t0 := binary.LittleEndian.Uint32(otk[0:4])
	t1 := binary.LittleEndian.Uint32(otk[4:8])
	t2 := binary.LittleEndian.Uint32(otk[8:12])
	t3 := binary.LittleEndian.Uint32(otk[12:16])

	st := &poly1305State{}
	st.r[0] = uint64(t0) & 0x3ffffff
	st.r[1] = (uint64(t0>>26) | uint64(t1)<<6) & 0x3ffff03
	st.r[2] = (uint64(t1>>20) | uint64(t2)<<12) & 0x3ffc0ff
	st.r[3] = (uint64(t2>>14) | uint64(t3)<<18) & 0x3f03fff
	st.r[4] = uint64(t3>>8) & 0x00fffff

	st.pad[0] = binary.LittleEndian.Uint32(otk[16:20])
	st.pad[1] = binary.LittleEndian.Uint32(otk[20:24])
	st.pad[2] = binary.LittleEndian.Uint32(otk[24:28])
	st.pad[3] = binary.LittleEndian.Uint32(otk[28:32])
	return st
}

func (st *poly1305State) block(m [16]byte, hibit uint64) {
	r0, r1, r2, r3, r4 := st.r[0], st.r[1], st.r[2], st.r[3], st.r[4]
	s1, s2, s3, s4 := r1*5, r2*5, r3*5, r4*5

	t0 := binary.LittleEndian.Uint32(m[0:4])
	t1 := binary.LittleEndian.Uint32(m[4:8])
	t2 := binary.LittleEndian.Uint32(m[8:12])
	t3 := binary.LittleEndian.Uint32(m[12:16])

	h0 := st.h[0] + (uint64(t0) & 0x3ffffff)
	h1 := st.h[1] + ((uint64(t0>>26) | uint64(t1)<<6) & 0x3ffffff)
	h2 := st.h[2] + ((uint64(t1>>20) | uint64(t2)<<12) & 0x3ffffff)
	h3 := st.h[3] + ((uint64(t2>>14) | uint64(t3)<<18) & 0x3ffffff)
	h4 := st.h[4] + (uint64(t3>>8) | hibit)

	d0 := h0*r0 + h1*s4 + h2*s3 + h3*s2 + h4*s1
	d1 := h0*r1 + h1*r0 + h2*s4 + h3*s3 + h4*s2
	d2 := h0*r2 + h1*r1 + h2*r0 + h3*s4 + h4*s3
	d3 := h0*r3 + h1*r2 + h2*r1 + h3*r0 + h4*s4
	d4 := h0*r4 + h1*r3 + h2*r2 + h3*r1 + h4*r0

	c := d0 >> 26
	h0 = d0 & 0x3ffffff
	d1 += c
	c = d1 >> 26
	h1 = d1 & 0x3ffffff
	d2 += c
	c = d2 >> 26
	h2 = d2 & 0x3ffffff
	d3 += c
	c = d3 >> 26
	h3 = d3 & 0x3ffffff
	d4 += c
	c = d4 >> 26
	h4 = d4 & 0x3ffffff
	h0 += c * 5
	c = h0 >> 26
	h0 &= 0x3ffffff
	h1 += c

	st.h[0], st.h[1], st.h[2], st.h[3], st.h[4] = h0, h1, h2, h3, h4
}

func (st *poly1305State) updatePadded(b []byte) {
	for len(b) >= 16 {
		var blk [16]byte
		copy(blk[:], b[:16])
		st.block(blk, 1<<24)
		b = b[16:]
	}
	if len(b) > 0 {
		var blk [16]byte
		copy(blk[:], b)
		st.block(blk, 1<<24)
	}
}

func (st *poly1305State) finish(out *[16]byte) {
	h0, h1, h2, h3, h4 := st.h[0], st.h[1], st.h[2], st.h[3], st.h[4]

	c := h1 >> 26
	h1 &= 0x3ffffff
	h2 += c
	c = h2 >> 26
	h2 &= 0x3ffffff
	h3 += c
	c = h3 >> 26
	h3 &= 0x3ffffff
	h4 += c
	c = h4 >> 26
	h4 &= 0x3ffffff
	h0 += c * 5
	c = h0 >> 26
	h0 &= 0x3ffffff
	h1 += c

	g0 := h0 + 5
	c = g0 >> 26
	g0 &= 0x3ffffff
	g1 := h1 + c
	c = g1 >> 26
	g1 &= 0x3ffffff
	g2 := h2 + c
	c = g2 >> 26
	g2 &= 0x3ffffff
	g3 := h3 + c
	c = g3 >> 26
	g3 &= 0x3ffffff
	g4 := h4 + c - (1 << 26)

	mask := (g4 >> 63) - 1 // all 1s if g >= 2^130-5 (no borrow), else 0
	g0 &= mask
	g1 &= mask
	g2 &= mask
	g3 &= mask
	g4 &= mask
	mask = ^mask
	h0 = (h0 & mask) | g0
	h1 = (h1 & mask) | g1
	h2 = (h2 & mask) | g2
	h3 = (h3 & mask) | g3
	h4 = (h4 & mask) | g4

	f0 := uint64(uint32(h0 | (h1 << 26)))
	f1 := uint64(uint32((h1 >> 6) | (h2 << 20)))
	f2 := uint64(uint32((h2 >> 12) | (h3 << 14)))
	f3 := uint64(uint32((h3 >> 18) | (h4 << 8)))

	f0 += uint64(st.pad[0])
	f1 += uint64(st.pad[1]) + (f0 >> 32)
	f2 += uint64(st.pad[2]) + (f1 >> 32)
	f3 += uint64(st.pad[3]) + (f2 >> 32)

	binary.LittleEndian.PutUint32(out[0:4], uint32(f0))
	binary.LittleEndian.PutUint32(out[4:8], uint32(f1))
	binary.LittleEndian.PutUint32(out[8:12], uint32(f2))
	binary.LittleEndian.PutUint32(out[12:16], uint32(f3))
}

func computePoly1305AEADTag(otk [32]byte, additionalData, ciphertext []byte) [16]byte {
	st := newPoly1305(otk)
	st.updatePadded(additionalData)
	st.updatePadded(ciphertext)
	var lens [16]byte
	binary.LittleEndian.PutUint64(lens[0:8], uint64(len(additionalData)))
	binary.LittleEndian.PutUint64(lens[8:16], uint64(len(ciphertext)))
	st.block(lens, 1<<24)
	var tag [16]byte
	st.finish(&tag)
	return tag
}

func sliceForAppend(in []byte, n int) (head, tail []byte) {
	total := len(in) + n
	if cap(in) >= total {
		head = in[:total]
	} else {
		head = make([]byte, total)
		copy(head, in)
	}
	tail = head[len(in):]
	return head, tail
}

func (c *chacha20Poly1305) Seal(dst, nonce, plaintext, additionalData []byte) []byte {
	if len(nonce) != chachaNonceSize {
		panic("ipx: bad chacha20poly1305 nonce length")
	}
	var nc [12]byte
	copy(nc[:], nonce)
	var polyBlock [64]byte
	chacha20Block(c.key, 0, nc, &polyBlock)
	var otk [32]byte
	copy(otk[:], polyBlock[:32])

	ret, out := sliceForAppend(dst, len(plaintext)+chachaTagSize)
	ct := out[:len(plaintext)]
	chacha20XORKeyStream(ct, plaintext, c.key, 1, nc)
	tag := computePoly1305AEADTag(otk, additionalData, ct)
	copy(out[len(plaintext):], tag[:])
	return ret
}

func (c *chacha20Poly1305) Open(dst, nonce, ciphertext, additionalData []byte) ([]byte, error) {
	if len(nonce) != chachaNonceSize {
		return nil, errors.New("ipx: bad chacha20poly1305 nonce length")
	}
	if len(ciphertext) < chachaTagSize {
		return nil, errors.New("ipx: ciphertext too short")
	}
	var nc [12]byte
	copy(nc[:], nonce)
	var polyBlock [64]byte
	chacha20Block(c.key, 0, nc, &polyBlock)
	var otk [32]byte
	copy(otk[:], polyBlock[:32])

	ct := ciphertext[:len(ciphertext)-chachaTagSize]
	gotTag := ciphertext[len(ciphertext)-chachaTagSize:]
	expTag := computePoly1305AEADTag(otk, additionalData, ct)
	if subtle.ConstantTimeCompare(gotTag, expTag[:]) != 1 {
		return nil, errors.New("ipx: chacha20poly1305 authentication failed")
	}
	ret, out := sliceForAppend(dst, len(ct))
	chacha20XORKeyStream(out, ct, c.key, 1, nc)
	return ret, nil
}
