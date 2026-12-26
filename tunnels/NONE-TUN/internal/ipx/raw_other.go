//go:build !linux

package ipx

import "errors"

type Carrier struct{}

func OpenCarrier(codec *Codec, ifaceName string, rcvBuf, sndBuf int, tpacketProfile string) (*Carrier, error) {
	return nil, errors.New("raw IPX sockets require Linux")
}

func (c *Carrier) UsingTPacket() bool       { return false }
func (c *Carrier) TPacketSpec() TPacketSpec { return TPacketSpec{} }
func (c *Carrier) Interface() string        { return "" }
func (c *Carrier) WriteInner(inner, scratch []byte) ([]byte, error) {
	return scratch, errors.New("unsupported OS")
}
func (c *Carrier) WriteBatch(_ [][]byte) (int, error)   { return 0, errors.New("unsupported OS") }
func (c *Carrier) ReadLoop(fn func([]byte) error) error { return errors.New("unsupported OS") }
func (c *Carrier) Close() error                         { return nil }
