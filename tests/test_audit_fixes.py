"""Tests unitaires de non-régression pour les corrections issues de la revue de code complète."""

import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import tests._mock_deps  # noqa: F401 — assure le stub psutil si absent


class TestExecutionAndSafetyFixes(unittest.TestCase):
    """Vérifie les corrections critiques sur GPU, réseau, FIO et stats."""

    def test_gpu_fryer_has_fault_watch_and_respects_stop_and_rc(self):
        from core import bench_nvidia
        # Décoré par @with_fault_watch
        self.assertTrue(hasattr(bench_nvidia.bench_gpu_fryer, "__wrapped__"))

        with tempfile.TemporaryDirectory() as tmp:
            # 1. Faux gpu-fryer qui échoue avec rc=1 sans message NVML
            fail_bin = os.path.join(tmp, "gpu-fryer-fail")
            with open(fail_bin, "w", encoding="utf-8") as fh:
                fh.write(f"#!{sys.executable}\nimport sys; print('CUDA error'); sys.exit(1)\n")
            os.chmod(fail_bin, 0o755)

            with mock.patch.object(bench_nvidia, "_find_tool_path", return_value=fail_bin), \
                 mock.patch.object(bench_nvidia, "_poll_gpu_sensors", lambda *a, **kw: None), \
                 mock.patch.object(bench_nvidia, "_log_window_wait", lambda *a, **kw: None), \
                 mock.patch.object(bench_nvidia, "LOG_PRE_SECONDS", 0), \
                 mock.patch.object(bench_nvidia, "LOG_POST_SECONDS", 0), \
                 mock.patch("core.telemetry_aggregator.start_background_telemetry", lambda *a, **kw: None):
                r_err = bench_nvidia.bench_gpu_fryer.__wrapped__(time_s=5)
                self.assertEqual(r_err.status, "error")

            # 2. Faux gpu-fryer arrêté par kill_event → status="stopped"
            slow_bin = os.path.join(tmp, "gpu-fryer-slow")
            with open(slow_bin, "w", encoding="utf-8") as fh:
                fh.write(f"#!{sys.executable}\nimport time; time.sleep(30)\n")
            os.chmod(slow_bin, 0o755)

            ev = threading.Event()
            def stop_soon():
                import time
                time.sleep(0.25)
                ev.set()
            threading.Thread(target=stop_soon, daemon=True).start()

            with mock.patch.object(bench_nvidia, "_find_tool_path", return_value=slow_bin), \
                 mock.patch.object(bench_nvidia, "_poll_gpu_sensors", lambda *a, **kw: None), \
                 mock.patch.object(bench_nvidia, "_log_window_wait", lambda *a, **kw: None), \
                 mock.patch.object(bench_nvidia, "LOG_PRE_SECONDS", 0), \
                 mock.patch.object(bench_nvidia, "LOG_POST_SECONDS", 0), \
                 mock.patch("core.telemetry_aggregator.start_background_telemetry", lambda *a, **kw: None):
                r_stop = bench_nvidia.bench_gpu_fryer.__wrapped__(time_s=30, kill_event=ev)
                self.assertEqual(r_stop.status, "stopped")

    def test_nvbandwidth_large_output_no_pipe_deadlock_and_sets_command(self):
        from core import bench_nvidia
        with tempfile.TemporaryDirectory() as tmp:
            fake_nvb = os.path.join(tmp, "nvbandwidth")
            # Émet > 120 Ko (> tampon pipe 64 Ko) avant de sortir
            with open(fake_nvb, "w", encoding="utf-8") as fh:
                fh.write(
                    f"#!{sys.executable}\n"
                    "import json\n"
                    "print('#' * 130000)\n"
                    "print(json.dumps({'testcases': [{'name': 'device_local_copy', 'results': {'average': 912.5}}]}))\n"
                )
            os.chmod(fake_nvb, 0o755)

            with mock.patch.object(bench_nvidia, "_find_tool_path", return_value=fake_nvb), \
                 mock.patch.object(bench_nvidia, "_poll_gpu_sensors", lambda *a, **kw: None), \
                 mock.patch.object(bench_nvidia, "_log_window_wait", lambda *a, **kw: None), \
                 mock.patch.object(bench_nvidia, "LOG_PRE_SECONDS", 0), \
                 mock.patch.object(bench_nvidia, "LOG_POST_SECONDS", 0):
                res = bench_nvidia.bench_gpu_nvbandwidth.__wrapped__(iterations=1)
                self.assertEqual(res.status, "ok")
                self.assertEqual(res.score, 912.5)
                self.assertTrue(bool(res.command))
                self.assertIn("nvbandwidth", res.metrics.get("command", ""))

    def test_iperf3_large_output_no_pipe_deadlock(self):
        from core import bench_net
        rc, out, err, killed = bench_net._iperf3_run(
            [sys.executable, "-c", "print('A' * 130000)"],
            time_s=5,
        )
        self.assertEqual(rc, 0)
        self.assertFalse(killed)
        self.assertGreaterEqual(len(out), 130000)

    def test_vram_bandwidth_decorated_and_oclburn_errors_fail(self):
        from core import bench_compute
        self.assertTrue(hasattr(bench_compute.bench_gpu_vram_bandwidth, "__wrapped__"))

        # Simulation oclburn avec erreurs de calcul → status doit être "error"
        fake_out = (
            "START dev=0 name=FakeGPU vram_pct=90\n"
            "RESULT dev=0 name=FakeGPU fp32_gflops=10000 compute_errors=3 memory_errors=0\n"
        )
        with mock.patch.object(bench_compute, "_oclburn_binary", return_value=("/bin/true", "")), \
             mock.patch.object(bench_compute, "_opencl_icd_present", return_value=True), \
             mock.patch.object(bench_compute, "_oclburn_devices", return_value=[{"idx": 0, "name": "FakeGPU", "pci": ""}]), \
             mock.patch.object(bench_compute, "_stream_peak_tool", return_value=(0, fake_out, {"t": [0, 1]}, 2.0, False)):
            res = bench_compute.bench_gpu_oclburn.__wrapped__(time_s=10)
            self.assertEqual(res.status, "error")
            self.assertEqual(res.metrics.get("compute_errors"), 3)

    def test_parse_fio_cli_directory_and_spaced_options(self):
        from core import fio_runner
        # --directory=/ doit être extrait dans targets
        p1 = fio_runner._parse_fio_cli("fio --name=j --directory=/ --rw=write --size=1G")
        self.assertEqual(p1["error"], "")
        self.assertIn("/", p1["targets"])
        self.assertTrue(p1["writes"])

        # --directory / (séparé par espace) et options espacées --bs 4k --size 1G
        p2 = fio_runner._parse_fio_cli("fio --name j --bs 4k --size 1G --directory /mnt/data --rw randwrite")
        self.assertEqual(p2["error"], "")
        self.assertEqual(p2["targets"], ["/mnt/data"])
        self.assertTrue(p2["writes"])

        # Fichier de job avec directory=/
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as jf:
            jf.write("[job]\ndirectory=/\nrw=write\n")
            jf_path = jf.name
        try:
            p3 = fio_runner._parse_fio_cli(f"fio {jf_path}")
            self.assertEqual(p3["error"], "")
            self.assertIn("/", p3["targets"])
            self.assertTrue(p3["writes"])
        finally:
            os.remove(jf_path)

    def test_gpu_stats_handles_all_none_series(self):
        from core.gpu_stats import gpu_load_metrics
        series = {
            "t": [0, 1, 2],
            "gpu0_temp": [None, "N/A", None],
            "gpu0_temp_hotspot": [None, None, None],
            "gpu0_temp_vram": [None, None, None],
            "gpu0_power": [None, None, None],
        }
        out = gpu_load_metrics(series, 0)
        self.assertIsInstance(out, dict)
        self.assertNotIn("gpu0_temp_max_c", out)


class TestExportsCliAndViewerFixes(unittest.TestCase):
    """Vérifie les corrections HTML, CLI, Fleet, Windows Viewer, csv2html et .bat."""

    def test_html_light_theme_preserves_closing_head(self):
        from exporters import html_report
        tpl = "<html><head><style>\nbody { color: #fff; }\n</style></head><body>OK</body></html>"
        out = html_report._add_light_theme(tpl)
        self.assertIn("</head>", out)
        self.assertIn('id="lightCss"', out)
        self.assertLess(out.index('id="lightCss"'), out.index("</head>"))

    def test_latest_session_finds_new_and_legacy_dirs(self):
        from clitui.run import latest_session
        from core import cli_session as cs
        with tempfile.TemporaryDirectory() as tmp:
            sdir = os.path.join(tmp, "BenchSuite_v1.0.19_2026-11-26_12-00-00_srv_session")
            os.makedirs(sdir)
            cs.save(sdir, [], None, {"dir": "run1"})
            found = latest_session(tmp)
            self.assertEqual(found, sdir)

    def test_fleet_finds_session_report_json(self):
        import json
        from core.fleet import _latest_reports
        with tempfile.TemporaryDirectory() as tmp:
            sdir = os.path.join(tmp, "BenchSuite_v1.0.19_2026-11-26_srv_session")
            os.makedirs(sdir)
            rpath = os.path.join(sdir, "benchsuite_report.json")
            with open(rpath, "w", encoding="utf-8") as fh:
                json.dump({"exported_at": "2026-11-26T12:00:00", "metadata": {"serial": "SN-01"}}, fh)
            found = _latest_reports(tmp)
            self.assertEqual(found.get("SN-01"), rpath)

    def test_clitui_choices_include_oclburn_power(self):
        from clitui import model
        self.assertIn("power", model._CHOICES["mode"])
        self.assertIn("power", model._CHOICES["verification"])
        self.assertNotIn("tensor", model._CHOICES["precision"])

    def test_windows_viewer_js_syntax_and_sequence_channel_key(self):
        from windows_viewer.benchsuite_viewer import build_viewer_html
        html = build_viewer_html()
        self.assertIn("c.v || c.values", html)
        self.assertIn("function escJs", html)
        # Vérification syntaxe JS réelle avec node --check si présent
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        self.assertTrue(scripts)
        js_code = "\n".join(scripts)
        res = subprocess.run(["node", "--check"], input=js_code, text=True, capture_output=True, timeout=10)
        self.assertEqual(res.returncode, 0, f"Erreur JS windows_viewer : {res.stderr}")

    def test_csv2html_zero_syntax_warning_and_bat_for_d(self):
        res = subprocess.run(
            [sys.executable, "-W", "error::SyntaxWarning", "-m", "py_compile", os.path.join(ROOT, "csv2html.py")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(res.returncode, 0, f"SyntaxWarning dans csv2html.py : {res.stderr}")

        for rel in ("Lancer_csv2html.bat", "windows_viewer/Lancer_csv2html.bat", "windows_viewer/Lancer_BenchSuite_Viewer.bat"):
            txt = Path(ROOT, rel).read_text(encoding="utf-8")
            self.assertIn("for /D %%D in", txt, f"for /D manquant dans {rel}")

    def test_gtk_search_entry_placeholder_compat_gtk_4_6(self):
        """Gtk.SearchEntry.set_placeholder_text n'existe que depuis GTK 4.10 (absent sous Ubuntu 22.04 / GTK 4.6)."""
        import ast

        src = Path(ROOT, "main.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="main.py")
        fn_node = next(
            (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_set_search_placeholder"),
            None,
        )
        self.assertIsNotNone(fn_node, "_set_search_placeholder manquant dans main.py")

        ns = {}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "main.py", "exec"), ns)
        helper = ns["_set_search_placeholder"]

        # 1) GTK >= 4.10 : set_placeholder_text présent
        class SearchNew:
            def __init__(self):
                self.val = None

            def set_placeholder_text(self, text):
                self.val = text

        w_new = SearchNew()
        helper(w_new, "Rechercher… (Ctrl+F)")
        self.assertEqual(w_new.val, "Rechercher… (Ctrl+F)")

        # 2) GTK 4.0–4.8 (Ubuntu 22.04) : pas de set_placeholder_text, propriété placeholder-text disponible
        class SearchOld:
            def __init__(self):
                self.props_set = {}
                self.tooltip = None

            def set_property(self, name, val):
                self.props_set[name] = val

            def set_tooltip_text(self, text):
                self.tooltip = text

        w_old = SearchOld()
        helper(w_old, "Rechercher… (Ctrl+F)")
        self.assertEqual(w_old.props_set.get("placeholder-text"), "Rechercher… (Ctrl+F)")

        # 3) Repli ultime sur tooltip si set_property échoue
        class SearchNoProp:
            def __init__(self):
                self.tooltip = None

            def set_property(self, name, val):
                raise TypeError("unknown property")

            def set_tooltip_text(self, text):
                self.tooltip = text

        w_fb = SearchNoProp()
        helper(w_fb, "Rechercher… (Ctrl+F)")
        self.assertEqual(w_fb.tooltip, "Rechercher… (Ctrl+F)")

        # Vérifier qu'aucun Gtk.SearchEntry dans main.py ou ui/*.py n'appelle .set_placeholder_text()
        self.assertNotIn("search.set_placeholder_text(", src)

    def test_stress_stopped_never_shows_error_and_kill_event_race_handled(self):
        """Arrêter un test CPU (StressPage + bench_stress_profile) doit afficher STOP/Arrêté et jamais ERR."""
        import ast
        import io
        import threading
        import xml.etree.ElementTree as ET
        from core import benchmarks
        from core.benchmarks import BenchmarkResult

        # 1) Vérifier format_stress_status extrait de ui/stress_page.py sans exiger GTK
        src = Path(ROOT, "ui/stress_page.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="ui/stress_page.py")
        fn_node = next(
            (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "format_stress_status"),
            None,
        )
        self.assertIsNotNone(fn_node, "format_stress_status manquant dans ui/stress_page.py")
        import html as _html
        ns = {"html": _html, "BenchmarkResult": BenchmarkResult}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "ui/stress_page.py", "exec"), ns)
        fmt = ns["format_stress_status"]

        res_stopped_no_score = BenchmarkResult("CPU — Test rapide (2 min)", "CPU + RAM", None, "bogo-ops/s", 5.0, "", status="stopped")
        sc, un, frac, prog, wst = fmt(res_stopped_no_score)
        self.assertIn("STOP", sc)
        self.assertNotIn("ERR", sc)
        self.assertIn("Arrêté", prog)
        self.assertNotEqual(prog, "Erreur")
        self.assertIn("#f9e2af", sc)
        ET.fromstring(f"<r>{sc}{un}</r>")

        res_stopped_score = BenchmarkResult("CPU — Test rapide (2 min)", "CPU + RAM", 1234.5, "bogo-ops/s", 5.0, "", status="stopped")
        sc2, un2, frac2, prog2, _ = fmt(res_stopped_score)
        self.assertIn("1234.5", sc2)
        self.assertIn("arrêté avant la fin", un2)
        self.assertEqual(prog2, "Arrêté par l’utilisateur")
        ET.fromstring(f"<r>{sc2}{un2}</r>")

        sc_sk, un_sk, _, prog_sk, _ = fmt(BenchmarkResult("CPU", "CPU + RAM", None, "bogo-ops/s", 0.0, "", status="skipped"))
        self.assertIn("N/D", sc_sk)
        self.assertEqual(prog_sk, "Ignoré")
        ET.fromstring(f"<r>{sc_sk}{un_sk}</r>")

        sc_er, un_er, _, prog_er, _ = fmt(BenchmarkResult("CPU", "CPU + RAM", None, "bogo-ops/s", 0.0, "", status="error"))
        self.assertIn("ERR", sc_er)
        self.assertEqual(prog_er, "Erreur")
        ET.fromstring(f"<r>{sc_er}{un_er}</r>")

        # 2) Vérifier que bench_stress_profile et bench_cpu_stress renvoient status="stopped" même si proc termine avant poll()
        class FakeProc:
            def __init__(self):
                self.pid = 999999
                self.returncode = -15
                self.stdout = io.StringIO("")

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                pass

        kill_ev = threading.Event()
        kill_ev.set()
        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(benchmarks, "tool_exists", return_value=True), \
             mock.patch.object(benchmarks, "_poll_cpu_sensors", lambda *a, **k: None), \
             mock.patch.object(benchmarks, "_log_window_wait", lambda *a, **k: None), \
             mock.patch.object(benchmarks, "get_system_info", return_value={}), \
             mock.patch.object(benchmarks, "_freq_diagnostic", return_value={}), \
             mock.patch.object(benchmarks.subprocess, "Popen", side_effect=lambda *a, **k: FakeProc()):
            r1 = benchmarks.bench_stress_profile(
                cpu_workers=4, time_s=120, profile_name="CPU — Test rapide (2 min)", kill_event=kill_ev
            )
            self.assertEqual(r1.status, "stopped")
            self.assertIn("arrêté avant la fin", r1.notes)

            r2 = benchmarks.bench_cpu_stress(threads=4, time_s=120, kill_event=kill_ev)
            self.assertEqual(r2.status, "stopped")
            self.assertIn("arrêté avant la fin", r2.notes)

    def test_sidebar_outils_grouped_and_nothing_dangling_under_rapports(self):
        """Outils & dépendances doit être dans Diagnostic (pas flottant sous Rapports)."""
        import ast
        src = Path(ROOT, "main.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="main.py")
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BenchWindow")
        fn_build = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_build_sidebar")
        fn_search = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_on_nav_search")

        class _W:
            def __init__(self, **kw):
                self.kw = kw
                self.children = []
                self.child = None
                self.text = ""
                self.markup = ""
                self.visible = True
                self.reveal = True
                self.handlers = {}
                self.css = []

            def add_css_class(self, c):
                self.css.append(c)

            def set_size_request(self, *a):
                pass

            def set_hexpand(self, *a):
                pass

            def set_vexpand(self, *a):
                pass

            def set_policy(self, *a):
                pass

            def set_margin_bottom(self, *a):
                pass

            def set_halign(self, *a):
                pass

            def set_transition_duration(self, *a):
                pass

            def set_reveal_child(self, v):
                self.reveal = bool(v)

            def get_reveal_child(self):
                return self.reveal

            def set_child(self, c):
                self.child = c

            def append(self, c):
                self.children.append(c)

            def set_markup(self, m):
                self.markup = m

            def set_text(self, t):
                self.text = t

            def get_text(self):
                return self.text

            def set_visible(self, v):
                self.visible = bool(v)

            def set_tooltip_text(self, t):
                self.tooltip = t

            def connect(self, sig, cb, *args):
                self.handlers[sig] = (cb, args)

        class _FakeGtk:
            Orientation = type("O", (), {"VERTICAL": 1, "HORIZONTAL": 2})
            PolicyType = type("P", (), {"NEVER": 1, "AUTOMATIC": 2})
            Align = type("A", (), {"START": 1, "FILL": 2})
            Box = _W
            SearchEntry = _W
            ScrolledWindow = _W
            Button = _W
            Label = _W
            Revealer = _W
            Separator = _W

        class _FakeGLib:
            @staticmethod
            def markup_escape_text(t):
                return str(t)

        class _FakeTheme:
            def __init__(self):
                self.settings = {"nav_collapsed": []}

            def get_setting(self, k, default=None):
                return self.settings.get(k, default)

            def set_setting(self, k, v):
                self.settings[k] = v

        class _FakeWin:
            _NAV_ICONS = {"CPU + RAM": "🧠"}
            _NAV_SUB = {}

            def __init__(self):
                self._nav_btns = {}

            def _make_nav_btn(self, label, page_id, icon="▫", missing=False):
                b = _W(label=label, page_id=page_id, icon=icon)
                self._nav_btns[page_id] = b
                return b

        ns = {
            "Gtk": _FakeGtk,
            "GLib": _FakeGLib,
            "theme": _FakeTheme(),
            "CATALOG": [],
            "CAT_ORDER": ["CPU + RAM", "Stockage", "GPU", "Réseau"],
            "_NAV_SUB": {},
            "_nav_short_name": lambda n, c: n,
            "tool_exists": lambda t: True,
            "_set_search_placeholder": lambda *a: None,
        }
        mod = ast.Module(body=[fn_build, fn_search], type_ignores=[])
        exec(compile(mod, "main.py", "exec"), ns)
        _FakeWin._on_nav_search = ns["_on_nav_search"]
        win = _FakeWin()
        sidebar = ns["_build_sidebar"](win)
        scroll = sidebar.children[1]
        inner = scroll.child

        # Le bouton "Outils & dépendances" ("installation") ne doit plus être directement dans inner (flottant sous Rapports)
        self.assertNotIn(win._nav_btns["installation"], inner.children)

        # Il doit appartenir au groupe Diagnostic et se cacher si Diagnostic est replié
        diag_grp = next((g for g in win._nav_groups if "DIAGNOSTIC" in g[0].child.children[0].markup), None)
        rap_grp = next((g for g in win._nav_groups if "RAPPORTS" in g[0].child.children[0].markup), None)
        self.assertIsNotNone(diag_grp)
        self.assertIsNotNone(rap_grp)
        self.assertIn(win._nav_btns["installation"], diag_grp[1].child.children)

        # Rapports doit être le dernier élément de inner : aucun bouton après son Revealer
        self.assertIs(inner.children[-1], rap_grp[1])

        # Depuis la v1.0.45, tous les groupes démarrent repliés ; un clic déplie puis replie Rapports
        rap_hdr, rap_rev, _ = rap_grp
        self.assertFalse(rap_rev.get_reveal_child())
        rap_hdr.handlers["clicked"][0](rap_hdr)
        self.assertTrue(rap_rev.get_reveal_child())
        rap_hdr.handlers["clicked"][0](rap_hdr)
        self.assertFalse(rap_rev.get_reveal_child())

        # La recherche Ctrl+F retrouve toujours "outils" dans Diagnostic
        win._nav_search.set_text("outils")
        ns["_on_nav_search"](win, win._nav_search)
        self.assertTrue(win._nav_btns["installation"].visible)
        self.assertTrue(diag_grp[1].get_reveal_child())


if __name__ == "__main__":
    unittest.main()
