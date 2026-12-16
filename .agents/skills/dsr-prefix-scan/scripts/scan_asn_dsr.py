#!/usr/bin/env python3
"""Zero-abuse, zero-backscatter DSR return-path scanner for ASNs or IP lists."""

import argparse
import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request

import paramiko


def socks5_connect(proxy_url: str, dest_ip: str, dest_port: int = 22, timeout: int = 15) -> socket.socket:
    parsed = urllib.parse.urlparse(proxy_url if "://" in proxy_url else f"socks5://{proxy_url}")
    host = parsed.hostname
    port = parsed.port or 1080
    user = urllib.parse.unquote(parsed.username or "")
    pw = urllib.parse.unquote(parsed.password or "")

    s = socket.create_connection((host, port), timeout=timeout)
    if user:
        s.sendall(b"\x05\x01\x02")
        if s.recv(2) != b"\x05\x02":
            raise RuntimeError("SOCKS5 greeting failed")
        ub, pb = user.encode(), pw.encode()
        s.sendall(b"\x01" + bytes([len(ub)]) + ub + bytes([len(pb)]) + pb)
        r = s.recv(2)
        if len(r) < 2 or r[1] != 0:
            raise RuntimeError("SOCKS5 auth failed")
    else:
        s.sendall(b"\x05\x01\x00")
        if s.recv(2) != b"\x05\x00":
            raise RuntimeError("SOCKS5 no-auth greeting failed")

    s.sendall(b"\x05\x01\x00\x01" + socket.inet_aton(dest_ip) + dest_port.to_bytes(2, "big"))
    r = s.recv(10)
    if len(r) < 2 or r[1] != 0:
        raise RuntimeError("SOCKS5 connect failed")
    return s


def ssh_connect(ip: str, password: str, socks5: str = "") -> paramiko.SSHClient:
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    sock = socks5_connect(socks5, ip, 22) if socks5 else None
    c.connect(ip, username="root", password=password, sock=sock, timeout=15, look_for_keys=False, allow_agent=False)
    return c


def run_cmd(c: paramiko.SSHClient, cmd: str, timeout: int = 60):
    _, out, err = c.exec_command(cmd, timeout=timeout)
    return out.read().decode(errors="ignore").strip(), err.read().decode(errors="ignore").strip()


def fetch_asn_targets(asn: str, mode: str = "all24"):
    asn_num = asn.upper().lstrip("AS")
    url = f"https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS{asn_num}"
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.loads(r.read().decode())

    raw_prefixes = sorted(
        {p["prefix"] for p in data["data"]["prefixes"] if ":" not in p["prefix"]},
        key=lambda x: ipaddress.ip_network(x),
    )

    if mode == "announced":
        targets = []
        for p in raw_prefixes:
            net = ipaddress.ip_network(p)
            hosts = list(net.hosts()) if net.prefixlen >= 22 else []
            if hosts:
                ip = str(hosts[9] if len(hosts) >= 10 else hosts[0])
            else:
                # For large blocks (/18, /19, /20), pick .10 of the first /24
                ip = str(net.network_address + 10)
            targets.append((p, ip))
        return targets

    subnets_24 = set()
    for p in raw_prefixes:
        net = ipaddress.ip_network(p)
        if net.prefixlen <= 24:
            for s24 in net.subnets(new_prefix=24):
                subnets_24.add(s24)
        else:
            subnets_24.add(net)

    targets = []
    for s24 in sorted(subnets_24):
        hosts = list(s24.hosts())
        ip = str(hosts[9] if len(hosts) >= 10 else hosts[0])
        targets.append((str(s24), ip))
    return targets


def main():
    ap = argparse.ArgumentParser(description="Zero-abuse DSR return-path scanner")
    ap.add_argument("--asn", help="Target ASN (e.g. 25184) to expand into prefixes")
    ap.add_argument("--mode", choices=["all24", "announced"], default="all24", help="all24 expands supernets; announced tests 1 IP per announced BGP prefix")
    ap.add_argument("--ips", help="Comma-separated list of candidate IPv4 addresses")
    ap.add_argument("--kharej-ip", required=True, help="Spoof-capable Kharej sender IP")
    ap.add_argument("--kharej-pass", default=os.environ.get("XFWD_KHAREJ_PASS", ""), help="Kharej root password")
    ap.add_argument("--ir-ip", required=True, help="Controlled Iran receiver IP")
    ap.add_argument("--ir-pass", default=os.environ.get("XFWD_IR_PASS", ""), help="Iran receiver root password")
    ap.add_argument("--ir-iface", default="ens33", help="Iran receiver WAN interface (default: ens33)")
    ap.add_argument("--socks5", default=os.environ.get("XFWD_SOCKS5", ""), help="Optional SOCKS5 proxy for Iran SSH")
    ap.add_argument("--port", type=int, default=54400, help="Unused TCP dst port for test (default: 54400)")
    ap.add_argument("--count", type=int, default=2, help="Packets per target (default: 2)")
    ap.add_argument("--delay", type=float, default=0.02, help="Inter-packet delay in seconds (default: 0.02)")
    ap.add_argument("--out", help="Optional JSON output path")
    args = ap.parse_args()

    if not args.kharej_pass or not args.ir_pass:
        raise SystemExit("Provide --kharej-pass/--ir-pass or set XFWD_KHAREJ_PASS / XFWD_IR_PASS.")

    if args.asn:
        targets = fetch_asn_targets(args.asn, args.mode)
    elif args.ips:
        targets = [(f"{ip}/32", ip.strip()) for ip in args.ips.split(",") if ip.strip()]
    else:
        raise SystemExit("Specify either --asn or --ips.")

    total_pkts = len(targets) * args.count
    est_kb = total_pkts * 40 / 1024.0
    listen_secs = max(8, int(total_pkts * args.delay) + 8)
    print(f"Targets: {len(targets)} | Packets: {total_pkts} (~{est_kb:.1f} KB) | Port: {args.port}")

    ck = ssh_connect(args.kharej_ip, args.kharej_pass)
    cr = ssh_connect(args.ir_ip, args.ir_pass, socks5=args.socks5)

    run_cmd(cr, f"iptables -I INPUT -p tcp --dport {args.port} -j DROP")
    res = {"out": ""}
    try:
        def listen():
            filt = f"dst host {args.ir_ip} and tcp dst port {args.port}"
            res["out"], _ = run_cmd(cr, f'timeout {listen_secs} tcpdump -nn -i {args.ir_iface} "{filt}" 2>&1', timeout=listen_secs + 10)

        t = threading.Thread(target=listen)
        t.start()
        time.sleep(1.5)

        ip_list = [ip for _, ip in targets]
        send_py = f"""python3 -c '
import socket, struct, time
def csum(b):
    if len(b)%2: b+=b"\\x00"
    s=sum(struct.unpack("!%dH"%(len(b)//2),b))
    s=(s>>16)+(s&0xffff); s+=s>>16
    return (~s)&0xffff
ips={json.dumps(ip_list)}
dst="{args.ir_ip}"
port={args.port}
s=socket.socket(socket.AF_INET,socket.SOCK_RAW,socket.IPPROTO_TCP)
s.setsockopt(socket.IPPROTO_IP,socket.IP_HDRINCL,1)
for r in range({args.count}):
    for idx, src in enumerate(ips):
        ip_h=struct.pack("!BBHHHBBH4s4s",69,0,40,20000+idx+r*1000,0x4000,64,6,0,socket.inet_aton(src),socket.inet_aton(dst))
        tcp_p=struct.pack("!HHLLBBHHH",30000+(idx%30000),port,1000+r,0,5<<4,2,65535,0,0)
        psh=struct.pack("!4s4sBBH",socket.inet_aton(src),socket.inet_aton(dst),0,6,20)
        ck=csum(psh+tcp_p)
        tcp_h=struct.pack("!HHLLBBHHH",30000+(idx%30000),port,1000+r,0,5<<4,2,65535,ck,0)
        s.sendto(ip_h+tcp_h,(dst,0))
        time.sleep({args.delay})
print("SENT_COUNT", len(ips)*{args.count})
'"""
        so, se = run_cmd(ck, send_py, timeout=listen_secs + 15)
        print("Kharej:", so, se)
        t.join()
    finally:
        run_cmd(cr, f"iptables -D INPUT -p tcp --dport {args.port} -j DROP || true")
        ck.close()
        cr.close()

    counts = {}
    pat = re.compile(rf"IP (\d+\.\d+\.\d+\.\d+)\.\d+ > {re.escape(args.ir_ip)}\.{args.port}:")
    for line in res["out"].splitlines():
        m = pat.search(line)
        if m:
            src = m.group(1)
            counts[src] = counts.get(src, 0) + 1

    passed = [{"cidr": c, "ip": ip, "rx": counts[ip]} for c, ip in targets if ip in counts]
    failed = [{"cidr": c, "ip": ip} for c, ip in targets if ip not in counts]

    print(f"\n=== PASSED: {len(passed)} / {len(targets)} ===")
    for item in passed:
        print(f"  PASS {item['cidr']:<18} ({item['ip']}) -> {item['rx']}/{args.count}")

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"total": len(targets), "passed": passed, "failed": failed}, f, indent=2)
        print(f"Saved JSON results to {args.out}")


if __name__ == "__main__":
    main()
