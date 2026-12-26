# -*- coding: utf-8 -*-
"""Point d'entrée unique pour l'exécutable Linux BenchSuite (.pyz).

Gère :
- le lancement graphique GTK4 sans terminal visible (redirection des journaux avec rotation) ;
- les options de ligne de commande intégrées (`--cli`, `--install-desktop`, `--detach`, `--foreground`, `--debug`, `--version`) ;
- la configuration graphique/IPMI équivalente à `benchsuite.sh` ;
- les alertes graphiques (`zenity` / `kdialog` / `notify-send` / `xmessage`) si un paquet `apt` manque.
"""

from __future__ import annotations

import datetime
import os
import re
import shutil
import subprocess
import sys
from typing import List, Optional, Tuple

from core.resources import (
    get_executable_path,
    get_log_path,
    get_resource_path,
    get_system_python,
    open_rotating_log,
    read_build_info,
    read_resource_bytes,
    read_resource_text,
)

APP_ID = "io.benchsuite.app"
APP_NAME = "BenchSuite"
_APT_GUI_CMD = (
    "sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 "
    "gir1.2-adw-1 libadwaita-1-0 python3-psutil python3-reportlab"
)
_NOISE_RE = re.compile(r"^(libEGL warning: DRI[23]|MESA: warning:|libGL error: failed to authenticate)")


def _read_version() -> str:
    info = read_build_info()
    v = str(info.get("version") or "").strip()
    commit = str(info.get("commit") or "").strip()
    if v:
        return f"{v} [{commit}]" if commit else v
    src = read_resource_text("main.py")
    for line in src.splitlines():
        m = re.match(r'^VERSION\s*=\s*"([^"]+)"', line)
        if m:
            return m.group(1).strip()
    return "dev"


def _has_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _show_gui_message(title: str, body: str, error: bool = True) -> None:
    """Affiche une fenêtre graphique de diagnostic sans dépendre de GTK4 (best-effort)."""
    if not _has_display():
        return
    try:
        if shutil.which("zenity"):
            flag = "--error" if error else "--info"
            subprocess.Popen(
                ["zenity", flag, "--no-markup", f"--title={title}", f"--text={body}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        if shutil.which("kdialog"):
            flag = "--error" if error else "--msgbox"
            subprocess.Popen(
                ["kdialog", flag, body, "--title", title],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        if shutil.which("notify-send"):
            urgency = "critical" if error else "normal"
            subprocess.Popen(
                ["notify-send", "-u", urgency, title, body],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        if shutil.which("xmessage"):
            subprocess.Popen(
                ["xmessage", "-center", f"{title}\n\n{body}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except Exception:
        pass


def _configure_runtime_env() -> None:
    """Reprend les réglages de `benchsuite.sh` avant tout import GTK."""
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if os.environ.get("BENCHSUITE_ALLOW_GL", "0") != "1":
        os.environ.setdefault("GSK_RENDERER", "cairo")
        os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
    if os.environ.get("BENCHSUITE_READ_ONLY", "0") != "1" and shutil.which("sudo"):
        for mod in ("ipmi_si", "ipmi_devintf"):
            try:
                subprocess.run(
                    ["sudo", "-n", "modprobe", mod],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                )
            except Exception:
                pass


def _check_gui_dependencies() -> Tuple[bool, List[str]]:
    """Vérifie les dépendances Python/GTK4 minimales avant de lancer l'interface."""
    missing: List[str] = []
    for mod, pkg in (("psutil", "python3-psutil"), ("reportlab", "python3-reportlab")):
        try:
            __import__(mod)
        except Exception:
            missing.append(pkg)
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Gtk, Adw  # noqa: F401
    except Exception as exc:
        missing.append(f"GTK4 / Libadwaita ({exc})")
    return (len(missing) == 0), missing


def _quote_desktop_exec(path: str) -> str:
    """Échappe un chemin pour la clé `Exec=` d'un fichier `.desktop`."""
    escaped = path.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'


def install_desktop_entry(target_exec: Optional[str] = None) -> Tuple[bool, str]:
    """Installe l'icône SVG et les raccourcis `.desktop` (`Terminal=false`) vers l'exécutable unique."""
    exe = target_exec or get_executable_path()
    if not exe:
        exe = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
    if not exe or not os.path.isfile(exe):
        return False, "Chemin de l'exécutable BenchSuite introuvable."
    exe = os.path.realpath(exe)

    data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    icon_dir = os.path.join(data_home, "icons", "hicolor", "scalable", "apps")
    apps_dir = os.path.join(data_home, "applications")

    try:
        svg = read_resource_bytes("assets", f"{APP_ID}.svg")
        if svg:
            os.makedirs(icon_dir, exist_ok=True)
            with open(os.path.join(icon_dir, f"{APP_ID}.svg"), "wb") as f:
                f.write(svg)
            if shutil.which("gtk-update-icon-cache"):
                subprocess.run(
                    ["gtk-update-icon-cache", "-f", "-t", os.path.join(data_home, "icons", "hicolor")],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                )

        desk_content = (
            "[Desktop Entry]\n"
            "Version=1.0\n"
            "Type=Application\n"
            f"Name={APP_NAME}\n"
            "GenericName=Benchmark Suite\n"
            "Comment=Bench et recette matérielle — CPU, RAM, GPU, stockage, réseau\n"
            f"Exec={_quote_desktop_exec(exe)}\n"
            f"Icon={APP_ID}\n"
            "Terminal=false\n"
            "Categories=System;Monitor;Utility;\n"
            "Keywords=benchmark;performance;cpu;gpu;ram;storage;\n"
            f"StartupWMClass={APP_ID}\n"
            "StartupNotify=true\n"
        )

        os.makedirs(apps_dir, exist_ok=True)
        desk_path = os.path.join(apps_dir, f"{APP_ID}.desktop")
        with open(desk_path, "w", encoding="utf-8") as f:
            f.write(desk_content)
        os.chmod(desk_path, 0o755)
        if shutil.which("update-desktop-database"):
            subprocess.run(
                ["update-desktop-database", apps_dir],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )

        desktop_msg = f"Menu Applications : {desk_path}"
        for cand in (os.path.expanduser("~/Bureau"), os.path.expanduser("~/Desktop")):
            if os.path.isdir(cand):
                bpath = os.path.join(cand, "BenchSuite.desktop")
                with open(bpath, "w", encoding="utf-8") as f:
                    f.write(desk_content)
                os.chmod(bpath, 0o755)
                if shutil.which("gio"):
                    subprocess.run(
                        ["gio", "set", bpath, "metadata::trusted", "true"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                    )
                desktop_msg += f"\nRaccourci bureau : {bpath}"
                break

        return True, f"Raccourcis BenchSuite installés (sans terminal).\n{desktop_msg}\nExécutable : {exe}"
    except Exception as exc:
        return False, f"Échec de création des raccourcis : {exc}"


class _FilteredLogStream:
    """Filtre les avertissements EGL/DRI connus avant écriture dans le journal."""

    def __init__(self, target):
        self._target = target
        self._buf = ""

    def write(self, data):
        if not data:
            return 0
        text = str(data)
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if not _NOISE_RE.match(line):
                self._target.write(line + "\n")
        return len(text)

    def flush(self):
        if self._buf and not _NOISE_RE.match(self._buf):
            self._target.write(self._buf)
        self._buf = ""
        try:
            self._target.flush()
        except Exception:
            pass

    def isatty(self):
        return False


def _redirect_logs_to_file() -> Optional[object]:
    """Redirige stdout/stderr (et les fd OS 1/2) vers `~/.cache/benchsuite/benchsuite.log`."""
    fh = open_rotating_log()
    if fh is None:
        return None
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fh.write(f"\n=== BenchSuite {_read_version()} — démarrage {ts} ===\n")
    fh.flush()
    try:
        os.dup2(fh.fileno(), 1)
        os.dup2(fh.fileno(), 2)
    except Exception:
        pass
    sys.stdout = fh
    sys.stderr = _FilteredLogStream(fh)
    return fh


def _print_help() -> None:
    print(
        f"BenchSuite {_read_version()} — exécutable unique Linux\n"
        "\n"
        "Usage :\n"
        "  BenchSuite [options]              Lance l'interface GTK4 (sans terminal visible)\n"
        "  BenchSuite --cli [args...]        Lance le mode CLI (ex. --cli --suites)\n"
        "  BenchSuite --install-desktop      Crée l'icône et le raccourci menu/bureau (Terminal=false)\n"
        "  BenchSuite --detach               Relance l'interface en arrière-plan et libère le terminal\n"
        "  BenchSuite --foreground           Affiche les journaux directement dans le terminal courant\n"
        "  BenchSuite --debug                Mode verbeux console (équivalent BENCHSUITE_DEBUG=1)\n"
        "  BenchSuite --version              Affiche la version et quitte\n"
        "\n"
        f"Journal GUI : {get_log_path()}\n"
    )


def _spawn_detached(pass_args: List[str]) -> int:
    """Relance cet exécutable dans une session détachée (stdout/stderr -> journal)."""
    exe = get_executable_path()
    py = get_system_python()
    if exe:
        cmd = [py, exe] + pass_args
    else:
        cmd = [py, os.path.abspath(sys.argv[0])] + pass_args

    fh = open_rotating_log()
    stdout_target = fh if fh is not None else subprocess.DEVNULL
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=stdout_target,
            stderr=stdout_target,
            start_new_session=True,
            close_fds=True,
        )
        return 0
    except Exception as exc:
        sys.stderr.write(f"Impossible de détacher BenchSuite : {exc}\n")
        return 1
    finally:
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass


def _run_cli(cli_args: List[str]) -> int:
    """Exécute `cli.py` depuis le même fichier exécutable."""
    # Pré-extraire `suites/` si nécessaire (en mode .pyz)
    get_resource_path("suites")
    import cli as _cli

    prog = os.path.basename(sys.argv[0] or "BenchSuite")
    sys.argv = [f"{prog} --cli"] + cli_args
    try:
        return int(_cli.main() or 0)
    except KeyboardInterrupt:
        sys.stderr.write("\nInterruption par l'utilisateur.\n")
        return 130


def main(argv: Optional[List[str]] = None) -> int:
    """Point d'entrée du lanceur unique BenchSuite."""
    args = list(sys.argv[1:] if argv is None else argv)

    if "--help-launcher" in args:
        _print_help()
        return 0

    if "--version" in args and "--cli" not in args:
        print(f"BenchSuite {_read_version()}")
        return 0

    if "--cli" in args:
        idx = args.index("--cli")
        return _run_cli(args[idx + 1:])

    if "--install-desktop" in args:
        ok, msg = install_desktop_entry()
        if sys.stdout and getattr(sys.stdout, "isatty", lambda: False)():
            print(msg)
        else:
            _show_gui_message("BenchSuite — Raccourcis", msg, error=not ok)
        return 0 if ok else 1

    detach = "--detach" in args
    foreground = "--foreground" in args
    debug = ("--debug" in args) or (os.environ.get("BENCHSUITE_DEBUG") == "1")
    clean_args = [a for a in args if a not in ("--detach", "--foreground", "--debug")]

    if detach:
        return _spawn_detached(clean_args)

    _configure_runtime_env()

    log_fh = None
    had_tty = bool(sys.stdout and getattr(sys.stdout, "isatty", lambda: False)())
    if not debug and not foreground:
        if had_tty:
            try:
                sys.stdout.write(f"BenchSuite — journal : {get_log_path()}\n")
                sys.stdout.flush()
            except Exception:
                pass
        log_fh = _redirect_logs_to_file()

    ok, missing = _check_gui_dependencies()
    if not ok:
        msg = (
            "Des paquets système requis manquent pour lancer BenchSuite :\n\n"
            + "\n".join(f"• {m}" for m in missing)
            + "\n\nInstalle-les sur Ubuntu/Debian avec :\n"
            + _APT_GUI_CMD
            + f"\n\nJournal : {get_log_path()}"
        )
        try:
            sys.stderr.write(msg + "\n")
            sys.stderr.flush()
        except Exception:
            pass
        _show_gui_message("BenchSuite — Dépendances manquantes", msg, error=True)
        if log_fh is not None:
            try:
                log_fh.close()
            except Exception:
                pass
        return 1

    # Matérialiser l'icône et les séquences intégrées en mode .pyz
    get_resource_path("suites")
    get_resource_path("assets", f"{APP_ID}.svg")

    sys.argv = [sys.argv[0]] + clean_args
    try:
        import main as _gui_main
        return int(_gui_main.main() or 0)
    except Exception as exc:
        import traceback
        tb = traceback.format_exc()
        try:
            sys.stderr.write(tb + "\n")
            sys.stderr.flush()
        except Exception:
            pass
        _show_gui_message(
            "BenchSuite — Erreur au démarrage",
            f"Une erreur est survenue :\n{exc}\n\nConsulte le journal :\n{get_log_path()}",
            error=True,
        )
        return 1
    finally:
        if log_fh is not None:
            try:
                log_fh.flush()
                log_fh.close()
            except Exception:
                pass
