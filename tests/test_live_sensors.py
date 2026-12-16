# -*- coding: utf-8 -*-
"""Tests unitaires pour l'onglet Capteurs temps réel (core/live_sensors.py & ui/live_sensors_page.py)."""

import csv
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from core import live_sensors as ls
from core import theme


class TestLiveSensorCollector(unittest.TestCase):
    def test_inactive_at_init_and_strict_start_stop_lifecycle(self):
        """Le collecteur ne démarre AUCUN thread au __init__ et s'arrête dès stop()."""
        calls = []
        ev_called = threading.Event()

        def on_upd(readings, hist):
            calls.append((len(readings), len(hist.get("t", []))))
            ev_called.set()

        fake_reading = ls.LiveSensorReading(
            key="cpu0_temp", label="CPU0 — Température", group="cpu",
            category="temperature", value=52.0, unit="°C", source="hwmon",
        )

        with mock.patch.object(ls, "_collect_cpu_readings", return_value=[fake_reading]), \
             mock.patch.object(ls, "_collect_gpu_readings", return_value=[]), \
             mock.patch.object(ls, "_collect_storage_readings", return_value=[]), \
             mock.patch.object(ls, "_collect_ram_readings", return_value=[]), \
             mock.patch.object(ls, "_collect_board_readings", return_value=[]):

            col = ls.LiveSensorCollector(on_update=on_upd, interval_s=0.5)
            # Strictement inactif avant start()
            self.assertFalse(col.is_active)
            time.sleep(0.2)
            self.assertEqual(calls, [])

            # Actif après start()
            col.start()
            self.assertTrue(col.is_active)
            self.assertTrue(ev_called.wait(timeout=2.0))
            self.assertGreaterEqual(len(calls), 1)

            # Inactif immédiatement après stop()
            col.stop()
            self.assertFalse(col.is_active)
            count_after_stop = len(calls)
            time.sleep(0.7)
            self.assertEqual(len(calls), count_after_stop)

    def test_minmax_tracking_reset_and_export(self):
        """Vérifie le calcul Min/Max sur plusieurs échantillons, reset_stats() et l'export JSON+CSV."""
        vals = iter([48.0, 74.5, 61.0])

        def fake_cpu(_prev):
            v = next(vals)
            return [ls.LiveSensorReading(
                key="cpu0_temp", label="CPU0 — Température", group="cpu",
                category="temperature", value=v, unit="°C", source="hwmon",
            )]

        with mock.patch.object(ls, "_collect_cpu_readings", side_effect=fake_cpu), \
             mock.patch.object(ls, "_collect_gpu_readings", return_value=[]), \
             mock.patch.object(ls, "_collect_storage_readings", return_value=[]), \
             mock.patch.object(ls, "_collect_ram_readings", return_value=[]), \
             mock.patch.object(ls, "_collect_board_readings", return_value=[]):

            col = ls.LiveSensorCollector(interval_s=1.0)
            r1, _ = col.collect_once()
            r2, _ = col.collect_once()
            r3, hist = col.collect_once()

            self.assertEqual(r3[0].value, 61.0)
            self.assertEqual(r3[0].min_val, 48.0)
            self.assertEqual(r3[0].max_val, 74.5)
            self.assertEqual(len(hist["t"]), 3)
            self.assertEqual(hist["series"]["cpu0_temp"], [48.0, 74.5, 61.0])

            with tempfile.TemporaryDirectory() as tmp:
                jp, cp = col.export_snapshot(tmp)
                self.assertTrue(os.path.isfile(jp))
                self.assertTrue(os.path.isfile(cp))
                with open(jp, encoding="utf-8") as f:
                    doc = json.load(f)
                self.assertEqual(doc["sensor_count"], 1)
                self.assertEqual(doc["sensors"][0]["min_val"], 48.0)
                self.assertEqual(doc["sensors"][0]["max_val"], 74.5)
                with open(cp, encoding="utf-8") as f:
                    rows = list(csv.reader(f))
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[1][2], "CPU0 — Température")

            col.reset_stats()
            self.assertEqual(len(col._history_t), 0)
            self.assertEqual(len(col._min_max), 0)

    def test_bmc_opt_in_and_soft_cadence(self):
        """BMC/IPMI n'est jamais interrogé si include_bmc=False, et respecte la cadence douce si activé."""
        from core import telemetry_aggregator as ta

        ipmi_metric = ta.TelemetryMetric(
            name="PSU1 Power", category="power", value=320.0, unit="W", source="ipmi"
        )
        ipmi_mock = mock.MagicMock(return_value=[ipmi_metric])

        with mock.patch.object(ta, "collect_hwmon_telemetry", return_value=[]), \
             mock.patch.object(ta, "collect_ipmi_telemetry", ipmi_mock), \
             mock.patch.object(ta, "collect_dcmi_power_telemetry", return_value=[]), \
             mock.patch.object(ta, "collect_redfish_telemetry", return_value=[]):

            cache = {}
            # Désactivé par défaut : 0 appel IPMI
            res_off = ls._collect_board_readings(include_bmc=False, bmc_cache=cache)
            self.assertEqual(ipmi_mock.call_count, 0)
            self.assertEqual(res_off, [])

            # Activé : 1er appel interroge IPMI, 2e appel immédiat réutilise le cache (cadence >= 5 s)
            res_on1 = ls._collect_board_readings(include_bmc=True, bmc_cache=cache, bmc_min_interval=5.0)
            res_on2 = ls._collect_board_readings(include_bmc=True, bmc_cache=cache, bmc_min_interval=5.0)
            self.assertEqual(ipmi_mock.call_count, 1)
            self.assertEqual(len(res_on1), 1)
            self.assertEqual(len(res_on2), 1)
            self.assertEqual(res_on1[0].label, "PSU1 Power")

    def test_nvidia_gpu_throttling_alert_and_theme_css(self):
        """Vérifie la détection throttling NVIDIA et la compatibilité thème clair du CSS."""
        fake_proc = mock.MagicMock(
            returncode=0,
            stdout="0, 00000000:01:00.0, 88, 345.5, 99, 2400, 9500, 85, Active\n",
        )
        with mock.patch("core.safety.nvidia_smi_usable", return_value=True), \
             mock.patch.object(ls.subprocess, "run", return_value=fake_proc):
            gpus = ls._collect_gpu_readings()
        temp_items = [g for g in gpus if g.key == "gpu0_temp"]
        self.assertEqual(len(temp_items), 1)
        self.assertEqual(temp_items[0].alert, "crit")
        self.assertIn("Throttling", temp_items[0].detail)

        # Thème clair déduit proprement
        out_css = theme.light_css(".sensor-card { background-color:#141414; color:#cbd5e1; }")
        self.assertIn(".sensor-filter-btn.active", out_css)


if __name__ == "__main__":
    unittest.main()
