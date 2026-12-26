//go:build linux

package ipx

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/netip"
	"sync"
	"sync/atomic"
	"syscall"
	"unsafe"
)

const (
	solPacket      = 263
	packetRxRing   = 5
	packetVersion  = 10
	tpacketV2      = 1
	tpacketV3      = 2
	tpStatusKernel = 0
	tpStatusUser   = 1
	pktOutgoing    = 4
	efdCloexec     = 02000000
	efdNonblock    = 04000
)

type tpacketReq struct {
	blockSize uint32
	blockNr   uint32
	frameSize uint32
	frameNr   uint32
}

type tpacketReq3 struct {
	blockSize      uint32
	blockNr        uint32
	frameSize      uint32
	frameNr        uint32
	retireBlkTov   uint32
	sizeofPriv     uint32
	featureReqWord uint32
}

type Carrier struct {
	codec      *Codec
	ifaceName  string
	rxFD       int
	txFD       int
	wakeFD     int
	dstAddr    syscall.SockaddrInet4
	rawDstAddr [16]byte
	ring       []byte
	ringSpec   TPacketSpec
	blockSize  int
	blockCount int
	frameSize  int
	frameCount int
	cursorIdx  int
	useRing    bool
	rxBuf      []byte
	closed     atomic.Bool
	rxMu       sync.Mutex
	txMu       sync.Mutex

	batchPkts [][]byte
	batchIov  []syscall.Iovec
	batchMsgs []rawMmsghdr
}

func htons(v uint16) uint16 {
	var b [2]byte
	binary.BigEndian.PutUint16(b[:], v)
	return *(*uint16)(unsafe.Pointer(&b[0]))
}

func resolveInterface(ifaceName string, listenIP netip.Addr, outerMTU int) (*net.Interface, error) {
	ifaces, err := net.Interfaces()
	if err != nil {
		return nil, err
	}
	for _, ifc := range ifaces {
		if ifaceName != "" && ifc.Name != ifaceName {
			continue
		}
		if ifc.Flags&net.FlagUp == 0 {
			continue
		}
		addrs, err := ifc.Addrs()
		if err != nil {
			continue
		}
		for _, a := range addrs {
			pfx, perr := netip.ParsePrefix(a.String())
			if perr == nil && pfx.Addr().Unmap() == listenIP {
				if ifc.MTU < outerMTU {
					return nil, fmt.Errorf("interface %s MTU (%d) < outer_mtu (%d)", ifc.Name, ifc.MTU, outerMTU)
				}
				cp := ifc
				return &cp, nil
			}
		}
	}
	return nil, fmt.Errorf("listen_ip %s is not assigned to any active matching interface", listenIP.String())
}

func eventfd() (int, error) {
	fd, _, errno := syscall.Syscall(syscall.SYS_EVENTFD2, 0, efdCloexec|efdNonblock, 0)
	if errno != 0 {
		return -1, errno
	}
	return int(fd), nil
}

// OpenCarrier initializes the AF_INET/IPPROTO_RAW TX socket and AF_PACKET RX socket
// with a kernel BPF filter and TPACKET_V2/V3 ring buffer (with Recvfrom fallback).
func OpenCarrier(codec *Codec, ifaceName string, rcvBuf, sndBuf int, tpacketProfile string) (*Carrier, error) {
	ifc, err := resolveInterface(ifaceName, codec.ListenIP(), codec.OuterMTU())
	if err != nil {
		return nil, err
	}
	if rcvBuf <= 0 {
		rcvBuf = 4 * 1024 * 1024
	}
	if sndBuf <= 0 {
		sndBuf = 4 * 1024 * 1024
	}

	c := &Carrier{
		codec:     codec,
		ifaceName: ifc.Name,
		rxFD:      -1,
		txFD:      -1,
		wakeFD:    -1,
		dstAddr:   syscall.SockaddrInet4{Addr: codec.DstIP().As4()},
		rxBuf:     make([]byte, codec.OuterMTU()+64),
	}
	binary.LittleEndian.PutUint16(c.rawDstAddr[0:2], uint16(syscall.AF_INET))
	dstA := codec.DstIP().As4()
	copy(c.rawDstAddr[4:8], dstA[:])

	ok := false
	defer func() {
		if !ok {
			_ = c.Close()
		}
	}()

	// 1. AF_PACKET SOCK_DGRAM RX socket bound to WAN interface
	c.rxFD, err = syscall.Socket(syscall.AF_PACKET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC|syscall.SOCK_NONBLOCK, int(htons(syscall.ETH_P_IP)))
	if err != nil {
		return nil, fmt.Errorf("open AF_PACKET rx socket: %w", err)
	}
	if err = syscall.Bind(c.rxFD, &syscall.SockaddrLinklayer{
		Protocol: htons(syscall.ETH_P_IP),
		Ifindex:  ifc.Index,
	}); err != nil {
		return nil, fmt.Errorf("bind AF_PACKET rx socket: %w", err)
	}

	// Attach socket-local BPF filter: ip.proto == proto && ip.src == expected_src && ip.dst == listen_ip
	expSrc := codec.ExpectedSrc().As4()
	locIP := codec.ListenIP().As4()
	bpf := []syscall.SockFilter{
		{Code: syscall.BPF_LD | syscall.BPF_B | syscall.BPF_ABS, K: 9},
		{Code: syscall.BPF_JMP | syscall.BPF_JEQ | syscall.BPF_K, Jt: 1, Jf: 0, K: uint32(codec.Protocol())},
		{Code: syscall.BPF_RET | syscall.BPF_K, K: 0},
		{Code: syscall.BPF_LD | syscall.BPF_W | syscall.BPF_ABS, K: 12},
		{Code: syscall.BPF_JMP | syscall.BPF_JEQ | syscall.BPF_K, Jt: 1, Jf: 0, K: binary.BigEndian.Uint32(expSrc[:])},
		{Code: syscall.BPF_RET | syscall.BPF_K, K: 0},
		{Code: syscall.BPF_LD | syscall.BPF_W | syscall.BPF_ABS, K: 16},
		{Code: syscall.BPF_JMP | syscall.BPF_JEQ | syscall.BPF_K, Jt: 1, Jf: 0, K: binary.BigEndian.Uint32(locIP[:])},
		{Code: syscall.BPF_RET | syscall.BPF_K, K: 0},
		{Code: syscall.BPF_RET | syscall.BPF_K, K: uint32(codec.OuterMTU() + 64)},
	}
	prog := syscall.SockFprog{Len: uint16(len(bpf)), Filter: &bpf[0]}
	_, _, errno := syscall.Syscall6(
		syscall.SYS_SETSOCKOPT,
		uintptr(c.rxFD),
		uintptr(syscall.SOL_SOCKET),
		uintptr(syscall.SO_ATTACH_FILTER),
		uintptr(unsafe.Pointer(&prog)),
		uintptr(unsafe.Sizeof(prog)),
		0,
	)
	if errno != 0 {
		return nil, fmt.Errorf("attach BPF filter: %w", errno)
	}
	_ = syscall.SetsockoptInt(c.rxFD, syscall.SOL_SOCKET, syscall.SO_RCVBUF, rcvBuf)

	// Try TPACKET mmap ring buffer using requested preset with graceful ENOMEM step-down.
	c.initTPacket(ResolveTPacketProfile(tpacketProfile))

	// 2. AF_INET SOCK_RAW IPPROTO_RAW TX socket with IP_HDRINCL
	c.txFD, err = syscall.Socket(syscall.AF_INET, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC|syscall.SOCK_NONBLOCK, syscall.IPPROTO_RAW)
	if err != nil {
		return nil, fmt.Errorf("open IPPROTO_RAW tx socket: %w", err)
	}
	if err = syscall.SetsockoptInt(c.txFD, syscall.IPPROTO_IP, syscall.IP_HDRINCL, 1); err != nil {
		return nil, fmt.Errorf("set IP_HDRINCL: %w", err)
	}
	if err = syscall.BindToDevice(c.txFD, ifc.Name); err != nil {
		return nil, fmt.Errorf("bind tx socket to %s: %w", ifc.Name, err)
	}
	if err = syscall.Bind(c.txFD, &syscall.SockaddrInet4{Addr: codec.ListenIP().As4()}); err != nil {
		return nil, fmt.Errorf("bind tx socket to %s: %w", codec.ListenIP(), err)
	}
	_ = syscall.SetsockoptInt(c.txFD, syscall.SOL_SOCKET, syscall.SO_SNDBUF, sndBuf)

	c.wakeFD, err = eventfd()
	if err != nil {
		return nil, fmt.Errorf("open wake eventfd: %w", err)
	}
	ok = true
	return c, nil
}

func (c *Carrier) tryTPacketSpec(spec TPacketSpec) bool {
	rb := spec.RingBytes64()
	if rb == 0 || rb > uint64(math.MaxInt) {
		return false
	}
	verConst := tpacketV2
	if spec.Version == 3 {
		verConst = tpacketV3
	}
	if err := syscall.SetsockoptInt(c.rxFD, solPacket, packetVersion, verConst); err != nil {
		return false
	}

	teardownRing := func() {
		if spec.Version == 3 {
			var z tpacketReq3
			_, _, _ = syscall.Syscall6(
				syscall.SYS_SETSOCKOPT,
				uintptr(c.rxFD),
				uintptr(solPacket),
				uintptr(packetRxRing),
				uintptr(unsafe.Pointer(&z)),
				uintptr(unsafe.Sizeof(z)),
				0,
			)
		} else {
			var z tpacketReq
			_, _, _ = syscall.Syscall6(
				syscall.SYS_SETSOCKOPT,
				uintptr(c.rxFD),
				uintptr(solPacket),
				uintptr(packetRxRing),
				uintptr(unsafe.Pointer(&z)),
				uintptr(unsafe.Sizeof(z)),
				0,
			)
		}
	}

	frameNr := (spec.BlockSize / spec.FrameSize) * spec.BlockNr
	var errno syscall.Errno
	if spec.Version == 3 {
		req := tpacketReq3{
			blockSize:    spec.BlockSize,
			blockNr:      spec.BlockNr,
			frameSize:    spec.FrameSize,
			frameNr:      frameNr,
			retireBlkTov: spec.RetireMs,
		}
		_, _, errno = syscall.Syscall6(
			syscall.SYS_SETSOCKOPT,
			uintptr(c.rxFD),
			uintptr(solPacket),
			uintptr(packetRxRing),
			uintptr(unsafe.Pointer(&req)),
			uintptr(unsafe.Sizeof(req)),
			0,
		)
	} else {
		req := tpacketReq{
			blockSize: spec.BlockSize,
			blockNr:   spec.BlockNr,
			frameSize: spec.FrameSize,
			frameNr:   frameNr,
		}
		_, _, errno = syscall.Syscall6(
			syscall.SYS_SETSOCKOPT,
			uintptr(c.rxFD),
			uintptr(solPacket),
			uintptr(packetRxRing),
			uintptr(unsafe.Pointer(&req)),
			uintptr(unsafe.Sizeof(req)),
			0,
		)
	}
	if errno != 0 {
		return false
	}
	ring, err := syscall.Mmap(c.rxFD, 0, int(rb), syscall.PROT_READ|syscall.PROT_WRITE, syscall.MAP_SHARED)
	if err != nil {
		teardownRing()
		return false
	}
	c.ring = ring
	c.ringSpec = spec
	c.blockSize = int(spec.BlockSize)
	c.blockCount = int(spec.BlockNr)
	c.frameSize = int(spec.FrameSize)
	c.frameCount = int(frameNr)
	c.useRing = true
	return true
}

func (c *Carrier) initTPacket(primary TPacketSpec) {
	for _, spec := range TPacketFallbacks(primary) {
		if c.tryTPacketSpec(spec) {
			return
		}
	}
}

func (c *Carrier) UsingTPacket() bool       { return c.useRing }
func (c *Carrier) TPacketSpec() TPacketSpec { return c.ringSpec }
func (c *Carrier) Interface() string        { return c.ifaceName }

type pollFd struct {
	fd      int32
	events  int16
	revents int16
}

func (c *Carrier) waitFD(fd int, events int16) error {
	const (
		pollin  = 0x0001
		pollerr = 0x0008
		pollhup = 0x0010
	)
	fds := [2]pollFd{
		{fd: int32(fd), events: events},
		{fd: int32(c.wakeFD), events: pollin},
	}
	for !c.closed.Load() {
		fds[0].revents = 0
		fds[1].revents = 0
		_, _, errno := syscall.Syscall6(
			syscall.SYS_PPOLL,
			uintptr(unsafe.Pointer(&fds[0])),
			2,
			0,
			0,
			0,
			0,
		)
		if errno == syscall.EINTR {
			continue
		}
		if errno != 0 {
			return errno
		}
		if c.closed.Load() || fds[1].revents != 0 {
			return io.ErrClosedPipe
		}
		if fds[0].revents&events != 0 {
			return nil
		}
		if fds[0].revents&(pollerr|pollhup) != 0 {
			return io.ErrUnexpectedEOF
		}
	}
	return io.ErrClosedPipe
}

func (c *Carrier) sendtoOne(pkt []byte) error {
	for !c.closed.Load() {
		err := syscall.Sendto(c.txFD, pkt, 0, &c.dstAddr)
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		if errors.Is(err, syscall.EAGAIN) || errors.Is(err, syscall.ENOBUFS) {
			if werr := c.waitFD(c.txFD, 0x0004); werr != nil {
				return werr
			}
			continue
		}
		return err
	}
	return io.ErrClosedPipe
}

// WriteInner encodes an inner IP packet and transmits it via IPPROTO_RAW.
func (c *Carrier) WriteInner(inner, scratch []byte) ([]byte, error) {
	c.txMu.Lock()
	defer c.txMu.Unlock()
	if c.closed.Load() {
		return scratch, io.ErrClosedPipe
	}
	pkt, err := c.codec.EncodeInto(scratch, inner)
	if err != nil {
		return scratch, err
	}
	return pkt, c.sendtoOne(pkt)
}

// WriteBatch encodes a batch of inner IP packets and transmits them in one
// SYS_SENDMMSG kernel call (with clean Sendto fallback if ENOSYS/single-packet).
func (c *Carrier) WriteBatch(inners [][]byte) (int, error) {
	if len(inners) == 0 {
		return 0, nil
	}
	c.txMu.Lock()
	defer c.txMu.Unlock()
	if c.closed.Load() {
		return 0, io.ErrClosedPipe
	}

	if len(c.batchPkts) < len(inners) {
		extra := len(inners) - len(c.batchPkts)
		for i := 0; i < extra; i++ {
			c.batchPkts = append(c.batchPkts, make([]byte, 0, c.codec.OuterMTU()))
		}
		c.batchIov = make([]syscall.Iovec, len(inners))
		c.batchMsgs = make([]rawMmsghdr, len(inners))
	}

	count := 0
	for _, inner := range inners {
		pkt, err := c.codec.EncodeInto(c.batchPkts[count], inner)
		if err != nil {
			continue
		}
		c.batchPkts[count] = pkt
		c.batchIov[count] = syscall.Iovec{
			Base: &pkt[0],
		}
		c.batchIov[count].SetLen(len(pkt))
		c.batchMsgs[count] = rawMmsghdr{
			hdr: syscall.Msghdr{
				Name:    &c.rawDstAddr[0],
				Namelen: uint32(len(c.rawDstAddr)),
				Iov:     &c.batchIov[count],
				Iovlen:  1,
			},
		}
		count++
	}
	if count == 0 {
		return 0, nil
	}

	sent := 0
	for sent < count && !c.closed.Load() {
		n, err := sendmmsgRaw(c.txFD, c.batchMsgs[sent:count])
		if n > 0 {
			sent += n
		}
		if err == nil {
			if n == 0 {
				break
			}
			continue
		}
		if errors.Is(err, syscall.ENOSYS) {
			for i := sent; i < count; i++ {
				if serr := c.sendtoOne(c.batchPkts[i]); serr != nil {
					return sent, serr
				}
				sent++
			}
			return sent, nil
		}
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		if errors.Is(err, syscall.EAGAIN) || errors.Is(err, syscall.ENOBUFS) {
			if werr := c.waitFD(c.txFD, 0x0004); werr != nil {
				return sent, werr
			}
			continue
		}
		return sent, err
	}
	return sent, nil
}

// ReadLoop reads decoded inner IP packets from TPACKET_V2/V3 (or Recvfrom fallback)
// and invokes fn(innerPacket) for each valid packet.
func (c *Carrier) ReadLoop(fn func([]byte) error) error {
	c.rxMu.Lock()
	defer c.rxMu.Unlock()
	if c.closed.Load() {
		return io.ErrClosedPipe
	}
	if c.useRing {
		if c.ringSpec.Version == 2 {
			return c.readRingLoopV2(fn)
		}
		return c.readRingLoopV3(fn)
	}
	return c.readRecvLoop(fn)
}

func (c *Carrier) readRingLoopV2(fn func([]byte) error) error {
	decodeScratch := make([]byte, 0, c.codec.OuterMTU())
	for !c.closed.Load() {
		frameStart := c.cursorIdx * c.frameSize
		frame := c.ring[frameStart : frameStart+c.frameSize]
		statusPtr := (*uint32)(unsafe.Pointer(&frame[0]))
		status := atomic.LoadUint32(statusPtr)
		if status&tpStatusUser == 0 {
			if err := c.waitFD(c.rxFD, 0x0001); err != nil {
				return err
			}
			continue
		}

		snapLen := int(binary.LittleEndian.Uint32(frame[8:12]))
		tpMac := int(binary.LittleEndian.Uint16(frame[12:14]))
		tpNet := int(binary.LittleEndian.Uint16(frame[14:16]))
		l3Off := tpNet
		if l3Off == 0 {
			l3Off = tpMac
		}
		start := l3Off
		end := start + snapLen
		if l3Off > 0 && snapLen >= 20 && end <= len(frame) {
			inner, err := c.codec.DecodeInto(decodeScratch, frame[start:end])
			if err == nil {
				decodeScratch = inner
				if werr := fn(inner); werr != nil {
					atomic.StoreUint32(statusPtr, tpStatusKernel)
					c.cursorIdx = (c.cursorIdx + 1) % c.frameCount
					return werr
				}
			}
		}
		atomic.StoreUint32(statusPtr, tpStatusKernel)
		c.cursorIdx = (c.cursorIdx + 1) % c.frameCount
	}
	return io.ErrClosedPipe
}

func (c *Carrier) readRingLoopV3(fn func([]byte) error) error {
	decodeScratch := make([]byte, 0, c.codec.OuterMTU())
	for !c.closed.Load() {
		blkStart := c.cursorIdx * c.blockSize
		blk := c.ring[blkStart : blkStart+c.blockSize]
		statusPtr := (*uint32)(unsafe.Pointer(&blk[8]))
		status := atomic.LoadUint32(statusPtr)
		if status&tpStatusUser == 0 {
			if err := c.waitFD(c.rxFD, 0x0001); err != nil {
				return err
			}
			continue
		}

		numPkts := int(binary.LittleEndian.Uint32(blk[12:16]))
		pktOff := int(binary.LittleEndian.Uint32(blk[16:20]))
		for i := 0; i < numPkts && pktOff+28 <= len(blk); i++ {
			nextOff := int(binary.LittleEndian.Uint32(blk[pktOff : pktOff+4]))
			snapLen := int(binary.LittleEndian.Uint32(blk[pktOff+12 : pktOff+16]))
			tpMac := int(binary.LittleEndian.Uint16(blk[pktOff+24 : pktOff+26]))
			tpNet := int(binary.LittleEndian.Uint16(blk[pktOff+26 : pktOff+28]))
			l3Off := tpNet
			if l3Off == 0 {
				l3Off = tpMac
			}
			start := pktOff + l3Off
			end := start + snapLen
			if l3Off > 0 && snapLen >= 20 && end <= len(blk) {
				inner, err := c.codec.DecodeInto(decodeScratch, blk[start:end])
				if err == nil {
					decodeScratch = inner
					if werr := fn(inner); werr != nil {
						atomic.StoreUint32(statusPtr, tpStatusKernel)
						c.cursorIdx = (c.cursorIdx + 1) % c.blockCount
						return werr
					}
				}
			}
			if nextOff == 0 {
				break
			}
			pktOff += nextOff
		}
		atomic.StoreUint32(statusPtr, tpStatusKernel)
		c.cursorIdx = (c.cursorIdx + 1) % c.blockCount
	}
	return io.ErrClosedPipe
}

func (c *Carrier) readRecvLoop(fn func([]byte) error) error {
	decodeScratch := make([]byte, 0, c.codec.OuterMTU())
	for !c.closed.Load() {
		n, from, err := syscall.Recvfrom(c.rxFD, c.rxBuf, 0)
		if err != nil {
			if errors.Is(err, syscall.EINTR) {
				continue
			}
			if errors.Is(err, syscall.EAGAIN) {
				if werr := c.waitFD(c.rxFD, 0x0001); werr != nil {
					return werr
				}
				continue
			}
			return err
		}
		if ll, ok := from.(*syscall.SockaddrLinklayer); ok && ll.Pkttype == pktOutgoing {
			continue
		}
		if n < 20 || n > len(c.rxBuf) {
			continue
		}
		inner, derr := c.codec.DecodeInto(decodeScratch, c.rxBuf[:n])
		if derr != nil {
			continue
		}
		decodeScratch = inner
		if werr := fn(inner); werr != nil {
			return werr
		}
	}
	return io.ErrClosedPipe
}

func (c *Carrier) Close() error {
	if !c.closed.CompareAndSwap(false, true) {
		return nil
	}
	if c.wakeFD >= 0 {
		var one [8]byte
		binary.LittleEndian.PutUint64(one[:], 1)
		_, _ = syscall.Write(c.wakeFD, one[:])
	}
	c.txMu.Lock()
	c.rxMu.Lock()
	defer c.rxMu.Unlock()
	defer c.txMu.Unlock()
	if c.ring != nil {
		_ = syscall.Munmap(c.ring)
		c.ring = nil
	}
	for _, fd := range []int{c.rxFD, c.txFD, c.wakeFD} {
		if fd >= 0 {
			_ = syscall.Close(fd)
		}
	}
	c.rxFD, c.txFD, c.wakeFD = -1, -1, -1
	return nil
}
