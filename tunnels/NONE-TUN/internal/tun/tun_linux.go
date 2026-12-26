//go:build linux

package tun

import (
	"errors"
	"fmt"
	"net/netip"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"unsafe"
)

const (
	tunSetIff     = 0x400454ca
	iffTun        = 0x0001
	iffNoPi       = 0x1000
	iffMultiQueue = 0x0100
)

type Device struct {
	name   string
	queues []int
	mu     sync.Mutex
	closed bool
}

type ifreq struct {
	name  [16]byte
	flags uint16
	pad   [22]byte
}

// Open creates a multi-queue Linux TUN interface (falling back to single-queue
// if IFF_MULTI_QUEUE is unavailable), assigns IP/MTU/routes, and brings it UP.
func Open(name, localCIDR, remoteAddr string, mtu, queues int, routes []string) (*Device, error) {
	if queues < 1 {
		queues = 1
	}
	flags := uint16(iffTun | iffNoPi | iffMultiQueue)
	fds := make([]int, 0, queues)
	cleanup := func() {
		for _, fd := range fds {
			_ = syscall.Close(fd)
		}
	}

	openOne := func(fl uint16) (int, string, error) {
		fd, err := syscall.Open("/dev/net/tun", syscall.O_RDWR|syscall.O_CLOEXEC, 0)
		if err != nil {
			return -1, "", fmt.Errorf("open /dev/net/tun: %w", err)
		}
		var req ifreq
		copy(req.name[:], name)
		req.flags = fl
		_, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), uintptr(tunSetIff), uintptr(unsafe.Pointer(&req)))
		if errno != 0 {
			_ = syscall.Close(fd)
			return -1, "", errno
		}
		actual := strings.TrimRight(string(req.name[:]), "\x00")
		return fd, actual, nil
	}

	fd0, actualName, err := openOne(flags)
	if err != nil && queues > 1 {
		flags = uint16(iffTun | iffNoPi)
		queues = 1
		fd0, actualName, err = openOne(flags)
	}
	if err != nil {
		return nil, err
	}
	fds = append(fds, fd0)

	for i := 1; i < queues; i++ {
		fdi, _, err := openOne(flags)
		if err != nil {
			break
		}
		fds = append(fds, fdi)
	}

	if err := configureInterface(actualName, localCIDR, remoteAddr, mtu, routes); err != nil {
		cleanup()
		return nil, err
	}

	return &Device{name: actualName, queues: fds}, nil
}

func runIP(args ...string) error {
	cmd := exec.Command("ip", args...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return fmt.Errorf("ip %s: %w (%s)", strings.Join(args, " "), err, strings.TrimSpace(string(out)))
	}
	return nil
}

func configureInterface(name, localCIDR, remoteAddr string, mtu int, routes []string) error {
	if err := runIP("link", "set", "dev", name, "mtu", strconv.Itoa(mtu), "txqueuelen", "1000", "up"); err != nil {
		return err
	}
	if err := runIP("addr", "replace", localCIDR, "dev", name); err != nil {
		return err
	}
	peerStr := strings.TrimSpace(remoteAddr)
	if pfx, err := netip.ParsePrefix(peerStr); err == nil {
		peerStr = pfx.Addr().String()
	}
	if addr, err := netip.ParseAddr(peerStr); err == nil && addr.Is4() {
		_ = runIP("route", "replace", addr.String()+"/32", "dev", name)
	}
	for _, r := range routes {
		if pfx, err := netip.ParsePrefix(strings.TrimSpace(r)); err == nil {
			_ = runIP("route", "replace", pfx.String(), "dev", name)
		}
	}
	return nil
}

func (d *Device) Name() string   { return d.name }
func (d *Device) NumQueues() int { return len(d.queues) }

func (d *Device) ReadQueue(idx int, buf []byte) (int, error) {
	if idx < 0 || idx >= len(d.queues) {
		return 0, errors.New("tun: invalid queue index")
	}
	fd := d.queues[idx]
	for {
		n, err := syscall.Read(fd, buf)
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		return n, err
	}
}

func (d *Device) Write(pkt []byte) (int, error) {
	if len(d.queues) == 0 {
		return 0, syscall.EBADF
	}
	fd := d.queues[0]
	for {
		n, err := syscall.Write(fd, pkt)
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		return n, err
	}
}

func (d *Device) Close() error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.closed {
		return nil
	}
	d.closed = true
	for _, fd := range d.queues {
		_ = syscall.Close(fd)
	}
	return nil
}
