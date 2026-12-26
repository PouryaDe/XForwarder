// XForwarder NONE-TUN (Raw IPX + Symmetric Spoof + Multi-Queue TUN) Daemon.
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"

	"xforwarder.local/none-tun/internal/config"
	"xforwarder.local/none-tun/internal/engine"
)

const version = "2.0.0-xfwd"

func main() {
	cfgPath := flag.String("c", "", "path to the configuration file (TOML format)")
	checkOnly := flag.Bool("check", false, "validate configuration and exit")
	showVer := flag.Bool("v", false, "print the version and exit")
	flag.Parse()

	if *showVer {
		fmt.Println(version)
		return
	}
	if *cfgPath == "" {
		flag.Usage()
		os.Exit(2)
	}

	cfg, err := config.Load(*cfgPath)
	if err != nil {
		log.Fatalf("[ERR] config error: %v", err)
	}
	if *checkOnly {
		fmt.Printf("[OK] config valid: %s (mode=%s profile=%s iface=%s mtu=%d enc=%v)\n",
			*cfgPath, cfg.IPX.Mode, cfg.IPX.Profile, cfg.TUN.Name, cfg.TUN.MTU, cfg.Security.EnableEncryption)
		return
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	if err := engine.Run(ctx, cfg); err != nil {
		log.Fatalf("[ERR] runtime failed: %v", err)
	}
}
