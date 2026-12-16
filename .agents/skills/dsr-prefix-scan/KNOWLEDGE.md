# Empirical DSR Return-Path Knowledge Base (Iran)

Field notes and verified scan findings collected while mapping Iranian ASNs and `/24` prefixes for **DSR Hybrid (Half-Spoof)** compatibility from Kharej (`132.243.161.53`) into Iran (`109.122.251.99`).

---

## 1. Core Architectural Findings

1. **Filtering Is Per-Prefix / Sub-Allocation, Not Per-ASN:**
   - Anti-Spoof / uRPF policies at Iran's international border (`AS49666` TIC-GW) and ISP edges are applied **per prefix or customer block**, not uniformly across an entire ASN.
   - **Afranet (`AS25184`):** Full `227` `/24` scan -> only **`2 / 227`** passed (`79.175.180.0/24` and `79.175.189.0/24`); `225 / 227` failed `0/2`.
   - **MTN Irancell (`AS44244`):** Full `563` announced-prefix scan (`4,812` `/24`s total) -> **`29 / 563`** passed, and **100% of passing prefixes belong to `2.145.0.0/16` (`netname: Colo-Reserved`)**. All `534` other prefixes (including `2.144.0.0/16`, `netname: IR-IRAN-CELL-20101022`) failed `0/2`.
   - **MizbanDadehPardis (`AS213953`):** `88.218.16.0/24` passed `3/3` (`83.46 ms`), while `185.42.214.0/24` failed `0/3`.

2. **WHOIS `netname` Is a Strong Clue:**
   - Passing prefixes inside otherwise-blocked ASNs frequently correspond to colocation or dedicated sub-allocations rather than residential/CGNAT pools:
     - `2.145.0.0/16` (`AS44244`) -> `Colo-Reserved` (PASS) vs `2.144.0.0/16` -> `IR-IRAN-CELL-20101022` (FAIL).
     - `79.175.189.0/24` (`AS25184`) -> `NoAvaran-Fanavazeh` (PASS).
     - `79.175.180.0/24` (`AS25184`) -> `IR-AFRANET-20071112` (PASS).

3. **ICMP Blocked Does Not Mean DSR Blocked:**
   - `193.37.37.97` (`AS34412`, Saba Abr Mizban) and `37.152.178.150` (`AS202468`, AbrArvan) showed `100%` ICMP ping loss from Kharej (`132.243.161.53`), yet both passed `3/3` in raw TCP `SYN` spoof tests. Never skip a candidate IP based on `ping`.

4. **Respina (`AS42337`) Is the Strongest Upstream, Not the Only One:**
   - `AS42337` (`109.122.248.85`), `AS214567` (`109.122.251.0/24`), `AS219466` (`94.184.40.66`, `.207`), `AS49556` (`185.27.45.27`), and `AS202468` (`37.152.178.150`) all pass and share `AS42337` in their upstream path.
   - Exceptions proven on the wire: `AS34412` (`193.37.37.97`) passes via `AS43754` / `AS34918` without `AS42337`, and `AS44244` `2.145.0.0/16` passes directly behind `AS49666`.

---

## 2. Verified ASN & Prefix Summary (as of 2026-12-15)

| ASN | Holder | Status | Verified Notes |
| :--- | :--- | :--- | :--- |
| `AS42337` | Respina | **PASS** | `109.122.248.85` wire-verified |
| `AS214567` | MitralHost | **PASS** | `109.122.251.0/24` production active |
| `AS219466` | MehranHost | **PASS** | `94.184.40.66`, `94.184.40.207` (`3/3`) |
| `AS49556` | Webdade | **PASS** | `185.27.45.27` (`3/3`, `85.14 ms`) |
| `AS34412` | Saba Abr Mizban | **PASS** | `193.37.37.97` (`3/3`, ICMP blocked) |
| `AS202468` | AbrArvan | **PASS** | `37.152.178.150` (`3/3`, ICMP blocked) |
| `AS213953` | MizbanDadehPardis | **MIXED** | `88.218.16.0/24` PASS (`3/3`), `185.42.214.0/24` FAIL (`0/3`) |
| `AS25184` | Afranet | **MIXED** | `2/227` `/24`s PASS (`79.175.180.0/24`, `79.175.189.0/24`); `225` FAIL |
| `AS44244` | MTN Irancell | **MIXED** | `29/563` prefixes PASS (`2.145.0.0/16` `Colo-Reserved`); `534` FAIL |
| `AS214192` | EspyrCloud | **FAIL** | `185.215.229.193` (`0/3`; GRE Half-Spoof via `194.225.152.x` works) |
| `AS213807` | TehranServer | **FAIL** | `94.182.129.158` (`0/3`) |

---

## 3. Operational Scanning Best Practices

1. **Zero-Backscatter Rule:** Always insert `iptables -I INPUT -p tcp --dport <PORT> -j DROP` on the Iran receiver before sending spoofed `SYN` packets, and remove it in `finally`. `tcpdump` (`AF_PACKET`) captures before `INPUT`, so `0` `RST` packets leave the receiver toward candidate IPs.
2. **Choose `--mode` by ASN Size:**
   - Hosting ASNs (`<= 500` `/24`s, e.g. `AS25184` = `227` `/24`s): use `--mode all24` (`~17.7 KB` total).
   - Large telecom/mobile ASNs (`> 500` `/24`s, e.g. `AS44244` = `4,812` `/24`s): run `--mode announced` first (`563` prefixes = `~44.0 KB`) to isolate clean `/16` or `/20` blocks before zooming in.
3. **Final Mobile Check:** Passing the Kharej -> Iran-Receiver test proves the international border (`AS49666`) + Kharej upstream allow spoofed packets with that source IP into Iran. Always validate with a real mobile connection (`VLESS TCP Reality` test) when deploying a new production node.
