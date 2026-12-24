# -*- coding: utf-8 -*-
"""Tests unitaires pour le lot R&D v1.0.44 :
- Détection d'identité multi-sources (DMI, dmidecode, IPMI FRU, hostname)
- Nommage des fichiers exportés avec le nom système saisi
- Persistance des métadonnées étendues (châssis, carte mère, capot, modifications physiques)
- Compatibilité fleet.py et windows_viewer avec les nouveaux noms de fichiers
"""

import csv
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from core import fleet, identity
from core.result import BenchmarkResult
from exporters.common import format_report_file_stem, load_report_meta, save_report_meta
from exporters.export import export_all


class TestIdentityMultiSource(unittest.TestCase):
    def test_parse_ipmi_fru_prefers_builtin_and_ignores_psu(self):
        sample = """
FRU Device Description : PSU1 (ID 10)
 Board Mfg             : Delta
 Board Product         : PSU-2000W
 Board Serial          : PSU-BAD-SN

FRU Device Description : Builtin FRU Device (ID 0)
 Chassis Type          : Rack Mount Chassis
 Chassis Serial        : CH-2CRSI-0042
 Board Mfg             : Supermicro
 Board Product         : X13DEG-QT
 Board Serial          : MB-99887766
 Product Manufacturer  : 2CRSi
 Product Name          : OCtoPus-2-ORv3
 Product Serial        : SYS-11223344
"""
        parsed = identity.parse_ipmi_fru(sample)
        self.assertEqual(parsed["vendor"], "2CRSi")
        self.assertEqual(parsed["model"], "OCtoPus-2-ORv3")
        self.assertEqual(parsed["serial"], "SYS-11223344")
        self.assertEqual(parsed["chassis_serial"], "CH-2CRSI-0042")
        self.assertEqual(parsed["board_vendor"], "Supermicro")
        self.assertEqual(parsed["board_product"], "X13DEG-QT")
        self.assertEqual(parsed["board_serial"], "MB-99887766")
        self.assertNotIn("PSU-BAD-SN", parsed.values())

    def test_collect_identity_falls_back_to_fru_when_dmi_blank(self):
        fru_data = {
            "vendor": "2CRSi",
            "model": "Proto-Node-A",
            "serial": "SYS-FRU-01",
            "chassis_serial": "CH-FRU-02",
            "board_vendor": "GigaComputing",
            "board_product": "MZ73-LM0",
            "board_serial": "BM-FRU-03",
        }
        with mock.patch.object(identity, "_read_dmi", return_value=""), \
             mock.patch.object(identity, "_dmidecode", return_value=""), \
             mock.patch.object(identity, "_collect_ipmi_fru", return_value=fru_data), \
             mock.patch.object(identity, "_collect_hostname", return_value="node-rd-01"):
            ident = identity.collect_identity()

        self.assertEqual(ident["model"], "Proto-Node-A")
        self.assertEqual(ident["chassis_serial"], "CH-FRU-02")
        self.assertEqual(ident["board_serial"], "BM-FRU-03")
        self.assertEqual(ident["hostname"], "node-rd-01")
        self.assertEqual(ident["sources"]["chassis_serial"], "IPMI FRU")
        self.assertEqual(ident["sources"]["hostname"], "hostname")
        self.assertEqual(identity.best_serial(ident), "SYS-FRU-01")


class TestReportNamingAndMetadata(unittest.TestCase):
    def test_format_report_file_stem_sanitizes_name(self):
        dt = datetime(2026, 12, 24, 11, 30, 22)
        stem = format_report_file_stem({"system_name": "Proto Pad 3mm / Node #1"}, dt=dt)
        self.assertEqual(stem, "Proto_Pad_3mm_Node_1_20261224_113022")

    def test_export_all_uses_system_name_and_persists_new_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta = {
                "system_name": "Proto_Pad_3mm",
                "operator": "David",
                "client": "R&D P50010",
                "order_no": "CMD-42",
                "model": "2CRSi OCtoPus",
                "board_product": "Supermicro X13",
                "serial": "SYS-001",
                "chassis_serial": "CH-002",
                "board_serial": "BM-003",
                "chassis_cover": "Ouvert",
                "ambient_temp": "22 °C",
                "fan_speed": "60 %",
                "hw_changes": "Changement pâte CPU0 + ajout déflecteur slot 2",
            }
            res = BenchmarkResult(
                name="CPU stress-ng",
                category="CPU + RAM",
                score=1500.0,
                unit="bogo-ops/s",
                duration_s=15.0,
                raw_output="ok",
                status="ok",
                metrics={"series_t": [0, 5, 10], "series_temp": [40, 55, 60]},
            )
            paths = export_all([res], tmp, report_meta=meta, system_info_data={"hostname": "rd"})

            # 1. Tous les fichiers portent le nom donné et le même horodatage
            stems = set()
            for kind in ("csv", "json", "pdf", "html"):
                bn = os.path.basename(paths[kind])
                self.assertTrue(bn.startswith("Proto_Pad_3mm_"), f"{kind} mal nommé: {bn}")
                stems.add(os.path.splitext(bn)[0])
            self.assertEqual(len(stems), 1, f"Horodatages divergents: {stems}")
            dmesg_bn = os.path.basename(paths["dmesg"])
            self.assertTrue(dmesg_bn.startswith("Proto_Pad_3mm_") and dmesg_bn.endswith("_dmesg.txt"), dmesg_bn)

            # 2. JSON contient toutes les nouvelles métadonnées
            with open(paths["json"], encoding="utf-8") as f:
                pl = json.load(f)
            pm = pl["metadata"]
            self.assertEqual(pm["chassis_serial"], "CH-002")
            self.assertEqual(pm["board_serial"], "BM-003")
            self.assertEqual(pm["board_product"], "Supermicro X13")
            self.assertEqual(pm["chassis_cover"], "Ouvert")
            self.assertIn("déflecteur slot 2", pm["hw_changes"])

            # 3. CSV contient les nouvelles métadonnées
            with open(paths["csv"], encoding="utf-8") as f:
                csv_rows = list(csv.DictReader(f))
            csv_meta = {r["item"]: r["value"] for r in csv_rows if r["section"] == "metadata"}
            self.assertEqual(csv_meta["chassis_serial"], "CH-002")
            self.assertEqual(csv_meta["chassis_cover"], "Ouvert")
            self.assertIn("pâte CPU0", csv_meta["hw_changes"])

            # 4. HTML affiche les nouvelles infos et le bloc éditable hwChangesEditor
            html_txt = Path(paths["html"]).read_text(encoding="utf-8")
            self.assertIn("CH-002", html_txt)
            self.assertIn("BM-003", html_txt)
            self.assertIn("Ouvert", html_txt)
            self.assertIn('id="hwChangesEditor"', html_txt)
            self.assertIn("déflecteur slot 2", html_txt)

            # 5. fleet.py retrouve le rapport JSON même sans préfixe benchsuite_report_
            fleet_rows = fleet.collect_fleet(tmp)
            self.assertEqual(len(fleet_rows), 1)
            self.assertEqual(fleet_rows[0]["machine"], "SYS-001")

            # 6. windows_viewer classe correctement les fichiers renommés et associe dmesg/html/pdf/csv
            import sys
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "windows_viewer"))
            import benchsuite_viewer as wv
            db = wv.BenchSuiteDB(Path(tmp))
            db.scan()
            ov = db.get_overview()["reports"]
            self.assertEqual(len(ov), 1)
            self.assertTrue(ov[0]["html_rel_path"].endswith(".html"))
            if paths["pdf"].endswith(".pdf"):
                self.assertTrue(ov[0]["pdf_rel_path"].endswith(".pdf"))
            else:
                self.assertTrue(paths["pdf"].endswith(".txt"))
            self.assertTrue(ov[0]["csv_rel_path"].endswith(".csv"))
            self.assertTrue(ov[0]["dmesg_rel_path"].endswith("_dmesg.txt"))

    def test_save_and_load_report_meta_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", tmp))
            with fake_home:
                save_report_meta({
                    "system_name": "Essai_A",
                    "chassis_serial": "CH-A",
                    "board_serial": "BM-A",
                    "hw_changes": "Pad 2mm",
                })
                loaded = load_report_meta()
            self.assertEqual(loaded["system_name"], "Essai_A")
            self.assertEqual(loaded["chassis_serial"], "CH-A")
            self.assertEqual(loaded["board_serial"], "BM-A")
            self.assertEqual(loaded["hw_changes"], "Pad 2mm")
            self.assertIn("chassis_cover", loaded)


if __name__ == "__main__":
    unittest.main()
