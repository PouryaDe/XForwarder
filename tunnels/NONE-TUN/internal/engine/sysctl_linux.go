//go:build linux

package engine

import (
	"os"
	"runtime/debug"
	"strings"
	"syscall"
)

type sysctlPair struct {
	path string
	val  string
}

// raiseFileLimit raises RLIMIT_NOFILE to match high-concurrency tunnel workloads.
func raiseFileLimit() {
	var rl syscall.Rlimit
	if err := syscall.Getrlimit(syscall.RLIMIT_NOFILE, &rl); err == nil {
		const target = 1048576
		if rl.Cur < target {
			rl.Cur = target
			if rl.Max < target {
				rl.Max = target
			}
			_ = syscall.Setrlimit(syscall.RLIMIT_NOFILE, &rl)
		}
	}
}

// applyBufferProfile applies Go runtime GC / memory limit tuning profiles.
func applyBufferProfile(profile string) {
	switch strings.ToLower(strings.TrimSpace(profile)) {
	case "low_memory", "low-memory", "lowmem":
		debug.SetGCPercent(50)
		debug.SetMemoryLimit(256 * 1024 * 1024)
	case "low_cpu", "low-cpu", "lowcpu":
		debug.SetGCPercent(200)
	case "ultra_low_cpu", "ultra-low-cpu", "ultralowcpu":
		debug.SetGCPercent(400)
	case "extreme_low_cpu", "extreme-low-cpu", "extremelowcpu":
		debug.SetGCPercent(800)
	case "balanced", "default", "":
		debug.SetGCPercent(100)
	}
}

// applyKernelTuning writes non-fatal sysctl knobs matching reference profiles
// when tuning.auto_tuning is enabled.
func applyKernelTuning(profile string) {
	pairs := []sysctlPair{
		{path: "/proc/sys/net/ipv4/ip_forward", val: "1"},
		{path: "/proc/sys/net/core/rmem_max", val: "134217728"},
		{path: "/proc/sys/net/core/wmem_max", val: "134217728"},
		{path: "/proc/sys/net/core/rmem_default", val: "1048576"},
		{path: "/proc/sys/net/core/wmem_default", val: "1048576"},
		{path: "/proc/sys/net/core/somaxconn", val: "65535"},
		{path: "/proc/sys/net/ipv4/ip_local_port_range", val: "1024 65535"},
		{path: "/proc/sys/net/ipv4/tcp_max_syn_backlog", val: "262144"},
		{path: "/proc/sys/net/ipv4/tcp_tw_reuse", val: "1"},
		{path: "/proc/sys/net/ipv4/tcp_fin_timeout", val: "15"},
		{path: "/proc/sys/net/ipv4/tcp_window_scaling", val: "1"},
		{path: "/proc/sys/net/ipv4/tcp_fastopen", val: "3"},
		{path: "/proc/sys/net/ipv4/tcp_notsent_lowat", val: "32768"},
	}
	switch strings.ToLower(strings.TrimSpace(profile)) {
	case "low_resource", "low-resource", "lowmem", "low_cpu", "low_mem", "resource", "constrained":
		pairs = append(pairs,
			sysctlPair{"/proc/sys/net/core/default_qdisc", "pfifo_fast"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_congestion_control", "cubic"},
			sysctlPair{"/proc/sys/net/core/netdev_max_backlog", "4096"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_rmem", "4096 131072 1048576"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_wmem", "4096 131072 1048576"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_timestamps", "1"},
			sysctlPair{"/proc/sys/net/core/busy_read", "1"},
			sysctlPair{"/proc/sys/net/core/busy_poll", "1"},
		)
	case "low_latency", "low-latency", "lowlatency", "interactive":
		pairs = append(pairs,
			sysctlPair{"/proc/sys/net/core/default_qdisc", "fq"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_congestion_control", "cubic"},
			sysctlPair{"/proc/sys/net/core/netdev_max_backlog", "8192"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_rmem", "4096 262144 4194304"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_wmem", "4096 262144 4194304"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_slow_start_after_idle", "0"},
			sysctlPair{"/proc/sys/net/core/busy_read", "1"},
			sysctlPair{"/proc/sys/net/core/busy_poll", "1"},
		)
	case "balanced", "auto", "default":
		pairs = append(pairs,
			sysctlPair{"/proc/sys/net/core/default_qdisc", "fq"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_congestion_control", "cubic"},
			sysctlPair{"/proc/sys/net/core/netdev_max_backlog", "32768"},
		)
	default: // "fast", "high_throughput", "high-throughput", "high", "bbr", "throughput"
		pairs = append(pairs,
			sysctlPair{"/proc/sys/net/core/default_qdisc", "fq"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_congestion_control", "bbr"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_mem", "134217728 268435456 536870912"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_rmem", "4096 1048576 134217728"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_wmem", "4096 1048576 134217728"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_slow_start_after_idle", "0"},
			sysctlPair{"/proc/sys/net/core/netdev_max_backlog", "262144"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_mtu_probing", "1"},
			sysctlPair{"/proc/sys/net/ipv4/tcp_timestamps", "1"},
			sysctlPair{"/proc/sys/net/core/busy_read", "50"},
			sysctlPair{"/proc/sys/net/core/busy_poll", "50"},
		)
	}
	for _, p := range pairs {
		_ = os.WriteFile(p.path, []byte(p.val), 0644)
	}
}
