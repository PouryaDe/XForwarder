//go:build !linux

package tun

import "errors"

type Device struct{}

func Open(name, localCIDR, remoteAddr string, mtu, queues int, routes []string) (*Device, error) {
	return nil, errors.New("TUN device requires Linux")
}

func (d *Device) Name() string                               { return "" }
func (d *Device) NumQueues() int                             { return 0 }
func (d *Device) ReadQueue(idx int, buf []byte) (int, error) { return 0, errors.New("unsupported OS") }
func (d *Device) Write(pkt []byte) (int, error)              { return 0, errors.New("unsupported OS") }
func (d *Device) Close() error                               { return nil }
