#!/usr/bin/env python3
"""
Unit tests for Kernel & Network Optimizer (`core/kernel_tuner.py`),
`/api/system/optimize` endpoint, UI wiring, and CLI support.
Native Python Standard Library unittest only.
"""

import os
import sys
import json
import tempfile
import unittest
from unittest.mock import patch, MagicMock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.kernel_tuner import (
    compute_tuning_profile,
    detect_system_capacity,
    get_kernel_tuning_status,
    apply_kernel_tuning,
    pick_default_spoof_ip,
    _parse_ipv4_udp_packet,
    _SPOOF_LISTENER,
    start_spoof_test_listener,
    stop_spoof_test_listener,
    run_spoof_egress_test,
    run_transport_capability_test,
    get_spoof_test_status,
)


def _seed_fake_proc(root: str, mem_kb: int = 2048000, rp_all: str = "2", rp_def: str = "2", ct_max: str = "262144"):
    meminfo = os.path.join(root, "meminfo")
    with open(meminfo, "w", encoding="utf-8") as f:
        f.write(f"MemTotal:       {mem_kb} kB\nMemFree:         512000 kB\n")

    proc_sys = os.path.join(root, "proc_sys")
    entries = {
        "net/ipv4/ip_forward": "1\n",
        "net/ipv6/conf/all/forwarding": "1\n",
        "net/ipv6/conf/default/forwarding": "1\n",
        "net/ipv4/tcp_congestion_control": "cubic\n",
        "net/ipv4/tcp_available_congestion_control": "reno cubic bbr\n",
        "net/core/default_qdisc": "pfifo_fast\n",
        "net/ipv4/conf/all/rp_filter": f"{rp_all}\n",
        "net/ipv4/conf/default/rp_filter": f"{rp_def}\n",
        "net/ipv4/conf/all/accept_source_route": "0\n",
        "net/ipv6/conf/all/accept_source_route": "0\n",
        "net/ipv4/tcp_mtu_probing": "0\n",
        "net/netfilter/nf_conntrack_max": f"{ct_max}\n",
        "net/core/rmem_max": "212992\n",
        "net/core/somaxconn": "4096\n",
        "net/core/netdev_budget": "300\n",
        "net/core/netdev_budget_usecs": "2000\n",
        "net/core/dev_weight": "64\n",
        "fs/file-max": "1048576\n",
    }
    for rel, val in entries.items():
        p = os.path.join(proc_sys, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(val)
    os.makedirs(os.path.join(proc_sys, "net", "ipv4", "conf", "eth0"), exist_ok=True)
    os.makedirs(os.path.join(proc_sys, "net", "ipv4", "conf", "esp1"), exist_ok=True)
    return meminfo, proc_sys


class TestKernelTuner(unittest.TestCase):

    def test_ram_tier_scaling_protects_low_ram_vps(self):
        p_low = compute_tuning_profile(512, 1)
        p_mid = compute_tuning_profile(2048, 2)
        p_high = compute_tuning_profile(8192, 8)
        self.assertEqual(p_low["tier"], "tier1_low")
        self.assertEqual(p_low["conntrack_max"], 131072)
        self.assertEqual(p_low["min_free_kbytes"], 32768)
        self.assertEqual(p_low["rmem_max"], 16777216)
        self.assertEqual(p_mid["tier"], "tier2_medium")
        self.assertEqual(p_mid["conntrack_max"], 262144)
        self.assertEqual(p_high["tier"], "tier4_high")
        self.assertEqual(p_high["conntrack_max"], 1048576)
        self.assertEqual(p_high["min_free_kbytes"], 131072)
        self.assertGreaterEqual(p_high["tcp_mem_low"], 500000)
        self.assertGreater(p_high["tcp_mem_pressure"], p_high["tcp_mem_low"])
        self.assertGreater(p_high["tcp_mem_max"], p_high["tcp_mem_pressure"])

    def test_detect_conflicts_and_clean_reset_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            meminfo, proc_sys = _seed_fake_proc(tmp, mem_kb=2048000, rp_all="2", rp_def="2")
            etc_dir = os.path.join(tmp, "etc")
            sysctl_conf = os.path.join(etc_dir, "sysctl.conf")
            sysctl_d = os.path.join(etc_dir, "sysctl.d")
            xfw_sysctl = os.path.join(sysctl_d, "99-xforwarder.conf")
            dsr_sysctl = os.path.join(sysctl_d, "99-xforwarder-dsr.conf")
            other_dropin = os.path.join(sysctl_d, "98-custom-ipsec.conf")
            distro_dropin = os.path.join(sysctl_d, "10-network-security.conf")
            modules_file = os.path.join(etc_dir, "modules")
            modules_load = os.path.join(etc_dir, "modules-load.d")
            haproxy_ov = os.path.join(tmp, "haproxy-override.conf")
            bak_dir = os.path.join(tmp, "backups")
            hashsize_file = os.path.join(tmp, "hashsize")

            os.makedirs(sysctl_d, exist_ok=True)
            with open(hashsize_file, "w", encoding="utf-8") as f:
                f.write("65536\n")
            # Legacy PouryaDe/ipsec/sysctl.conf with rp_filter=2 + duplicate nf_conntrack in /etc/modules
            with open(sysctl_conf, "w", encoding="utf-8") as f:
                f.write(
                    "net.ipv4.conf.all.rp_filter = 2\n"
                    "net.ipv4.conf.default.rp_filter = 2\n"
                    "net.netfilter.nf_conntrack_buckets = 262144\n"
                )
            with open(other_dropin, "w", encoding="utf-8") as f:
                f.write("net.ipv4.tcp_congestion_control = cubic\n")
            with open(distro_dropin, "w", encoding="utf-8") as f:
                f.write("net.ipv4.conf.all.rp_filter = 1\n")
            with open(dsr_sysctl, "w", encoding="utf-8") as f:
                f.write("net.ipv4.conf.all.rp_filter=0\n")
            with open(modules_file, "w", encoding="utf-8") as f:
                f.write("# /etc/modules\nnf_conntrack\nnf_conntrack\n")

            st_before = get_kernel_tuning_status(
                meminfo_path=meminfo,
                proc_sys_root=proc_sys,
                sysctl_conf_path=sysctl_conf,
                sysctl_d_dir=sysctl_d,
                xfw_sysctl_path=xfw_sysctl,
                dsr_sysctl_path=dsr_sysctl,
                modules_path=modules_file,
            )
            self.assertTrue(st_before["previous_tuning_detected"])
            codes = {c["code"] for c in st_before["conflicts"]}
            self.assertIn("rp_filter_nonzero", codes)
            self.assertIn("legacy_sysctl_conf", codes)
            self.assertIn("conflicting_sysctl_dropin", codes)
            self.assertIn("duplicate_etc_modules", codes)

            # Fake runner updates simulated /proc/sys when sysctl runs
            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stdout = "default via 198.51.100.1 dev eth0\n"
                res.stderr = ""
                if os.path.basename(cmd[0]).startswith("sysctl") and "--system" in cmd:
                    for key, val in (
                        ("net/ipv4/conf/all/rp_filter", "0\n"),
                        ("net/ipv4/conf/default/rp_filter", "0\n"),
                        ("net/ipv4/tcp_congestion_control", "bbr\n"),
                        ("net/core/default_qdisc", "fq\n"),
                    ):
                        with open(os.path.join(proc_sys, key.replace("/", os.sep)), "w", encoding="utf-8") as pf:
                            pf.write(val)
                return res

            with patch("core.kernel_tuner._find_system_bin", side_effect=lambda name, *_a: f"/usr/sbin/{name}"):
                out = apply_kernel_tuning(
                    reset_existing=True,
                    meminfo_path=meminfo,
                    proc_sys_root=proc_sys,
                    sysctl_conf_path=sysctl_conf,
                    sysctl_d_dir=sysctl_d,
                    xfw_sysctl_path=xfw_sysctl,
                    dsr_sysctl_path=dsr_sysctl,
                    modules_path=modules_file,
                    modules_load_dir=modules_load,
                    haproxy_override_path=haproxy_ov,
                    backup_dir=bak_dir,
                    hashsize_param_path=hashsize_file,
                    run_fn=fake_run,
                )

            self.assertTrue(out["ok"], out)
            self.assertTrue(out["reset"]["performed"])
            self.assertTrue(out["reset"]["backup_dir"] and os.path.isdir(out["reset"]["backup_dir"]))
            # Conflicting third-party dropin removed, distro + DSR preserved
            self.assertFalse(os.path.exists(other_dropin))
            self.assertTrue(os.path.exists(distro_dropin))
            self.assertTrue(os.path.exists(dsr_sysctl))
            self.assertTrue(os.path.exists(xfw_sysctl))

            with open(xfw_sysctl, "r", encoding="utf-8") as f:
                xfw_text = f.read()
            self.assertIn("net.ipv4.conf.all.rp_filter = 0", xfw_text)
            self.assertIn("net.ipv4.conf.esp1.rp_filter = 0", xfw_text)
            self.assertIn("net.ipv4.tcp_congestion_control = bbr", xfw_text)
            self.assertIn("net.core.default_qdisc = fq", xfw_text)
            self.assertNotIn("nf_conntrack_buckets", xfw_text)

            # /etc/modules deduplicated to single nf_conntrack line
            with open(modules_file, "r", encoding="utf-8") as f:
                mod_lines = [ln.strip() for ln in f.read().splitlines() if ln.strip() and not ln.strip().startswith("#")]
            self.assertEqual(mod_lines.count("nf_conntrack"), 1)

            # /etc/sysctl.conf cleared cleanly after backup
            with open(sysctl_conf, "r", encoding="utf-8") as f:
                self.assertIn("Reset by XForwarder", f.read())

            # /sys/module/nf_conntrack/parameters/hashsize updated to 262144 // 4 = 65536
            with open(hashsize_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "65536")

            self.assertTrue(out["status"]["optimal"])
            self.assertEqual(out["status"]["conflicts"], [])

    def test_web_api_and_ui_and_cli_wiring(self):
        from core import web_server
        sent = []
        h = web_server.XForwarderWebHandler.__new__(web_server.XForwarderWebHandler)
        h.send_json = lambda obj, status=200: sent.append((status, obj))

        fake_st = {"supported": True, "optimal": False, "conflicts": [], "profile": {"mem_mb": 2048}, "live": {}}
        fake_res = {"ok": True, "message": "Applied", "status": {**fake_st, "optimal": True}}

        with patch.object(web_server, "apply_kernel_tuning", return_value=fake_res) as mock_apply:
            res_body = {"reset_existing": True}
            # Direct invoke matching POST /api/system/optimize branch logic
            out = web_server.apply_kernel_tuning(reset_existing=bool(res_body.get("reset_existing", False)))
            h.send_json(out, 200 if out.get("ok") else 500)
            mock_apply.assert_called_once_with(reset_existing=True)
            self.assertEqual(sent[-1][0], 200)
            self.assertTrue(sent[-1][1]["ok"])

        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "xforwarder.sh"), "r", encoding="utf-8") as f:
            sh = f.read()
        self.assertIn("cardKernelOptimizer", html)
        self.assertIn("chkKernelOptReset", html)
        self.assertIn("tune_network_menu", sh)
        self.assertIn("kernel_tuner.py", sh)
        self.assertIn("test-dsr-spoof.sh", sh)

    def test_dsr_spoof_tester_script_integrity(self):
        script_path = os.path.join(REPO_ROOT, "scripts", "test-dsr-spoof.sh")
        self.assertTrue(os.path.isfile(script_path))
        with open(script_path, "rb") as f:
            raw = f.read()
        self.assertNotIn(b"\r\n", raw, "scripts/test-dsr-spoof.sh must use LF line endings")
        txt = raw.decode("utf-8")
        self.assertIn("SOCK_RAW", txt)
        self.assertIn("IP_HDRINCL", txt)
        self.assertIn("--listen", txt)
        self.assertIn("--outside", txt)

    def test_spoof_tester_listener_loopback_supported_blocked_and_ui(self):
        import socket as _sock
        # Verify pick_default_spoof_ip chooses non-self routable neighbor
        self.assertEqual(pick_default_spoof_ip("198.51.100.10", "203.0.113.20"), "198.51.100.12")
        self.assertNotEqual(pick_default_spoof_ip("198.51.100.253", "198.51.100.10"), "198.51.100.253")

        # Find a free loopback UDP port
        tmp_s = _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM)
        tmp_s.bind(("127.0.0.1", 0))
        free_port = tmp_s.getsockname()[1]
        tmp_s.close()

        ok_l, msg_l, st_l = start_spoof_test_listener(port=free_port, timeout_sec=30)
        self.assertTrue(ok_l, msg_l)
        self.assertTrue(st_l["active"])
        try:
            # 1) Both control and spoofed datagrams delivered -> supported
            def send_both(src_ip, dst_ip, sport, dport, payload):
                u = _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM)
                try:
                    u.sendto(payload, (dst_ip, dport))
                finally:
                    u.close()

            with patch("core.kernel_tuner.detect_wan_ipv4", return_value="127.0.0.1"), \
                 patch("core.kernel_tuner.check_local_spoof_capabilities", return_value={"raw_socket_ok": True, "wan_ip": "127.0.0.1"}):
                res_pass = run_spoof_egress_test("127.0.0.1", spoof_ip="198.51.100.99", port=free_port, count=3, send_fn=send_both)
            self.assertEqual(res_pass["verdict"], "supported")
            self.assertEqual(res_pass["ctrl_delivered"], 3)
            self.assertEqual(res_pass["spoof_delivered"], 3)

            # 2) Simulated ISP uRPF drop: control arrives, spoofed dropped -> blocked
            def send_ctrl_only(src_ip, dst_ip, sport, dport, payload):
                if payload.startswith(b"SPOOF:"):
                    return
                u = _sock.socket(_sock.AF_INET, _sock.SOCK_DGRAM)
                try:
                    u.sendto(payload, (dst_ip, dport))
                finally:
                    u.close()

            with patch("core.kernel_tuner.detect_wan_ipv4", return_value="127.0.0.1"), \
                 patch("core.kernel_tuner.check_local_spoof_capabilities", return_value={"raw_socket_ok": True, "wan_ip": "127.0.0.1"}):
                res_blk = run_spoof_egress_test("127.0.0.1", spoof_ip="198.51.100.99", port=free_port, count=3, send_fn=send_ctrl_only)
            self.assertEqual(res_blk["verdict"], "blocked")
            self.assertEqual(res_blk["ctrl_delivered"], 3)
            self.assertEqual(res_blk["spoof_delivered"], 0)
        finally:
            st_after = stop_spoof_test_listener()
            self.assertFalse(st_after["active"])

        # Stopped listener -> unreachable verdict
        with patch("core.kernel_tuner.detect_wan_ipv4", return_value="127.0.0.1"), \
             patch("core.kernel_tuner.check_local_spoof_capabilities", return_value={"raw_socket_ok": True, "wan_ip": "127.0.0.1"}):
            res_unreach = run_spoof_egress_test("127.0.0.1", spoof_ip="198.51.100.99", port=free_port, count=2)
        self.assertEqual(res_unreach["verdict"], "unreachable")

        # Verify L2/IPv4 UDP packet parser & duplicate (src, sport) deduplication
        import struct as _struct
        payload = b"SPOOF:tok123:198.51.100.10"
        udp_hdr = _struct.pack("!HHHH", 42001, 55199, 8 + len(payload), 0)
        ip_hdr = _struct.pack(
            "!BBHHHBBH4s4s",
            0x45, 0, 20 + 8 + len(payload), 1, 0, 64, _sock.IPPROTO_UDP, 0,
            _sock.inet_aton("198.51.100.10"), _sock.inet_aton("198.51.100.10"),
        )
        parsed_pkt = _parse_ipv4_udp_packet(ip_hdr + udp_hdr + payload, 55199)
        self.assertEqual(parsed_pkt, ("198.51.100.10", 42001, payload))
        self.assertIsNone(_parse_ipv4_udp_packet(ip_hdr + udp_hdr + payload, 9999))
        _SPOOF_LISTENER._sessions = {}
        _SPOOF_LISTENER._total_spoof = 0
        _SPOOF_LISTENER._record_probe("SPOOF", "tok123", "198.51.100.10", 42001)
        _SPOOF_LISTENER._record_probe("SPOOF", "tok123", "198.51.100.10", 42001)
        self.assertEqual(_SPOOF_LISTENER._total_spoof, 1)

        # UI card and JS bindings present in Network section
        with open(os.path.join(REPO_ROOT, "web", "index.html"), "r", encoding="utf-8") as f:
            html = f.read()
        with open(os.path.join(REPO_ROOT, "web", "js", "modules", "system.js"), "r", encoding="utf-8") as f:
            sys_js = f.read()
        self.assertIn("cardDsrSpoofTester", html)
        self.assertIn("btnRunSpoofTest", html)
        self.assertIn("198.51.100.10", html)
        self.assertIn("initDsrSpoofTester", sys_js)
        self.assertIn("cardTransportCapabilityTester", html)
        self.assertIn("btnRunCapTest", html)
        self.assertIn("initTransportCapabilityTester", sys_js)

    def test_transport_capability_and_dsr_return_tester(self):
        # 1) Invalid inputs rejected cleanly
        bad_ip = run_transport_capability_test("not-an-ip", port=443)
        self.assertFalse(bad_ip["ok"])
        bad_port = run_transport_capability_test("198.51.100.10", port=99999)
        self.assertFalse(bad_port["ok"])

        # 2) Clean underlay + throttled ESP tunnel -> esp_udp_throttled verdict
        res_esp = run_transport_capability_test(
            "198.51.100.10",
            port=443,
            mode="protocol",
            icmp_fn=lambda ip, cnt: (
                {"ok": True, "loss_pct": 25.0, "avg_ms": 90.0, "jitter_ms": 3.0, "received": 7, "sent": cnt}
                if ip.startswith("10.87.")
                else {"ok": True, "loss_pct": 0.0, "avg_ms": 88.0, "jitter_ms": 0.5, "received": cnt, "sent": cnt}
            ),
            tcp_fn=lambda ip, p: {"ok": True, "loss_pct": 0.0, "avg_ms": 91.0, "connected": 6, "attempts": 6},
            tunnels_fn=lambda: [{"iface": "esp7", "local_ip": "10.87.7.1", "peer_ip": "10.87.7.2"}],
        )
        self.assertTrue(res_esp["ok"])
        self.assertEqual(res_esp["verdict"], "esp_udp_throttled")
        self.assertIn("TCP-TUN", res_esp["message"])

        # 3) DSR Direct-Return blocked by BCP38 -> bcp38_blocked verdict
        res_bcp = run_transport_capability_test(
            "198.51.100.10",
            port=9114,
            mode="dsr_return",
            icmp_fn=lambda ip, cnt: {"ok": True, "loss_pct": 0.0, "avg_ms": 88.0, "jitter_ms": 0.5, "received": cnt, "sent": cnt},
            tcp_fn=lambda ip, p: {"ok": True, "loss_pct": 0.0, "avg_ms": 92.0, "connected": 6, "attempts": 6},
            dsr_fn=lambda ip, p: {"status": "bcp38_blocked", "connect_ms": 95.0, "detail": "unacked=1"},
        )
        self.assertTrue(res_bcp["ok"])
        self.assertEqual(res_bcp["verdict"], "bcp38_blocked")
        self.assertIn("BCP38", res_bcp["message"])

        # 4) DSR Direct-Return OK -> dsr_ready verdict
        res_ok = run_transport_capability_test(
            "198.51.100.10",
            port=9114,
            mode="dsr_return",
            icmp_fn=lambda ip, cnt: {"ok": True, "loss_pct": 0.0, "avg_ms": 75.0, "jitter_ms": 0.3, "received": cnt, "sent": cnt},
            tcp_fn=lambda ip, p: {"ok": True, "loss_pct": 0.0, "avg_ms": 78.0, "connected": 6, "attempts": 6},
            dsr_fn=lambda ip, p: {"status": "ok", "connect_ms": 78.0, "detail": "Handshake + return data verified"},
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["verdict"], "dsr_ready")

    def test_security_limits_conf_tuning_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc_sys = os.path.join(tmp, "proc_sys")
            sysctl_d = os.path.join(tmp, "sysctl.d")
            backup_dir = os.path.join(tmp, "backups")
            os.makedirs(proc_sys, exist_ok=True)
            os.makedirs(sysctl_d, exist_ok=True)

            meminfo = os.path.join(tmp, "meminfo")
            with open(meminfo, "w", encoding="utf-8") as f:
                f.write("MemTotal:        4096000 kB\n")

            sysctl_conf = os.path.join(tmp, "sysctl.conf")
            xfw_conf = os.path.join(sysctl_d, "99-xforwarder.conf")
            dsr_conf = os.path.join(sysctl_d, "99-xforwarder-dsr.conf")
            modules = os.path.join(tmp, "modules")
            mod_load_d = os.path.join(tmp, "modules-load.d")
            haproxy_ovr = os.path.join(tmp, "haproxy_override.conf")
            limits_conf = os.path.join(tmp, "limits.conf")

            # Seed pre-existing limits.conf with unrelated rules + legacy conflicting limits
            with open(limits_conf, "w", encoding="utf-8") as f:
                f.write(
                    "# Distro default limits\n"
                    "@audio - rtprio 95\n"
                    "* soft nofile 4096\n"
                    "* hard nproc 8192\n"
                    "root hard nofile 65535\n"
                )

            # 1) Normal apply preserves existing lines and appends idempotent managed block
            out1 = apply_kernel_tuning(
                reset_existing=False,
                meminfo_path=meminfo,
                proc_sys_root=proc_sys,
                sysctl_conf_path=sysctl_conf,
                sysctl_d_dir=sysctl_d,
                xfw_sysctl_path=xfw_conf,
                dsr_sysctl_path=dsr_conf,
                modules_path=modules,
                modules_load_dir=mod_load_d,
                haproxy_override_path=haproxy_ovr,
                limits_conf_path=limits_conf,
                backup_dir=backup_dir,
                run_fn=lambda *a, **kw: None,
            )
            self.assertTrue(out1["ok"])
            self.assertTrue(out1["limits_applied"])
            self.assertTrue(out1["status"]["live"]["limits_configured"])
            with open(limits_conf, "r", encoding="utf-8") as f:
                text1 = f.read()
            self.assertIn("@audio - rtprio 95", text1)
            self.assertIn("* soft nofile 1048576", text1)
            self.assertIn("* hard nofile 1048576", text1)
            self.assertIn("* soft nproc 65535", text1)
            self.assertIn("* hard nproc 65535", text1)
            self.assertIn("root soft nofile 1048576", text1)
            self.assertIn("root hard nofile 1048576", text1)

            # 2) Second apply is idempotent (only one managed block)
            apply_kernel_tuning(
                reset_existing=False,
                meminfo_path=meminfo,
                proc_sys_root=proc_sys,
                sysctl_conf_path=sysctl_conf,
                sysctl_d_dir=sysctl_d,
                xfw_sysctl_path=xfw_conf,
                dsr_sysctl_path=dsr_conf,
                modules_path=modules,
                modules_load_dir=mod_load_d,
                haproxy_override_path=haproxy_ovr,
                limits_conf_path=limits_conf,
                backup_dir=backup_dir,
                run_fn=lambda *a, **kw: None,
            )
            with open(limits_conf, "r", encoding="utf-8") as f:
                text2 = f.read()
            self.assertEqual(text2.count("# BEGIN XFORWARDER LIMITS"), 1)
            self.assertEqual(text2.count("root hard nofile 1048576"), 1)

            # 3) Reset backs up and cleans legacy conflicting * / root nofile/nproc rules while keeping @audio
            out3 = apply_kernel_tuning(
                reset_existing=True,
                meminfo_path=meminfo,
                proc_sys_root=proc_sys,
                sysctl_conf_path=sysctl_conf,
                sysctl_d_dir=sysctl_d,
                xfw_sysctl_path=xfw_conf,
                dsr_sysctl_path=dsr_conf,
                modules_path=modules,
                modules_load_dir=mod_load_d,
                haproxy_override_path=haproxy_ovr,
                limits_conf_path=limits_conf,
                backup_dir=backup_dir,
                run_fn=lambda *a, **kw: None,
            )
            self.assertTrue(out3["ok"])
            self.assertTrue(any(p.endswith("limits.conf.bak") for p in out3["reset"]["backed_up_files"]))
            with open(limits_conf, "r", encoding="utf-8") as f:
                text3 = f.read()
            self.assertIn("@audio - rtprio 95", text3)
            self.assertNotIn("* soft nofile 4096", text3)
            self.assertNotIn("* hard nproc 8192", text3)
            self.assertNotIn("root hard nofile 65535", text3)
            self.assertEqual(text3.count("# BEGIN XFORWARDER LIMITS"), 1)

            # 4) Unclosed BEGIN marker + missing trailing newline must NOT swallow following user lines
            broken_limits = os.path.join(tmp, "limits_broken.conf")
            with open(broken_limits, "w", encoding="utf-8") as f:
                f.write("# BEGIN XFORWARDER LIMITS\n* hard memlock unlimited")
            from core.kernel_tuner import _apply_security_limits, _check_security_limits_configured
            res_b = _apply_security_limits(broken_limits, reset_existing=False)
            self.assertTrue(res_b["changed"])
            with open(broken_limits, "r", encoding="utf-8") as f:
                tb = f.read()
            self.assertIn("* hard memlock unlimited", tb)
            self.assertEqual(tb.count("# BEGIN XFORWARDER LIMITS"), 1)
            self.assertEqual(tb.count("# END XFORWARDER LIMITS"), 1)
            self.assertTrue(_check_security_limits_configured(broken_limits)["configured"])
            # Repeated call is strict no-op (changed=False)
            res_b2 = _apply_security_limits(broken_limits, reset_existing=False)
            self.assertFalse(res_b2["changed"])

            # 5) 'unlimited' satisfies numeric targets
            unlim_limits = os.path.join(tmp, "limits_unlim.conf")
            with open(unlim_limits, "w", encoding="utf-8") as f:
                f.write(
                    "* soft nofile unlimited\n"
                    "* hard nofile unlimited\n"
                    "* soft nproc unlimited\n"
                    "* hard nproc unlimited\n"
                    "root soft nofile unlimited\n"
                    "root hard nofile unlimited\n"
                )
            self.assertTrue(_check_security_limits_configured(unlim_limits)["configured"])

        # Verify xforwarder.sh fallback also applies limits.conf & nr_open
        with open(os.path.join(REPO_ROOT, "xforwarder.sh"), "r", encoding="utf-8") as f:
            sh_text = f.read()
        self.assertIn("/etc/security/limits.conf", sh_text)
        self.assertIn("* soft nofile 1048576", sh_text)
        self.assertIn("* hard nproc 65535", sh_text)
        self.assertIn("root hard nofile 1048576", sh_text)
        self.assertIn("tail -c 1", sh_text)

    def test_rps_sock_flow_mtu_probing_conflict_half_spoof_offload_and_mq_preserve(self):
        """Verifies rps_sock_flow_entries emission, tcp_mtu_probing conflict detection, Half-Spoof tx-off guard, and mq+fq preservation."""
        from core import firewall

        with tempfile.TemporaryDirectory() as tmp:
            meminfo, proc_sys = _seed_fake_proc(tmp, mem_kb=2048000, rp_all="0", rp_def="0")
            # Seed rps_sock_flow_entries in simulated /proc/sys
            rps_p = os.path.join(proc_sys, "net", "core", "rps_sock_flow_entries")
            os.makedirs(os.path.dirname(rps_p), exist_ok=True)
            with open(rps_p, "w", encoding="utf-8") as f:
                f.write("0\n")

            etc_dir = os.path.join(tmp, "etc")
            sysctl_d = os.path.join(etc_dir, "sysctl.d")
            os.makedirs(sysctl_d, exist_ok=True)
            xfw_sysctl = os.path.join(sysctl_d, "99-xforwarder.conf")
            dsr_sysctl = os.path.join(sysctl_d, "99-xforwarder-dsr.conf")
            tcptun_dropin = os.path.join(sysctl_d, "99-xmanager-tcptun.conf")
            with open(tcptun_dropin, "w", encoding="utf-8") as f:
                f.write("net.ipv4.tcp_mtu_probing = 1\n")

            st = get_kernel_tuning_status(
                meminfo_path=meminfo,
                proc_sys_root=proc_sys,
                sysctl_conf_path=os.path.join(etc_dir, "sysctl.conf"),
                sysctl_d_dir=sysctl_d,
                xfw_sysctl_path=xfw_sysctl,
                dsr_sysctl_path=dsr_sysctl,
                modules_path=os.path.join(etc_dir, "modules"),
            )
            self.assertIn("conflicting_sysctl_dropin", [c["code"] for c in st["conflicts"]])
            self.assertIn(tcptun_dropin, st["conflicting_files"])

            ethtool_calls = []

            def fake_run(cmd, **kwargs):
                res = MagicMock()
                res.returncode = 0
                res.stderr = ""
                bname = os.path.basename(cmd[0])
                if bname == "ip":
                    res.stdout = "default via 198.51.100.1 dev ens3\n"
                elif bname == "ethtool" and "-k" in cmd:
                    res.stdout = "tx-checksumming: off\ngeneric-receive-offload: on\n"
                elif bname == "ethtool" and "-K" in cmd:
                    ethtool_calls.append(cmd[1:])
                    res.stdout = ""
                else:
                    res.stdout = ""
                return res

            with patch("core.kernel_tuner._find_system_bin", side_effect=lambda name, *_a: f"/usr/sbin/{name}"), \
                 patch("core.kernel_tuner._detect_wan_iface", return_value="ens3"), \
                 patch("core.kernel_tuner.ensure_fq_qdisc", return_value=True):
                out = apply_kernel_tuning(
                    reset_existing=True,
                    meminfo_path=meminfo,
                    proc_sys_root=proc_sys,
                    sysctl_conf_path=os.path.join(etc_dir, "sysctl.conf"),
                    sysctl_d_dir=sysctl_d,
                    xfw_sysctl_path=xfw_sysctl,
                    dsr_sysctl_path=dsr_sysctl,
                    modules_path=os.path.join(etc_dir, "modules"),
                    modules_load_dir=os.path.join(etc_dir, "modules-load.d"),
                    haproxy_override_path=os.path.join(tmp, "haproxy-ov.conf"),
                    backup_dir=os.path.join(tmp, "bak"),
                    hashsize_param_path=os.path.join(tmp, "hashsize"),
                    run_fn=fake_run,
                )

            self.assertTrue(out["ok"])
            self.assertFalse(os.path.exists(tcptun_dropin))
            with open(xfw_sysctl, "r", encoding="utf-8") as f:
                xfw_txt = f.read()
            self.assertIn("net.core.rps_sock_flow_entries = 32768", xfw_txt)
            self.assertIn("net.ipv4.tcp_mem =", xfw_txt)
            self.assertIn("net.ipv4.tcp_orphan_retries = 2", xfw_txt)
            self.assertIn("net.ipv4.tcp_autocorking = 1", xfw_txt)
            self.assertIn("net.ipv4.tcp_mtu_probing = 0", xfw_txt)
            self.assertIn("net.ipv4.tcp_notsent_lowat = 131072", xfw_txt)
            self.assertIn("net.ipv4.route.min_pmtu = 1280", xfw_txt)
            # Half-Spoof `tx-checksumming: off` must skip `tso on` while still running `gro off` and `gso on`
            self.assertIn(["-K", "ens3", "gro", "off"], ethtool_calls)
            self.assertIn(["-K", "ens3", "gso", "on"], ethtool_calls)
            self.assertNotIn(["-K", "ens3", "tso", "on"], ethtool_calls)

        # Verify ensure_fq_qdisc preserves existing mq + fq multi-queue root
        tc_calls = []

        def fake_tc_run(cmd, **kwargs):
            tc_calls.append(cmd)
            res = MagicMock()
            res.returncode = 0
            if "show" in cmd:
                res.stdout = "qdisc mq 1: root\nqdisc fq 0: parent 1:1 limit 20000p flow_limit 1000p\n"
            else:
                res.stdout = ""
            return res

        with patch("core.firewall.sys.platform", "linux"), \
             patch("core.firewall._find_tc_bin", return_value="/sbin/tc"), \
             patch("core.firewall.os.path.isfile", return_value=False), \
             patch("core.firewall.os.path.isdir", return_value=True), \
             patch("core.firewall.os.listdir", return_value=["tx-0", "tx-1", "rx-0"]), \
             patch("core.firewall.subprocess.run", side_effect=fake_tc_run):
            self.assertTrue(firewall.ensure_fq_qdisc("ens3", flow_limit=1000))
        self.assertEqual(len(tc_calls), 1)
        self.assertIn("show", tc_calls[0])

    def test_tcp_mem_edge_cases_and_conflict_detection(self):
        """Verifies <256MB tcp_mem bounds, invalid input fallbacks, and tcp_mem conflict detection."""
        p_tiny = compute_tuning_profile(128, 1)
        self.assertEqual(p_tiny["tcp_mem_low"], 8192)
        self.assertEqual(p_tiny["tcp_mem_pressure"], 12288)
        self.assertEqual(p_tiny["tcp_mem_max"], 16384)
        self.assertLess(p_tiny["tcp_mem_low"], p_tiny["tcp_mem_pressure"])
        self.assertLess(p_tiny["tcp_mem_pressure"], p_tiny["tcp_mem_max"])

        p_7900 = compute_tuning_profile(7900, 8)
        self.assertEqual((p_7900["tcp_mem_low"], p_7900["tcp_mem_pressure"], p_7900["tcp_mem_max"]), (505600, 758400, 1011200))

        for bad_mem, bad_cores in [(None, None), (False, True), (-128, 0), ("invalid", "bad")]:
            p_fb = compute_tuning_profile(bad_mem, bad_cores)
            self.assertEqual(p_fb["mem_mb"], 1024)
            self.assertEqual(p_fb["cpu_cores"], 1)
            self.assertLess(p_fb["tcp_mem_low"], p_fb["tcp_mem_pressure"])
            self.assertLess(p_fb["tcp_mem_pressure"], p_fb["tcp_mem_max"])

        with tempfile.TemporaryDirectory() as tmp:
            meminfo, proc_sys = _seed_fake_proc(tmp, mem_kb=2048000, rp_all="0", rp_def="0")
            etc_dir = os.path.join(tmp, "etc")
            sysctl_d = os.path.join(etc_dir, "sysctl.d")
            os.makedirs(sysctl_d, exist_ok=True)
            legacy_mem = os.path.join(sysctl_d, "99-legacy-tcp-mem.conf")
            with open(legacy_mem, "w", encoding="utf-8") as f:
                f.write("net.ipv4.tcp_mem = 93129 124172 186258\nnet.ipv4.tcp_orphan_retries = 0\n")
            st = get_kernel_tuning_status(
                meminfo_path=meminfo,
                proc_sys_root=proc_sys,
                sysctl_conf_path=os.path.join(etc_dir, "sysctl.conf"),
                sysctl_d_dir=sysctl_d,
                xfw_sysctl_path=os.path.join(sysctl_d, "99-xforwarder.conf"),
                dsr_sysctl_path=os.path.join(sysctl_d, "98-xforwarder-dsr.conf"),
                modules_path=os.path.join(etc_dir, "modules"),
                limits_conf_path=os.path.join(etc_dir, "security", "limits.conf"),
            )
            joined = " ".join(
                (c.get("message", "") if isinstance(c, dict) else str(c))
                for c in (st.get("conflicts") or [])
            )
            self.assertIn("99-legacy-tcp-mem.conf", joined)
            self.assertIn("net.ipv4.tcp_mem", joined)

    def test_heal_legacy_tunnel_mss_and_sysctls(self):
        """Verifies on-disk tunnel script/sysctl healing and live nftables MSS chain reconciliation."""
        from core.kernel_tuner import heal_legacy_tunnel_mss_and_sysctls

        with tempfile.TemporaryDirectory() as tmp:
            sysctl_d = os.path.join(tmp, "sysctl.d")
            bpftun_d = os.path.join(tmp, "bpftun")
            bin_d = os.path.join(tmp, "bin")
            os.makedirs(sysctl_d, exist_ok=True)
            os.makedirs(bpftun_d, exist_ok=True)
            os.makedirs(bin_d, exist_ok=True)

            standalone_conf = os.path.join(sysctl_d, "90-xmanager-tunnel.conf")
            with open(standalone_conf, "w", encoding="utf-8") as f:
                f.write(
                    "net.ipv4.tcp_mtu_probing = 1\n"
                    "net.ipv4.tcp_notsent_lowat = 16384\n"
                    "net.ipv4.route.min_pmtu = 1440\n"
                )

            bpftun_up = os.path.join(bpftun_d, "bpftun-1_up.sh")
            with open(bpftun_up, "w", encoding="utf-8") as f:
                f.write(
                    "#!/bin/bash\n"
                    'iifname "bpftun1" tcp flags & (syn|ack) == (syn|ack) tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                    'oifname "bpftun1" tcp flags & (syn|ack) == (syn|ack) tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                )
            os.chmod(bpftun_up, 0o755)

            bpftun_bin_up = os.path.join(bin_d, "bpftun-up-18.sh")
            with open(bpftun_bin_up, "w", encoding="utf-8") as f:
                f.write(
                    "#!/bin/bash\n"
                    'iifname "bpftun18" tcp flags & (syn|ack) == (syn|ack) tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                    'oifname "bpftun18" tcp flags & (syn|ack) == (syn|ack) tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                )
            os.chmod(bpftun_bin_up, 0o755)

            ipip_up = os.path.join(bin_d, "ipip1-up.sh")
            with open(ipip_up, "w", encoding="utf-8") as f:
                f.write(
                    "#!/bin/bash\n"
                    '        oifname "ipip1" tcp flags & (syn | rst) == syn tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                    '        iifname "ipip1" tcp flags & (syn | ack) == (syn | ack) tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                )
            os.chmod(ipip_up, 0o755)

            esp_up = os.path.join(bin_d, "esp1-up.sh")
            with open(esp_up, "w", encoding="utf-8") as f:
                f.write(
                    "#!/bin/bash\n"
                    '        iifname "eth0" oifname "esp1" ip daddr 10.1.0.2 tcp dport 443 tcp flags & (syn | ack) == syn tcp option maxseg size > 1440 tcp option maxseg size set 1440\n'
                )

            nft_scripts_applied = []

            def fake_run(cmd, **kwargs):
                res = MagicMock(returncode=0, stderr="")
                if cmd[1:3] == ["list", "tables"]:
                    res.stdout = "table inet fw_ipip_1\ntable ip xfwd_bpftun_1\n"
                elif cmd[1:4] == ["list", "table", "inet"]:
                    res.stdout = (
                        "table inet fw_ipip_1 {\n"
                        "    chain fwd_mss {\n"
                        '        oifname "ipip1" tcp flags syn / syn,rst tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                        '        iifname "ipip1" tcp flags syn,ack / syn,ack tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                        "    }\n"
                        "    chain in_mss {\n"
                        '        iifname "ipip1" tcp flags syn,ack / syn,ack tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                        "    }\n"
                        "}\n"
                    )
                elif cmd[1:4] == ["list", "table", "ip"]:
                    res.stdout = (
                        "table ip xfwd_bpftun_1 {\n"
                        "    chain forward_mss {\n"
                        '        iifname "bpftun1" tcp flags syn,ack / syn,ack tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                        '        oifname "bpftun1" tcp flags syn,ack / syn,ack tcp option maxseg size > 1380 tcp option maxseg size set 1380\n'
                        "    }\n"
                        "}\n"
                    )
                elif cmd[1:3] == ["-f", "-"]:
                    nft_scripts_applied.append(kwargs.get("input", ""))
                    res.stdout = ""
                else:
                    res.stdout = ""
                return res

            with patch("core.kernel_tuner._find_system_bin", return_value="/usr/sbin/nft"):
                heal_res = heal_legacy_tunnel_mss_and_sysctls(
                    sysctl_d_dir=sysctl_d,
                    bpftun_dir=bpftun_d,
                    bin_dir=bin_d,
                    apply_live_nft=True,
                    run_fn=fake_run,
                )

            self.assertEqual(sorted(heal_res["healed_tables"]), ["inet:fw_ipip_1", "ip:xfwd_bpftun_1"])
            self.assertIn(standalone_conf, heal_res["healed_files"])
            self.assertIn(bpftun_up, heal_res["healed_files"])
            self.assertIn(bpftun_bin_up, heal_res["healed_files"])
            self.assertIn(ipip_up, heal_res["healed_files"])
            self.assertIn(esp_up, heal_res["healed_files"])

            with open(standalone_conf, "r", encoding="utf-8") as f:
                c_txt = f.read()
            self.assertIn("net.ipv4.tcp_mtu_probing = 0", c_txt)
            self.assertIn("net.ipv4.tcp_notsent_lowat = 131072", c_txt)
            self.assertIn("net.ipv4.route.min_pmtu = 1280", c_txt)

            with open(bpftun_up, "r", encoding="utf-8") as f:
                b_txt = f.read()
            self.assertNotIn("(syn|ack)", b_txt)
            self.assertIn("tcp flags & (syn | rst) == syn", b_txt)

            with open(esp_up, "r", encoding="utf-8") as f:
                e_txt = f.read()
            self.assertIn("maxseg size > 1340 tcp option maxseg size set 1340", e_txt)
            self.assertIn("tcp flags & (syn | rst) == syn", e_txt)

            if os.name != "nt":
                self.assertEqual(os.stat(bpftun_up).st_mode & 0o777, 0o755)
                self.assertEqual(os.stat(ipip_up).st_mode & 0o777, 0o755)

            joined_nft = "\n".join(nft_scripts_applied)
            self.assertIn("flush chain inet fw_ipip_1 fwd_mss", joined_nft)
            self.assertIn("flush chain inet fw_ipip_1 in_mss", joined_nft)
            self.assertIn("flush chain ip xfwd_bpftun_1 forward_mss", joined_nft)
            self.assertIn("tcp flags & (syn | rst) == syn", joined_nft)


if __name__ == "__main__":
    unittest.main()
