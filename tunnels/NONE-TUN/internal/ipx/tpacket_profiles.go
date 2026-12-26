package ipx

import (
	"math"
	"strings"
)

// TPacketSpec defines AF_PACKET mmap ring geometry for RX capture.
type TPacketSpec struct {
	Name      string
	Version   int // 2 = TPACKET_V2, 3 = TPACKET_V3
	FrameSize uint32
	BlockSize uint32
	BlockNr   uint32
	RetireMs  uint32
}

// RingBytes64 computes the full ring size without 32-bit signed integer overflow.
func (s TPacketSpec) RingBytes64() uint64 {
	return uint64(s.BlockSize) * uint64(s.BlockNr)
}

func (s TPacketSpec) RingBytes() int {
	rb := s.RingBytes64()
	if rb > uint64(math.MaxInt) {
		return math.MaxInt
	}
	return int(rb)
}

// ResolveTPacketProfile maps named presets to AF_PACKET ring parameters.
func ResolveTPacketProfile(name string) TPacketSpec {
	switch strings.ToLower(strings.TrimSpace(name)) {
	case "lowlatency", "low-latency", "low_latency", "interactive":
		return TPacketSpec{
			Name:      "LowLatency",
			Version:   2,
			FrameSize: 2048,
			BlockSize: 262144, // 256 KiB
			BlockNr:   64,     // 16 MiB
		}
	case "fast", "high", "throughput", "high-throughput", "high_throughput", "bbr":
		return TPacketSpec{
			Name:      "HighThroughput",
			Version:   2,
			FrameSize: 2048,
			BlockSize: 4194304, // 4 MiB
			BlockNr:   256,     // 1 GiB
		}
	case "capture", "full", "full_capture":
		return TPacketSpec{
			Name:      "Capture",
			Version:   3,
			FrameSize: 2048,
			BlockSize: 8388608, // 8 MiB
			BlockNr:   512,     // 4 GiB
			RetireMs:  2,
		}
	default: // "balanced", "auto", "default", ""
		return TPacketSpec{
			Name:      "Balanced",
			Version:   2,
			FrameSize: 2048,
			BlockSize: 1048576, // 1 MiB
			BlockNr:   128,     // 128 MiB
		}
	}
}

// TPacketFallbacks returns an ordered slice starting at primary followed by
// smaller rings so low-memory VPS nodes degrade gracefully instead of failing ENOMEM.
func TPacketFallbacks(primary TPacketSpec) []TPacketSpec {
	out := []TPacketSpec{primary}
	candidates := []TPacketSpec{
		ResolveTPacketProfile("balanced"),
		ResolveTPacketProfile("lowlatency"),
		{
			Name:      "Compact",
			Version:   3,
			FrameSize: 2048,
			BlockSize: 65536, // 64 KiB
			BlockNr:   64,    // 4 MiB
			RetireMs:  2,
		},
	}
	for _, cand := range candidates {
		if cand.Name == primary.Name && cand.Version == primary.Version && cand.RingBytes() == primary.RingBytes() {
			continue
		}
		if cand.RingBytes() < primary.RingBytes() || primary.Version != cand.Version {
			out = append(out, cand)
		}
	}
	return out
}
