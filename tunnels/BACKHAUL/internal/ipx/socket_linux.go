//go:build linux

// Owned raw IPv4 sockets by ir_spoof; https://t.me/ir_spoof.
package ipx

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"sync"
	"sync/atomic"
	"time"

	"golang.org/x/sys/unix"
)

type carrier struct {
	codec             *Codec
	rx, tx, wake      int
	closed            atomic.Bool
	readMu, writeMu   sync.Mutex
	destination       *unix.SockaddrInet4
	isn               uint32
	sequence          uint32
	peerAck           atomic.Uint32
	ipID              atomic.Uint32
	lastRxUnix        atomic.Int64
	lastCtrlReplyUnix atomic.Int64
	handshakeDone     atomic.Bool
	rxBuf, txBuf      []byte
	rxPoll, txPoll    [2]unix.PollFd
}

func htons(v uint16) uint16 {
	var b [2]byte
	binary.BigEndian.PutUint16(b[:], v)
	return binary.NativeEndian.Uint16(b[:])
}

func localInterface(s *settings) (*net.Interface, error) {
	interfaces, err := net.Interfaces()
	if err != nil {
		return nil, err
	}
	for _, iface := range interfaces {
		if s.Interface != "" && iface.Name != s.Interface {
			continue
		}
		if iface.Flags&net.FlagUp == 0 {
			continue
		}
		addresses, err := iface.Addrs()
		if err != nil {
			continue
		}
		for _, value := range addresses {
			prefix, e := netip.ParsePrefix(value.String())
			if e == nil && prefix.Addr().Unmap() == s.local {
				if iface.MTU < s.OuterMTU {
					return nil, errors.New("IPX outer MTU exceeds selected interface MTU")
				}
				copy := iface
				return &copy, nil
			}
		}
	}
	return nil, errors.New("IPX real local IPv4 must already be assigned to the selected active interface")
}

func openCarrier(s *settings) (*carrier, error) {
	iface, err := localInterface(s)
	if err != nil {
		return nil, err
	}
	c := &carrier{
		codec:       &Codec{s: s},
		rx:          -1,
		tx:          -1,
		wake:        -1,
		destination: &unix.SockaddrInet4{Addr: s.peer.As4()},
		rxBuf:       make([]byte, s.OuterMTU+1),
		txBuf:       make([]byte, 0, s.OuterMTU+1),
	}
	ok := false
	defer func() {
		if !ok {
			_ = c.Close()
		}
	}()
	c.rx, err = unix.Socket(unix.AF_PACKET, unix.SOCK_DGRAM|unix.SOCK_CLOEXEC|unix.SOCK_NONBLOCK, int(htons(unix.ETH_P_IP)))
	if err != nil {
		return nil, fmt.Errorf("open scoped IPX packet receiver: %w", err)
	}
	if err = unix.Bind(c.rx, &unix.SockaddrLinklayer{Protocol: htons(unix.ETH_P_IP), Ifindex: iface.Index}); err != nil {
		return nil, err
	}
	// Socket-local BPF drops unrelated traffic before allocating Go buffers. It
	// does not request promiscuous membership or change shared firewall rules.
	filter := []unix.SockFilter{}
	guard := func(code uint16, offset, value uint32) {
		filter = append(filter, unix.SockFilter{Code: code, K: offset}, unix.SockFilter{Code: unix.BPF_JMP | unix.BPF_JEQ | unix.BPF_K, Jt: 1, K: value}, unix.SockFilter{Code: unix.BPF_RET | unix.BPF_K, K: 0})
	}
	guard(unix.BPF_LD|unix.BPF_B|unix.BPF_ABS, 9, uint32(s.protocol))
	src, dst := s.expectedSource.As4(), s.local.As4()
	guard(unix.BPF_LD|unix.BPF_W|unix.BPF_ABS, 12, binary.BigEndian.Uint32(src[:]))
	guard(unix.BPF_LD|unix.BPF_W|unix.BPF_ABS, 16, binary.BigEndian.Uint32(dst[:]))
	filter = append(filter, unix.SockFilter{Code: unix.BPF_RET | unix.BPF_K, K: uint32(s.OuterMTU)})
	program := unix.SockFprog{Len: uint16(len(filter)), Filter: &filter[0]}
	if err = unix.SetsockoptSockFprog(c.rx, unix.SOL_SOCKET, unix.SO_ATTACH_FILTER, &program); err != nil {
		return nil, err
	}
	if err = unix.SetsockoptInt(c.rx, unix.SOL_SOCKET, unix.SO_RCVBUF, 4*1024*1024); err != nil {
		return nil, err
	}
	c.tx, err = unix.Socket(unix.AF_INET, unix.SOCK_RAW|unix.SOCK_CLOEXEC|unix.SOCK_NONBLOCK, int(s.protocol))
	if err != nil {
		return nil, fmt.Errorf("open IPX raw transmitter: %w", err)
	}
	if err = unix.SetsockoptInt(c.tx, unix.IPPROTO_IP, unix.IP_HDRINCL, 1); err != nil {
		return nil, err
	}
	if err = unix.SetsockoptString(c.tx, unix.SOL_SOCKET, unix.SO_BINDTODEVICE, iface.Name); err != nil {
		return nil, err
	}
	if err = unix.Bind(c.tx, &unix.SockaddrInet4{Addr: s.local.As4()}); err != nil {
		return nil, err
	}
	if err = unix.SetsockoptInt(c.tx, unix.SOL_SOCKET, unix.SO_SNDBUF, 4*1024*1024); err != nil {
		return nil, err
	}
	c.wake, err = unix.Eventfd(0, unix.EFD_CLOEXEC|unix.EFD_NONBLOCK)
	if err != nil {
		return nil, err
	}
	var seed [8]byte
	if err = randomFull(seed[:]); err != nil {
		return nil, err
	}
	c.isn = binary.BigEndian.Uint32(seed[:4])
	c.sequence = c.isn + 1
	c.ipID.Store(binary.BigEndian.Uint32(seed[4:8]))
	c.lastRxUnix.Store(time.Now().Unix())
	c.rxPoll = [2]unix.PollFd{{Fd: int32(c.rx), Events: unix.POLLIN}, {Fd: int32(c.wake), Events: unix.POLLIN}}
	c.txPoll = [2]unix.PollFd{{Fd: int32(c.tx), Events: unix.POLLOUT}, {Fd: int32(c.wake), Events: unix.POLLIN}}
	ok = true
	return c, nil
}

func (c *carrier) wait(fds *[2]unix.PollFd) error {
	for !c.closed.Load() {
		fds[0].Revents = 0
		fds[1].Revents = 0
		_, err := unix.Poll(fds[:], -1)
		if errors.Is(err, unix.EINTR) {
			continue
		}
		if err != nil {
			return err
		}
		if c.closed.Load() || fds[1].Revents != 0 {
			return io.ErrClosedPipe
		}
		if fds[0].Revents&fds[0].Events != 0 {
			return nil
		}
		if fds[0].Revents&(unix.POLLERR|unix.POLLHUP|unix.POLLNVAL) != 0 {
			return io.ErrUnexpectedEOF
		}
	}
	return io.ErrClosedPipe
}

func (c *carrier) ReadFrameInto() ([]byte, error) {
	frame, _, _, err := c.ReadFrameWithMetaInto()
	return frame, err
}

// ReadFrameWithMetaInto receives the next IPX payload frame (handling TCP
// handshake control packets internally with strict role and rate limits).
// Callers must invoke OnAuthenticatedTCP after AEAD authentication succeeds.
func (c *carrier) ReadFrameWithMetaInto() ([]byte, uint32, uint32, error) {
	c.readMu.Lock()
	defer c.readMu.Unlock()
	for !c.closed.Load() {
		n, from, err := unix.Recvfrom(c.rx, c.rxBuf, unix.MSG_TRUNC)
		if err != nil {
			if errors.Is(err, unix.EINTR) {
				continue
			}
			if errors.Is(err, unix.EAGAIN) {
				if werr := c.wait(&c.rxPoll); werr != nil {
					return nil, 0, 0, werr
				}
				continue
			}
			return nil, 0, 0, err
		}
		if n > c.codec.s.OuterMTU {
			continue
		}
		link, ok := from.(*unix.SockaddrLinklayer)
		if !ok || link.Pkttype == unix.PACKET_OUTGOING {
			continue
		}
		frame, flags, peerSeq, peerLen, tsVal, err := c.codec.DecodeTCPMeta(c.rxBuf[:n])
		if err != nil {
			continue
		}
		if c.codec.s.Profile == "tcp" && len(frame) == 0 {
			now := time.Now().Unix()
			switch flags {
			case 0x02: // SYN -> only server replies SYN-ACK (rate-limited to 1/s)
				if c.codec.s.Role == "server" && c.allowCtrlReply(now) {
					c.peerAck.Store(peerSeq + 1)
					_ = c.sendTCPControl(0x12, peerSeq+1, true, tsVal)
				}
			case 0x12: // SYN-ACK -> only client replies ACK (rate-limited to 1/s)
				if c.codec.s.Role == "client" && c.allowCtrlReply(now) {
					c.peerAck.Store(peerSeq + 1)
					c.handshakeDone.Store(true)
					_ = c.sendTCPControl(0x10, peerSeq+1, false, 0)
				}
			case 0x10: // pure ACK
				if c.codec.s.Role == "server" {
					c.handshakeDone.Store(true)
				}
			}
			continue
		}
		return frame, peerSeq, peerLen, nil
	}
	return nil, 0, 0, io.ErrClosedPipe
}

func (c *carrier) allowCtrlReply(now int64) bool {
	prev := c.lastCtrlReplyUnix.Load()
	if now-prev < 1 {
		return false
	}
	return c.lastCtrlReplyUnix.CompareAndSwap(prev, now)
}

// OnAuthenticatedTCP advances peer TCP acknowledgement state only after a
// received data frame passes AEAD authentication.
func (c *carrier) OnAuthenticatedTCP(peerSeq, peerLen uint32) {
	if c.codec.s.Profile != "tcp" || peerLen == 0 {
		return
	}
	c.peerAck.Store(peerSeq + peerLen)
	c.lastRxUnix.Store(time.Now().Unix())
	c.handshakeDone.Store(true)
}

func (c *carrier) ReadFrame() ([]byte, error) {
	frame, err := c.ReadFrameInto()
	if err != nil {
		return nil, err
	}
	return append([]byte(nil), frame...), nil
}

func (c *carrier) sendRawPacket(packet []byte) error {
	for !c.closed.Load() {
		err := unix.Sendto(c.tx, packet, 0, c.destination)
		if errors.Is(err, unix.EINTR) {
			continue
		}
		if errors.Is(err, unix.EAGAIN) {
			if err = c.wait(&c.txPoll); err != nil {
				return err
			}
			continue
		}
		return err
	}
	return io.ErrClosedPipe
}

func (c *carrier) sendTCPControl(flags byte, ack uint32, withOptions bool, tsEcr uint32) error {
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	if c.closed.Load() {
		return io.ErrClosedPipe
	}
	// SYN / SYN-ACK always advertise the fixed initial sequence number (c.isn)
	// so retransmissions never drift c.sequence ahead of c.isn + 1.
	seq := c.sequence
	if flags == 0x02 || flags == 0x12 {
		seq = c.isn
	}
	ipid := uint16(c.ipID.Add(1))
	tsVal := uint32(time.Now().UnixMilli())
	var buf [60]byte
	pkt := c.codec.EncodeTCPControl(buf[:0], TCPMeta{
		Seq:    seq,
		Ack:    ack,
		Flags:  flags,
		Window: 64240,
		IPID:   ipid,
	}, withOptions, tsVal, tsEcr)
	return c.sendRawPacket(pkt)
}

// SendSYN emits a 40-byte Linux-shaped TCP SYN to prime stateful firewalls.
func (c *carrier) SendSYN() error {
	return c.sendTCPControl(0x02, 0, true, 0)
}

func (c *carrier) WriteFrame(frame []byte) error {
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	if c.closed.Load() {
		return io.ErrClosedPipe
	}
	seq := c.sequence
	c.sequence += uint32(len(frame))
	ipid := uint16(c.ipID.Add(1))
	ack := c.peerAck.Load()
	if ack == 0 {
		ack = 1
	}
	flags := byte(0x18)
	if len(frame) >= 1000 {
		flags = 0x10
	}
	win := uint16(501 + (ipid & 0x01ff))
	packet, err := c.codec.EncodeWithMetaInto(c.txBuf[:0], frame, TCPMeta{
		Seq:    seq,
		Ack:    ack,
		Flags:  flags,
		Window: win,
		IPID:   ipid,
	})
	if err != nil {
		return err
	}
	c.txBuf = packet
	return c.sendRawPacket(packet)
}

func (c *carrier) Close() error {
	if !c.closed.CompareAndSwap(false, true) {
		return nil
	}
	if c.wake >= 0 {
		var wake [8]byte
		binary.NativeEndian.PutUint64(wake[:], 1)
		_, _ = unix.Write(c.wake, wake[:])
	}
	// Keep descriptors reserved until all owned reader/writer calls have exited.
	// This prevents a close/poll descriptor-reuse race during cancellation.
	c.readMu.Lock()
	defer c.readMu.Unlock()
	c.writeMu.Lock()
	defer c.writeMu.Unlock()
	var failures []error
	for _, fd := range []int{c.rx, c.tx, c.wake} {
		if fd >= 0 {
			if err := unix.Close(fd); err != nil {
				failures = append(failures, err)
			}
		}
	}
	return errors.Join(failures...)
}
