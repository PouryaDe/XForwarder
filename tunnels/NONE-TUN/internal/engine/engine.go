// Multi-worker TUN <-> Raw IPX forwarding engine with coalesced sendmmsg batching
// and in-tunnel UDP heartbeat.
package engine

import (
	"context"
	"fmt"
	"log"
	"net"
	"net/netip"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"xforwarder.local/none-tun/internal/config"
	"xforwarder.local/none-tun/internal/forwarder"
	"xforwarder.local/none-tun/internal/ipx"
	"xforwarder.local/none-tun/internal/tun"
)

// Run starts the TUN device, raw IPX carrier, multi-queue forwarding workers,
// optional port forwarders, and optional in-tunnel UDP health heartbeat until ctx is cancelled.
func Run(ctx context.Context, cfg config.Config) error {
	raiseFileLimit()
	applyBufferProfile(cfg.Tuning.BufferProfile)
	if cfg.Tuning.AutoTuning {
		applyKernelTuning(cfg.Tuning.TuningProfile)
	}

	workers := cfg.Tuning.Workers
	if workers <= 0 {
		workers = runtime.NumCPU()
		if workers < 1 {
			workers = 1
		}
		if workers > 64 {
			workers = 64
		}
	}

	codec, err := ipx.NewCodec(ipx.CodecOptions{
		Mode:          cfg.IPX.Mode,
		Profile:       cfg.IPX.Profile,
		CustomProto:   cfg.IPX.CustomProto,
		CustomPacket:  cfg.IPX.CustomPacket,
		ICMPType:      cfg.IPX.ICMPType,
		ICMPCode:      cfg.IPX.ICMPCode,
		ListenIP:      cfg.IPX.ListenIP,
		DstIP:         cfg.IPX.DstIP,
		SpoofSrcIP:    cfg.IPX.SpoofSrcIP,
		SpoofDstIP:    cfg.IPX.SpoofDstIP,
		LocalPort:     cfg.IPX.LocalPort,
		PeerPort:      cfg.IPX.PeerPort,
		OuterMTU:      cfg.IPX.OuterMTU,
		Encrypted:     cfg.Security.EnableEncryption,
		PSK:           cfg.Security.PSK,
		Algorithm:     cfg.Security.Algorithm,
		KDFIterations: cfg.Security.KDFIterations,
		KDFSalt:       cfg.Security.KDFSalt,
	})
	if err != nil {
		return err
	}

	carrier, err := ipx.OpenCarrier(codec, cfg.IPX.Interface, cfg.Tuning.RecvBuffer, cfg.Tuning.SendBuffer, cfg.Tuning.TPacketProfile)
	if err != nil {
		return err
	}
	defer carrier.Close()

	spec := carrier.TPacketSpec()
	log.Printf("[INFO] TPACKET Profile: %s (v%d ring=%v size=%dMiB)",
		spec.Name, spec.Version, carrier.UsingTPacket(), spec.RingBytes()/(1024*1024))
	log.Printf("[INFO] Bound send socket to %s on %s", cfg.IPX.ListenIP, carrier.Interface())
	log.Printf("[INFO] BPF filter applied to %s (proto=%s)", codec.ExpectedSrc(), cfg.IPX.Profile)
	if cfg.IPX.SpoofSrcIP != "" || cfg.IPX.SpoofDstIP != "" {
		log.Printf("[INFO] spoofing enabled, srcIP: %s, dstIP: %s, expectedPeerSrc: %s",
			cfg.IPX.SpoofSrcIP, cfg.IPX.DstIP, codec.ExpectedSrc())
	}

	dev, err := tun.Open(cfg.TUN.Name, cfg.TUN.LocalAddr, cfg.TUN.RemoteAddr, cfg.TUN.MTU, workers, cfg.TUN.Routes)
	if err != nil {
		return err
	}
	defer dev.Close()

	stopCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		<-stopCtx.Done()
		_ = carrier.Close()
		_ = dev.Close()
	}()

	batchSize := cfg.Tuning.BatchSize
	if batchSize < 1 {
		batchSize = 64
	}
	batchTimeout := time.Duration(cfg.Tuning.BatchTimeoutMs) * time.Millisecond
	if batchTimeout <= 0 {
		batchTimeout = 2 * time.Millisecond
	}

	log.Printf("[INFO] starting %d TUN queues with channel=%d batch=%d/%v (mtu=%d, enc=%v)",
		dev.NumQueues(), cfg.Tuning.ChannelSize, batchSize, batchTimeout, cfg.TUN.MTU, cfg.Security.EnableEncryption)

	var wg sync.WaitGroup
	errCh := make(chan error, dev.NumQueues()+3)
	txQueue := make(chan []byte, cfg.Tuning.ChannelSize)
	bufPool := sync.Pool{
		New: func() any {
			return make([]byte, cfg.TUN.MTU+64)
		},
	}

	// Single coalesced batch TX sender using SYS_SENDMMSG so parallel TUN readers
	// do not contend on raw-socket mutex per packet.
	wg.Add(1)
	go func() {
		defer wg.Done()
		batch := make([][]byte, 0, batchSize)
		timer := time.NewTimer(batchTimeout)
		timer.Stop()
		defer timer.Stop()

		flush := func() bool {
			if len(batch) == 0 {
				return true
			}
			_, werr := carrier.WriteBatch(batch)
			for i, p := range batch {
				bufPool.Put(p[:cap(p)])
				batch[i] = nil
			}
			batch = batch[:0]
			if werr != nil && stopCtx.Err() == nil && !isTransientNetErr(werr) {
				select {
				case errCh <- werr:
				default:
				}
				cancel()
				return false
			}
			return true
		}

		for {
			select {
			case <-stopCtx.Done():
				return
			case pkt := <-txQueue:
				batch = append(batch, pkt)
				if len(batch) == 1 {
					timer.Reset(batchTimeout)
				}
				for len(batch) < batchSize {
					select {
					case more := <-txQueue:
						batch = append(batch, more)
					default:
						goto checkFull
					}
				}
			checkFull:
				if len(batch) >= batchSize {
					if !timer.Stop() {
						select {
						case <-timer.C:
						default:
						}
					}
					if !flush() {
						return
					}
				}
			case <-timer.C:
				if !flush() {
					return
				}
			}
		}
	}()

	// TUN -> txQueue readers (one reader per TUN multi-queue FD)
	for q := 0; q < dev.NumQueues(); q++ {
		qIdx := q
		wg.Add(1)
		go func() {
			defer wg.Done()
			buf := make([]byte, 65535)
			for stopCtx.Err() == nil {
				n, rerr := dev.ReadQueue(qIdx, buf)
				if rerr != nil {
					if stopCtx.Err() == nil {
						select {
						case errCh <- rerr:
						default:
						}
						cancel()
					}
					return
				}
				if n < 20 || n > cfg.TUN.MTU {
					continue
				}
				pooled := bufPool.Get().([]byte)
				if cap(pooled) < n {
					pooled = make([]byte, n)
				} else {
					pooled = pooled[:n]
				}
				copy(pooled, buf[:n])
				select {
				case txQueue <- pooled:
				case <-stopCtx.Done():
					return
				default:
					// Drop tail under extreme burst so TX queue never deadlocks TUN reads.
					bufPool.Put(pooled[:cap(pooled)])
				}
			}
		}()
	}

	// IPX -> TUN RX loop
	wg.Add(1)
	go func() {
		defer wg.Done()
		rerr := carrier.ReadLoop(func(inner []byte) error {
			if len(inner) > cfg.TUN.MTU {
				return nil
			}
			_, werr := dev.Write(inner)
			if werr != nil && stopCtx.Err() == nil {
				log.Printf("[WARN] tun write error (len=%d): %v", len(inner), werr)
			}
			return nil
		})
		if rerr != nil && stopCtx.Err() == nil {
			select {
			case errCh <- rerr:
			default:
			}
			cancel()
		}
	}()

	// Optional in-tunnel UDP heartbeat
	if cfg.TUN.HealthPort > 0 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			runHealthMonitor(stopCtx, cfg)
		}()
	}

	// Optional [ports] forwarding when ports.mapping is configured
	if len(cfg.Ports.Mapping) > 0 {
		remoteTunIP := strings.TrimSpace(cfg.TUN.RemoteAddr)
		if pfx, perr := netip.ParsePrefix(remoteTunIP); perr == nil {
			remoteTunIP = pfx.Addr().String()
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			if ferr := forwarder.Start(stopCtx, cfg.Ports, remoteTunIP); ferr != nil && stopCtx.Err() == nil {
				select {
				case errCh <- ferr:
				default:
				}
				cancel()
			}
		}()
	}

	<-stopCtx.Done()
	_ = carrier.Close()
	_ = dev.Close()
	wg.Wait()

	select {
	case e := <-errCh:
		return e
	default:
		return nil
	}
}

func isTransientNetErr(err error) bool {
	return err == ipx.ErrMalformed
}

func runHealthMonitor(ctx context.Context, cfg config.Config) {
	localPfx, err := netip.ParsePrefix(cfg.TUN.LocalAddr)
	if err != nil {
		return
	}
	localIP := localPfx.Addr().String()
	remoteStr := strings.TrimSpace(cfg.TUN.RemoteAddr)
	if pfx, perr := netip.ParsePrefix(remoteStr); perr == nil {
		remoteStr = pfx.Addr().String()
	}
	targetAddr := net.JoinHostPort(remoteStr, fmt.Sprintf("%d", cfg.TUN.HealthPort))
	listenAddr := net.JoinHostPort(localIP, fmt.Sprintf("%d", cfg.TUN.HealthPort))

	if cfg.IPX.Mode == "server" {
		pc, err := net.ListenPacket("udp4", listenAddr)
		if err != nil {
			log.Printf("[WARN] health UDP listener failed on %s: %v", listenAddr, err)
			return
		}
		defer pc.Close()
		go func() {
			<-ctx.Done()
			_ = pc.Close()
		}()
		log.Printf("[INFO] Health service listening on %s/udp", listenAddr)
		buf := make([]byte, 256)
		var connected atomic.Bool
		for ctx.Err() == nil {
			n, peer, rerr := pc.ReadFrom(buf)
			if rerr != nil {
				return
			}
			if n > 0 {
				if connected.CompareAndSwap(false, true) {
					log.Printf("[INFO] Connected remote=%s", peer.String())
				}
				// Reply with matching protocol wire heartbeat (binary 0x01->0x25 or text ping->pong).
				if n == 1 && buf[0] == 0x01 {
					_, _ = pc.WriteTo([]byte{0x25}, peer)
				} else {
					_, _ = pc.WriteTo([]byte("NONET-PONG"), peer)
				}
			}
		}
		return
	}

	// Client heartbeat probe
	interval := time.Duration(cfg.Transport.HeartbeatInterval) * time.Second
	timeout := time.Duration(cfg.Transport.HeartbeatTimeout) * time.Second
	raddr, err := net.ResolveUDPAddr("udp4", targetAddr)
	if err != nil {
		return
	}
	laddr, _ := net.ResolveUDPAddr("udp4", net.JoinHostPort(localIP, "0"))
	conn, err := net.DialUDP("udp4", laddr, raddr)
	if err != nil {
		log.Printf("[WARN] health dial failed to %s: %v", targetAddr, err)
		return
	}
	defer conn.Close()
	go func() {
		<-ctx.Done()
		_ = conn.Close()
	}()
	log.Printf("[INFO] Health service connected to %s", targetAddr)

	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	lastPong := time.Now()
	isUp := false
	buf := make([]byte, 128)
	for ctx.Err() == nil {
		_, _ = conn.Write([]byte{0x01})
		_ = conn.SetReadDeadline(time.Now().Add(2 * time.Second))
		n, _, rerr := conn.ReadFromUDP(buf)
		if rerr == nil && n > 0 && (buf[0] == 0x25 || strings.HasPrefix(string(buf[:n]), "NONET-PONG")) {
			lastPong = time.Now()
			if !isUp {
				isUp = true
				log.Printf("[INFO] Connected remote=%s", targetAddr)
			}
		} else if isUp && time.Since(lastPong) > timeout {
			isUp = false
			log.Printf("[WARN] Heartbeat timeout (%s)", timeout)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
