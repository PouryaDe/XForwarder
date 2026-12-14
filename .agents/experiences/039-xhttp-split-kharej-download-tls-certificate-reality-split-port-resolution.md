# Experience 039: XHTTP-SPLIT Kharej Download TLS Certificate & REALITY Split Port Resolution

**Date:** 2026-12-13  
**Category:** Networking  
**Status:** Active  

---

## 1. Context & Motivation
In XHTTP Split-Upload deployments (`TLS` and `REALITY`), clients frequently exhibited a deceptive symptom where server latency/TCP ping succeeded while all proxied HTTP/HTTPS traffic stalled or reset.

## 2. Root Cause / Core Dynamics
1. **Kharej Public Download TLS Certificate Mismatch:** `build_install_command()` in `core/tunnel_manager.py` only forwarded `--cert-file`/`--key-file` to `role == "iran"`, while `tunnels/XHTTP-SPLIT/xhttp-split.sh` unconditionally fell back to `/root/cert/ip/fullchain.pem` (IP-SAN only) on Kharej even when `DOWNLOAD_TLS_NAME` / `DOWNLOAD_DOMAIN` was a domain. Clients dialing `downloadSettings` with domain SNI hit `tls: bad certificate` (`x509: certificate is not valid for any names`), while upload pings to Iran succeeded.
2. **Backhaul SNI Leak on DNS `backhaul_addr`:** `buildBackhaulTLSConfig()` in `tunnels/XHTTP-SPLIT/internal/relay/pool.go` copied `host` to `wireSNI` whenever `host` was a DNS name, even when `link_server_name` was an internal mTLS identity (`*.internal`), leaking domain SNI on the backhaul link.
3. **`DOWNLOAD_PORT=0` Falsy Coercion & Shared-Domain Upload Routing:** `core/tunnel_discovery.py`, `core/tunnel_manager.py`, and `web/js/modules/tunnels.js` coerced `download_port=0` (single-path or external REALITY port) to `8445` (colliding with sibling TLS relays) and used `upload_domain` as the client dial address even when a single domain pointed to Kharej's IP.

## 3. Architecture & Solution Implemented
- Updated `core/tunnel_manager.py` (`build_install_command`) to pass `--cert-file`/`--key-file` to Kharej whenever `download_port > 0` in `tls` mode, and updated `tunnels/XHTTP-SPLIT/xhttp-split.sh` to look up `/root/cert/<domain>/` and `/etc/letsencrypt/live/<domain>/` before falling back to IP/self-signed certs.
- Updated `buildBackhaulTLSConfig()` in `pool.go` to keep `wireSNI` empty when `serverName` is non-empty (e.g. `xhttp-exit.internal`).
- Updated `core/tunnel_discovery.py`, `core/tunnel_manager.py`, `web/index.html`, and `web/js/modules/tunnels.js` to preserve `download_port=0` for `reality` / single-path profiles, surface REALITY `pbk`/`sid`/`sni`/download-port fields in `#tunnelDetailsModal`, and dial `iran_public_ip` while sending `sni=upload_domain` when upload and download share a Kharej-pointed domain.

## 4. Invariants & Rules for AI Agents
- Never let Kharej `xhttp-split` download listeners pick `/root/cert/ip/` when `DOWNLOAD_TLS_NAME` / `DOWNLOAD_DOMAIN` is a hostname.
- Preserve `0` explicitly for `download_port` and `max_age` across bash, Python discovery (`str.isdigit()`), and JS (`!== undefined && !== null && !== ""`) rather than using `|| 8445` / `or 8445`.
- Keep `wireSNI` empty on `xhttp-split` mTLS backhaul links unless explicit public DNS verification is configured.

## 5. Verification & Testing
- Verified with `go test ./...` in `tunnels/XHTTP-SPLIT`, `python .agents/scripts/verify-all.py`, strict `curl --resolve` TLS checks, and ephemeral Xray 26.2.6 `HTTP 204` end-to-end probes.
