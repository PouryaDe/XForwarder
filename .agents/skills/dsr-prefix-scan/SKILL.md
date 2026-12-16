---
name: dsr-prefix-scan
description: "Zero-abuse, zero-backscatter DSR Hybrid return-path scanner for full Iranian ASNs or prefix lists, plus workflow to update tools/dsr-map/."
---

# Zero-Abuse DSR Prefix Scan Skill

Use this skill when the user wants to test **all `/24` prefixes of an Iranian ASN/datacenter** (or a batch of candidate IPs) for **DSR Hybrid (Half-Spoof) return-path compatibility** without needing SSH access to the target IPs and without triggering abuse/DDoS alerts.

---

## 1. Non-Negotiable Safety & Zero-Abuse Rules

1. **Zero Backscatter (`DROP` before `tcpdump`):**
   - On the controlled **Iran receiver** node, ALWAYS insert a temporary Netfilter drop rule on the test port (`iptables -I INPUT -p tcp --dport <PORT> -j DROP`) before sending packets, and ALWAYS remove it in a `finally` block.
   - `tcpdump` (`AF_PACKET`) captures incoming packets **before** `INPUT` drops them, while the kernel sends **0 `RST` packets** back to the spoofed candidate IPs.
2. **Ultra-Low Packet & Byte Budget:**
   - Send at most **2 packets** (40 bytes each, raw TCP `SYN` with `IP_HDRINCL`) per `/24` subnet, paced at **`20 ms` (`0.02s`)** per packet (`~2 KB/s`).
   - Example: a full `/18` + `/20` ASN (`227` `/24`s) = `454` packets = **`17.7 KB` total** over ~10 seconds.
3. **Strict `tcpdump` Filter:**
   - Capture on the receiver's WAN interface with `dst host <IR_IP> and tcp dst port <PORT>` so unrelated client connections on other ports never cause false positives.
4. **No Credentials in Repo:**
   - Never hardcode SSH passwords or SOCKS5 credentials into scripts or docs. Pass them via CLI arguments or environment variables (`XFWD_KHAREJ_PASS`, `XFWD_IR_PASS`, `XFWD_SOCKS5`).

---

## 2. Execution Workflow

### Step 1: Run the Scanner
Use [scan_asn_dsr.py](scripts/scan_asn_dsr.py):

```powershell
python .agents/skills/dsr-prefix-scan/scripts/scan_asn_dsr.py `
  --asn 25184 `
  --kharej-ip <KHAREJ_IP> `
  --ir-ip <IR_RECEIVER_IP> `
  --ir-iface ens33 `
  --socks5 "user:pass@proxy_host:proxy_port" `
  --out scan_results.json
```

Or test specific IPs without expanding an entire ASN:
```powershell
python .agents/skills/dsr-prefix-scan/scripts/scan_asn_dsr.py `
  --ips 2.144.29.57,185.27.45.27 `
  --kharej-ip <KHAREJ_IP> `
  --ir-ip <IR_RECEIVER_IP>
```

### Step 2: Check WHOIS for Passing `/24`s
For any `/24` that passes (`rx > 0`), query `https://stat.ripe.net/data/whois/data.json?resource=<CIDR>` to see whether it is a customer sub-allocation (`netname`) or direct ISP pool.

### Step 3: Update `tools/dsr-map/`
1. Update `knownPrefixes` in `tools/dsr-map/data.js`:
   - Add passing `/24`s as `status: "PASS"`.
   - Add failing `/24`s or aggregate supernets (`/18`, `/19`, `/20`) as `status: "FAIL"` (longest-prefix match in `tools/dsr-map/index.html` ensures `/24` `PASS` entries override aggregate `FAIL` supernets).
2. Update `knownAsns` (`PASS`, `FAIL`, or `MIXED`) and `testedIps` in `tools/dsr-map/data.js`.
3. Update the SVG node label in `tools/dsr-map/index.html` if counts or status changed.
4. Never predict untested ASNs or untested prefixes of `MIXED` ASNs — keep them `UNCERTAIN`.

---

## 3. Knowledge Base
See [KNOWLEDGE.md](KNOWLEDGE.md) for all empirical findings (per-prefix vs per-ASN filtering, WHOIS `netname` signals, ICMP-blocked false negatives, and verified ASN/prefix tables).
