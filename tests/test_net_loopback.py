# -*- coding: utf-8 -*-
"""Tests unitaires pour le benchmark réseau port-à-port local (isolation netns)."""

import json
import os
import subprocess
import unittest
from unittest import mock

import core.bench_net as bench_net
from core import priv_helper


class _FakeServerProc:
    """Processus factice pour simuler `iperf3 -s` dans un network namespace."""

    def __init__(self):
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


class TestNetIperfLoopback(unittest.TestCase):
    """Vérifie la sécurité, la construction des commandes netns, le parsing --bidir et le nettoyage."""

    def test_priv_helper_allows_ip_and_iperf3(self):
        self.assertTrue(priv_helper._validate_cmd(["ip", "netns", "add", "bs_test"])[0])
        self.assertTrue(priv_helper._validate_cmd(["iperf3", "-s", "-p", "5201"])[0])

    def test_rejects_invalid_or_identical_ifaces(self):
        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(bench_net, "tool_exists", return_value=True):
            r_same = bench_net.bench_net_iperf_loopback(iface_a="ens1f2np2", iface_b="ens1f2np2")
            self.assertEqual(r_same.status, "error")
            self.assertIn("différentes", r_same.metrics.get("erreur", ""))

            r_lo = bench_net.bench_net_iperf_loopback(iface_a="lo", iface_b="ens1f3np3")
            self.assertEqual(r_lo.status, "error")

    def test_protects_default_route_and_ssh_iface(self):
        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(bench_net, "tool_exists", return_value=True), \
             mock.patch.object(bench_net, "_default_route_ifaces", return_value={"eno1"}), \
             mock.patch.object(bench_net, "_ssh_connection_ifaces", return_value={"eno2"}):
            r1 = bench_net.bench_net_iperf_loopback(iface_a="ens1f2np2", iface_b="eno1")
            self.assertEqual(r1.status, "error")
            self.assertIn("Refus de déplacer eno1", r1.metrics.get("erreur", ""))

            r2 = bench_net.bench_net_iperf_loopback(iface_a="ens1f2np2", iface_b="eno2")
            self.assertEqual(r2.status, "error")
            self.assertIn("Refus de déplacer eno2", r2.metrics.get("erreur", ""))

    def test_bidir_loopback_full_lifecycle_and_cleanup(self):
        priv_cmds = []
        srv_cmds = []
        fake_srv = _FakeServerProc()

        def fake_run_priv(cmd, timeout=15):
            priv_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_start_srv(cmd):
            srv_cmds.append(list(cmd))
            return fake_srv

        bidir_json = json.dumps({
            "start": {"connected": [{"local_host": "198.18.250.1", "remote_host": "198.18.250.2"}]},
            "intervals": [
                {
                    "sum": {"end": 1.0, "bits_per_second": 94_000_000_000},
                    "sum_bidir_reverse": {"end": 1.0, "bits_per_second": 93_500_000_000},
                },
                {
                    "sum": {"end": 2.0, "bits_per_second": 95_000_000_000},
                    "sum_bidir_reverse": {"end": 2.0, "bits_per_second": 94_500_000_000},
                },
            ],
            "end": {
                "sum_received": {"bits_per_second": 94_500_000_000},
                "sum_sent": {"bits_per_second": 94_500_000_000, "retransmits": 2},
                "sum_received_bidir_reverse": {"bits_per_second": 94_000_000_000},
                "sum_sent_bidir_reverse": {"bits_per_second": 94_000_000_000, "retransmits": 1},
            },
        })

        seen_client_cmd = []

        def fake_iperf_run(cmd, time_s, kill_event):
            seen_client_cmd.append(list(cmd))
            return 0, bidir_json, "", False

        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(bench_net, "tool_exists", return_value=True), \
             mock.patch.object(bench_net, "_default_route_ifaces", return_value={"eno1"}), \
             mock.patch.object(bench_net, "_ssh_connection_ifaces", return_value=set()), \
             mock.patch("core.privileged.is_root", return_value=True), \
             mock.patch.object(bench_net, "_pick_loopback_subnet", return_value=("198.18.250.1", "198.18.250.2", 30)), \
             mock.patch.object(bench_net, "_read_iface_carrier", return_value=True), \
             mock.patch.object(bench_net, "_read_iface_counters", return_value={"rx_errors": 0, "tx_errors": 0, "rx_crc_errors": 0}), \
             mock.patch.object(bench_net, "_read_nic_temps", return_value={}), \
             mock.patch.object(bench_net, "_run_net_priv", side_effect=fake_run_priv), \
             mock.patch.object(bench_net, "_start_net_priv_server", side_effect=fake_start_srv), \
             mock.patch.object(bench_net, "_iperf3_run", side_effect=fake_iperf_run), \
             mock.patch.object(bench_net.time, "sleep", return_value=None):
            res = bench_net.bench_net_iperf_loopback(
                iface_a="ens1f2np2", iface_b="ens1f3np3",
                mode="tcp_bidir", port=5201, time_s=10, parallel=4,
            )

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.score, 188500.0)
        self.assertEqual(res.metrics["debit_tx_Mbit_s"], 94500.0)
        self.assertEqual(res.metrics["debit_rx_Mbit_s"], 94000.0)
        self.assertEqual(res.metrics["retransmits"], 3)
        self.assertEqual(res.metrics["series"]["net_mbps"], [187500.0, 189500.0])
        self.assertTrue(res.metrics.get("isolation_netns"))
        self.assertNotIn("boucle_locale", res.metrics)
        self.assertIn("--bidir", seen_client_cmd[0])
        self.assertIn("-B", seen_client_cmd[0])
        self.assertIn("198.18.250.1", seen_client_cmd[0])
        self.assertIn("198.18.250.2", seen_client_cmd[0])

        # Vérifie que le serveur a été arrêté et le namespace/IP nettoyés en finally
        self.assertTrue(fake_srv.terminated)
        self.assertTrue(any(c[:3] == ["ip", "netns", "add"] for c in priv_cmds))
        self.assertTrue(any(c[:4] == ["ip", "link", "set", "ens1f3np3"] and "netns" in c for c in priv_cmds))
        self.assertTrue(any(c[:3] == ["ip", "addr", "del"] and "ens1f2np2" in c for c in priv_cmds))
        self.assertTrue(any(c[:3] == ["ip", "netns", "del"] for c in priv_cmds))
        self.assertEqual(priv_cmds[-1], ["ip", "link", "set", "ens1f3np3", "up"])

    def test_nic_crc_errors_fail_test_and_cleanup_runs_on_error(self):
        priv_cmds = []
        fake_srv = _FakeServerProc()
        counter_calls = {"n": 0}

        def fake_counters(iface, netns="", run_priv_fn=None):
            counter_calls["n"] += 1
            if counter_calls["n"] <= 2:
                return {"rx_errors": 0, "tx_errors": 0, "rx_crc_errors": 0}
            return {"rx_errors": 0, "tx_errors": 0, "rx_crc_errors": 4 if iface == "ens1f3np3" else 0}

        ok_json = json.dumps({
            "intervals": [{"sum": {"end": 1.0, "bits_per_second": 25_000_000_000}}],
            "end": {"sum_received": {"bits_per_second": 25_000_000_000}},
        })

        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(bench_net, "tool_exists", return_value=True), \
             mock.patch.object(bench_net, "_default_route_ifaces", return_value=set()), \
             mock.patch.object(bench_net, "_ssh_connection_ifaces", return_value=set()), \
             mock.patch("core.privileged.is_root", return_value=True), \
             mock.patch.object(bench_net, "_read_iface_carrier", return_value=True), \
             mock.patch.object(bench_net, "_read_iface_counters", side_effect=fake_counters), \
             mock.patch.object(bench_net, "_read_nic_temps", return_value={}), \
             mock.patch.object(bench_net, "_run_net_priv", side_effect=lambda c, timeout=15: (priv_cmds.append(list(c)), subprocess.CompletedProcess(c, 0, "", ""))[1]), \
             mock.patch.object(bench_net, "_start_net_priv_server", return_value=fake_srv), \
             mock.patch.object(bench_net, "_iperf3_run", return_value=(0, ok_json, "", False)), \
             mock.patch.object(bench_net.time, "sleep", return_value=None):
            res = bench_net.bench_net_iperf_loopback(iface_a="ens1f2np2", iface_b="ens1f3np3", mode="tcp", time_s=5)

        self.assertEqual(res.status, "error")
        self.assertEqual(res.score, 25000.0)
        self.assertEqual(res.metrics["nic_hw_errors"], 4)
        self.assertEqual(res.metrics["port_b_rx_crc_errors_delta"], 4)
        self.assertTrue(fake_srv.terminated)
        self.assertTrue(any(c[:3] == ["ip", "netns", "del"] for c in priv_cmds))


if __name__ == "__main__":
    unittest.main()
