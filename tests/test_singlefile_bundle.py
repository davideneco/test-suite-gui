# -*- coding: utf-8 -*-
"""Tests unitaires et d'intégration de l'exécutable unique Linux (.pyz)."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from core import resources

ROOT = Path(__file__).resolve().parent.parent


class TestSingleFileBundle(unittest.TestCase):
    def test_resources_reject_path_traversal(self):
        with self.assertRaises(ValueError):
            resources.get_resource_path("..", "etc", "passwd")
        with self.assertRaises(ValueError):
            resources.read_resource_bytes("../main.py")

    def test_build_and_run_isolated_singlefile(self):
        build_script = ROOT / "build_singlefile.sh"
        self.assertTrue(build_script.is_file(), "build_singlefile.sh manquant")
        res = subprocess.run([str(build_script)], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

        # Trouver l'artefact produit (dist/BenchSuite-v*)
        ver = None
        for line in (ROOT / "main.py").read_text(encoding="utf-8").splitlines():
            if line.startswith("VERSION"):
                ver = line.split('"')[1].split()[0]
                break
        self.assertTrue(ver)
        built = ROOT / "dist" / f"BenchSuite-v{ver}"
        self.assertTrue(built.is_file())
        self.assertLess(built.stat().st_size, 5 * 1024 * 1024, "L'exécutable léger doit rester compact (< 5 Mo)")

        with tempfile.TemporaryDirectory() as tmp:
            # Copier dans un dossier contenant un espace, hors du dépôt, avec HOME isolé
            run_dir = Path(tmp) / "Mon Dossier"
            home_dir = Path(tmp) / "home"
            desk_dir = home_dir / "Bureau"
            run_dir.mkdir(parents=True)
            desk_dir.mkdir(parents=True)
            isolated_exe = run_dir / built.name
            shutil.copy2(built, isolated_exe)
            os.chmod(isolated_exe, 0o755)

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home_dir),
                "XDG_CACHE_HOME": str(home_dir / ".cache"),
                "XDG_DATA_HOME": str(home_dir / ".local" / "share"),
                "BENCHSUITE_READ_ONLY": "1",
            }
            # Retirer DISPLAY pour éviter toute popup zenity pendant les tests
            env.pop("DISPLAY", None)
            env.pop("WAYLAND_DISPLAY", None)

            # 1. --version et --help-launcher
            r_ver = subprocess.run([str(isolated_exe), "--version"], cwd=tmp, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r_ver.returncode, 0, msg=r_ver.stderr)
            self.assertIn(f"BenchSuite {ver}", r_ver.stdout)

            r_help = subprocess.run([str(isolated_exe), "--help-launcher"], cwd=tmp, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r_help.returncode, 0, msg=r_help.stderr)
            self.assertIn("--cli --suites", r_help.stdout)
            self.assertIn("--install-desktop", r_help.stdout)

            # 2. --cli --suites trouve bien les séquences embarquées
            r_suites = subprocess.run([str(isolated_exe), "--cli", "--suites"], cwd=tmp, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(r_suites.returncode, 0, msg=r_suites.stdout + r_suites.stderr)
            self.assertIn("recette_serveur", r_suites.stdout)
            self.assertIn("rapide_cpu_ram", r_suites.stdout)

            # 3. --install-desktop crée l'icône et les .desktop (Terminal=false, chemin échappé)
            r_inst = subprocess.run([str(isolated_exe), "--install-desktop"], cwd=tmp, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r_inst.returncode, 0, msg=r_inst.stdout + r_inst.stderr)
            icon_svg = home_dir / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "io.benchsuite.app.svg"
            app_desk = home_dir / ".local" / "share" / "applications" / "io.benchsuite.app.desktop"
            bur_desk = desk_dir / "BenchSuite.desktop"
            self.assertTrue(icon_svg.is_file() and icon_svg.stat().st_size > 100)
            for dfile in (app_desk, bur_desk):
                self.assertTrue(dfile.is_file(), f"{dfile} manquant")
                txt = dfile.read_text(encoding="utf-8")
                self.assertIn("Terminal=false", txt)
                self.assertIn(f'Exec="{os.path.realpath(isolated_exe)}"', txt)

            # 4. Vérifier ressources extraites, Chart.js hors ligne, priv_helper et zipimport (-I)
            probe = (
                "import json, os, stat, sys\n"
                f"sys.path.insert(0, {str(isolated_exe)!r})\n"
                "from core import resources, privileged\n"
                "from exporters import html_report\n"
                "from clitui import model as cm\n"
                "assert resources.is_bundled() is True\n"
                "helper = privileged._get_helper_path()\n"
                "assert os.path.isfile(helper)\n"
                "stream_c = resources.get_resource_path('third_party', 'stream', 'stream.c')\n"
                "ocl_c = resources.get_resource_path('third_party', 'benchsuite_oclburn', 'oclburn.c')\n"
                "assert os.path.isfile(stream_c) and os.path.isfile(ocl_c)\n"
                "scripts = html_report._chart_scripts_html()\n"
                "assert 'cdn.jsdelivr.net' not in scripts and '<script>' in scripts\n"
                "out = {\n"
                "  'helper': helper,\n"
                "  'helper_mode': oct(stat.S_IMODE(os.stat(helper).st_mode)),\n"
                "  'dir_mode': oct(stat.S_IMODE(os.stat(resources.get_bundle_extract_dir()).st_mode)),\n"
                "  'py_root': resources.get_python_import_root(),\n"
                "  'version': cm.read_version(),\n"
                "}\n"
                "print(json.dumps(out))\n"
            )
            r_probe = subprocess.run([sys.executable, "-I", "-c", probe], cwd=tmp, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(r_probe.returncode, 0, msg=r_probe.stdout + r_probe.stderr)
            info = json.loads(r_probe.stdout.strip())
            self.assertEqual(info["helper_mode"], "0o600")
            self.assertEqual(info["dir_mode"], "0o700")
            self.assertEqual(info["py_root"], os.path.realpath(isolated_exe))
            self.assertEqual(info["version"], ver)

            # Vérifier que l'assistant priv_helper extrait démarre proprement avec python3 -I -u
            r_hlp = subprocess.run(
                [sys.executable, "-I", "-u", info["helper"]],
                input='{"cmd":"ping"}\n',
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r_hlp.returncode, 0, msg=r_hlp.stderr)
            self.assertIn('"event": "ready"', r_hlp.stdout)

            # 5. Lancement sans GTK4 : écrit une erreur claire avec commande apt dans benchsuite.log
            r_gui = subprocess.run([str(isolated_exe)], cwd=tmp, env=env, capture_output=True, text=True, timeout=20)
            log_file = home_dir / ".cache" / "benchsuite" / "benchsuite.log"
            self.assertTrue(log_file.is_file(), "benchsuite.log non créé")
            log_txt = log_file.read_text(encoding="utf-8")
            # Si gi/GTK4 n'est pas installé dans ce conteneur, on attend code 1 + commande apt propre
            if r_gui.returncode != 0:
                self.assertIn("sudo apt install", log_txt)
                self.assertNotIn("Traceback (most recent call last)", log_txt)


if __name__ == "__main__":
    unittest.main()
