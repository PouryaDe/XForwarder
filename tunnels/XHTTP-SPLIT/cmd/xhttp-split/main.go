// XForwarder XHTTP Split-Upload Relay (Open-Source Native Go Core).
package main

import (
	"context"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"xforwarder.local/xhttp-split/internal/certs"
	"xforwarder.local/xhttp-split/internal/config"
	"xforwarder.local/xhttp-split/internal/relay"
)

const version = "1.0.0"

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintf(os.Stderr, "Usage: %s <serve|status|init-certs|self-signed|version> [flags]\n", os.Args[0])
		os.Exit(2)
	}

	switch os.Args[1] {
	case "version":
		fmt.Printf("xhttp-split %s\n", version)
	case "serve":
		fs := flag.NewFlagSet("serve", flag.ExitOnError)
		cfgPath := fs.String("c", "/etc/xhttp-split/xhttp-1.json", "Path to JSON config")
		_ = fs.Parse(os.Args[2:])
		cfg, err := config.Load(*cfgPath)
		if err != nil {
			fmt.Fprintf(os.Stderr, "config error: %v\n", err)
			os.Exit(1)
		}
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
		defer stop()
		if err := relay.Run(ctx, cfg); err != nil {
			fmt.Fprintf(os.Stderr, "relay error: %v\n", err)
			os.Exit(1)
		}
	case "status":
		fs := flag.NewFlagSet("status", flag.ExitOnError)
		cfgPath := fs.String("c", "/etc/xhttp-split/xhttp-1.json", "Path to JSON config")
		_ = fs.Parse(os.Args[2:])
		cfg, err := config.Load(*cfgPath)
		if err != nil {
			fmt.Fprintf(os.Stderr, "config error: %v\n", err)
			os.Exit(1)
		}
		client := &http.Client{Timeout: 3 * time.Second}
		resp, err := client.Get("http://" + cfg.StatusListen + "/status")
		if err != nil {
			fmt.Fprintf(os.Stderr, "status error: %v\n", err)
			os.Exit(1)
		}
		defer resp.Body.Close()
		body, _ := io.ReadAll(resp.Body)
		fmt.Println(string(body))
		if resp.StatusCode != http.StatusOK {
			os.Exit(1)
		}
	case "init-certs":
		fs := flag.NewFlagSet("init-certs", flag.ExitOnError)
		outDir := fs.String("out", ".", "Output directory for mTLS bundle")
		host := fs.String("host", "xhttp-exit.internal", "ServerName SAN")
		exitIP := fs.String("ip", "", "Optional exit IPv4 SAN")
		_ = fs.Parse(os.Args[2:])
		if err := certs.GenerateLinkBundle(*outDir, *host, *exitIP); err != nil {
			fmt.Fprintf(os.Stderr, "cert generation error: %v\n", err)
			os.Exit(1)
		}
		fmt.Printf("Generated mTLS bundle in %s\n", *outDir)
	case "self-signed":
		fs := flag.NewFlagSet("self-signed", flag.ExitOnError)
		certPath := fs.String("cert", "", "Output certificate path")
		keyPath := fs.String("key", "", "Output private key path")
		domain := fs.String("domain", "localhost", "Domain or IP SAN")
		_ = fs.Parse(os.Args[2:])
		if *certPath == "" || *keyPath == "" {
			fmt.Fprintln(os.Stderr, "--cert and --key are required")
			os.Exit(2)
		}
		if err := certs.GenerateSelfSignedPublic(*certPath, *keyPath, *domain); err != nil {
			fmt.Fprintf(os.Stderr, "self-signed cert error: %v\n", err)
			os.Exit(1)
		}
		fmt.Printf("Generated fallback TLS cert %s\n", *certPath)
	default:
		fmt.Fprintf(os.Stderr, "Unknown subcommand %q\n", os.Args[1])
		os.Exit(2)
	}
}
