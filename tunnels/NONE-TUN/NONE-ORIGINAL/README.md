# NONE-ORIGINAL (`tunnels/NONE-TUN/NONE-ORIGINAL/`)

Standalone archive of the original upstream `nonetunnel-linux-amd64` binary together with an interactive Linux management script (`nonet.sh`).

> Notice: `tunnels/NONE-TUN/` remains the active open-source, zero-telemetry Go implementation integrated with the XForwarder Web Panel. This subfolder (`tunnels/NONE-TUN/NONE-ORIGINAL/`) is kept separate for standalone CLI usage with the original server binary.

## Contents
- `nonetunnel-linux-amd64` — Original `linux/amd64` ELF binary (`17,256,632` bytes)
- `nonet.sh` — Interactive management menu (`Setup`, `Fast Setup`, `Tunnels`, `Logs`, `Config`, `Watchdog`, `Binary Install`) managing `/usr/local/none-tunnel/*.toml` and `none-*.service` systemd units.

## Quick Run
```bash
# Run directly via curl
bash <(curl -Ls https://raw.githubusercontent.com/PouryaDe/XForwarder/refs/heads/main/tunnels/NONE-TUN/NONE-ORIGINAL/nonet.sh)

# Or locally from a cloned repo
sudo bash tunnels/NONE-TUN/NONE-ORIGINAL/nonet.sh
```
