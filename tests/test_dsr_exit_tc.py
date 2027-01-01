#!/usr/bin/env python3
"""
Unit tests for `core/dsr_exit_spoof.c` and `core/dsr_exit_tc.py`.
Pure stdlib unittest + mocks (cross-platform: runs cleanly on Windows & Linux).
"""

import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import dsr_exit_tc as tc_mod


class TestDSRExitSpoofSource(unittest.TestCase):
    def test_ebpf_c_source_structure_and_guards(self):
        c_path = os.path.join(REPO_ROOT, "core", "dsr_exit_spoof.c")
        self.assertTrue(os.path.isfile(c_path), "core/dsr_exit_spoof.c must exist")
        with open(c_path, "rb") as f:
            raw = f.read()
        self.assertNotIn(b"\r\n", raw, "eBPF C source must use LF line endings")
        src = raw.decode("utf-8")

        for marker in (
            'SEC("tc_egress_eth")',
            'SEC("tc_egress_l3")',
            'SEC(".maps")',
            'SEC("maps")',
            "BPF_F_PSEUDO_HDR",
            "TCP_FLAG_SYN | TCP_FLAG_ACK",
            "bpf_l3_csum_replace",
            "bpf_l4_csum_replace",
            "bpf_skb_load_bytes",
            "ETH_P_8021Q",
            "ETH_P_8021AD",
            "xfwd_dsr_spoof",
            "xfwd_dsr_stat",
            "_Static_assert(sizeof(struct dsr_spoof_key) == 8",
            "_Static_assert(sizeof(struct dsr_spoof_val) == 8",
            'SEC("license")',
        ):
            self.assertIn(marker, src, f"Missing required marker in dsr_exit_spoof.c: {marker}")


class TestDSRExitTCController(unittest.TestCase):
    def test_pack_spoof_key_and_val(self):
        k = tc_mod.pack_spoof_key("10.92.4.2", 443)
        self.assertEqual(len(k), 8)
        ip_b, port, pad = struct.unpack("!4sHH", k)
        self.assertEqual(socket.inet_ntoa(ip_b), "10.92.4.2")
        self.assertEqual(port, 443)
        self.assertEqual(pad, 0)

        # Same port -> rewrite_sport == 0 (flags stored in host byte order to match C u16)
        v_same = tc_mod.pack_spoof_val("109.122.251.102", 443, 443)
        self.assertEqual(len(v_same), 8)
        sip_b, rport = struct.unpack("!4sH", v_same[:6])
        flags = struct.unpack("=H", v_same[6:8])[0]
        self.assertEqual(socket.inet_ntoa(sip_b), "109.122.251.102")
        self.assertEqual(rport, 0)
        self.assertEqual(flags, 1)

        # Different port -> rewrite_sport == client_port
        v_diff = tc_mod.pack_spoof_val("109.122.251.102", 8443, 443)
        rport_d = struct.unpack("!H", v_diff[4:6])[0]
        flags_d = struct.unpack("=H", v_diff[6:8])[0]
        self.assertEqual(rport_d, 8443)
        self.assertEqual(flags_d, 1)

    def test_is_l3_interface_and_discover_detour_ifaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "eth0"))
            with open(os.path.join(tmp, "eth0", "type"), "w", encoding="utf-8") as f:
                f.write("1\n")
            os.makedirs(os.path.join(tmp, "detourch0"))
            with open(os.path.join(tmp, "detourch0", "type"), "w", encoding="utf-8") as f:
                f.write("768\n")
            os.makedirs(os.path.join(tmp, "detourfra6"))
            with open(os.path.join(tmp, "detourfra6", "type"), "w", encoding="utf-8") as f:
                f.write("768\n")
            os.makedirs(os.path.join(tmp, "bpftun1"))

            self.assertFalse(tc_mod.is_l3_interface("eth0", sys_net_dir=tmp))
            self.assertTrue(tc_mod.is_l3_interface("detourch0", sys_net_dir=tmp))
            self.assertTrue(tc_mod.is_l3_interface("detourfra6", sys_net_dir=tmp))
            self.assertFalse(tc_mod.is_l3_interface("../etc", sys_net_dir=tmp))
            self.assertEqual(tc_mod.discover_detour_ifaces(sys_net_dir=tmp), ["detourch0", "detourfra6"])

    def test_compile_cache_hit_and_btf_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "dsr_exit_spoof.c")
            lib_dir = os.path.join(tmp, "lib")
            with open(src, "w", encoding="utf-8") as f:
                f.write("int x;\n")
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                out_idx = cmd.index("-o") + 1
                with open(cmd[out_idx], "wb") as f:
                    f.write(b"\x7fELF")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(tc_mod, "_find_bin", return_value="/usr/bin/clang"), \
                 patch.object(tc_mod.subprocess, "run", side_effect=fake_run):
                ok1, obj1 = tc_mod.ensure_bpf_object_compiled(True, src_path=src, lib_dir=lib_dir)
                self.assertTrue(ok1, obj1)
                self.assertTrue(obj1.endswith("dsr_exit_spoof_btf.o"))
                self.assertIn("-DXFWD_LIBBPF", calls[0])
                # Second call must hit SHA-256 cache without invoking clang
                ok2, obj2 = tc_mod.ensure_bpf_object_compiled(True, src_path=src, lib_dir=lib_dir)
                self.assertTrue(ok2)
                self.assertEqual(obj1, obj2)
                self.assertEqual(len(calls), 1)
                # Legacy build uses separate object without -DXFWD_LIBBPF
                ok3, obj3 = tc_mod.ensure_bpf_object_compiled(False, src_path=src, lib_dir=lib_dir)
                self.assertTrue(ok3)
                self.assertTrue(obj3.endswith("dsr_exit_spoof.o"))
                self.assertNotIn("-DXFWD_LIBBPF", calls[1])

    def test_sync_spoof_map_diff_and_cleanup_never_deletes_clsact(self):
        # Verify diff sync inserts new keys and deletes stale keys
        stale_k = tc_mod.pack_spoof_key("10.92.9.2", 9999)
        keep_k = tc_mod.pack_spoof_key("10.92.4.2", 443)
        store = {stale_k: b"\x00" * 8}
        deleted = []
        updated = {}
        closed = []

        def fake_get_next(fd, key, key_size=8):
            keys = list(store.keys())
            if key is None:
                return keys[0] if keys else None
            idx = keys.index(key)
            return keys[idx + 1] if idx + 1 < len(keys) else None

        with patch.object(tc_mod, "_bpf_obj_get", return_value=42), \
             patch.object(tc_mod, "_bpf_map_get_next_key", side_effect=fake_get_next), \
             patch.object(tc_mod, "_bpf_map_update", side_effect=lambda fd, k, v, f: updated.__setitem__(k, v)), \
             patch.object(tc_mod, "_bpf_map_delete", side_effect=lambda fd, k: deleted.append(k)), \
             patch.object(tc_mod.os, "close", side_effect=lambda fd: closed.append(fd)):
            ok, err = tc_mod.sync_spoof_map("/sys/fs/bpf/tc/globals/xfwd_dsr_spoof", [
                {"tunnel_ip": "10.92.4.2", "backend_port": 443, "spoof_ip": "109.122.251.102", "client_port": 443},
            ])
        self.assertTrue(ok, err)
        self.assertIn(keep_k, updated)
        self.assertEqual(deleted, [stale_k])
        self.assertEqual(closed, [42])

        # Verify cleanup_dsr_exit_tc removes ONLY `filter del ... egress pref 50`, NEVER `qdisc del`
        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "dsr_exit_tc.json")
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({
                    "wan_iface": "eth0",
                    "attached_ifaces": ["eth0", "detourch0"],
                    "entries": [{"tunnel_ip": "10.92.4.2", "backend_port": 443, "spoof_ip": "109.122.251.102", "client_port": 443}],
                }, f)
            tc_cmds = []

            def fake_run(cmd, **kwargs):
                tc_cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(tc_mod, "_find_bin", return_value="/sbin/tc"), \
                 patch.object(tc_mod, "_cleanup_pinned_maps"), \
                 patch.object(tc_mod.subprocess, "run", side_effect=fake_run):
                tc_mod.cleanup_dsr_exit_tc(state_path=state_path)

            self.assertEqual(len(tc_cmds), 2)
            for cmd in tc_cmds:
                self.assertIn("filter", cmd)
                self.assertIn("del", cmd)
                self.assertIn("egress", cmd)
                self.assertIn("pref", cmd)
                self.assertIn("50", cmd)
                self.assertNotIn("qdisc", cmd)
            self.assertFalse(os.path.exists(state_path))

    def test_ensure_dsr_exit_tc_attaches_eth_and_l3_and_reconciles_new_detour(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys_net = os.path.join(tmp, "net")
            os.makedirs(os.path.join(sys_net, "eth0"))
            with open(os.path.join(sys_net, "eth0", "type"), "w", encoding="utf-8") as f:
                f.write("1\n")
            os.makedirs(os.path.join(sys_net, "detourch0"))
            with open(os.path.join(sys_net, "detourch0", "type"), "w", encoding="utf-8") as f:
                f.write("768\n")
            obj_path = os.path.join(tmp, "dsr_exit_spoof_btf.o")
            with open(obj_path, "wb") as f:
                f.write(b"\x7fELF")
            state_path = os.path.join(tmp, "state.json")
            cmds = []

            def fake_run(cmd, **kwargs):
                cmds.append(cmd)
                if "qdisc" in cmd and "show" in cmd:
                    # Simulate existing clsact on eth0 (e.g. bpftun) and missing on detourch0
                    out = "qdisc clsact ffff: parent ffff:fff1\n" if "eth0" in cmd else ""
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                if "filter" in cmd and "show" in cmd:
                    # Pretend eth0 already has pref 50, detourfra6 missing
                    out = "filter protocol all pref 50 bpf\n" if "eth0" in cmd else ""
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(tc_mod.sys, "platform", "linux"), \
                 patch.object(tc_mod, "_find_bin", return_value="/sbin/tc"), \
                 patch.object(tc_mod, "_get_bpf_syscall_nr", return_value=321), \
                 patch.object(tc_mod, "detect_tc_uses_libbpf", return_value=True), \
                 patch.object(tc_mod, "ensure_bpf_object_compiled", return_value=(True, obj_path)), \
                 patch.object(tc_mod, "ensure_bpffs_mounted", return_value=True), \
                 patch.object(tc_mod, "_locate_pin_path", return_value="/sys/fs/bpf/tc/globals/xfwd_dsr_spoof"), \
                 patch.object(tc_mod, "sync_spoof_map", return_value=(True, None)), \
                 patch.object(tc_mod.os.path, "exists", side_effect=lambda p: True), \
                 patch.object(tc_mod.subprocess, "run", side_effect=fake_run):
                ok, err = tc_mod.ensure_dsr_exit_tc(
                    "eth0",
                    [{"tunnel_ip": "10.92.4.2", "backend_port": 443, "spoof_ip": "109.122.251.102", "client_port": 443}],
                    state_path=state_path,
                    sys_net_dir=sys_net,
                )
                self.assertTrue(ok, err)

                # eth0 already had clsact so must NOT run `qdisc add dev eth0 clsact`
                self.assertFalse(any(c[:5] == ["/sbin/tc", "qdisc", "add", "dev", "eth0"] for c in cmds))
                # detourch0 did NOT have clsact so MUST add it
                self.assertTrue(any(c[:5] == ["/sbin/tc", "qdisc", "add", "dev", "detourch0"] for c in cmds))
                # Check exact eBPF sections per interface type
                self.assertTrue(any("eth0" in c and "tc_egress_eth" in c for c in cmds))
                self.assertTrue(any("detourch0" in c and "tc_egress_l3" in c for c in cmds))

                # Now simulate a newly created RAM-only detourfra6 and reconcile
                os.makedirs(os.path.join(sys_net, "detourfra6"))
                with open(os.path.join(sys_net, "detourfra6", "type"), "w", encoding="utf-8") as f:
                    f.write("768\n")
                cmds.clear()
                repaired = tc_mod.reconcile_dsr_exit_tc(state_path=state_path, sys_net_dir=sys_net)
                self.assertTrue(repaired)
                self.assertTrue(any("detourfra6" in c and "tc_egress_l3" in c for c in cmds))

    def test_pack_bounds_cpu_count_and_per_line_pref_check(self):
        with self.assertRaises(ValueError):
            tc_mod.pack_spoof_key("10.92.4.2", 0)
        with self.assertRaises(ValueError):
            tc_mod.pack_spoof_key("10.92.4.2", 70000)
        with self.assertRaises(ValueError):
            tc_mod.pack_spoof_val("109.122.251.102", 0, 443)
        with self.assertRaises(ValueError):
            tc_mod.pack_spoof_val("109.122.251.102", 443, 70000)

        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "possible")
            with open(p, "w", encoding="utf-8") as f:
                f.write("0,2-3\n")
            self.assertEqual(tc_mod._get_possible_cpu_count(p), 3)
            with open(p, "w", encoding="utf-8") as f:
                f.write("0-7\n")
            self.assertEqual(tc_mod._get_possible_cpu_count(p), 8)

        # Fake per-CPU lookup sum across 4 CPUs
        vals = [10, 20, 30, 40]
        raw_vals = struct.pack("<4Q", *vals)

        def fake_sys(cmd, attr):
            # attr[16..24] holds pointer to v_buf
            v_ptr = struct.unpack_from("Q", attr, 16)[0]
            import ctypes
            ctypes.memmove(v_ptr, raw_vals, len(raw_vals))
            return 0

        with patch.object(tc_mod, "_bpf_syscall", side_effect=fake_sys):
            self.assertEqual(tc_mod._bpf_map_lookup_percpu_sum(7, 0, num_cpus=4), 100)

        # Per-line pref check: non-BPF at pref 50 + BPF at pref 101 must return False
        mixed_out = (
            "filter protocol all pref 50 u32 chain 0\n"
            "filter protocol all pref 101 bpf chain 0\n"
        )
        with patch.object(tc_mod.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, mixed_out, "")):
            self.assertFalse(tc_mod._tc_has_egress_pref("/sbin/tc", "eth0", pref=50))
        ok_out = "filter protocol all pref 50 bpf chain 0 handle 0x1\n"
        with patch.object(tc_mod.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, ok_out, "")):
            self.assertTrue(tc_mod._tc_has_egress_pref("/sbin/tc", "eth0", pref=50))

    def test_sync_no_prune_and_ensure_rollback_on_pin_or_map_failure(self):
        stale_k = tc_mod.pack_spoof_key("10.92.9.2", 9999)
        deleted = []
        updated = {}
        with patch.object(tc_mod, "_bpf_obj_get", return_value=42), \
             patch.object(tc_mod, "_bpf_map_get_next_key", side_effect=[stale_k, None]), \
             patch.object(tc_mod, "_bpf_map_update", side_effect=lambda fd, k, v, f: updated.__setitem__(k, v)), \
             patch.object(tc_mod, "_bpf_map_delete", side_effect=lambda fd, k: deleted.append(k)), \
             patch.object(tc_mod.os, "close"):
            ok, err = tc_mod.sync_spoof_map(
                "/sys/fs/bpf/tc/globals/xfwd_dsr_spoof",
                [{"tunnel_ip": "10.92.4.2", "backend_port": 443, "spoof_ip": "109.122.251.102", "client_port": 443}],
                prune_stale=False,
            )
        self.assertTrue(ok, err)
        self.assertEqual(deleted, [])
        self.assertEqual(len(updated), 1)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "state.json")
            obj_path = os.path.join(tmp, "dsr_exit_spoof_btf.o")
            with open(obj_path, "wb") as f:
                f.write(b"\x7fELF")
            detached = []

            with patch.object(tc_mod.sys, "platform", "linux"), \
                 patch.object(tc_mod, "_find_bin", return_value="/sbin/tc"), \
                 patch.object(tc_mod, "_get_bpf_syscall_nr", return_value=321), \
                 patch.object(tc_mod, "detect_tc_uses_libbpf", return_value=True), \
                 patch.object(tc_mod, "ensure_bpf_object_compiled", return_value=(True, obj_path)), \
                 patch.object(tc_mod, "ensure_bpffs_mounted", return_value=True), \
                 patch.object(tc_mod, "discover_detour_ifaces", return_value=[]), \
                 patch.object(tc_mod, "attach_tc_egress_filter", return_value=(True, None)), \
                 patch.object(tc_mod, "detach_tc_egress_filter", side_effect=lambda tc, iface, pref=50: detached.append(iface)), \
                 patch.object(tc_mod, "_locate_pin_path", return_value=None):
                ok_pin, err_pin = tc_mod.ensure_dsr_exit_tc(
                    "eth0",
                    [{"tunnel_ip": "10.92.4.2", "backend_port": 443, "spoof_ip": "109.122.251.102", "client_port": 443}],
                    state_path=state_path,
                )
            self.assertFalse(ok_pin)
            self.assertIn("not found", err_pin)
            self.assertEqual(detached, ["eth0"])

            detached.clear()
            with patch.object(tc_mod.sys, "platform", "linux"), \
                 patch.object(tc_mod, "_find_bin", return_value="/sbin/tc"), \
                 patch.object(tc_mod, "_get_bpf_syscall_nr", return_value=321), \
                 patch.object(tc_mod, "detect_tc_uses_libbpf", return_value=True), \
                 patch.object(tc_mod, "ensure_bpf_object_compiled", return_value=(True, obj_path)), \
                 patch.object(tc_mod, "ensure_bpffs_mounted", return_value=True), \
                 patch.object(tc_mod, "discover_detour_ifaces", return_value=[]), \
                 patch.object(tc_mod, "attach_tc_egress_filter", return_value=(True, None)), \
                 patch.object(tc_mod, "detach_tc_egress_filter", side_effect=lambda tc, iface, pref=50: detached.append(iface)), \
                 patch.object(tc_mod, "_locate_pin_path", return_value="/sys/fs/bpf/tc/globals/xfwd_dsr_spoof"), \
                 patch.object(tc_mod, "sync_spoof_map", return_value=(False, "map boom")):
                ok_map, err_map = tc_mod.ensure_dsr_exit_tc(
                    "eth0",
                    [{"tunnel_ip": "10.92.4.2", "backend_port": 443, "spoof_ip": "109.122.251.102", "client_port": 443}],
                    state_path=state_path,
                )
            self.assertFalse(ok_map)
            self.assertEqual(err_map, "map boom")
            self.assertEqual(detached, ["eth0"])

    def test_multi_ingress_three_tunnels_same_backend_port_no_overwrite_or_wrong_prune(self):
        # 3 distinct tunnel IPs sharing client_port=4001, backend_port=4001, spoof_ip=79.175.189.52
        entries_3 = [
            {"tunnel_ip": "10.80.27.2", "backend_port": 4001, "spoof_ip": "79.175.189.52", "client_port": 4001},
            {"tunnel_ip": "10.92.27.2", "backend_port": 4001, "spoof_ip": "79.175.189.52", "client_port": 4001},
            {"tunnel_ip": "10.88.27.2", "backend_port": 4001, "spoof_ip": "79.175.189.52", "client_port": 4001},
        ]
        norm = tc_mod._normalize_entries(entries_3)
        self.assertEqual(len(norm), 3)
        self.assertEqual([e["tunnel_ip"] for e in norm], ["10.80.27.2", "10.88.27.2", "10.92.27.2"])

        store = {}
        k_gre = tc_mod.pack_spoof_key("10.80.27.2", 4001)
        k_bpf = tc_mod.pack_spoof_key("10.92.27.2", 4001)
        k_tcp = tc_mod.pack_spoof_key("10.88.27.2", 4001)
        self.assertEqual(len({k_gre, k_bpf, k_tcp}), 3)

        def fake_get_next(fd, key, key_size=8):
            keys = list(store.keys())
            if key is None:
                return keys[0] if keys else None
            idx = keys.index(key)
            return keys[idx + 1] if idx + 1 < len(keys) else None

        with tempfile.TemporaryDirectory() as tmp:
            state_path = os.path.join(tmp, "dsr_exit_tc.json")
            with open(state_path, "w", encoding="utf-8") as f:
                json.dump({"pin_path": "/sys/fs/bpf/tc/globals/xfwd_dsr_spoof", "entries": []}, f)
            with patch.object(tc_mod.sys, "platform", "linux"), \
                 patch.object(tc_mod, "_bpf_obj_get", return_value=7), \
                 patch.object(tc_mod, "_bpf_map_get_next_key", side_effect=fake_get_next), \
                 patch.object(tc_mod, "_bpf_map_update", side_effect=lambda fd, k, v, fl: store.__setitem__(k, v)), \
                 patch.object(tc_mod, "_bpf_map_delete", side_effect=lambda fd, k: store.pop(k, None)), \
                 patch.object(tc_mod.os, "close"):
                ok1, err1 = tc_mod.prune_dsr_exit_tc_map(entries_3, state_path=state_path)
                self.assertTrue(ok1, err1)
                self.assertEqual(set(store.keys()), {k_gre, k_bpf, k_tcp})
                saved1 = json.load(open(state_path, encoding="utf-8"))
                self.assertEqual(len(saved1["entries"]), 3)

                # Removing tcptun27 must prune ONLY k_tcp while preserving gre27 and bpftun27
                ok2, err2 = tc_mod.prune_dsr_exit_tc_map(entries_3[:2], state_path=state_path)
                self.assertTrue(ok2, err2)
                self.assertEqual(set(store.keys()), {k_gre, k_bpf})
                saved2 = json.load(open(state_path, encoding="utf-8"))
                self.assertEqual([e["tunnel_ip"] for e in saved2["entries"]], ["10.80.27.2", "10.92.27.2"])


if __name__ == "__main__":
    unittest.main()
