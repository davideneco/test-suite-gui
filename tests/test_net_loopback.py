# -*- coding: utf-8 -*-
"""Tests unitaires pour le benchmark réseau port-à-port local (double isolation netns + rapatriement synchrone)."""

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
    """Vérifie la sécurité, la double isolation netns, le repli nmcli et le rapatriement synchrone."""

    def test_priv_helper_allows_ip_iperf3_and_nmcli(self):
        self.assertTrue(priv_helper._validate_cmd(["ip", "netns", "add", "bs_test"])[0])
        self.assertTrue(priv_helper._validate_cmd(["iperf3", "-s", "-p", "5201"])[0])
        self.assertTrue(priv_helper._validate_cmd(["nmcli", "dev", "set", "ens1f2np2", "managed", "no"])[0])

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

    def test_double_netns_bidir_and_synchronous_netns_1_return(self):
        """Cas nominal (iface_a et iface_b hors route par défaut/SSH) :
        double isolation ns_a + ns_b et rapatriement synchrone vers netns 1 avant ip netns del."""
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
                    "sum": {"end": 1.0, "bits_per_second": 9_400_000_000},
                    "sum_bidir_reverse": {"end": 1.0, "bits_per_second": 9_350_000_000},
                },
                {
                    "sum": {"end": 2.0, "bits_per_second": 9_500_000_000},
                    "sum_bidir_reverse": {"end": 2.0, "bits_per_second": 9_450_000_000},
                },
            ],
            "end": {
                "sum_received": {"bits_per_second": 9_450_000_000},
                "sum_sent": {"bits_per_second": 9_450_000_000, "retransmits": 2},
                "sum_received_bidir_reverse": {"bits_per_second": 9_400_000_000},
                "sum_sent_bidir_reverse": {"bits_per_second": 9_400_000_000, "retransmits": 1},
            },
        })

        seen_client_cmd = []

        def fake_iperf_netns(cmd, time_s, kill_event):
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
             mock.patch.object(bench_net, "_wait_iface_in_init_net", return_value=True), \
             mock.patch.object(bench_net, "_run_net_priv", side_effect=fake_run_priv), \
             mock.patch.object(bench_net, "_start_net_priv_server", side_effect=fake_start_srv), \
             mock.patch.object(bench_net, "_iperf3_run_netns", side_effect=fake_iperf_netns), \
             mock.patch.object(bench_net.time, "sleep", return_value=None):
            res = bench_net.bench_net_iperf_loopback(
                iface_a="ens1f2np2", iface_b="ens1f3np3",
                mode="tcp_bidir", port=5201, time_s=10, parallel=4,
            )

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.score, 18850.0)
        self.assertEqual(res.metrics["debit_tx_Mbit_s"], 9450.0)
        self.assertEqual(res.metrics["debit_rx_Mbit_s"], 9400.0)
        self.assertEqual(res.metrics["retransmits"], 3)
        self.assertEqual(res.metrics["isolation_netns"], "double")
        self.assertNotIn("boucle_locale", res.metrics)

        # Le client tourne dans ns_a via `ip netns exec <ns_a> iperf3 ... --bidir`
        self.assertEqual(seen_client_cmd[0][:3], ["ip", "netns", "exec"])
        self.assertTrue(seen_client_cmd[0][3].endswith("_a"))
        self.assertIn("--bidir", seen_client_cmd[0])

        # Vérifie l'ordre strict du rapatriement synchrone pour iface_a et iface_b :
        # addr flush -> link set down -> link set netns 1 -> link set up -> ip netns del
        self.assertTrue(fake_srv.terminated)
        for iface, suffix in [("ens1f2np2", "_a"), ("ens1f3np3", "_b")]:
            idx_flush = next(i for i, c in enumerate(priv_cmds) if len(c) >= 6 and c[2].endswith(suffix) and c[3:6] == ["addr", "flush", "dev"] and c[6] == iface)
            idx_down = next(i for i, c in enumerate(priv_cmds) if len(c) >= 6 and c[2].endswith(suffix) and c[3:7] == ["link", "set", iface, "down"])
            idx_ret1 = next(i for i, c in enumerate(priv_cmds) if len(c) >= 7 and c[2].endswith(suffix) and c[3:8] == ["link", "set", iface, "netns", "1"])
            idx_up = next(i for i, c in enumerate(priv_cmds) if c == ["ip", "link", "set", iface, "up"])
            idx_del = next(i for i, c in enumerate(priv_cmds) if len(c) == 4 and c[:3] == ["ip", "netns", "del"] and c[3].endswith(suffix))
            self.assertLess(idx_flush, idx_down)
            self.assertLess(idx_down, idx_ret1)
            self.assertLess(idx_ret1, idx_up)
            self.assertLess(idx_up, idx_del)

    def test_fallback_single_netns_uses_nmcli_managed_no_and_restores_yes(self):
        """Si iface_a est protégé (route par défaut), il reste dans init_net avec nmcli managed no/yes."""
        priv_cmds = []
        fake_srv = _FakeServerProc()
        ok_json = json.dumps({
            "intervals": [{"sum": {"end": 1.0, "bits_per_second": 10_000_000_000}}],
            "end": {"sum_received": {"bits_per_second": 10_000_000_000}},
        })

        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(bench_net, "tool_exists", return_value=True), \
             mock.patch.object(bench_net, "_default_route_ifaces", return_value={"eno1"}), \
             mock.patch.object(bench_net, "_ssh_connection_ifaces", return_value=set()), \
             mock.patch("core.privileged.is_root", return_value=True), \
             mock.patch.object(bench_net, "_is_nm_managed", return_value=True), \
             mock.patch.object(bench_net, "_read_iface_carrier", return_value=True), \
             mock.patch.object(bench_net, "_read_iface_counters", return_value={"rx_errors": 0, "tx_errors": 0, "rx_crc_errors": 0}), \
             mock.patch.object(bench_net, "_read_nic_temps", return_value={}), \
             mock.patch.object(bench_net, "_wait_iface_in_init_net", return_value=True), \
             mock.patch.object(bench_net, "_run_net_priv", side_effect=lambda c, timeout=15: (priv_cmds.append(list(c)), subprocess.CompletedProcess(c, 0, "", ""))[1]), \
             mock.patch.object(bench_net, "_start_net_priv_server", return_value=fake_srv), \
             mock.patch.object(bench_net, "_iperf3_run", return_value=(0, ok_json, "", False)), \
             mock.patch.object(bench_net.time, "sleep", return_value=None):
            res = bench_net.bench_net_iperf_loopback(iface_a="eno1", iface_b="ens1f3np3", mode="tcp", time_s=5)

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.metrics["isolation_netns"], "single")
        self.assertIn(["nmcli", "dev", "set", "eno1", "managed", "no"], priv_cmds)
        self.assertIn(["nmcli", "dev", "set", "eno1", "managed", "yes"], priv_cmds)
        # eno1 n'a jamais été déplacé en netns
        self.assertFalse(any(c[:4] == ["ip", "link", "set", "eno1"] and "netns" in c for c in priv_cmds))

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
             mock.patch.object(bench_net, "_wait_iface_in_init_net", return_value=True), \
             mock.patch.object(bench_net, "_run_net_priv", side_effect=lambda c, timeout=15: (priv_cmds.append(list(c)), subprocess.CompletedProcess(c, 0, "", ""))[1]), \
             mock.patch.object(bench_net, "_start_net_priv_server", return_value=fake_srv), \
             mock.patch.object(bench_net, "_iperf3_run_netns", return_value=(0, ok_json, "", False)), \
             mock.patch.object(bench_net.time, "sleep", return_value=None):
            res = bench_net.bench_net_iperf_loopback(iface_a="ens1f2np2", iface_b="ens1f3np3", mode="tcp", time_s=5)

        self.assertEqual(res.status, "error")
        self.assertEqual(res.score, 25000.0)
        self.assertEqual(res.metrics["nic_hw_errors"], 4)
        self.assertEqual(res.metrics["port_b_rx_crc_errors_delta"], 4)
        self.assertTrue(fake_srv.terminated)
        self.assertTrue(any(len(c) >= 8 and c[3:8] == ["link", "set", "ens1f3np3", "netns", "1"] for c in priv_cmds))


if __name__ == "__main__":
    unittest.main()
