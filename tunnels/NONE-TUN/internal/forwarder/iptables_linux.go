//go:build linux

package forwarder

import (
	"context"
	"fmt"
	"log"
	"os/exec"
	"strconv"
	"strings"
)

func runIPTablesForwarder(ctx context.Context, rules []Rule) error {
	var cleanups [][]string
	apply := func(args ...string) error {
		if err := exec.Command("iptables", args...).Run(); err != nil {
			return err
		}
		del := append([]string{}, args...)
		for i := range del {
			if del[i] == "-A" {
				del[i] = "-D"
				break
			}
		}
		cleanups = append(cleanups, del)
		return nil
	}
	defer func() {
		for i := len(cleanups) - 1; i >= 0; i-- {
			_ = exec.Command("iptables", cleanups[i]...).Run()
		}
	}()

	for _, r := range rules {
		protos := []string{"tcp", "udp"}
		if r.Proto == "tcp" || r.Proto == "udp" {
			protos = []string{r.Proto}
		}
		span := r.ListenPortEnd - r.ListenPortStart
		dport := strconv.Itoa(r.ListenPortStart)
		toDest := fmt.Sprintf("%s:%d", r.TargetIP, r.TargetPortStart)
		if span > 0 {
			dport = fmt.Sprintf("%d:%d", r.ListenPortStart, r.ListenPortEnd)
			toDest = fmt.Sprintf("%s:%d-%d", r.TargetIP, r.TargetPortStart, r.TargetPortStart+span)
		}
		for _, p := range protos {
			args := []string{"-t", "nat", "-A", "PREROUTING"}
			if r.ListenIP != "" && r.ListenIP != "0.0.0.0" {
				args = append(args, "-d", r.ListenIP)
			}
			args = append(args, "-p", p, "--dport", dport, "-j", "DNAT", "--to-destination", toDest)
			if err := apply(args...); err != nil {
				log.Printf("[WARN] iptables DNAT apply (%s) failed: %v", strings.Join(args, " "), err)
			}
			if err := apply("-t", "nat", "-A", "POSTROUTING", "-d", r.TargetIP, "-p", p, "--dport",
				func() string {
					if span > 0 {
						return fmt.Sprintf("%d:%d", r.TargetPortStart, r.TargetPortStart+span)
					}
					return strconv.Itoa(r.TargetPortStart)
				}(), "-j", "MASQUERADE"); err != nil {
				log.Printf("[WARN] iptables MASQUERADE apply failed: %v", err)
			}
		}
	}
	<-ctx.Done()
	return nil
}
