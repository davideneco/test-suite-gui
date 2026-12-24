# -*- coding: utf-8 -*-
"""Tests unitaires et d'intégration de core/compare.py, --diff CLI et de la conclusion comparative HTML."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from core import compare
from core.result import BenchmarkResult
from exporters.html_report import export_html


def _make_payload(
    name: str,
    gpu0_core: float = 70.0,
    gpu0_hotspot: float = 82.0,
    gpu0_vram: float = 74.0,
    gpu0_power: float = 350.0,
    cpu0_temp: float = 68.0,
    throttle: bool = False,
    status: str = "ok",
    hw_events: list = None,
    ambient_temp: str = "22 °C",
    fan_speed: str = "Auto",
    chassis_cover: str = "Fermé",
    hw_changes: str = "",
    model: str = "2CRSi OctoPus 2",
    bios: str = "1.4",
    verdict_status: str = "",
) -> dict:
    metrics = {
        "cpu0_temp_max_c": cpu0_temp,
        "series": {
            "t": [0, 30, 60],
            "cpu0_temp": [cpu0_temp - 5, cpu0_temp - 2, cpu0_temp],
        },
    }
    if hw_events:
        metrics["hardware_events"] = hw_events
    payload = {
        "benchsuite_version": "1.0.46",
        "exported_at": "2026-12-24T10:00:00",
        "metadata": {
            "system_name": name,
            "ambient_temp": ambient_temp,
            "fan_speed": fan_speed,
            "chassis_cover": chassis_cover,
            "hw_changes": hw_changes,
            "model": model,
        },
        "system": {
            "name": name,
            "snapshot_at_start": {
                "bios": {"version": bios},
                "cpu": {"modele": "EPYC 9554"},
                "gpus": [{"index": 0, "pilote": "550.54"}],
            },
        },
        "telemetry_summary": {
            "gpus": [
                {
                    "gpu_index": 0,
                    "temp_core_max_c": gpu0_core,
                    "temp_hotspot_max_c": gpu0_hotspot,
                    "temp_vram_max_c": gpu0_vram,
                    "power_moy_w": gpu0_power,
                    "throttle_detected": throttle,
                    "throttle_samples": 3 if throttle else 0,
                }
            ]
        },
        "results": [
            {
                "name": "gpu-burn",
                "category": "GPU",
                "status": status,
                "duration_s": 60.0,
                "metrics": metrics,
            }
        ],
    }
    if verdict_status:
        payload["verdict"] = {"status": verdict_status, "label": verdict_status}
    return payload


class TestCompareCore(unittest.TestCase):
    def test_clean_proto_beats_ref_with_exact_deltas_and_names(self):
        ref = _make_payload(
            "Ref_Origine",
            gpu0_core=74.0,
            gpu0_hotspot=88.4,
            cpu0_temp=71.1,
            gpu0_power=352.0,
        )
        proto = _make_payload(
            "Proto_Pad_3mm",
            gpu0_core=71.0,
            gpu0_hotspot=82.0,
            cpu0_temp=69.0,
            gpu0_power=351.0,
            hw_changes="Pad thermique GPU 3 mm",
        )
        comp = compare.compare_reports([("Ref_Origine", ref), ("Proto_Pad_3mm", proto)])
        self.assertFalse(comp["tied"])
        self.assertEqual(comp["winner"]["name"], "Proto_Pad_3mm")
        self.assertEqual(comp["runner_up"]["name"], "Ref_Origine")
        self.assertIn("Proto_Pad_3mm", comp["conclusion_text"])
        self.assertIn("Ref_Origine", comp["conclusion_text"])
        self.assertIn("−6,4 °C", comp["conclusion_text"])
        self.assertIn("−2,1 °C", comp["conclusion_text"])
        self.assertEqual(comp["context_warnings"], [])
        self.assertEqual(comp["winner"]["context"]["hw_changes"], "Pad thermique GPU 3 mm")

    def test_reliability_priority_cooler_run_with_xid_loses(self):
        hot_clean = _make_payload("Ref_Propre", gpu0_core=78.0, gpu0_hotspot=91.0, cpu0_temp=75.0)
        cool_faulty = _make_payload(
            "Proto_Froid_Xid",
            gpu0_core=60.0,
            gpu0_hotspot=68.0,
            cpu0_temp=58.0,
            hw_events=[{"severity": "critical", "category": "Xid", "device": "GPU 0"}],
        )
        comp = compare.compare_reports([("Proto_Froid_Xid", cool_faulty), ("Ref_Propre", hot_clean)])
        self.assertFalse(comp["tied"])
        self.assertEqual(comp["win_reason"], "fiabilité")
        self.assertEqual(comp["winner"]["name"], "Ref_Propre")
        self.assertEqual(comp["ranking"][1]["name"], "Proto_Froid_Xid")

    def test_reliability_priority_failed_test_loses(self):
        clean = _make_payload("Essai_OK", gpu0_hotspot=89.0)
        failed = _make_payload("Essai_KO", gpu0_hotspot=65.0, status="failed")
        comp = compare.compare_reports([("Essai_KO", failed), ("Essai_OK", clean)])
        self.assertEqual(comp["winner"]["name"], "Essai_OK")
        self.assertEqual(comp["win_reason"], "fiabilité")

    def test_throttling_priority_cooler_throttled_loses(self):
        clean = _make_payload("Sans_Throttle", gpu0_hotspot=86.0, throttle=False)
        throttled = _make_payload("Avec_Throttle", gpu0_hotspot=78.0, throttle=True)
        comp = compare.compare_reports([("Avec_Throttle", throttled), ("Sans_Throttle", clean)])
        self.assertEqual(comp["winner"]["name"], "Sans_Throttle")
        self.assertEqual(comp["win_reason"], "throttling")

    def test_neutral_zone_under_one_degree_is_tied(self):
        a = _make_payload("Essai_A", gpu0_core=70.0, gpu0_hotspot=82.0, gpu0_vram=74.0, cpu0_temp=68.0)
        b = _make_payload("Essai_B", gpu0_core=70.6, gpu0_hotspot=82.5, gpu0_vram=74.4, cpu0_temp=68.3)
        comp = compare.compare_reports([("Essai_A", a), ("Essai_B", b)])
        self.assertTrue(comp["tied"])
        self.assertIn("équivalent", comp["conclusion_text"])

    def test_context_warnings_detected(self):
        a = _make_payload("A", ambient_temp="20 °C", fan_speed="Auto", chassis_cover="Fermé", model="SrvA", bios="1.0")
        b = _make_payload("B", ambient_temp="26 °C", fan_speed="Full", chassis_cover="Ouvert", model="SrvB", bios="2.0")
        comp = compare.compare_reports([("A", a), ("B", b)])
        joined = " | ".join(comp["context_warnings"])
        self.assertIn("Température ambiante", joined)
        self.assertIn("Ventilation", joined)
        self.assertIn("capot", joined)
        self.assertIn("Modèle", joined)
        self.assertIn("BIOS", joined)

    def test_single_report_conclusion_contains_user_name_and_hw_changes(self):
        p = _make_payload("Proto_Deflecteur", gpu0_hotspot=81.5, hw_changes="Déflecteur PCIe slot 2")
        txt = compare.format_single_conclusion(p)
        self.assertIn("Proto_Deflecteur", txt)
        self.assertIn("STABLE", txt)
        self.assertIn("81,5 °C", txt)
        self.assertIn("Déflecteur PCIe slot 2", txt)


class TestCompareHtmlAndCli(unittest.TestCase):
    def test_load_payload_from_exported_html_and_auto_conclusion_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = BenchmarkResult(
                name="gpu-burn",
                category="GPU",
                score=10.0,
                unit="TFLOPS",
                duration_s=30.0,
                raw_output="OK",
                status="ok",
                metrics={"gpu0_temp_hotspot_max_c": 84.5, "cpu0_temp_max_c": 67.2},
            )
            html_path = export_html(
                [res],
                tmp,
                report_meta={"system_name": "Proto_HTML_Test", "hw_changes": "Pâte Kryonaut"},
                system_info_data={},
            )
            with open(html_path, encoding="utf-8") as f:
                doc = f.read()
            self.assertIn('id="autoConclusionBox"', doc)
            self.assertIn("Proto_HTML_Test", doc)
            self.assertIn('id="reportSummaryBox"', doc)
            self.assertIn('id="hwChangesBox"', doc)

            loaded = compare.load_report_payload(html_path)
            self.assertEqual(loaded["metadata"]["system_name"], "Proto_HTML_Test")
            self.assertEqual(loaded["metadata"]["hw_changes"], "Pâte Kryonaut")

            # Validation syntaxique JS + exécution Node.js de renderCompareConclusion()
            if shutil.which("node"):
                scripts = re.findall(r"<script(?![^>]*\bsrc=)(?![^>]*application/json)[^>]*>(.*?)</script>", doc, re.S)
                self.assertTrue(scripts)
                js_path = os.path.join(tmp, "report.js")
                with open(js_path, "w", encoding="utf-8") as f:
                    f.write(scripts[-1])
                chk = subprocess.run(["node", "--check", js_path], capture_output=True, text=True, timeout=15)
                self.assertEqual(chk.returncode, 0, msg=chk.stderr)

                # Test fonctionnel : Proto_Pad_3mm vs Ref_Origine dans renderCompareConclusion
                harness = os.path.join(tmp, "harness.js")
                ref_js = json.dumps(_make_payload("Ref_Origine", gpu0_hotspot=88.4, cpu0_temp=71.1))
                pro_js = json.dumps(_make_payload("Proto_Pad_3mm", gpu0_hotspot=82.0, cpu0_temp=69.0, hw_changes="Pad 3 mm"))
                code = scripts[-1].split("benchOptions();")[0]
                code += f"""
compareReports.length = 0;
compareReports.push(
  {{label:'ref', customName:'Ref_Origine', payload:{ref_js}}},
  {{label:'pro', customName:'Proto_Pad_3mm', payload:{pro_js}}}
);
const out = renderCompareConclusion();
if (!out.includes('Meilleur essai : Proto_Pad_3mm')) throw new Error('winner manquant: ' + out);
if (!out.includes('−6,4 °C')) throw new Error('delta manquant: ' + out);
if (!out.includes('Pad 3 mm')) throw new Error('hw_changes manquant: ' + out);
console.log('OK');
"""
                # Stubs DOM minimaux pour parser le bloc JS sans navigateur
                stubs = """
const _noop = () => {};
const _el = () => ({addEventListener:_noop,querySelector:()=>null,querySelectorAll:()=>[],classList:{add:_noop,remove:_noop,toggle:_noop},style:{},dataset:{},value:'',innerHTML:'',textContent:'{}',insertAdjacentHTML:_noop,parentElement:{innerHTML:''},appendChild:_noop,getContext:()=>({})});
global.document = {body:_el(),getElementById:(id)=>id==='payload'?{textContent:'{}'}:null,querySelector:()=>null,querySelectorAll:()=>[],addEventListener:_noop,createElement:_el};
global.window = {matchMedia:()=>({matches:false,addEventListener:_noop}),addEventListener:_noop};
global.localStorage = {getItem:()=>null,setItem:_noop};
"""
                with open(harness, "w", encoding="utf-8") as f:
                    f.write(stubs + "\n" + code)
                run = subprocess.run(["node", harness], capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 0, msg=run.stderr + run.stdout)
                self.assertIn("OK", run.stdout)

    def test_cli_diff_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            p_ref = os.path.join(tmp, "ref.json")
            p_pro = os.path.join(tmp, "proto.json")
            with open(p_ref, "w", encoding="utf-8") as f:
                json.dump(_make_payload("Ref_Origine", gpu0_hotspot=88.0, cpu0_temp=72.0), f)
            with open(p_pro, "w", encoding="utf-8") as f:
                json.dump(_make_payload("Proto_Pad_3mm", gpu0_hotspot=81.0, cpu0_temp=68.5, hw_changes="Pad 3 mm"), f)
            out_dir = os.path.join(tmp, "diff_out")
            cli_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cli.py")
            proc = subprocess.run(
                [sys.executable, cli_path, "--diff", p_ref, p_pro, "--diff-out", out_dir],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertIn("Proto_Pad_3mm", proc.stdout)
            self.assertIn("−7,0 °C", proc.stdout)
            files = [fn for fn in os.listdir(out_dir) if fn.startswith("comparaison_") and fn.endswith(".html")]
            self.assertEqual(len(files), 1)
            with open(os.path.join(out_dir, files[0]), encoding="utf-8") as f:
                html_txt = f.read()
            self.assertIn("Meilleur essai : Proto_Pad_3mm", html_txt)
            self.assertIn("Pad 3 mm", html_txt)

    def test_collect_reports_from_dir_and_cli_diff_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub_ref = os.path.join(tmp, "Ref")
            sub_pro = os.path.join(tmp, "Proto")
            os.makedirs(sub_ref)
            os.makedirs(sub_pro)
            # Fichiers techniques à ignorer
            for ign in ("state.json", "session.json", "inventaire_avant.json", "comparaison_old.html"):
                with open(os.path.join(tmp, ign), "w", encoding="utf-8") as f:
                    f.write("{}" if ign.endswith(".json") else "<html></html>")
            # Ancien + nouveau rapport pour le même system_name : seul le plus récent doit être retenu
            old_ref = _make_payload("Ref_Origine", gpu0_hotspot=95.0)
            old_ref["exported_at"] = "2026-12-01T08:00:00"
            new_ref = _make_payload("Ref_Origine", gpu0_hotspot=88.0)
            new_ref["exported_at"] = "2026-12-02T08:00:00"
            with open(os.path.join(sub_ref, "Ref_Origine_old.json"), "w", encoding="utf-8") as f:
                json.dump(old_ref, f)
            with open(os.path.join(sub_ref, "Ref_Origine_new.json"), "w", encoding="utf-8") as f:
                json.dump(new_ref, f)
            # Un rapport au format HTML seul (sans .json correspondant)
            res = BenchmarkResult(
                name="gpu-burn",
                category="GPU",
                score=10.0,
                unit="TFLOPS",
                duration_s=30.0,
                raw_output="OK",
                status="ok",
                metrics={"gpu0_temp_hotspot_max_c": 81.5},
            )
            export_html([res], sub_pro, report_meta={"system_name": "Proto_HTML_Dir", "hw_changes": "Pâte PTM7950"}, system_info_data={})

            found = compare.collect_reports_from_dir(tmp)
            names = [x[0] for x in found]
            self.assertEqual(names, ["Proto_HTML_Dir", "Ref_Origine"])
            ref_payload = dict((x[0], x[2]) for x in found)["Ref_Origine"]
            self.assertEqual(ref_payload["exported_at"], "2026-12-02T08:00:00")

            cli_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cli.py")
            proc = subprocess.run(
                [sys.executable, cli_path, "--diff", tmp],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertIn("Proto_HTML_Dir", proc.stdout)
            self.assertIn("Ref_Origine", proc.stdout)
            self.assertIn("−6,5 °C", proc.stdout)

    def test_viewer_lot1_sqlite_migration_and_compare_conclusion_js(self):
        import sqlite3
        from pathlib import Path
        from windows_viewer import benchsuite_viewer as bv

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "benchsuite.db"
            # Simule une ancienne base SQLite sans les 5 colonnes du Lot 1
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE reports (id INTEGER PRIMARY KEY AUTOINCREMENT, rel_path TEXT UNIQUE NOT NULL, "
                "dir_rel_path TEXT NOT NULL, file_name TEXT NOT NULL, file_size INTEGER NOT NULL, "
                "mtime REAL NOT NULL, sha1 TEXT NOT NULL, exported_at TEXT, benchsuite_version TEXT, "
                "system_name TEXT, model TEXT, serial TEXT, order_no TEXT, operator TEXT, client TEXT, "
                "ambient_temp TEXT, fan_speed TEXT, verdict_status TEXT, verdict_label TEXT, "
                "critical_faults_count INTEGER DEFAULT 0, warn_faults_count INTEGER DEFAULT 0, "
                "bench_count INTEGER DEFAULT 0, ok_count INTEGER DEFAULT 0, failed_count INTEGER DEFAULT 0, "
                "stopped_count INTEGER DEFAULT 0, skipped_count INTEGER DEFAULT 0, cpu_model TEXT, "
                "ram_total_gb REAL, os_info TEXT, gpu_count INTEGER DEFAULT 0, gpu_temp_max_c REAL, "
                "gpu_hotspot_max_c REAL, throttle_detected INTEGER DEFAULT 0, pcie_anomalies_count INTEGER DEFAULT 0, "
                "inventory_diffs_count INTEGER DEFAULT 0, incomplete_sections_count INTEGER DEFAULT 0, "
                "dmesg_rel_path TEXT, html_rel_path TEXT, pdf_rel_path TEXT, csv_rel_path TEXT, alerts_summary TEXT)"
            )
            conn.commit()
            conn.close()

            payload = _make_payload("Proto_Pad_3mm", gpu0_hotspot=82.0, hw_changes="Pad 3 mm", chassis_cover="Ouvert")
            payload["metadata"]["board_product"] = "X13DEI-T"
            payload["metadata"]["chassis_serial"] = "CH-99"
            payload["metadata"]["board_serial"] = "MB-42"
            jpath = root / "Proto_Pad_3mm_20261224_100000.json"
            jpath.write_text(json.dumps(payload), encoding="utf-8")

            db = bv.BenchSuiteDB(root, db_path)
            db.scan()
            state = db.get_overview(q="MB-42")
            self.assertEqual(len(state["reports"]), 1)
            r = state["reports"][0]
            self.assertEqual(r["board_product"], "X13DEI-T")
            self.assertEqual(r["chassis_serial"], "CH-99")
            self.assertEqual(r["board_serial"], "MB-42")
            self.assertEqual(r["chassis_cover"], "Ouvert")
            self.assertEqual(r["hw_changes"], "Pad 3 mm")

            if shutil.which("node"):
                page = bv.build_viewer_html()
                scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", page, re.S)
                self.assertTrue(scripts)
                js_path = os.path.join(tmp, "viewer.js")
                with open(js_path, "w", encoding="utf-8") as f:
                    f.write(scripts[-1])
                chk = subprocess.run(["node", "--check", js_path], capture_output=True, text=True, timeout=15)
                self.assertEqual(chk.returncode, 0, msg=chk.stderr)

    def test_ambient_normalized_delta_and_test_duration_warnings(self):
        ref = _make_payload("Ref_22C", gpu0_hotspot=88.0, cpu0_temp=70.0, ambient_temp="22 °C")
        ref["results"][0]["duration_s"] = 300.0
        pro = _make_payload("Proto_26C", gpu0_hotspot=86.0, cpu0_temp=69.0, ambient_temp="26 °C")
        pro["results"][0]["duration_s"] = 1800.0
        pro["results"].append({"name": "stress-ng CPU", "category": "CPU", "status": "ok", "duration_s": 300.0, "metrics": {}})

        comp = compare.compare_reports([("Ref_22C", ref), ("Proto_26C", pro)])
        self.assertTrue(comp["ambient_norm_available"])
        hs = next(d for d in comp["temp_deltas"] if d["key"] == "gpu0_hotspot")
        # Mesuré : 86 - 88 = -2.0 °C ; ramené à l'ambiante : (86-26) - (88-22) = 60 - 66 = -6.0 °C
        self.assertEqual(hs["delta"], -2.0)
        self.assertEqual(hs["delta_norm"], -6.0)
        warns = " | ".join(comp["context_warnings"])
        self.assertIn("Température ambiante", warns)
        self.assertIn("Tests exécutés différents", warns)
        self.assertIn("Durée différente", warns)
        txt = compare.render_comparison_text(comp)
        self.assertIn("ramené à l'ambiante : −6,0 °C", txt)
        html_doc = compare.render_comparison_html(comp)
        self.assertIn("ramené à l'ambiante", html_doc)
        csv_txt = compare.render_comparison_csv(comp)
        self.assertIn("ecart_thermique;GPU 0 hotspot;Proto_26C;86.00;88.00;-2.00;-6.00;better", csv_txt)

    def test_cli_build_meta_lot1_and_diff_all_csv_json(self):
        import cli as cli_mod

        parser = cli_mod.build_parser()
        args = parser.parse_args([
            "--sysname", "Proto_X",
            "--chassis-serial", "CH-1",
            "--board-serial", "MB-2",
            "--board-product", "X13DEI-T",
            "--cover", "Ouvert",
            "--hw-changes", "Pad 3 mm GPU0",
        ])
        meta = cli_mod.build_meta(args, {"vendor": "2CRSi", "model": "OctoPus"})
        self.assertEqual(meta["chassis_serial"], "CH-1")
        self.assertEqual(meta["board_serial"], "MB-2")
        self.assertEqual(meta["board_product"], "X13DEI-T")
        self.assertEqual(meta["chassis_cover"], "Ouvert")
        self.assertEqual(meta["hw_changes"], "Pad 3 mm GPU0")

        with tempfile.TemporaryDirectory() as tmp:
            # Deux runs portant le même system_name : --diff-all doit les comparer tous les deux
            r1 = _make_payload("MemeNom", gpu0_hotspot=90.0, ambient_temp="22 °C")
            r1["exported_at"] = "2026-12-01T10:00:00"
            r2 = _make_payload("MemeNom", gpu0_hotspot=82.0, ambient_temp="22 °C")
            r2["exported_at"] = "2026-12-02T10:00:00"
            with open(os.path.join(tmp, "run1.json"), "w", encoding="utf-8") as f:
                json.dump(r1, f)
            with open(os.path.join(tmp, "run2.json"), "w", encoding="utf-8") as f:
                json.dump(r2, f)
            j_out = os.path.join(tmp, "diff.json")
            c_out = os.path.join(tmp, "diff.csv")
            cli_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cli.py")
            proc = subprocess.run(
                [sys.executable, cli_path, "--diff", tmp, "--diff-all", "--diff-json", j_out, "--diff-csv", c_out, "--no-export"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertIn("−8,0 °C", proc.stdout)
            self.assertTrue(os.path.isfile(j_out))
            self.assertTrue(os.path.isfile(c_out))
            with open(j_out, encoding="utf-8") as f:
                data_j = json.load(f)
            self.assertEqual(len(data_j["ranking"]), 2)

    def test_reexport_html_preserves_lot1_metadata(self):
        from exporters.html_report import reexport_html

        with tempfile.TemporaryDirectory() as tmp:
            res = BenchmarkResult(
                name="gpu-burn", category="GPU", score=10.0, unit="TFLOPS",
                duration_s=30.0, raw_output="OK", status="ok",
                metrics={"gpu0_temp_hotspot_max_c": 83.0},
            )
            src = export_html(
                [res],
                tmp,
                report_meta={
                    "system_name": "Proto_Reexport",
                    "board_product": "X13DEI-T",
                    "chassis_serial": "CH-77",
                    "board_serial": "MB-88",
                    "chassis_cover": "Ouvert",
                    "hw_changes": "PTM7950 CPU0",
                },
                system_info_data={},
            )
            dst = os.path.join(tmp, "optimise.html")
            reexport_html(src, dst)
            reloaded = compare.load_report_payload(dst)
            m = reloaded["metadata"]
            self.assertEqual(m["board_product"], "X13DEI-T")
            self.assertEqual(m["chassis_serial"], "CH-77")
            self.assertEqual(m["board_serial"], "MB-88")
            self.assertEqual(m["chassis_cover"], "Ouvert")
            self.assertEqual(m["hw_changes"], "PTM7950 CPU0")
            with open(dst, encoding="utf-8") as f:
                self.assertIn('id="autoConclusionBox"', f.read())


if __name__ == "__main__":
    unittest.main()
