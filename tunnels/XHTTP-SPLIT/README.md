# XHTTP Split-Upload Relay (`tunnels/XHTTP-SPLIT/`)

100% open-source, stdlib-only Go 1.22+ Layer-7 split-path relay for **VLESS/XHTTP** (`downloadSettings`).

## Architecture
1. **Upload path (Client -> Iran -> Kharej):** Client connects over HTTPS/HTTP2 to the Iran (`upload`) node (`public_port`, default `443`). Iran terminates TLS and forwards matched `InboundRoutes` prefixes over a **pre-warmed, max-age-rotating mTLS HTTP/2 backhaul pool** (`port`, default `9443`) to Kharej (`exit`).
2. **Download path (Kharej -> Direct to Client):** Kharej forwards the request to a local XHTTP inbound (e.g. `127.0.0.1:19101`), and the client opens its download leg directly to `download_domain` (with optional separate `download_tls_name` SNI), saving Iran egress bandwidth without requiring datacenter IP spoofing.

## Features
- Zero external Go dependencies (`go.mod` uses standard library only).
- Automatic ECDSA P-256 mTLS link certificate provisioning across Iran and Kharej (`link-ca.pem`, `link-cert.pem`, `link-key.pem`).
- Hot-reloading TLS certificates (every 60s on mtime change) and optional TCP-layer `AllowedFrontCIDRs` filtering before TLS handshake.
- `BackhaulPrewarm` + `BackhaulMaxAgeSeconds` make-before-break HTTP/2 lane rotation.
- Zero telemetry, zero external control servers.
