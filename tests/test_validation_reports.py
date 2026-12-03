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


if __name__ == "__main__":
    unittest.main()
