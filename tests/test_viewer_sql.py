# -*- coding: utf-8 -*-
"""Tests unitaires et d'intégration du schéma SQLite relationnel v2 et de l'Explorateur SQL du viewer Windows."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from windows_viewer import benchsuite_viewer as bv


def _sample_report(
    name: str,
    model: str = "2CRSi OctoPus 2",
    hotspot0: float = 82.5,
    hotspot1: float = 91.2,
    throttle1: bool = False,
    hw_changes: str = "Pad thermique 3 mm",
    xid: bool = False,
) -> dict:
    hw_events = [{"severity": "critical", "category": "Xid", "device": "GPU 1", "line": "NVRM: Xid 79"}] if xid else []
    return {
        "benchsuite_version": "1.0.48",
        "exported_at": "2026-12-24T12:00:00",
        "metadata": {
            "system_name": name,
            "model": model,
            "board_product": "X13DEI-T",
            "serial": "SYS-001",
            "chassis_serial": "CH-002",
            "board_serial": "MB-42",
            "client": "R&D",
            "operator": "David",
            "ambient_temp": "22 °C",
            "fan_speed": "Auto",
            "chassis_cover": "Fermé",
            "hw_changes": hw_changes,
        },
        "system": {
            "name": name,
            "snapshot_at_start": {
                "cpu": {"modele": "EPYC 9554"},
                "ram": {"total_go": 256},
                "gpus": [{"index": 0, "nom": "H100"}, {"index": 1, "nom": "H100"}],
            },
        },
        "verdict": {
            "status": "NON_CONFORME" if (xid or throttle1) else "CONFORME",
            "label": "Non conforme" if (xid or throttle1) else "Conforme",
            "rules": ([{"level": "fail", "label": "Panne Xid détectée", "detail": "GPU 1"}] if xid else []),
        },
        "telemetry_summary": {
            "gpus": [
                {
                    "gpu_index": 0,
                    "label": "GPU 0 · 01:00.0",
                    "temp_core_max_c": 70.0,
                    "temp_core_moy_c": 67.5,
                    "temp_hotspot_max_c": hotspot0,
                    "temp_hotspot_moy_c": hotspot0 - 2.0,
                    "temp_vram_max_c": 76.0,
                    "delta_hotspot_moy_c": 13.0,
                    "delta_hotspot_p95_c": 15.0,
                    "delta_hotspot_status": "optimal",
                    "power_moy_w": 340.0,
                    "power_max_w": 360.0,
                    "freq_min_mhz": 1800.0,
                    "freq_max_mhz": 1980.0,
                    "throttle_detected": False,
                    "throttle_samples": 0,
                },
                {
                    "gpu_index": 1,
                    "label": "GPU 1 · 41:00.0",
                    "temp_core_max_c": 78.0,
                    "temp_core_moy_c": 75.0,
                    "temp_hotspot_max_c": hotspot1,
                    "temp_hotspot_moy_c": hotspot1 - 1.5,
                    "temp_vram_max_c": 84.0,
                    "delta_hotspot_moy_c": 21.0,
                    "delta_hotspot_p95_c": 23.0,
                    "delta_hotspot_status": "avertissement",
                    "power_moy_w": 355.0,
                    "power_max_w": 380.0,
                    "freq_min_mhz": 1400.0 if throttle1 else 1790.0,
                    "freq_max_mhz": 1980.0,
                    "throttle_detected": throttle1,
                    "throttle_samples": 12 if throttle1 else 0,
                },
            ]
        },
        "results": [
            {
                "name": "gpu-burn",
                "category": "GPU",
                "status": "error" if xid else "ok",
                "score": 45.2,
                "unit": "TFLOPS",
                "duration_s": 180.0,
                "timestamp": "2026-12-24T11:55:00",
                "command": "gpu_burn 180",
                "metrics": {
                    "cpu0_temp_max_c": 66.0,
                    "cpu1_temp_max_c": 71.0,
                    "series": {
                        "t": [0, 60, 120, 180],
                        "cpu0_temp": [40.0, 58.0, 64.0, 66.0],
                        "ssd0_temp": [35.0, 42.0, 46.0, 48.0],
                    },
                    "hardware_events": hw_events,
                    "pcie_links": {
                        "periphériques": [
                            {
                                "bus": "0000:41:00.0",
                                "nom": "NVIDIA H100",
                                "anomalies": [{"level": "warn", "code": "largeur", "label": "x8 au lieu de x16"}],
                            }
                        ]
                    },
                },
            }
        ],
    }


class TestViewerRelationalSqlV2(unittest.TestCase):
    def test_v1_to_v2_migration_backfills_tables_views_and_fts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "benchsuite.db"

            # Crée un schéma v1 minimal existant avec une ligne déjà présente (même size/mtime)
            j1 = root / "Proto_A_20261224_120000.json"
            j2 = root / "Proto_B_20261224_120500.json"
            j1.write_text(json.dumps(_sample_report("Proto_A", hotspot0=80.0, hotspot1=85.0, throttle1=False, xid=False)), encoding="utf-8")
            j2.write_text(json.dumps(_sample_report("Proto_B", hotspot0=83.0, hotspot1=98.5, throttle1=True, xid=True, hw_changes="PTM7950 GPU1")), encoding="utf-8")
            st1 = j1.stat()

            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE meta_db (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO meta_db(key, value) VALUES('schema_version', '1');
                CREATE TABLE reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, rel_path TEXT UNIQUE NOT NULL,
                    dir_rel_path TEXT NOT NULL, file_name TEXT NOT NULL, file_size INTEGER NOT NULL,
                    mtime REAL NOT NULL, sha1 TEXT NOT NULL, exported_at TEXT, benchsuite_version TEXT,
                    system_name TEXT, model TEXT, serial TEXT, order_no TEXT, operator TEXT, client TEXT,
                    ambient_temp TEXT, fan_speed TEXT, verdict_status TEXT, verdict_label TEXT,
                    critical_faults_count INTEGER DEFAULT 0, warn_faults_count INTEGER DEFAULT 0,
                    bench_count INTEGER DEFAULT 0, ok_count INTEGER DEFAULT 0, failed_count INTEGER DEFAULT 0,
                    stopped_count INTEGER DEFAULT 0, skipped_count INTEGER DEFAULT 0, cpu_model TEXT,
                    ram_total_gb REAL, os_info TEXT, gpu_count INTEGER DEFAULT 0, gpu_temp_max_c REAL,
                    gpu_hotspot_max_c REAL, throttle_detected INTEGER DEFAULT 0, pcie_anomalies_count INTEGER DEFAULT 0,
                    inventory_diffs_count INTEGER DEFAULT 0, incomplete_sections_count INTEGER DEFAULT 0,
                    dmesg_rel_path TEXT, html_rel_path TEXT, pdf_rel_path TEXT, csv_rel_path TEXT, alerts_summary TEXT
                );
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, rel_path TEXT UNIQUE NOT NULL,
                    dir_rel_path TEXT NOT NULL, file_name TEXT NOT NULL, ext TEXT NOT NULL,
                    kind TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL,
                    report_id INTEGER, dmesg_error_count INTEGER DEFAULT 0
                );
                """
            )
            conn.execute(
                "INSERT INTO reports(rel_path, dir_rel_path, file_name, file_size, mtime, sha1, system_name) VALUES (?, '.', ?, ?, ?, 'abc', 'Proto_A')",
                (j1.name, j1.name, st1.st_size, st1.st_mtime),
            )
            conn.execute(
                "INSERT INTO files(rel_path, dir_rel_path, file_name, ext, kind, size, mtime) VALUES (?, '.', ?, '.json', 'report_json', ?, ?)",
                (j1.name, j1.name, st1.st_size, st1.st_mtime),
            )
            conn.commit()
            conn.close()

            # L'ouverture v2 doit migrer le schéma et déclencher le backfill même pour Proto_A déjà caché en v1
            db = bv.BenchSuiteDB(root, db_path)
            stats = db.scan()
            self.assertEqual(stats["schema_version"], 2)
            self.assertEqual(stats["updated_reports"], 2)

            # Vérifie les tables relationnelles et vues SQL
            gpu_res = db.execute_readonly_sql("SELECT system_name, gpu_index, temp_hotspot_max_c, throttle_detected FROM v_gpu_thermal ORDER BY temp_hotspot_max_c DESC")
            self.assertEqual(gpu_res["row_count"], 4)
            self.assertEqual(gpu_res["rows"][0][0], "Proto_B")
            self.assertEqual(gpu_res["rows"][0][1], 1)
            self.assertEqual(gpu_res["rows"][0][2], 98.5)
            self.assertEqual(gpu_res["rows"][0][3], 1)

            al_res = db.execute_readonly_sql("SELECT system_name, severity, category, title FROM v_top_alerts WHERE severity = 'critical'")
            self.assertGreaterEqual(al_res["row_count"], 1)
            self.assertTrue(any("Xid" in str(r[3]) for r in al_res["rows"]))

            sens_res = db.execute_readonly_sql("SELECT sensor_key, value_max, unit FROM v_sensors_overview WHERE system_name = 'Proto_A' ORDER BY sensor_key")
            keys = {r[0] for r in sens_res["rows"]}
            self.assertIn("cpu0_temp", keys)
            self.assertIn("cpu1_temp", keys)
            self.assertIn("ssd0_temp", keys)

            health_res = db.execute_readonly_sql("SELECT system_name, alerts_count, hw_changes FROM v_reports_health ORDER BY system_name")
            self.assertEqual(health_res["row_count"], 2)
            self.assertGreaterEqual(health_res["rows"][1][1], 2)

            # Recherche FTS5 + repli sous-chaîne
            ov_ptm = db.get_overview(q="PTM7950")
            self.assertEqual([r["system_name"] for r in ov_ptm["reports"]], ["Proto_B"])
            ov_sn = db.get_overview(q="MB-42")
            self.assertEqual(len(ov_sn["reports"]), 2)

            # Détail rapport enrichi
            rid = ov_ptm["reports"][0]["id"]
            det = db.get_report_detail(rid)
            self.assertEqual(len(det["gpu_telemetry"]), 2)
            self.assertGreaterEqual(len(det["sensors_summary"]), 3)
            self.assertGreaterEqual(len(det["alerts"]), 2)

            # Suppression d'un fichier : nettoyage FTS5 et CASCADE
            j2.unlink()
            db.scan()
            self.assertEqual(db.get_overview(q="PTM7950")["reports"], [])
            rem_gpus = db.execute_readonly_sql("SELECT COUNT(*) FROM gpu_telemetry")["rows"][0][0]
            self.assertEqual(rem_gpus, 2)

    def test_readonly_sql_security_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "A_20261224_120000.json").write_text(json.dumps(_sample_report("A")), encoding="utf-8")
            db = bv.BenchSuiteDB(root)
            db.scan()

            # Requêtes autorisées : SELECT, WITH, EXPLAIN, commentaire initial, ; final
            self.assertEqual(db.execute_readonly_sql("-- test\nSELECT COUNT(*) FROM reports;")["rows"][0][0], 1)
            self.assertEqual(db.execute_readonly_sql("WITH g AS (SELECT * FROM gpu_telemetry) SELECT COUNT(*) FROM g")["rows"][0][0], 2)
            self.assertGreater(db.execute_readonly_sql("EXPLAIN QUERY PLAN SELECT * FROM v_gpu_thermal")["row_count"], 0)

            # Troncature propre
            trunc = db.execute_readonly_sql("SELECT * FROM gpu_telemetry", max_rows=1)
            self.assertEqual(trunc["row_count"], 1)
            self.assertTrue(trunc["truncated"])

            # Lecture FTS5 via l'authorizer lecture seule (PRAGMA interne data_version autorisé)
            if db._has_fts5:
                self.assertEqual(db.execute_readonly_sql('SELECT * FROM "reports_fts" LIMIT 10')["row_count"], 1)
                fts_match = db.execute_readonly_sql(
                    "SELECT system_name FROM reports_fts WHERE reports_fts MATCH 'Pad'"
                )
                self.assertEqual(fts_match["rows"], [["A"]])

            # Opérations interdites (mode lecture seule strict)
            for bad_sql in (
                "DELETE FROM reports",
                "DROP TABLE reports",
                "INSERT INTO meta_db VALUES('x','y')",
                "UPDATE reports SET model='hack'",
                "PRAGMA writable_schema = ON",
                "PRAGMA data_version",
                "ATTACH DATABASE '/tmp/evil.db' AS evil",
                "SELECT 1; DROP TABLE reports;",
                "   -- juste un commentaire",
            ):
                with self.assertRaises(ValueError, msg=f"Aurait dû être refusé : {bad_sql}"):
                    db.execute_readonly_sql(bad_sql)

    def test_http_sql_endpoints_and_js_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "A_20261224_120000.json").write_text(json.dumps(_sample_report("Serveur_SQL")), encoding="utf-8")
            db = bv.BenchSuiteDB(root)
            db.scan()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), bv.make_handler(db))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/api/sql_schema", timeout=5) as resp:
                    schema = json.loads(resp.read().decode("utf-8"))
                names = {o["name"] for o in schema["objects"]}
                self.assertTrue({"reports", "gpu_telemetry", "sensors_summary", "alerts", "v_reports_health", "v_gpu_thermal", "v_top_alerts", "v_sensors_overview"}.issubset(names))

                req = urllib.request.Request(
                    f"{base}/api/sql",
                    data=json.dumps({"query": "SELECT system_name, gpu_index FROM v_gpu_thermal ORDER BY gpu_index", "limit": 50}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(res["row_count"], 2)
                self.assertEqual(res["rows"][0][0], "Serveur_SQL")

                q_enc = urllib.parse.quote("SELECT system_name, temp_hotspot_max_c FROM v_gpu_thermal")
                with urllib.request.urlopen(f"{base}/api/sql_export?format=csv&q={q_enc}", timeout=5) as resp:
                    csv_data = resp.read().decode("utf-8-sig")
                self.assertIn("system_name;temp_hotspot_max_c", csv_data)
                self.assertIn("Serveur_SQL", csv_data)

                bad_req = urllib.request.Request(
                    f"{base}/api/sql",
                    data=json.dumps({"query": "DROP TABLE reports"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                ctx.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

            if shutil.which("node"):
                page = bv.build_viewer_html()
                scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page, re.S)
                self.assertTrue(scripts)
                js_path = os.path.join(tmp, "viewer.js")
                with open(js_path, "w", encoding="utf-8") as f:
                    f.write(scripts[-1])
                chk = subprocess.run(["node", "--check", js_path], capture_output=True, text=True, timeout=15)
                self.assertEqual(chk.returncode, 0, msg=chk.stderr)


if __name__ == "__main__":
    unittest.main()
