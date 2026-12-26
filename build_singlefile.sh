#!/usr/bin/env bash
# build_singlefile.sh — Construit un exécutable unique Linux BenchSuite (.pyz auto-exécutable).
#
# Sortie : dist/BenchSuite-v<version>  (un seul fichier exécutable ~0,5–1 Mo, sans dossier).
# Utilise le Python / GTK4 / Libadwaita natifs d'Ubuntu (aucun conflit GPU/Wayland/glibc).
#
# Usage :
#   ./build_singlefile.sh            # crée dist/BenchSuite-v<version>
#   ./build_singlefile.sh --install  # crée l'exécutable + installe le raccourci bureau/menu (Terminal=false)
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PYTHON="${PYTHON:-$(command -v python3)}"
[ -n "$PYTHON" ] || { echo "✗ python3 introuvable" >&2; exit 1; }

VER="$(grep -m1 -oP '^VERSION\s*=\s*"\K[^"]+' main.py | awk '{print $1}')"
[ -n "$VER" ] || { echo "✗ version introuvable dans main.py" >&2; exit 1; }

COMMIT="$(git rev-parse --short HEAD 2>/dev/null || true)"
OUT_DIR="$ROOT/dist"
OUT="$OUT_DIR/BenchSuite-v${VER}"
mkdir -p "$OUT_DIR"

"$PYTHON" - "$ROOT" "$OUT" "$VER" "$COMMIT" <<'PY'
import datetime
import io
import json
import os
import sys
import zipfile

root, out_path, version, commit = sys.argv[1:5]

MAIN_STUB = """# -*- coding: utf-8 -*-
import sys
from core.launcher import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
"""

TOP_FILES = ["main.py", "cli.py", "csv2html.py"]
PY_DIRS = ["core", "ui", "exporters", "clitui"]
DATA_DIRS = [
    ("suites", (".json",)),
    ("assets", (".svg", ".png")),
    ("third_party/chartjs", (".js",)),
    ("third_party/stream", (".c", ".h")),
    ("third_party/benchsuite_oclburn", (".c", ".h")),
]

buf = io.BytesIO()
added = 0
with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    def add_file(abs_path: str, arc_name: str):
        global added
        arc = arc_name.replace("\\", "/")
        zf.write(abs_path, arc)
        added += 1

    # Point d'entrée unique + métadonnées de build
    zf.writestr("__main__.py", MAIN_STUB.encode("utf-8"))
    build_info = {
        "version": version,
        "commit": commit,
        "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    zf.writestr("_benchsuite_build.json", json.dumps(build_info, ensure_ascii=False, indent=2).encode("utf-8"))

    for fname in TOP_FILES:
        fpath = os.path.join(root, fname)
        if os.path.isfile(fpath):
            add_file(fpath, fname)

    for dname in PY_DIRS:
        base = os.path.join(root, dname)
        if not os.path.isdir(base):
            continue
        for cur, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
            for fn in sorted(files):
                if not fn.endswith(".py"):
                    continue
                fpath = os.path.join(cur, fn)
                rel = os.path.relpath(fpath, root)
                add_file(fpath, rel)

    for rel_dir, exts in DATA_DIRS:
        base = os.path.join(root, rel_dir)
        if not os.path.isdir(base):
            continue
        for cur, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
            for fn in sorted(files):
                if not fn.endswith(exts):
                    continue
                fpath = os.path.join(cur, fn)
                rel = os.path.relpath(fpath, root)
                add_file(fpath, rel)

tmp_path = out_path + ".tmp"
with open(tmp_path, "wb") as f:
    f.write(b"#!/usr/bin/env python3\n")
    f.write(buf.getvalue())
os.chmod(tmp_path, 0o755)
os.replace(tmp_path, out_path)
print(f"✓ {out_path} ({os.path.getsize(out_path) / 1024:.0f} Ko, {added} fichiers embarqués)")
PY

# Vérification rapide du binaire produit (sans GTK)
"$OUT" --version >/dev/null
"$OUT" --help-launcher >/dev/null
echo "✓ Vérification OK : $OUT --version → $("$OUT" --version)"

if [[ "${1:-}" == "--install" ]]; then
  "$OUT" --install-desktop
fi
