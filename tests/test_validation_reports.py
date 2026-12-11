# -*- coding: utf-8 -*-
"""Tests de génération des rapports de validation (FIO multi-disques, capteurs HDD/SSD, graphiques HTML/PDF)."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from core import runner as rn
from core import ssd_diagnostics as sd
from core.result import BenchmarkResult
from exporters.common import _series_for_result, unique_result_names
from exporters.html_report import export_html


class TestValidationReportGeneration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="benchsuite_valrep_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hdd_sensor_never_reads_unrelated_nvme_hwmon(self):
        """Un HDD (/dev/sda) sans drivetemp ne doit JAMAIS lire la température du NVMe (/sys/class/hwmon/hwmon0)."""
        fake_hwmon = os.path.join(self.tmp, "hwmon")
        nvme_hw = os.path.join(fake_hwmon, "hwmon0")
        os.makedirs(nvme_hw)
        with open(os.path.join(nvme_hw, "name"), "w") as f:
            f.write("nvme\n")
        with open(os.path.join(nvme_hw, "temp1_input"), "w") as f:
            f.write("34600\n")  # 34.6 °C du NVMe

        orig_isdir = os.path.isdir
        orig_exists = os.path.exists
        orig_listdir = os.listdir
        orig_get_val = sd._get_sysfs_val

        def fake_isdir(p):
            if p == "/sys/class/hwmon":
                return True
            if p.startswith("/sys/class/"):
                return False
            return orig_isdir(p)

        def fake_exists(p):
            if p.startswith("/sys/class/"):
                return False
            return orig_exists(p)

        def fake_listdir(p):
            if p == "/sys/class/hwmon":
                return ["hwmon0"]
            return orig_listdir(p)

        def fake_get_val(p):
            if p.startswith("/sys/class/hwmon/"):
                return orig_get_val(p.replace("/sys/class/hwmon", fake_hwmon, 1))
            return orig_get_val(p)

        sd._SMARTCTL_TEMP_CACHE.clear()
        fake_smart = MagicMock(stdout="194 Temperature_Celsius     0x0002   157   157   000    Old_age   Always       -       41 (Min/Max 22/45)\n")
        with patch("os.path.isdir", side_effect=fake_isdir), \
             patch("os.path.exists", side_effect=fake_exists), \
             patch("os.listdir", side_effect=fake_listdir), \
             patch.object(sd, "_get_sysfs_val", side_effect=fake_get_val), \
             patch("core.privileged.run_if_elevated", return_value=fake_smart):
            temp_hdd, pwr_hdd = sd._read_single_ssd_sensors("/dev/sda")
        self.assertEqual(temp_hdd, 41.0)
        self.assertEqual(pwr_hdd, 0.0)

    def test_split_multidisk_fio_in_runner_and_unique_names(self):
        """Un test FIO multi-disques en séquence est découpé en 1 résultat par disque avec ses propres métriques et courbes."""
        br = BenchmarkResult(
            name="fio — Stabilité — Intégrité des données (écriture + relecture CRC, 30 min)",
            category="Stockage",
            score=420.0,
            unit="MiB/s",
            duration_s=1800.0,
            raw_output="raw",
            status="ok",
            command="fio --name=job0 --filename=/dev/sda --name=job1 --filename=/dev/sdb",
            metrics={
                "path": "/dev/sda,/dev/sdb",
                "profile_id": "stab_verify_crc_30m",
                "mode": "randwrite",
                "taille_bloc": "16k",
                "iodepth": 32,
                "jobs": 4,
                "moteur_io": "libaio",
                "command": "fio --name=job0 --filename=/dev/sda --name=job1 --filename=/dev/sdb",
                "jobs_details": [
                    {
                        "name": "job0", "file": "/dev/sda",
                        "lecture_MiB_s": 0.0, "ecriture_MiB_s": 210.5,
                        "lecture_IOPS": 0, "ecriture_IOPS": 13472,
                        "lat_lect_moy_ms": 0.0, "lat_ecr_moy_ms": 9.4,
                        "disk_temp_max_c": 41.0, "disk_temp_moy_c": 39.5,
                        "series": {"t": [1.0, 2.0, 3.0], "disk_temp": [38.0, 40.0, 41.0]},
                        "series_labels": {"disk_temp": "sda — Température"},
                    },
                    {
                        "name": "job1", "file": "/dev/sdb",
                        "lecture_MiB_s": 0.0, "ecriture_MiB_s": 195.2,
                        "lecture_IOPS": 0, "ecriture_IOPS": 12490,
                        "lat_lect_moy_ms": 0.0, "lat_ecr_moy_ms": 10.1,
                        "disk_temp_max_c": 37.0, "disk_temp_moy_c": 36.0,
                        "series": {"t": [1.0, 2.0, 3.0], "disk_temp": [35.0, 36.0, 37.0]},
                        "series_labels": {"disk_temp": "sdb — Température"},
                    },
                ],
            },
        )
        split = rn._split_multidisk_fio(br)
        self.assertEqual(len(split), 2)
        self.assertIn("(/dev/sda)", split[0].name)
        self.assertIn("(/dev/sdb)", split[1].name)
        self.assertEqual(split[0].score, 210.5)
        self.assertEqual(split[1].score, 195.2)
        self.assertEqual(split[0].metrics["path"], "/dev/sda")
        self.assertEqual(split[1].metrics["path"], "/dev/sdb")
        self.assertEqual(split[0].metrics["series"]["disk_temp"], [38.0, 40.0, 41.0])
        self.assertEqual(split[1].metrics["series"]["disk_temp"], [35.0, 36.0, 37.0])
        self.assertEqual(split[0].metrics["command"], br.command)
        self.assertEqual(split[1].metrics["command"], br.command)

        # Deux résultats FIO de même nom sur des disques distincts → disambiguïsation par chemin (pas #1/#2)
        r1 = BenchmarkResult("fio — CRC", "Stockage", 500.0, "MiB/s", 60.0, "", metrics={"path": "/dev/nvme0n1"})
        r2 = BenchmarkResult("fio — CRC", "Stockage", 180.0, "MiB/s", 60.0, "", metrics={"path": "/dev/sda"})
        uniq = unique_result_names([r1, r2])
        self.assertEqual(uniq[0].name, "fio — CRC (/dev/nvme0n1)")
        self.assertEqual(uniq[1].name, "fio — CRC (/dev/sda)")

    def test_pdf_series_deduplicates_disk_temp_and_skips_zero_power(self):
        """_series_for_result ne doit jamais dupliquer disk_temp ni inclure disk_power tout à zéro."""
        r = BenchmarkResult(
            name="fio — HDD Burn",
            category="Stockage",
            score=200.0,
            unit="MiB/s",
            duration_s=120.0,
            raw_output="",
            metrics={
                "series": {
                    "t": [1.0, 2.0, 3.0],
                    "disk_temp": [38.0, 39.0, 40.0],
                    "disk_power": [0.0, 0.0, 0.0],
                },
                "series_t": [1.0, 2.0, 3.0],
                "series_temp": [38.0, 39.0, 40.0],
                "series_power": [0.0, 0.0, 0.0],
            },
        )
        ser = _series_for_result(r)
        self.assertIsNotNone(ser)
        self.assertEqual(len(ser["series"]), 1)
        self.assertEqual(ser["series"][0][2], [38.0, 39.0, 40.0])

    def test_html_report_clears_gpu_filters_and_deduplicates_fio_temp_series_in_node(self):
        """Reproduit les 2 captures utilisateur et exécute le JS réel du rapport HTML sous Node.js."""
        gpu_res = BenchmarkResult(
            name="GPU gpu-fryer",
            category="GPU",
            score=42.0,
            unit="TFLOPS",
            duration_s=60.0,
            raw_output="",
            status="ok",
            metrics={
                "series": {
                    "t": [0, 5, 10, 15],
                    "gpu0_temp": [45, 65, 70, 72],
                    "gpu0_temp_hotspot": [55, 76, 81, 83],
                    "gpu0_temp_vram": [50, 70, 75, 77],
                },
            },
        )
        # Capture 1 : test FIO en erreur sans métriques graphiques
        fio_err = BenchmarkResult(
            name="fio — Chauffe — Aléatoire mixte soutenu (4K 70/30, 1 h)",
            category="Stockage",
            score=None,
            unit="MiB/s",
            duration_s=2.0,
            raw_output="Device or resource busy",
            status="error",
            notes="Impossible d'exécuter fio sur le périphérique : Device or resource busy",
            metrics={"erreur": "Device or resource busy", "path": "/dev/sda"},
        )
        # Capture 2 : ancien format FIO multi-disques avec 6 courbes redondantes (disk_temp + ssd0..3 + series_temp) et power=0
        fio_legacy_multi = BenchmarkResult(
            name="fio — Stabilité — Intégrité des données (écriture + relecture CRC, 30 min)",
            category="Stockage",
            score=620.0,
            unit="MiB/s",
            duration_s=1800.0,
            raw_output="",
            status="ok",
            metrics={
                "path": "/dev/nvme0n1,/dev/sda,/dev/sdb,/dev/sdc",
                "mode": "randwrite",
                "taille_bloc": "16k",
                "lecture_MiB_s": 0.0,
                "ecriture_MiB_s": 620.0,
                "ecriture_IOPS": 39680,
                "lat_ecr_moy_ms": 3.2,
                "series": {
                    "t": [0, 10, 20, 30],
                    "disk_temp": [30.0, 33.0, 34.5, 34.9],
                    "disk_power": [0.0, 0.0, 0.0, 0.0],
                    "ssd0_temp": [30.0, 33.0, 34.5, 34.9],
                    "ssd0_power": [0.0, 0.0, 0.0, 0.0],
                    "ssd1_temp": [28.0, 30.0, 31.0, 31.5],
                    "ssd1_power": [0.0, 0.0, 0.0, 0.0],
                    "ssd2_temp": [27.0, 29.0, 30.0, 30.5],
                    "ssd2_power": [0.0, 0.0, 0.0, 0.0],
                    "ssd3_temp": [29.0, 31.0, 32.0, 32.5],
                    "ssd3_power": [0.0, 0.0, 0.0, 0.0],
                },
                "series_t": [0, 10, 20, 30],
                "series_temp": [30.0, 33.0, 34.5, 34.9],
                "series_power": [0.0, 0.0, 0.0, 0.0],
                "jobs_details": [
                    {"name": "job0", "file": "/dev/nvme0n1", "lecture_MiB_s": 0, "ecriture_MiB_s": 300.0, "ecriture_IOPS": 19200, "lat_ecr_moy_ms": 1.1, "disk_temp_max_c": 34.9, "disk_temp_moy_c": 33.1},
                    {"name": "job1", "file": "/dev/sda", "lecture_MiB_s": 0, "ecriture_MiB_s": 110.0, "ecriture_IOPS": 7040, "lat_ecr_moy_ms": 4.2, "disk_temp_max_c": 31.5, "disk_temp_moy_c": 30.1},
                    {"name": "job2", "file": "/dev/sdb", "lecture_MiB_s": 0, "ecriture_MiB_s": 105.0, "ecriture_IOPS": 6720, "lat_ecr_moy_ms": 4.5, "disk_temp_max_c": 30.5, "disk_temp_moy_c": 29.1},
                    {"name": "job3", "file": "/dev/sdc", "lecture_MiB_s": 0, "ecriture_MiB_s": 105.0, "ecriture_IOPS": 6720, "lat_ecr_moy_ms": 4.6, "disk_temp_max_c": 32.5, "disk_temp_moy_c": 31.1},
                ],
            },
        )
        html_path = export_html([gpu_res, fio_err, fio_legacy_multi], self.tmp, {"system_name": "srv-proto"}, {})
        with open(html_path, encoding="utf-8") as f:
            doc = f.read()

        # Tableau "Détail par disque (fio)" présent (jamais "série 4 points" pour jobs_details)
        self.assertIn("Détail par disque (fio)", doc)
        self.assertNotIn("jobs details</td><td>série 4 points", doc)

        # Payload HTML nettoyé : plus de series_temp/disk_temp redondants ni de disk_power tout à 0
        pm = re.search(r'<script[^>]*id="payload"[^>]*>(.*?)</script>', doc, re.S)
        self.assertIsNotNone(pm)
        pl = json.loads(pm.group(1).replace("<\\/", "</"))
        fio_m = pl["results"][2]["metrics"]
        self.assertNotIn("series_temp", fio_m)
        self.assertNotIn("series_power", fio_m)
        self.assertNotIn("disk_temp", fio_m["series"])
        self.assertNotIn("disk_power", fio_m["series"])
        self.assertNotIn("ssd0_power", fio_m["series"])

        # Exécuter le JS du rapport sous Node.js pour vérifier les transitions GPU -> FIO erreur -> FIO multi-disques
        if not shutil.which("node"):
            self.skipTest("node absent")
        scripts = re.findall(r"<script(?![^>]*\bsrc=)(?![^>]*id=\"payload\")(?![^>]*id=\"elecData\")[^>]*>(.*?)</script>", doc, re.S)
        main_js = scripts[-1]
        js_path = os.path.join(self.tmp, "report_check.js")
        payload_js = json.dumps(pm.group(1).replace("<\\/", "</"))
        harness = f"""
const payloadText = {payload_js};
function mkEl(id) {{
  return {{
    id, value: '0', innerHTML: '', textContent: '', innerText: '', style: {{}}, dataset: {{}},
    classList: {{ add(){{}}, remove(){{}}, contains(){{ return false; }} }},
    parentElement: {{ innerHTML: '' }},
    addEventListener(){{}}, querySelectorAll(){{ return []; }}, querySelector(){{ return null; }},
    hasAttribute(){{ return false; }}, getAttribute(){{ return ''; }}, setAttribute(){{}}, removeAttribute(){{}},
  }};
}}
const els = {{}};
const ids = ['payload','elecData','benchSelect','metricTabs','chartTitle','chartSubtitle','mainChart','statGrid','legendRow','chartQuickFilters','resetZoomBtn','compareBenchSelect','compareReportNames','compareOutput','nvbandwidthTab','nvbandwidth','nvbandwidthContent','jsonDump','themeBtn','lightCss','downloadEditedHtml','mainTabs'];
ids.forEach(id => els[id] = mkEl(id));
els.payload.textContent = payloadText;
els.elecData.textContent = '[]';
global.window = {{ __theme: 'dark', Chart: null }};
global.localStorage = {{ getItem(){{ return null; }}, setItem(){{}}, removeItem(){{}} }};
global.document = {{
  body: mkEl('body'),
  documentElement: mkEl('html'),
  getElementById(id) {{ if (!els[id]) els[id] = mkEl(id); return els[id]; }},
  querySelectorAll() {{ return []; }},
  addEventListener() {{}},
}};
global.Chart = function(canvas, cfg) {{
  this.cfg = cfg;
  this.destroy = () => {{}};
  this.resetZoom = () => {{}};
}};
global.Chart.instances = {{}};
{main_js}

// 1) GPU actif -> les filtres GPU (Cœurs / Hotspots / VRAM) doivent apparaître et Y ne commence pas à 0 sur temp
els.benchSelect.value = '0';
els.benchSelect.onchange();
if (mainChart.cfg.options.scales.y.beginAtZero !== false) {{
  throw new Error('beginAtZero attendu false pour temp, obtenu ' + mainChart.cfg.options.scales.y.beginAtZero);
}}
const gpuFilters = els.chartQuickFilters.innerHTML;
if (!gpuFilters.includes('Cœurs') || !gpuFilters.includes('Hotspots') || !gpuFilters.includes('VRAM')) {{
  throw new Error('Filtres GPU manquants: ' + gpuFilters);
}}

// 2) Bascule vers FIO en erreur (index 1) -> filtres GPU VIDÉS, titre sans "Température", carte "Test en erreur"
els.benchSelect.value = '1';
els.benchSelect.onchange();
if (els.chartQuickFilters.innerHTML !== '' || els.chartQuickFilters.style.display !== 'none') {{
  throw new Error('Filtres GPU résiduels sur test FIO en erreur: ' + els.chartQuickFilters.innerHTML);
}}
if (els.chartTitle.textContent.includes('Température')) {{
  throw new Error('Titre trompeur sur test en erreur: ' + els.chartTitle.textContent);
}}
if (!els.statGrid.innerHTML.includes('Test en erreur')) {{
  throw new Error('Carte erreur manquante: ' + els.statGrid.innerHTML);
}}

// 3) Bascule vers FIO multi-disques (index 2) -> Débit par disque (4 barres, Y à 0), Température = 4 disques nommés (Y auto)
els.benchSelect.value = '2';
els.benchSelect.onchange();
if (mainChart.cfg.options.scales.y.beginAtZero !== true) {{
  throw new Error('beginAtZero attendu true pour throughput, obtenu ' + mainChart.cfg.options.scales.y.beginAtZero);
}}
setActiveMetric('temp');
buildMainChart();
if (mainChart.cfg.options.scales.y.beginAtZero !== false) {{
  throw new Error('beginAtZero attendu false pour temp FIO, obtenu ' + mainChart.cfg.options.scales.y.beginAtZero);
}}
const tputScalars = groupScalars(payload.results[2], 'throughput');
if (tputScalars.length !== 4 || !tputScalars[0].label.includes('nvme0n1') || !tputScalars[1].label.includes('sda')) {{
  throw new Error('Débit par disque incorrect: ' + JSON.stringify(tputScalars));
}}
const tempSer = groupSeries(payload.results[2], 'temp').series;
if (tempSer.length !== 4) {{
  throw new Error('Attendu 4 courbes temp (1 par disque), obtenu ' + tempSer.length + ': ' + JSON.stringify(tempSer.map(s=>s.label)));
}}
const labels = tempSer.map(s => s.label);
if (labels[0] !== 'nvme0n1 — Température' || labels[1] !== 'sda — Température' || labels[2] !== 'sdb — Température' || labels[3] !== 'sdc — Température') {{
  throw new Error('Libellés temp incorrects: ' + JSON.stringify(labels));
}}
const pwrSer = groupSeries(payload.results[2], 'power').series;
if (pwrSer.length !== 0) {{
  throw new Error('Courbes puissance à 0 non filtrées: ' + JSON.stringify(pwrSer));
}}
if (!yBeginsAtZero('throughput') || !yBeginsAtZero('iops') || !yBeginsAtZero('power') || yBeginsAtZero('temp') || yBeginsAtZero('voltage')) {{
  throw new Error('yBeginsAtZero incohérent');
}}
console.log('NODE_VALIDATION_OK');
"""
        with open(js_path, "w", encoding="utf-8") as f:
            f.write(harness)
        r = subprocess.run(["node", js_path], capture_output=True, text=True, timeout=15)
        self.assertEqual(r.returncode, 0, msg=f"Node JS failed:\nSTDOUT: {r.stdout}\nSTDERR: {r.stderr}")
        self.assertIn("NODE_VALIDATION_OK", r.stdout)

    def test_fio_partial_error_keeps_healthy_disks_data_and_temps(self):
        """Quand 1 disque sur 3 est en erreur dans FIO (rc != 0 avec JSON ou erreur d'ouverture),
        les 2 autres disques gardent leurs résultats OK et leurs courbes de température."""
        from unittest import mock
        from core import fio_runner
        from core.runner import _fio_result, _split_multidisk_fio

        def _mk_job(name, dev, r_bw, w_bw, err_code=0, err_msg=""):
            return {
                "jobname": name,
                "error": err_code,
                "error_msg": err_msg,
                "job_options": {"filename": dev},
                "read": {"bw_bytes": int(r_bw * 1e6), "iops": r_bw * 100, "lat_ns": {"mean": 500000}},
                "write": {"bw_bytes": int(w_bw * 1e6), "iops": w_bw * 100, "lat_ns": {"mean": 600000}},
            }

        # Cas 1 : fio sort avec rc=1 mais fournit le JSON (nvme0n1 & nvme1n1 OK, nvme2n1 en erreur EIO)
        fake_json = json.dumps({
            "jobs": [
                _mk_job("job0", "/dev/nvme0n1", 1200.0, 900.0, 0),
                _mk_job("job1", "/dev/nvme1n1", 1180.0, 880.0, 0),
                _mk_job("job2", "/dev/nvme2n1", 0.0, 0.0, 5, "Input/output error"),
            ]
        })

        def fake_popen(cmd, timeout_s, stop_fn, cb, expected_runtime_s=30, target_path="", series=None, on_series=None):
            if series is not None:
                series["t"] = [0.0, 10.0, 20.0]
                series["disk_temp"] = [38.0, 46.0, 51.0]
                series["disk_power"] = [0.0, 0.0, 0.0]
                series["ssd0_temp"] = [38.0, 46.0, 51.0]
                series["ssd1_temp"] = [36.0, 44.0, 49.0]
                series["ssd2_temp"] = [35.0, 40.0, 40.0]
            return 1, fake_json, "fio: pid=1234, err=5/file:io_u.c:1800, func=io_u error, error=Input/output error"

        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(fio_runner, "tool_exists", return_value=True), \
             mock.patch.object(fio_runner, "best_engine", return_value="libaio"), \
             mock.patch("core.safety.check_targets", return_value=("ok", "")), \
             mock.patch("core.privileged.ensure_elevated_session", return_value=(True, "")), \
             mock.patch.object(fio_runner, "_nvme_snapshot", return_value=[]), \
             mock.patch.object(fio_runner, "_run_fio_popen", side_effect=fake_popen):
            rd = fio_runner.run_fio_from_params(
                path="/dev/nvme0n1,/dev/nvme1n1,/dev/nvme2n1",
                rw_mode="randrw", bs="16k", runtime_s=60, raw_device=True,
            )

        self.assertTrue(rd.get("partial_ok"))
        self.assertEqual(len(rd["metrics"]["jobs_details"]), 3)
        br = _fio_result("fio — Chauffe aléatoire mixte soutenue", rd, 0.0, "/dev/nvme0n1,/dev/nvme1n1,/dev/nvme2n1", media="ssd", profile_id="heat_rand_mixed_1h")
        split = _split_multidisk_fio(br)
        self.assertEqual(len(split), 3)
        self.assertEqual([r.status for r in split], ["ok", "ok", "error"])
        self.assertEqual([r.category for r in split], ["Stockage SSD", "Stockage SSD", "Stockage SSD"])
        self.assertEqual(split[0].metrics.get("disk_temp_max_c"), 51.0)
        self.assertEqual(split[1].metrics.get("disk_temp_max_c"), 49.0)
        self.assertGreater(split[0].score, 1000.0)
        self.assertIn("Input/output error", split[2].notes)

        # Cas 2 : 1 disque échoue à l'ouverture (Device or resource busy, 0 JSON) -> relance auto sur les 2 disques sains
        calls = []

        def fake_popen_open_err(cmd, timeout_s, stop_fn, cb, expected_runtime_s=30, target_path="", series=None, on_series=None):
            calls.append(target_path)
            if "/dev/nvme2n1" in target_path:
                return 1, "", "fio: failed opening blockdev /dev/nvme2n1: Device or resource busy"
            if series is not None:
                series["t"] = [0.0, 10.0]
                series["disk_temp"] = [42.0, 50.0]
                series["ssd0_temp"] = [42.0, 50.0]
                series["ssd1_temp"] = [40.0, 48.0]
            ok_json = json.dumps({
                "jobs": [
                    _mk_job("job0", "/dev/nvme0n1", 1000.0, 800.0, 0),
                    _mk_job("job1", "/dev/nvme1n1", 980.0, 790.0, 0),
                ]
            })
            return 0, ok_json, ""

        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(fio_runner, "tool_exists", return_value=True), \
             mock.patch.object(fio_runner, "best_engine", return_value="libaio"), \
             mock.patch("core.safety.check_targets", return_value=("ok", "")), \
             mock.patch("core.privileged.ensure_elevated_session", return_value=(True, "")), \
             mock.patch.object(fio_runner, "_nvme_snapshot", return_value=[]), \
             mock.patch.object(fio_runner, "_run_fio_popen", side_effect=fake_popen_open_err):
            rd2 = fio_runner.run_fio_from_params(
                path="/dev/nvme0n1,/dev/nvme1n1,/dev/nvme2n1",
                rw_mode="randrw", bs="16k", runtime_s=60, raw_device=True,
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], "/dev/nvme0n1,/dev/nvme1n1")
        self.assertTrue(rd2.get("partial_ok"))
        br2 = _fio_result("fio — Chauffe aléatoire mixte soutenue", rd2, 0.0, "/dev/nvme0n1,/dev/nvme1n1,/dev/nvme2n1", media="ssd")
        split2 = _split_multidisk_fio(br2)
        self.assertEqual([r.status for r in split2], ["ok", "ok", "error"])
        self.assertEqual(split2[0].metrics.get("disk_temp_max_c"), 50.0)
        self.assertEqual(split2[1].metrics.get("disk_temp_max_c"), 48.0)

    def test_fio_filter_disks_and_html_distinguishes_ssd_and_hdd(self):
        """filter_fio_disks sépare strictement SSD (NVMe+SATA) et HDD, et le rapport HTML affiche
        deux tableaux et badges distincts Stockage SSD / NVMe vs Stockage HDD."""
        import ast
        from pathlib import Path
        from exporters.html_report import export_html

        fio_src = (Path(__file__).resolve().parent.parent / "ui/fio_page.py").read_text(encoding="utf-8")
        tree = ast.parse(fio_src, filename="ui/fio_page.py")
        fn_node = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "filter_fio_disks"), None)
        self.assertIsNotNone(fn_node)
        ns = {}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "ui/fio_page.py", "exec"), ns)
        flt = ns["filter_fio_disks"]

        disks = [
            {"path": "/dev/nvme0n1", "tran": "nvme", "media": "SSD", "rota": False},
            {"path": "/dev/sda", "tran": "sata", "media": "SSD", "rota": False},
            {"path": "/dev/sdb", "tran": "sata", "media": "HDD", "rota": True},
        ]
        self.assertEqual([d["path"] for d in flt(disks, "nvme")], ["/dev/nvme0n1", "/dev/sda"])
        self.assertEqual([d["path"] for d in flt(disks, "hdd")], ["/dev/sdb"])

        ssd_res = BenchmarkResult(
            name="fio — Chauffe aléatoire mixte soutenue (/dev/nvme0n1)",
            category="Stockage SSD",
            score=1450.0, unit="MiB/s", duration_s=60.0, raw_output="", status="ok",
            metrics={"path": "/dev/nvme0n1", "media": "SSD", "profile_id": "heat_rand_mixed_1h", "lecture_MiB_s": 1450.0},
        )
        hdd_res = BenchmarkResult(
            name="fio — Burn-in HDD 2h (/dev/sdb)",
            category="Stockage HDD",
            score=210.0, unit="MiB/s", duration_s=60.0, raw_output="", status="ok",
            metrics={"path": "/dev/sdb", "media": "HDD", "profile_id": "hdd_burn_in_2h", "ecriture_MiB_s": 210.0},
        )
        html_path = export_html([ssd_res, hdd_res], self.tmp, {"system_name": "srv-mix"}, {})
        doc = Path(html_path).read_text(encoding="utf-8")
        self.assertIn("⚡ Résultats Stockage SSD / NVMe (fio)", doc)
        self.assertIn("💽 Résultats Stockage HDD (fio)", doc)
        self.assertIn("⚡ SSD / NVMe", doc)
        self.assertIn("💽 HDD", doc)
        self.assertIn('data-bucket="storage_ssd"', doc)
        self.assertIn('data-bucket="storage_hdd"', doc)
        self.assertIn("benchBucketFilters", doc)

    def test_preserve_data_on_error_across_all_benchmarks(self):
        """Tout benchmark en erreur ou en exception conserve ses séries, scores partiels et affiche
        le bandeau d'incident au-dessus des courbes dans le rapport HTML."""
        from pathlib import Path
        from unittest import mock
        import core.runner as runner
        import core.benchmarks as benchmarks
        import core.bench_net as bench_net
        from exporters.html_report import export_html

        # 1. Filet de sécurité dans core/runner.py : une étape qui émet des séries puis plante
        def crashing_gpu_bench(cb=None, series_cb=None, kill_event=None, **kw):
            if series_cb:
                series_cb({"t": 0.0, "gpu0_temp": 55.0, "gpu0_power": 180.0})
                series_cb({"t": 5.0, "gpu0_temp": 79.0, "gpu0_power": 310.0})
            raise RuntimeError("CUDA illegal memory access")

        fake_catalog = [{
            "id": "gpu_crash_test",
            "name": "GPU crash test",
            "category": "GPU",
            "fn": crashing_gpu_bench,
            "params": {},
        }]
        with mock.patch.object(benchmarks, "CATALOG", fake_catalog):
            res_crash = runner._run_step_inner({"bench": "gpu_crash_test"})
        self.assertEqual(res_crash.status, "error")
        self.assertEqual(res_crash.category, "GPU")
        self.assertIn("series", res_crash.metrics)
        self.assertEqual(res_crash.metrics["series"]["gpu0_temp"], [55.0, 79.0])
        self.assertEqual(res_crash.metrics["series"]["gpu0_power"], [180.0, 310.0])

        # 2. bench_storage_fio : rc != 0 mais séries + JSON partiel conservés
        partial_fio_json = json.dumps({
            "jobs": [{
                "read": {"bw_bytes": 524288000, "iops": 128000, "lat_ns": {"mean": 250000}},
                "write": {"bw_bytes": 0, "iops": 0, "lat_ns": {"mean": 0}},
            }]
        })

        def fake_poll_ssd(series, stop_ev, t0, path, on_series_cb):
            series["t"].extend([0.0, 4.0])
            series["temp"].extend([41.0, 56.0])
            series["power"].extend([5.0, 8.5])

        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(benchmarks, "tool_exists", return_value=True), \
             mock.patch("core.safety.check_targets", return_value=("ok", "")), \
             mock.patch.object(benchmarks, "_poll_ssd_sensors", side_effect=fake_poll_ssd), \
             mock.patch.object(benchmarks, "_run", return_value=(1, partial_fio_json, "fio: I/O error on sector 42")):
            res_fio = benchmarks.bench_storage_fio(path=self.tmp, rw_mode="randread", runtime_s=5)
        self.assertEqual(res_fio.status, "error")
        self.assertEqual(res_fio.score, 500.0)
        self.assertEqual(res_fio.metrics.get("disk_temp_max_c"), 56.0)
        self.assertEqual(res_fio.metrics["series"]["disk_temp"], [41.0, 56.0])

        # 3. Réseau iperf3 : rc != 0 avec intervalles JSON partiels conservés
        iperf_partial_json = json.dumps({
            "intervals": [
                {"sum": {"end": 1.0, "bits_per_second": 9_400_000_000}},
                {"sum": {"end": 2.0, "bits_per_second": 9_600_000_000}},
            ],
            "error": "the client has unexpectedly closed the connection",
        })
        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(bench_net, "tool_exists", return_value=True), \
             mock.patch.object(bench_net, "_iperf3_run", return_value=(1, iperf_partial_json, "", False)):
            res_net = bench_net.bench_net_iperf_tcp(host="192.0.2.10", time_s=10)
        self.assertEqual(res_net.status, "error")
        self.assertEqual(res_net.score, 9500.0)
        self.assertEqual(res_net.metrics["series"]["net_mbps"], [9400.0, 9600.0])

        # 4. Rapport HTML : bandeau #chartStatusBanner + courbes conservées sur test en erreur
        html_path = export_html([res_crash, res_net], self.tmp, {"system_name": "srv-err"}, {})
        doc = Path(html_path).read_text(encoding="utf-8")
        self.assertIn('id="chartStatusBanner"', doc)
        self.assertIn("données conservées jusqu’à l’incident", doc)
        self.assertIn("CUDA illegal memory access", doc)
        self.assertIn("net_mbps", doc)

    def test_dual_socket_cpu_labels_cpu0_and_cpu1(self):
        """Sur un serveur bi-socket, les courbes HTML et PDF doivent afficher CPU0 et CPU1
        de façon cohérente (jamais 'CPU — température' + 'temp s1')."""
        import shutil
        import subprocess
        from pathlib import Path
        from exporters.common import _series_for_result
        from exporters.html_report import export_html

        cpu_res = BenchmarkResult(
            name="CPU · Cœurs physiques — Rapide (30 min)",
            category="CPU + RAM",
            score=120000.0, unit="bogo-ops/s", duration_s=1800.0, raw_output="", status="ok",
            metrics={
                "series_t": [0.0, 10.0, 20.0],
                "series_temp": [72.1, 90.5, 93.5],
                "series_temp_s1": [70.0, 84.0, 84.8],
                "series_power": [180.0, 240.0, 245.0],
                "series_power_s1": [175.0, 235.0, 238.0],
                "series_freq": [3200, 3400, 3400],
                "series_freq_s1": [3150, 3350, 3350],
                "series_ram_temp": [38.0, 40.0, 40.0],
            },
        )
        # 1. PDF (_series_for_result)
        pdf_ser = _series_for_result(cpu_res)
        pdf_labels = [lbl for _k, lbl, _v in pdf_ser["series"]]
        self.assertIn("CPU0 — Température °C", pdf_labels)
        self.assertIn("CPU1 — Température °C", pdf_labels)
        self.assertIn("CPU0 — Puissance W", pdf_labels)
        self.assertIn("CPU1 — Puissance W", pdf_labels)

        # 2. HTML (exécution réelle JS sous Node.js)
        html_path = export_html([cpu_res], self.tmp, {"system_name": "srv-2s"}, {})
        doc = Path(html_path).read_text(encoding="utf-8")
        node = shutil.which("node")
        if node:
            m_pay = re.search(r'<script[^>]*id="payload"[^>]*>(.*?)</script>', doc, re.S)
            self.assertIsNotNone(m_pay)
            payload_js = m_pay.group(1).replace("<\\/", "</")
            idx_fn = doc.find("const METRIC_GROUPS=")
            idx_end = doc.find("function applicableMetrics(", idx_fn)
            snippet = doc[idx_fn:idx_end]
            js_test = (
                f"const payload = {payload_js};\n"
                f"{snippet}\n"
                "const r = payload.results[0];\n"
                "const temps = groupSeries(r, 'temp').series.map(s => s.label);\n"
                "const pwrs = groupSeries(r, 'power').series.map(s => s.label);\n"
                "const freqs = groupSeries(r, 'cpu_freq').series.map(s => s.label);\n"
                "console.log(JSON.stringify({temps, pwrs, freqs}));\n"
            )
            p = subprocess.run([node, "-e", js_test], capture_output=True, text=True, timeout=10)
            self.assertEqual(p.returncode, 0, msg=p.stderr)
            out = json.loads(p.stdout)
            self.assertIn("CPU0 — température", out["temps"])
            self.assertIn("CPU1 — température", out["temps"])
            self.assertNotIn("temp s1", out["temps"])
            self.assertIn("CPU0 — puissance", out["pwrs"])
            self.assertIn("CPU1 — puissance", out["pwrs"])
            self.assertIn("CPU0 — fréquence", out["freqs"])
            self.assertIn("CPU1 — fréquence", out["freqs"])

    def test_html_interactive_series_renaming_in_node(self):
        """Vérifie que l'utilisateur peut renommer les courbes dans le rapport HTML,
        que les noms sont stockés dans metrics.series_labels / localStorage,
        qu'un nom vide rétablit le nom par défaut et que le script HTML est valide."""
        import shutil
        import subprocess
        from pathlib import Path
        from exporters.html_report import export_html

        cpu_res = BenchmarkResult(
            name="CPU · Cœurs physiques — Rapide (30 min)",
            category="CPU + RAM",
            score=120000.0, unit="bogo-ops/s", duration_s=1800.0, raw_output="", status="ok",
            metrics={
                "series_t": [0.0, 10.0, 20.0],
                "series_temp": [72.1, 90.5, 93.5],
                "series_temp_s1": [70.0, 84.0, 84.8],
            },
        )
        html_path = export_html([cpu_res], self.tmp, {"system_name": "srv-rename"}, {})
        doc = Path(html_path).read_text(encoding="utf-8")

        self.assertIn('id="renameSeriesBtn"', doc)
        self.assertIn('id="seriesRenamePanel"', doc)
        self.assertIn("restoreSeriesLabels();buildMainChart();", doc)

        node = shutil.which("node")
        if not node:
            return

        # 1. Vérifier la syntaxe JS complète du script principal
        scripts = re.findall(
            r'<script(?![^>]*\bsrc=)(?![^>]*id="payload")(?![^>]*id="elecData")[^>]*>(.*?)</script>',
            doc,
            re.S,
        )
        self.assertTrue(scripts, "Bloc script principal introuvable dans le HTML")
        main_script = scripts[-1]
        script_file = os.path.join(self.tmp, "full_report_script.js")
        with open(script_file, "w", encoding="utf-8") as f:
            f.write(main_script)
        chk = subprocess.run([node, "--check", script_file], capture_output=True, text=True, timeout=10)
        self.assertEqual(chk.returncode, 0, msg=chk.stderr)

        # 2. Exécuter setSeriesCustomLabel + restoreSeriesLabels + groupSeries
        m_pay = re.search(r'<script[^>]*id="payload"[^>]*>(.*?)</script>', doc, re.S)
        self.assertIsNotNone(m_pay)
        payload_js = m_pay.group(1).replace("<\\/", "</")
        idx_start = doc.find("const METRIC_GROUPS=")
        idx_end = doc.find("function renderLegend(", idx_start)
        snippet = doc[idx_start:idx_end]
        js_test = (
            f"const payload = {payload_js};\n"
            "const SERIES_LABEL_STORAGE_KEY = 'test_series_labels';\n"
            "const _store = {};\n"
            "const localStorage = { getItem: k => _store[k] || null, setItem: (k, v) => { _store[k] = String(v); } };\n"
            f"{snippet}\n"
            "setSeriesCustomLabel(0, 'series.series_temp', 'CPU Principal');\n"
            "setSeriesCustomLabel(0, 'series_temp_s1', 'CPU Secondaire');\n"
            "const afterRename = groupSeries(payload.results[0], 'temp').series.map(s => s.label);\n"
            "const savedMap = Object.assign({}, payload.results[0].metrics.series_labels);\n"
            "// Simuler un rechargement depuis localStorage\n"
            "delete payload.results[0].metrics.series_labels;\n"
            "restoreSeriesLabels();\n"
            "const afterRestore = groupSeries(payload.results[0], 'temp').series.map(s => s.label);\n"
            "// Réinitialisation d'une courbe\n"
            "setSeriesCustomLabel(0, 'series.series_temp', '');\n"
            "const afterReset = groupSeries(payload.results[0], 'temp').series.map(s => s.label);\n"
            "console.log(JSON.stringify({afterRename, savedMap, afterRestore, afterReset}));\n"
        )
        p = subprocess.run([node, "-e", js_test], capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, msg=p.stderr)
        out = json.loads(p.stdout)
        self.assertIn("CPU Principal", out["afterRename"])
        self.assertIn("CPU Secondaire", out["afterRename"])
        self.assertEqual(out["savedMap"].get("series_temp"), "CPU Principal")
        self.assertEqual(out["savedMap"].get("series_temp_s1"), "CPU Secondaire")
        self.assertEqual(out["afterRestore"], out["afterRename"])
        self.assertIn("CPU0 — température", out["afterReset"])
        self.assertIn("CPU Secondaire", out["afterReset"])


if __name__ == "__main__":
    unittest.main()
