#!/usr/bin/env python3
"""
Unit tests for XForwarder Traffic Accounting Subsystem (core/traffic.py).
Standard library unittest only.
"""

import os
import sys
import time
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, MagicMock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.traffic import (
    parse_proc_net_dev,
    parse_haproxy_stats_csv,
    parse_nftables_counters_json,
    init_traffic_db,
    TrafficCollector,
    get_traffic_summary,
    get_traffic_timeseries,
    reset_traffic_counter,
    prune_old_traffic_records
)


SAMPLE_PROC_NET_DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1250000    5000    0    0    0     0          0         0  1250000    5000    0    0    0     0       0          0
  eth0: 9540000000 6800000    0    0    0     0          0         0 14200000000 7200000    0    0    0     0       0          0
  gre1: 2147483648 1500000    0    0    0     0          0         0  4294967296 2800000    0    0    0     0       0          0
 ipip1: 104857600  120000    0    0    0     0          0         0   209715200  210000    0    0    0     0       0          0
"""

SAMPLE_HAPROXY_STATS_CSV = """# pxname,svname,qcur,qmax,scur,smax,slim,spkt,bin,bout,dreq,dresp,ereq,econ,eresp,wretr,wredis,status,weight,act,bck,chkfail,chkdown,lastchg,downtime,qlimit,pid,iid,sid,throttle,lbtot,tracked,type,rate,rate_lim,rate_max,check_status,check_code,check_duration,hrsp_1xx,hrsp_2xx,hrsp_3xx,hrsp_4xx,hrsp_5xx,hrsp_other,hanafail,req_rate,req_rate_max,req_tot,cli_abrt,srv_abrt,comp_in,comp_out,comp_byp,comp_rsp,lastsess,last_chk,last_agt,qtime,ctime,rtime,ttime,agent_status,agent_code,agent_duration,
xfwd_standby,FRONTEND,,,0,0,100000,0,0,0,0,0,0,,,,,OPEN,,,,,,,,,1,1,0,,,,0,0,0,0,,,,0,0,0,0,0,0,,0,0,0,,,0,0,0,0,,,,,,,,
fwd_443,FRONTEND,,,2,45,100000,1200,1073741824,3221225472,0,0,0,,,,,OPEN,,,,,,,,,1,2,0,,,,0,5,0,25,,,,0,0,0,0,0,0,,5,25,450,,,0,0,0,0,,,,,,,,
fwd_443,srv_443,0,0,2,45,,1200,1073741824,3221225472,,0,,0,0,0,0,no check,1,1,0,,,,,,1,2,1,,450,,2,5,,25,,,,0,0,0,0,0,0,0,,,,0,0,,,,,,,,
fwd_8080,FRONTEND,,,0,12,100000,300,52428800,104857600,0,0,0,,,,,OPEN,,,,,,,,,1,3,0,,,,0,1,0,10,,,,0,0,0,0,0,0,,1,10,120,,,0,0,0,0,,,,,,,,
fwd_8080,srv_8080,0,0,0,12,,300,52428800,104857600,,0,,0,0,0,0,no check,1,1,0,,,,,,1,3,1,,120,,2,1,,10,,,,0,0,0,0,0,0,0,,,,0,0,,,,,,,,
"""

SAMPLE_NFTABLES_COUNTERS_JSON = """{
  "nftables": [
    {"metainfo": {"version": "0.9.8", "release_name": "E发布的", "json_schema_version": 1}},
    {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_in_443", "handle": 1, "packets": 5000, "bytes": 524288000}},
    {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_out_443", "handle": 2, "packets": 9000, "bytes": 1572864000}},
    {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_in_9090", "handle": 3, "packets": 800, "bytes": 83886080}},
    {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_out_9090", "handle": 4, "packets": 1200, "bytes": 125829120}}
  ]
}"""


class TestTrafficSubsystem(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test_traffic.db")
        init_traffic_db(self.db_path)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_parse_proc_net_dev(self):
        """Validates parsing of /proc/net/dev lines into interface rx/tx bytes."""
        stats = parse_proc_net_dev(SAMPLE_PROC_NET_DEV)
        self.assertIn("eth0", stats)
        self.assertIn("gre1", stats)
        self.assertIn("ipip1", stats)

        self.assertEqual(stats["gre1"]["rx_bytes"], 2147483648)
        self.assertEqual(stats["gre1"]["tx_bytes"], 4294967296)
        self.assertEqual(stats["ipip1"]["rx_bytes"], 104857600)
        self.assertEqual(stats["ipip1"]["tx_bytes"], 209715200)

    def test_parse_haproxy_stats_csv(self):
        """Validates parsing of HAProxy CSV stats output extracting bin and bout per port."""
        stats = parse_haproxy_stats_csv(SAMPLE_HAPROXY_STATS_CSV)
        self.assertIn(443, stats)
        self.assertIn(8080, stats)

        # Port 443: bin=1073741824 (1GB rx), bout=3221225472 (3GB tx)
        self.assertEqual(stats[443]["rx_bytes"], 1073741824)
        self.assertEqual(stats[443]["tx_bytes"], 3221225472)

        # Port 8080: bin=52428800 (50MB rx), bout=104857600 (100MB tx)
        self.assertEqual(stats[8080]["rx_bytes"], 52428800)
        self.assertEqual(stats[8080]["tx_bytes"], 104857600)

    def test_parse_nftables_counters_json(self):
        """Validates parsing of nft -j list counters extracting cnt_in and cnt_out."""
        stats = parse_nftables_counters_json(SAMPLE_NFTABLES_COUNTERS_JSON)
        self.assertIn(443, stats)
        self.assertIn(9090, stats)

        self.assertEqual(stats[443]["rx_bytes"], 524288000)
        self.assertEqual(stats[443]["tx_bytes"], 1572864000)
        self.assertEqual(stats[9090]["rx_bytes"], 83886080)
        self.assertEqual(stats[9090]["tx_bytes"], 125829120)

    def test_traffic_collector_delta_and_persistence(self):
        """Tests that TrafficCollector computes deltas and handles initial baseline without inflating."""
        collector = TrafficCollector(db_path=self.db_path)

        # Cycle 1: Initial baseline run (deltas should be 0 so no artificial jump)
        with patch("core.traffic.read_haproxy_port_stats", return_value={443: {"rx_bytes": 1000, "tx_bytes": 2000}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={}), \
             patch("core.traffic.read_proc_net_dev", return_value={"gre1": {"rx_bytes": 5000, "tx_bytes": 6000}}):
            res1 = collector.collect_cycle(ports=[443], tunnel_ifaces=["gre1"])
            self.assertEqual(res1["entities_updated"], 0)

        # Cycle 2: Traffic arrives (+500 rx, +1000 tx on port 443; +200 rx, +300 tx on gre1)
        with patch("core.traffic.read_haproxy_port_stats", return_value={443: {"rx_bytes": 1500, "tx_bytes": 3000}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={}), \
             patch("core.traffic.read_proc_net_dev", return_value={"gre1": {"rx_bytes": 5200, "tx_bytes": 6300}}):
            res2 = collector.collect_cycle(ports=[443], tunnel_ifaces=["gre1"])
            self.assertGreaterEqual(res2["entities_updated"], 2)

        # Verify SQLite contents
        summary = get_traffic_summary(period="24h", db_path=self.db_path)
        self.assertEqual(summary["total_rx"], 500 + 200)
        self.assertEqual(summary["total_tx"], 1000 + 300)
        self.assertEqual(summary["total_bytes"], 2000)

        self.assertIn("port:443", summary["entities"])
        self.assertEqual(summary["entities"]["port:443"]["rx_bytes"], 500)
        self.assertEqual(summary["entities"]["port:443"]["tx_bytes"], 1000)

        self.assertIn("tunnel:gre1", summary["entities"])
        self.assertEqual(summary["entities"]["tunnel:gre1"]["rx_bytes"], 200)
        self.assertEqual(summary["entities"]["tunnel:gre1"]["tx_bytes"], 300)

    def test_delta_handling_on_reboot_and_reload(self):
        """Verifies that when HAProxy or kernel counters reset to lower value, delta engine handles it smoothly."""
        collector = TrafficCollector(db_path=self.db_path)

        # Baseline
        with patch("core.traffic.read_haproxy_port_stats", return_value={443: {"rx_bytes": 10000, "tx_bytes": 20000}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={}), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[443])

        # Service reloaded: raw counter reset to 300 rx and 500 tx
        with patch("core.traffic.read_haproxy_port_stats", return_value={443: {"rx_bytes": 300, "tx_bytes": 500}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={}), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            res = collector.collect_cycle(ports=[443])
            # Delta should be 300 and 500, not negative!
            self.assertEqual(res["deltas"]["port:443"]["rx"], 300)
            self.assertEqual(res["deltas"]["port:443"]["tx"], 500)

        summary = get_traffic_summary(period="24h", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(summary["total_rx"], 300)
        self.assertEqual(summary["total_tx"], 500)

    def test_reset_traffic_counter_cycle_and_wipe(self):
        """Tests reset_traffic_counter: billing cycle resets to 0 while history remains intact, and wipe_history removes rows."""
        collector = TrafficCollector(db_path=self.db_path)

        # Insert some traffic
        with patch("core.traffic.read_haproxy_port_stats", return_value={443: {"rx_bytes": 0, "tx_bytes": 0}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={}), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[443])

        with patch("core.traffic.read_haproxy_port_stats", return_value={443: {"rx_bytes": 1000, "tx_bytes": 2000}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={}), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[443])

        # Prior to reset
        s_before = get_traffic_summary(period="24h", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(s_before["cycle_bytes"], 3000)
        self.assertEqual(s_before["total_bytes"], 3000)

        # Execute Cycle Reset (wipe_history=False)
        reset_res = reset_traffic_counter(entity_type="port", entity_id="443", wipe_history=False, db_path=self.db_path)
        self.assertTrue(reset_res["success"])

        # After cycle reset: cycle_bytes is reset, total_bytes is preserved!
        s_after = get_traffic_summary(period="24h", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(s_after["cycle_bytes"], 0)
        self.assertEqual(s_after["total_bytes"], 3000)

        # Now wipe completely
        wipe_res = reset_traffic_counter(entity_type="port", entity_id="443", wipe_history=True, db_path=self.db_path)
        self.assertTrue(wipe_res["success"])

        s_wiped = get_traffic_summary(period="24h", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(s_wiped["total_bytes"], 0)

    def test_get_traffic_timeseries(self):
        """Verifies that get_traffic_timeseries returns chronological buckets."""
        now = time.time()
        hour_start = int(now // 3600) * 3600

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes)
            VALUES ('port', '443', ?, 100, 200, 300);
        """, (hour_start,))
        conn.commit()
        conn.close()

        ts = get_traffic_timeseries(period="24h", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(len(ts), 1)
        self.assertEqual(ts[0]["rx_bytes"], 100)
        self.assertEqual(ts[0]["tx_bytes"], 200)
        self.assertEqual(ts[0]["total_bytes"], 300)

    def test_get_traffic_timeseries_30d_fill_gaps(self):
        """Verifies opt-in fill_gaps=True pads missing days to 30 calendar days without breaking sparse mode."""
        from datetime import datetime, timedelta

        today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        five_days_ago_ts = int((today_start - timedelta(days=5)).timestamp()) + 3600
        today_ts = int(today_start.timestamp()) + 3600

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes, overhead_bytes) VALUES ('port', '443', ?, 1200, 3400, 4600, 150);",
            (five_days_ago_ts,),
        )
        cursor.execute(
            "INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes, overhead_bytes) VALUES ('port', '443', ?, 500, 500, 1000, 0);",
            (today_ts,),
        )
        conn.commit()
        conn.close()

        # Default sparse mode preserves only recorded days
        sparse = get_traffic_timeseries(period="30d", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(len(sparse), 2)

        # Opt-in fill_gaps=True returns exact 30 calendar days ending today
        filled = get_traffic_timeseries(period="30d", entity_type="port", entity_id="443", db_path=self.db_path, fill_gaps=True)
        self.assertEqual(len(filled), 30)
        self.assertEqual(filled[-1]["total_bytes"], 1000)
        self.assertEqual(filled[-6]["total_bytes"], 4600)
        self.assertEqual(filled[-6]["overhead_bytes"], 150)
        self.assertEqual(filled[0]["total_bytes"], 0)

        # Non-existent DB with fill_gaps=True also returns 30 zero-filled calendar days
        missing_db = self.db_path + ".missing"
        filled_empty = get_traffic_timeseries(period="30d", db_path=missing_db, fill_gaps=True)
        self.assertEqual(len(filled_empty), 30)
        self.assertTrue(all(row["total_bytes"] == 0 for row in filled_empty))

        # Calendar-aligned summary matches 30-day window sum (excludes day -30 before start_day midnight)
        thirty_days_ago_midnight = int((today_start - timedelta(days=30)).timestamp())
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes, overhead_bytes) VALUES ('port', '443', ?, 9000, 9000, 18000, 0);",
            (thirty_days_ago_midnight + 3600 * 23,),
        )
        conn.commit()
        conn.close()

        aligned_sum = get_traffic_summary(period="30d", entity_type="port", entity_id="443", db_path=self.db_path, align_calendar=True)
        ts_sum = sum(row["total_bytes"] for row in get_traffic_timeseries(period="30d", entity_type="port", entity_id="443", db_path=self.db_path, fill_gaps=True))
        self.assertEqual(aligned_sum["total_bytes"], 5600)
        self.assertEqual(aligned_sum["total_bytes"], ts_sum)

    def test_prune_old_traffic_records(self):
        """Verifies that prune_old_traffic_records removes rows older than retention days."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        old_time = int(time.time() - (100 * 86400))  # 100 days old
        cursor.execute("""
            INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes)
            VALUES ('port', '443', ?, 50, 50, 100);
        """, (old_time,))
        conn.commit()
        conn.close()

        deleted = prune_old_traffic_records(retention_days=90, db_path=self.db_path)
        self.assertEqual(deleted, 1)


    def test_api_traffic_endpoints(self):
        """Tests that web_server exposes /api/traffic/summary, timeseries, and reset endpoints with auth."""
        from core.web_server import XForwarderWebHandler
        handler = MagicMock()
        handler.headers = {"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"}
        handler.is_authenticated.return_value = True
        handler.check_origin.return_value = True

        # Test GET summary
        handler.path = "/api/traffic/summary?period=24h"
        handler.resolve_path.return_value = (True, "/api/traffic/summary", "")
        with patch("core.web_server.get_traffic_summary", return_value={"total_bytes": 5000}):
            XForwarderWebHandler.do_GET(handler)
            handler.send_json.assert_called_with({"ok": True, "data": {"total_bytes": 5000}})

        # Test GET calendar-aligned 30d summary
        handler.path = "/api/traffic/summary?period=30d&align_calendar=1"
        handler.resolve_path.return_value = (True, "/api/traffic/summary", "")
        with patch("core.web_server.get_traffic_summary", return_value={"total_bytes": 5600}) as mock_sum:
            XForwarderWebHandler.do_GET(handler)
            mock_sum.assert_called_once_with(period="30d", entity_type=None, entity_id=None, align_calendar=True)
            handler.send_json.assert_called_with({"ok": True, "data": {"total_bytes": 5600}})

        # Test GET timeseries
        handler.path = "/api/traffic/timeseries?period=7d"
        handler.resolve_path.return_value = (True, "/api/traffic/timeseries", "")
        with patch("core.web_server.get_traffic_timeseries", return_value=[{"label": "2026-10-23", "total_bytes": 1000}]):
            XForwarderWebHandler.do_GET(handler)
            handler.send_json.assert_called_with({"ok": True, "data": [{"label": "2026-10-23", "total_bytes": 1000}]})

        # Test GET 30d timeseries with fill_gaps=1
        handler.path = "/api/traffic/timeseries?period=30d&fill_gaps=1"
        handler.resolve_path.return_value = (True, "/api/traffic/timeseries", "")
        with patch("core.web_server.get_traffic_timeseries", return_value=[{"label": "2026-10-23", "total_bytes": 0}]) as mock_ts:
            XForwarderWebHandler.do_GET(handler)
            mock_ts.assert_called_once_with(period="30d", entity_type=None, entity_id=None, fill_gaps=True)
            handler.send_json.assert_called_with({"ok": True, "data": [{"label": "2026-10-23", "total_bytes": 0}]})


    def test_reset_all_entities_individual_offsets(self):
        """Verifies that global reset populates individual offsets so single entity queries remain accurate."""
        now = time.time()
        hour_start = int(now // 3600) * 3600

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes) VALUES ('port', '443', ?, 1000, 2000, 3000);", (hour_start,))
        cursor.execute("INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes) VALUES ('port', '80', ?, 500, 500, 1000);", (hour_start,))
        cursor.execute("INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes) VALUES ('tunnel', 'gre1', ?, 5000, 5000, 10000);", (hour_start,))
        conn.commit()
        conn.close()

        # Reset all
        res = reset_traffic_counter(entity_type="all", entity_id="all", wipe_history=False, db_path=self.db_path)
        self.assertTrue(res["success"])

        # Query single port 443 -> cycle must be 0, total 3000
        s_443 = get_traffic_summary(period="24h", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(s_443["cycle_bytes"], 0)
        self.assertEqual(s_443["total_bytes"], 3000)

        # Add new traffic of 500 bytes to port 443
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE traffic_hourly SET rx_bytes = rx_bytes + 200, tx_bytes = tx_bytes + 300, total_bytes = total_bytes + 500
            WHERE entity_type = 'port' AND entity_id = '443';
        """)
        conn.commit()
        conn.close()

        s_443_new = get_traffic_summary(period="24h", entity_type="port", entity_id="443", db_path=self.db_path)
        self.assertEqual(s_443_new["cycle_bytes"], 500)
        self.assertEqual(s_443_new["total_bytes"], 3500)

    def test_wipe_history_resets_offset_to_zero(self):
        """Verifies that wipe_history=True zeroes baseline offsets so new traffic counts immediately from 0."""
        now = time.time()
        hour_start = int(now // 3600) * 3600

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes) VALUES ('port', '8443', ?, 50000, 50000, 100000);", (hour_start,))
        conn.commit()
        conn.close()

        # Wipe history
        res = reset_traffic_counter(entity_type="port", entity_id="8443", wipe_history=True, db_path=self.db_path)
        self.assertTrue(res["success"])

        # New traffic arrives after wipe
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO traffic_hourly (entity_type, entity_id, period_start, rx_bytes, tx_bytes, total_bytes) VALUES ('port', '8443', ?, 300, 400, 700);", (hour_start,))
        conn.commit()
        conn.close()

        s = get_traffic_summary(period="24h", entity_type="port", entity_id="8443", db_path=self.db_path)
        self.assertEqual(s["cycle_bytes"], 700)
        self.assertEqual(s["total_bytes"], 700)

    def test_proc_net_dev_corrupt_and_empty_edge_cases(self):
        """Verifies parse_proc_net_dev handles corrupt data, missing columns, and empty strings gracefully."""
        self.assertEqual(parse_proc_net_dev(""), {})
        self.assertEqual(parse_proc_net_dev("Just some random text\nno colons anywhere"), {})
        # Missing column values
        corrupt = "eth0: 100 200\n"
        self.assertEqual(parse_proc_net_dev(corrupt), {})
        # Non-numeric values
        non_num = "eth0: foo bar baz 0 0 0 0 0 0 qux 0\n"
        self.assertEqual(parse_proc_net_dev(non_num), {})

    def test_haproxy_csv_corrupt_and_partial_edge_cases(self):
        """Verifies parse_haproxy_stats_csv handles empty or corrupted CSV without crashing."""
        self.assertEqual(parse_haproxy_stats_csv(""), {})
        self.assertEqual(parse_haproxy_stats_csv("# pxname,svname\n"), {})
        # Malformed lines with non-int ports or non-numeric bin/bout
        bad_csv = "# pxname,svname,bin,bout\nfwd_abc,FRONTEND,100,200\nfwd_443,FRONTEND,not_a_number,200\n"
        res = parse_haproxy_stats_csv(bad_csv)
        self.assertNotIn("abc", res)

    def test_api_traffic_reset_input_validation(self):
        """Verifies that /api/traffic/reset strictly validates entity_type, port numbers, and tunnel names."""
        import io
        from core.web_server import XForwarderWebHandler
        handler = MagicMock()
        handler.headers = {"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"}
        handler.is_authenticated.return_value = True
        handler.check_origin.return_value = True
        handler.resolve_path.return_value = (True, "/api/traffic/reset", "")

        def set_body(payload):
            raw = json.dumps(payload).encode("utf-8")
            handler.headers["Content-Length"] = str(len(raw))
            handler.rfile = io.BytesIO(raw)

        # 1. Invalid entity_type
        set_body({"entity_type": "malicious"})
        XForwarderWebHandler.do_POST(handler)
        handler.send_json.assert_called_with({"ok": False, "error": "Invalid entity_type 'malicious'. Must be 'all', 'server', 'port', 'tunnel', 'method', or 'tunnel_type'."}, 400)

        # 1b. Invalid server identifier
        set_body({"entity_type": "server", "entity_id": "bad_id"})
        XForwarderWebHandler.do_POST(handler)
        handler.send_json.assert_called_with({"ok": False, "error": "Invalid server identifier 'bad_id'. Must be 'total' or 'all'."}, 400)

        # 1c. Valid server:total reset reaches backend
        with patch("core.web_server.reset_traffic_counter", return_value={"success": True, "entity_type": "server", "entity_id": "total"}) as mock_reset:
            set_body({"entity_type": "server", "entity_id": "total", "wipe_history": False})
            XForwarderWebHandler.do_POST(handler)
            mock_reset.assert_called_once_with(entity_type="server", entity_id="total", wipe_history=False)
            handler.send_json.assert_called_with({"ok": True, "success": True, "entity_type": "server", "entity_id": "total"})

        # 2. Invalid port number (out of bounds)
        set_body({"entity_type": "port", "entity_id": "70000"})
        XForwarderWebHandler.do_POST(handler)
        handler.send_json.assert_called_with({"ok": False, "error": "Invalid port number '70000'. Must be 1-65535 or 'all'."}, 400)

        # 3. Invalid tunnel interface name (injection characters)
        set_body({"entity_type": "tunnel", "entity_id": "gre1; rm -rf /"})
        XForwarderWebHandler.do_POST(handler)
        handler.send_json.assert_called_with({"ok": False, "error": "Invalid tunnel identifier 'gre1; rm -rf /'."}, 400)

    def test_path_breakdown_and_tunnel_type_differentiation(self):
        """Verifies tunnel protocol classification, per-port path breakdown, and global type breakdown."""
        from core.traffic import classify_tunnel_type, TrafficCollector, get_traffic_summary

        # 1. Test canonical protocol classification
        self.assertEqual(classify_tunnel_type("gre1"), "gre")
        self.assertEqual(classify_tunnel_type("gretap0"), "gre")
        self.assertEqual(classify_tunnel_type("ipip1"), "ipip")
        self.assertEqual(classify_tunnel_type("tunl0"), "ipip")
        self.assertEqual(classify_tunnel_type("awg0"), "wireguard")
        self.assertEqual(classify_tunnel_type("wg_client"), "wireguard")
        self.assertEqual(classify_tunnel_type("ftcp0"), "faketcp")
        self.assertEqual(classify_tunnel_type("sit1"), "6to4")
        self.assertEqual(classify_tunnel_type("vxlan10"), "vxlan")
        self.assertEqual(classify_tunnel_type("my_custom_tun"), "tunnel_other")

        # 2. Test path breakdown collection and summary
        collector = TrafficCollector(db_path=self.db_path)
        with patch("core.traffic.read_haproxy_port_stats", return_value={8080: {"rx_bytes": 1000, "tx_bytes": 2000}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={8080: {"rx_bytes": 500, "tx_bytes": 500}}), \
             patch("core.traffic.read_proc_net_dev", return_value={"gre1": {"rx_bytes": 1000, "tx_bytes": 2000}}):
            collector.collect_cycle(ports=[8080], tunnel_ifaces=["gre1"])

        with patch("core.traffic.read_haproxy_port_stats", return_value={8080: {"rx_bytes": 2000, "tx_bytes": 4000}}), \
             patch("core.traffic.read_nftables_port_stats", return_value={8080: {"rx_bytes": 800, "tx_bytes": 900}}), \
             patch("core.traffic.read_proc_net_dev", return_value={"gre1": {"rx_bytes": 1500, "tx_bytes": 2600}}):
            collector.collect_cycle(ports=[8080], tunnel_ifaces=["gre1"])

        # Query summary for specific port
        port_sum = get_traffic_summary(period="24h", entity_type="port", entity_id="8080", db_path=self.db_path)
        self.assertIn("path_breakdown", port_sum)
        paths = {p["key"]: p for p in port_sum["path_breakdown"]}
        self.assertIn("haproxy", paths)
        self.assertIn("nftables", paths)
        self.assertEqual(paths["haproxy"]["rx_bytes"], 1000)
        self.assertEqual(paths["haproxy"]["tx_bytes"], 2000)
        self.assertEqual(paths["nftables"]["rx_bytes"], 300)
        self.assertEqual(paths["nftables"]["tx_bytes"], 400)

        # Query global summary
        global_sum = get_traffic_summary(period="24h", entity_type="all", db_path=self.db_path)
        self.assertIn("type_breakdown", global_sum)
        type_keys = [t["key"] for t in global_sum["type_breakdown"]]
        self.assertIn("method:haproxy", type_keys)
        self.assertIn("method:nftables", type_keys)
        self.assertIn("tunnel_type:gre", type_keys)

    def test_physical_wan_excluded_from_tunnels_and_split_range_rollup(self):
        """Verifies eth0 physical NIC is excluded when tunnel_ifaces=None (no 2x double count)
        and split-range NFTables counters roll up to their parent canonical rule port."""
        collector = TrafficCollector(db_path=self.db_path)
        range_map = {1000: 1000, 1002: 1000, 2054: 1000}

        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 1002: {"rx_bytes": 1000, "tx_bytes": 2000},
                 2054: {"rx_bytes": 5000, "tx_bytes": 10000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "eth0": {"rx_bytes": 90000, "tx_bytes": 90000},
                 "backhaul1": {"rx_bytes": 10000, "tx_bytes": 3000},
             }):
            collector.collect_cycle(ports=[1000], port_range_map=range_map)

        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 1002: {"rx_bytes": 1500, "tx_bytes": 3000},
                 2054: {"rx_bytes": 7000, "tx_bytes": 14000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "eth0": {"rx_bytes": 150000, "tx_bytes": 150000},
                 "backhaul1": {"rx_bytes": 15000, "tx_bytes": 4000},
             }):
            collector.collect_cycle(ports=[1000], port_range_map=range_map)

        summary = get_traffic_summary(period="24h", db_path=self.db_path)
        self.assertNotIn("tunnel:eth0", summary["entities"])
        self.assertIn("tunnel:backhaul1", summary["entities"])
        self.assertIn("port:1000", summary["entities"])
        self.assertEqual(summary["entities"]["port:1000"]["rx_bytes"], 2500)
        self.assertEqual(summary["entities"]["port:1000"]["tx_bytes"], 5000)

        # Verify summary convenience dictionaries for ports and tunnels
        self.assertIn("ports", summary)
        self.assertIn("tunnels", summary)
        self.assertIn("1000", summary["ports"])
        self.assertIn("backhaul1", summary["tunnels"])
        self.assertEqual(summary["ports"]["1000"]["total_bytes"], 7500)
        self.assertEqual(summary["ports"]["1000"]["cycle_total"], 7500)
        self.assertEqual(summary["tunnels"]["backhaul1"]["total_bytes"], 6000)

    def test_split_range_subintervals_and_port_range_rollup(self):
        """Verifies that when a wide port range (e.g. 8000-9000) is split across web_port 8090,
        sub-intervals (8000-8089 and 8091-9000) both roll up into parent rule port 8000."""
        collector = TrafficCollector(db_path=self.db_path)
        range_map = {8000: 8000, 8091: 8000}

        # Baseline
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 8000: {"rx_bytes": 1000, "tx_bytes": 2000},
                 8091: {"rx_bytes": 3000, "tx_bytes": 4000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[8000], port_range_map=range_map)

        # Traffic delta (+1000 rx / +1000 tx on lower subinterval, +2000 rx / +2000 tx on upper subinterval)
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 8000: {"rx_bytes": 2000, "tx_bytes": 3000},
                 8091: {"rx_bytes": 5000, "tx_bytes": 6000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            res = collector.collect_cycle(ports=[8000], port_range_map=range_map)
            self.assertGreater(res["entities_updated"], 0)

        summary = get_traffic_summary(period="24h", db_path=self.db_path)
        self.assertIn("port:8000", summary["entities"])
        self.assertIn("8000", summary["ports"])
        # Combined rx: 1000 + 2000 = 3000, combined tx: 1000 + 2000 = 3000, total: 6000
        self.assertEqual(summary["ports"]["8000"]["rx_bytes"], 3000)
        self.assertEqual(summary["ports"]["8000"]["tx_bytes"], 3000)
        self.assertEqual(summary["ports"]["8000"]["total_bytes"], 6000)
        self.assertEqual(summary["total_port_bytes"], 6000)

    def test_query_traffic_by_port_range_and_exclusion_label(self):
        """Verifies querying summary, timeseries, and baseline reset using port range notation (8000-9000)
        or exclusion label (!={22,8090}) seamlessly resolves to the base port entity."""
        collector = TrafficCollector(db_path=self.db_path)
        range_map = {8000: 8000, 1: 1}

        # Baseline
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 8000: {"rx_bytes": 1000, "tx_bytes": 2000},
                 1: {"rx_bytes": 500, "tx_bytes": 500},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[8000, 1], port_range_map=range_map)

        # Delta
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 8000: {"rx_bytes": 3000, "tx_bytes": 6000},
                 1: {"rx_bytes": 1500, "tx_bytes": 1500},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[8000, 1], port_range_map=range_map)

        # 1. Query summary with range string "8000-9000"
        sum_range = get_traffic_summary(period="24h", entity_type="port", entity_id="8000-9000", db_path=self.db_path)
        self.assertIn("port:8000", sum_range["entities"])
        self.assertEqual(sum_range["entities"]["port:8000"]["rx_bytes"], 2000)
        self.assertEqual(sum_range["entities"]["port:8000"]["tx_bytes"], 4000)

        # 2. Query summary with exclusion label "!={22, 8090}"
        sum_excl = get_traffic_summary(period="24h", entity_type="port", entity_id="!={22, 8090}", db_path=self.db_path)
        self.assertIn("port:1", sum_excl["entities"])
        self.assertEqual(sum_excl["entities"]["port:1"]["rx_bytes"], 1000)
        self.assertEqual(sum_excl["entities"]["port:1"]["tx_bytes"], 1000)

        # 3. Query timeseries with range string "8000-9000"
        ts_range = get_traffic_timeseries(period="24h", entity_type="port", entity_id="8000-9000", db_path=self.db_path)
        self.assertGreater(len(ts_range), 0)
        self.assertEqual(ts_range[0]["total_bytes"], 6000)

        # 4. Reset counter with range string "8000-9000"
        reset_res = reset_traffic_counter(entity_type="port", entity_id="8000-9000", wipe_history=False, db_path=self.db_path)
        self.assertTrue(reset_res.get("success") or reset_res.get("ok"))
        self.assertEqual(reset_res["entity_id"], "8000")

        # After baseline offset reset, cycle traffic drops to 0 while historical total remains
        sum_after = get_traffic_summary(period="24h", entity_type="port", entity_id="8000", db_path=self.db_path)
        self.assertEqual(sum_after["entities"]["port:8000"]["cycle_bytes"], 0)
        self.assertEqual(sum_after["entities"]["port:8000"]["total_bytes"], 6000)

        # 5. Edge cases: hyphenated tunnel names and non-numeric port IDs must not be mangled
        from core.traffic import _normalize_traffic_entity_id
        self.assertEqual(_normalize_traffic_entity_id("tunnel", "gre-tehran-1"), "gre-tehran-1")
        self.assertEqual(_normalize_traffic_entity_id("port", "port-custom"), "port-custom")
        self.assertEqual(_normalize_traffic_entity_id("port", "8000-9000"), "8000")
        self.assertEqual(_normalize_traffic_entity_id("port", "!={22, 8090}"), "1")

    def test_wildcard_exclusion_rule_nft_traffic_rollup(self):
        """Verifies that cnt_in_1_excl counter output rolls up to port:1."""
        collector = TrafficCollector(db_path=self.db_path)
        range_map = {1: 1}

        # Baseline
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 1: {"rx_bytes": 1000, "tx_bytes": 1000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[1], port_range_map=range_map)

        # Delta (+5000 rx, +5000 tx)
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 1: {"rx_bytes": 6000, "tx_bytes": 6000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(ports=[1], port_range_map=range_map)

        summary = get_traffic_summary(period="24h", db_path=self.db_path)
        self.assertIn("port:1", summary["entities"])
        self.assertEqual(summary["ports"]["1"]["rx_bytes"], 5000)
        self.assertEqual(summary["ports"]["1"]["tx_bytes"], 5000)
        self.assertEqual(summary["ports"]["1"]["total_bytes"], 10000)

    def test_parse_nftables_counters_extracts_packets(self):
        """parse_nftables_counters_json extracts rx_packets and tx_packets alongside bytes."""
        stats = parse_nftables_counters_json(SAMPLE_NFTABLES_COUNTERS_JSON, include_packets=True)
        self.assertEqual(stats[443]["rx_packets"], 5000)
        self.assertEqual(stats[443]["tx_packets"], 9000)
        self.assertEqual(stats[9090]["rx_packets"], 800)
        self.assertEqual(stats[9090]["tx_packets"], 1200)

    def test_get_tunnel_overhead_bytes_per_packet(self):
        """Validates per-packet overhead lookup across tunnel protocols and physical NICs."""
        from core.traffic import get_tunnel_overhead_bytes_per_packet
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("esp1"), 56)
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("gre16"), 24)
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("ipip1"), 20)
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("awg0"), 60)
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("bh2"), 40)
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("xhttp1"), 0)
        self.assertEqual(get_tunnel_overhead_bytes_per_packet("ens33"), 0)
        self.assertEqual(get_tunnel_overhead_bytes_per_packet(""), 0)

    def test_tunnel_overhead_accounting_summary_timeseries_and_reset(self):
        """Tests per-port and per-tunnel overhead accumulation, global non-double-counting, timeseries, and resets."""
        collector = TrafficCollector(db_path=self.db_path)

        # Cycle 1: Baseline
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 9101: {"rx_bytes": 1000, "tx_bytes": 100, "rx_packets": 10, "tx_packets": 1},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "esp1": {"rx_bytes": 100, "tx_bytes": 1000, "rx_packets": 1, "tx_packets": 10},
             }):
            collector.collect_cycle(
                ports=[9101],
                tunnel_ifaces=["esp1"],
                port_method_map={9101: "nftables_dsr_synack"},
                port_tunnel_map={9101: "esp1"},
            )

        # Cycle 2: +100 rx pkts / +10 tx pkts -> 110 pkts * 56 B = 6160 B overhead
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 9101: {"rx_bytes": 11000, "tx_bytes": 700, "rx_packets": 110, "tx_packets": 11},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "esp1": {"rx_bytes": 700, "tx_bytes": 11000, "rx_packets": 11, "tx_packets": 110},
             }):
            collector.collect_cycle(
                ports=[9101],
                tunnel_ifaces=["esp1"],
                port_method_map={9101: "nftables_dsr_synack"},
                port_tunnel_map={9101: "esp1"},
            )

        # Port summary check
        p_sum = get_traffic_summary(period="24h", entity_type="port", entity_id="9101", db_path=self.db_path)
        self.assertEqual(p_sum["total_bytes"], 10600)
        self.assertEqual(p_sum["total_overhead_bytes"], 6160)
        self.assertEqual(p_sum["wire_total_bytes"], 16760)
        self.assertAlmostEqual(p_sum["overhead_pct"], 58.1, places=1)
        self.assertEqual(p_sum["path_breakdown"][0]["overhead_bytes"], 6160)

        # Global summary check (uses tunnel overhead to avoid double counting port + tunnel)
        g_sum = get_traffic_summary(period="24h", db_path=self.db_path)
        self.assertEqual(g_sum["total_overhead_bytes"], 6160)
        self.assertEqual(g_sum["cycle_overhead_bytes"], 6160)
        self.assertTrue(any(it.get("overhead_bytes") == 6160 for it in g_sum["type_breakdown"]))

        # Timeseries check
        ts = get_traffic_timeseries(period="24h", entity_type="port", entity_id="9101", db_path=self.db_path)
        self.assertEqual(len(ts), 1)
        self.assertEqual(ts[0]["overhead_bytes"], 6160)
        self.assertEqual(ts[0]["wire_total_bytes"], 16760)

        # Reset billing cycle preserves historical overhead but clears cycle_overhead_bytes
        reset_res = reset_traffic_counter(entity_type="port", entity_id="9101", wipe_history=False, db_path=self.db_path)
        self.assertTrue(reset_res["success"])
        p_after = get_traffic_summary(period="24h", entity_type="port", entity_id="9101", db_path=self.db_path)
        self.assertEqual(p_after["cycle_overhead_bytes"], 0)
        self.assertEqual(p_after["cycle_wire_bytes"], 0)
        self.assertEqual(p_after["total_overhead_bytes"], 6160)

    def test_legacy_sqlite_migration_adds_overhead_columns(self):
        """Verifies idempotent schema migration when opening a legacy DB without overhead columns."""
        legacy_db = os.path.join(self.temp_dir, "legacy.db")
        conn = sqlite3.connect(legacy_db)
        conn.execute("""
            CREATE TABLE traffic_hourly (
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                period_start INTEGER NOT NULL,
                rx_bytes INTEGER DEFAULT 0,
                tx_bytes INTEGER DEFAULT 0,
                total_bytes INTEGER DEFAULT 0,
                PRIMARY KEY (entity_type, entity_id, period_start)
            );
        """)
        conn.execute("""
            CREATE TABLE traffic_resets (
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                reset_timestamp REAL NOT NULL,
                reset_offset_rx INTEGER DEFAULT 0,
                reset_offset_tx INTEGER DEFAULT 0,
                PRIMARY KEY (entity_type, entity_id)
            );
        """)
        hour_start = int(time.time() // 3600) * 3600
        conn.execute("INSERT INTO traffic_hourly VALUES ('port', '443', ?, 1000, 2000, 3000);", (hour_start,))
        conn.commit()
        conn.close()

        # Querying directly on legacy DB should self-migrate cleanly
        s = get_traffic_summary(period="24h", db_path=legacy_db)
        self.assertEqual(s["total_bytes"], 3000)
        self.assertEqual(s["total_overhead_bytes"], 0)
        ts = get_traffic_timeseries(period="24h", db_path=legacy_db)
        self.assertEqual(len(ts), 1)
        self.assertEqual(ts[0]["overhead_bytes"], 0)

    def test_parse_nftables_counters_malformed_and_negative_values(self):
        """Malformed, null, or negative counter entries must not abort valid sibling counters."""
        payload = json.dumps({
            "nftables": [
                {"counter": {"name": "cnt_in_443", "bytes": "bad_str", "packets": 10}},
                {"counter": {"name": "cnt_out_443", "bytes": None, "packets": None}},
                {"counter": {"name": "cnt_in_8080", "bytes": -500, "packets": -20}},
                {"counter": {"name": "cnt_in_9101", "bytes": 4096, "packets": 100}},
                {"counter": {"name": "cnt_out_9101", "bytes": 512, "packets": 8}},
            ]
        })
        stats = parse_nftables_counters_json(payload, include_packets=True)
        # 'bad_str' is skipped while None/negative normalize safely to 0 without aborting 9101
        self.assertEqual(stats[443], {"rx_bytes": 0, "tx_bytes": 0, "rx_packets": 0, "tx_packets": 0})
        self.assertEqual(stats[8080], {"rx_bytes": 0, "tx_bytes": 0, "rx_packets": 0, "tx_packets": 0})
        self.assertEqual(stats[9101], {"rx_bytes": 4096, "tx_bytes": 512, "rx_packets": 100, "tx_packets": 8})

    def test_summary_method_and_tunnel_type_all_overhead_aggregation(self):
        """get_traffic_summary aggregates overhead cleanly when entity_type='method' or 'tunnel_type' with entity_id='all'."""
        collector = TrafficCollector(db_path=self.db_path)

        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 9101: {"rx_bytes": 1000, "tx_bytes": 100, "rx_packets": 10, "tx_packets": 1},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "gre16": {"rx_bytes": 100, "tx_bytes": 1000, "rx_packets": 1, "tx_packets": 10},
             }):
            collector.collect_cycle(
                ports=[9101],
                tunnel_ifaces=["gre16"],
                port_method_map={9101: "nftables_dsr"},
                port_tunnel_map={9101: "gre16"},
            )

        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 9101: {"rx_bytes": 3000, "tx_bytes": 300, "rx_packets": 60, "tx_packets": 1},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "gre16": {"rx_bytes": 300, "tx_bytes": 3000, "rx_packets": 1, "tx_packets": 60},
             }):
            collector.collect_cycle(
                ports=[9101],
                tunnel_ifaces=["gre16"],
                port_method_map={9101: "nftables_dsr"},
                port_tunnel_map={9101: "gre16"},
            )

        # 50 pkts * 24 B (GRE) = 1200 B overhead; payload = 2000 + 200 = 2200 B
        m_sum = get_traffic_summary(period="24h", entity_type="method", entity_id="all", db_path=self.db_path)
        self.assertEqual(m_sum["total_bytes"], 2200)
        self.assertEqual(m_sum["total_overhead_bytes"], 1200)
        self.assertEqual(m_sum["wire_total_bytes"], 3400)
        self.assertAlmostEqual(m_sum["overhead_pct"], 54.5, places=1)

        t_gre = get_traffic_summary(period="24h", entity_type="tunnel_type", entity_id="gre", db_path=self.db_path)
        self.assertEqual(t_gre["total_overhead_bytes"], 1200)
        t_all = get_traffic_summary(period="24h", entity_type="tunnel_type", entity_id="all", db_path=self.db_path)
        self.assertEqual(t_all["total_overhead_bytes"], 2400)

    def test_packet_counter_reset_never_produces_negative_overhead(self):
        """When nftables or /proc/net/dev packet counters drop (reload/reboot), overhead delta stays non-negative."""
        collector = TrafficCollector(db_path=self.db_path)

        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 9101: {"rx_bytes": 50000, "tx_bytes": 5000, "rx_packets": 500, "tx_packets": 50},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            collector.collect_cycle(
                ports=[9101],
                port_method_map={9101: "nftables_dsr"},
                port_tunnel_map={9101: "esp1"},
            )

        # Counter resets to lower packet count (10 rx, 2 tx -> 12 * 56 = 672 B)
        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 9101: {"rx_bytes": 1000, "tx_bytes": 100, "rx_packets": 10, "tx_packets": 2},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={}):
            res = collector.collect_cycle(
                ports=[9101],
                port_method_map={9101: "nftables_dsr"},
                port_tunnel_map={9101: "esp1"},
            )
            self.assertEqual(res["deltas"]["port:9101"]["ovh"], 672)
            self.assertGreaterEqual(res["deltas"]["port:9101"]["ovh"], 0)

    def test_total_server_physical_nic_accounting_and_no_double_count(self):
        """Records physical NIC deltas under server:total while keeping entity_type=all isolated and attaching server_summary."""
        collector = TrafficCollector(db_path=self.db_path)

        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 443: {"rx_bytes": 1000, "tx_bytes": 1000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "eth0": {"rx_bytes": 10000, "tx_bytes": 20000},
                 "lo": {"rx_bytes": 99999, "tx_bytes": 99999},
                 "dcvip1": {"rx_bytes": 5000, "tx_bytes": 5000},
                 "gre1": {"rx_bytes": 2000, "tx_bytes": 2000},
                 "docker0": {"rx_bytes": 7777, "tx_bytes": 7777},
             }):
            collector.collect_cycle(ports=[443])

        with patch("core.traffic.read_haproxy_port_stats", return_value={}), \
             patch("core.traffic.read_nftables_port_stats", return_value={
                 443: {"rx_bytes": 1500, "tx_bytes": 2000},
             }), \
             patch("core.traffic.read_proc_net_dev", return_value={
                 "eth0": {"rx_bytes": 14000, "tx_bytes": 26000},
                 "lo": {"rx_bytes": 199999, "tx_bytes": 199999},
                 "dcvip1": {"rx_bytes": 6000, "tx_bytes": 6500},
                 "gre1": {"rx_bytes": 2500, "tx_bytes": 2600},
                 "docker0": {"rx_bytes": 9999, "tx_bytes": 9999},
             }):
            collector.collect_cycle(ports=[443])

        # Global 'all' summary must NOT double-count server:total, and must include server_summary
        all_sum = get_traffic_summary(period="24h", entity_type="all", db_path=self.db_path)
        self.assertNotIn("server:total", all_sum["entities"])
        self.assertEqual(all_sum["server_summary"], {"rx_bytes": 4000, "tx_bytes": 6000, "total_bytes": 10000})

        # Explicit entity_type='server' returns physical NIC rollup cleanly
        srv_sum = get_traffic_summary(period="24h", entity_type="server", db_path=self.db_path)
        self.assertEqual(srv_sum["total_rx"], 4000)
        self.assertEqual(srv_sum["total_tx"], 6000)
        self.assertEqual(srv_sum["total_bytes"], 10000)
        self.assertEqual(srv_sum["total_overhead_bytes"], 0)

        srv_ts = get_traffic_timeseries(period="24h", entity_type="server", db_path=self.db_path)
        self.assertEqual(len(srv_ts), 1)
        self.assertEqual(srv_ts[0]["total_bytes"], 10000)

        # Reset server:total baseline clears cycle_bytes while retaining history
        reset_res = reset_traffic_counter(entity_type="server", entity_id="total", wipe_history=False, db_path=self.db_path)
        self.assertTrue(reset_res["success"])
        srv_after = get_traffic_summary(period="24h", entity_type="server", db_path=self.db_path)
        self.assertEqual(srv_after["cycle_bytes"], 0)
        self.assertEqual(srv_after["total_bytes"], 10000)


    def test_dsr_ingress_counters_parser_and_no_double_counting(self):
        from core.traffic import parse_nftables_dsr_ingress_counters_json

        raw_json = json.dumps({
            "nftables": [
                {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_in_4001", "packets": 100, "bytes": 50000}},
                {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_out_4001", "packets": 120, "bytes": 90000}},
                {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_dsr_4001_gre27", "packets": 60, "bytes": 30000}},
                {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_dsr_4001_eth0_d10", "packets": 40, "bytes": 20000}},
                {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_dsr_4001_a___h", "packets": 5, "bytes": 500}},
                {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_dsr_4001_a__h", "packets": 2, "bytes": 200}},
                {"counter": {"family": "ip", "table": "xfwd_orchestrator", "name": "cnt_dsr_4001_bad_x", "packets": 9, "bytes": 900}},
            ]
        })
        # Port accounting MUST completely ignore cnt_dsr_* (zero double-counting)
        port_stats = parse_nftables_counters_json(raw_json, include_packets=True)
        self.assertEqual(port_stats[4001]["rx_bytes"], 50000)
        self.assertEqual(port_stats[4001]["tx_bytes"], 90000)
        self.assertEqual(port_stats[4001]["rx_packets"], 100)

        # DSR ingress parser extracts ONLY valid cnt_dsr_* entries
        dsr_stats = parse_nftables_dsr_ingress_counters_json(raw_json)
        self.assertEqual(dsr_stats[(4001, "gre27")], {"rx_bytes": 30000, "rx_packets": 60})
        self.assertEqual(dsr_stats[(4001, "eth0.10")], {"rx_bytes": 20000, "rx_packets": 40})
        self.assertEqual(dsr_stats[(4001, "a_-")], {"rx_bytes": 500, "rx_packets": 5})
        self.assertEqual(dsr_stats[(4001, "a_h")], {"rx_bytes": 200, "rx_packets": 2})
        self.assertEqual(len(dsr_stats), 4)

    def test_dsr_ingress_activity_tracker_lifecycle(self):
        from core.traffic import DsrIngressActivityTracker

        tracker = DsrIngressActivityTracker(active_window_seconds=15.0, min_byte_delta=64, min_pkt_delta=1)
        # First read: baseline only (is_live=False)
        s0 = tracker.update({
            (4001, "gre27"): {"rx_bytes": 10000, "rx_packets": 20},
            (4001, "bpftun27"): {"rx_bytes": 5000, "rx_packets": 10},
        }, now=100.0)
        self.assertFalse(s0["4001"]["gre27"]["is_live"])
        self.assertEqual(s0["4001"]["gre27"]["rx_bps"], 0.0)

        # Traffic starts on gre27
        s1 = tracker.update({
            (4001, "gre27"): {"rx_bytes": 60000, "rx_packets": 70},
            (4001, "bpftun27"): {"rx_bytes": 5000, "rx_packets": 10},
        }, now=105.0)
        self.assertTrue(s1["4001"]["gre27"]["is_live"])
        self.assertAlmostEqual(s1["4001"]["gre27"]["rx_bps"], 10000.0, places=2)
        self.assertAlmostEqual(s1["4001"]["gre27"]["rx_pps"], 10.0, places=2)
        self.assertFalse(s1["4001"]["bpftun27"]["is_live"])

        # S2 transition: both briefly live while draining gre27 -> bpftun27
        s2 = tracker.update({
            (4001, "gre27"): {"rx_bytes": 62000, "rx_packets": 72},
            (4001, "bpftun27"): {"rx_bytes": 45000, "rx_packets": 50},
        }, now=110.0)
        self.assertTrue(s2["4001"]["gre27"]["is_live"])
        self.assertTrue(s2["4001"]["bpftun27"]["is_live"])

        # Within 15s hysteresis window (120 - 110 = 10 <= 15): gre27 still live
        s3 = tracker.update({
            (4001, "gre27"): {"rx_bytes": 62000, "rx_packets": 72},
            (4001, "bpftun27"): {"rx_bytes": 95000, "rx_packets": 100},
        }, now=120.0)
        self.assertTrue(s3["4001"]["gre27"]["is_live"])
        self.assertTrue(s3["4001"]["bpftun27"]["is_live"])

        # After 15s (126 - 110 = 16 > 15): gre27 transitions to idle
        s4 = tracker.update({
            (4001, "gre27"): {"rx_bytes": 62000, "rx_packets": 72},
            (4001, "bpftun27"): {"rx_bytes": 145000, "rx_packets": 150},
        }, now=126.0)
        self.assertFalse(s4["4001"]["gre27"]["is_live"])
        self.assertTrue(s4["4001"]["bpftun27"]["is_live"])

        # Counter reset (nft reload): zero fake spike
        s5 = tracker.update({
            (4001, "gre27"): {"rx_bytes": 0, "rx_packets": 0},
            (4001, "bpftun27"): {"rx_bytes": 100, "rx_packets": 1},
        }, now=131.0)
        self.assertEqual(s5["4001"]["gre27"]["rx_bps"], 0.0)
        self.assertFalse(s5["4001"]["gre27"]["is_live"])
        self.assertEqual(s5["4001"]["bpftun27"]["rx_bps"], 0.0)

        # Stale pruning (>300s absent)
        s6 = tracker.update({
            (4001, "bpftun27"): {"rx_bytes": 100, "rx_packets": 1},
        }, now=435.0)
        self.assertNotIn("gre27", s6["4001"])
        self.assertIn("bpftun27", s6["4001"])


if __name__ == "__main__":
    unittest.main()
