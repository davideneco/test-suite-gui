#!/usr/bin/env bash
# OpenBMC Fan Control — lanceur Linux (inspire de benchsuite.sh)
set -Eeuo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Evite les warnings EGL/DRI2/DRI3 sur consoles serveurs / BMC KVM / X11 distant
if [[ "${FANCTRL_ALLOW_GL:-0}" != "1" ]]; then
  export GSK_RENDERER="${GSK_RENDERER:-cairo}"
  export LIBGL_ALWAYS_SOFTWARE="${LIBGL_ALWAYS_SOFTWARE:-1}"
fi

export PYTHONDONTWRITEBYTECODE=1

if ! python3 - <<'PY' >/dev/null 2>&1
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw
PY
then
  echo "OpenBMC Fan Control: GTK4 / Libadwaita manquant."
  echo "Sur Ubuntu/Debian, installez :"
  echo "  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-gi-cairo openssh-client"
  exit 1
fi

if [[ "${FANCTRL_DEBUG:-0}" == "1" ]]; then
  exec python3 "$SCRIPT_DIR/main.py" "$@"
fi

python3 "$SCRIPT_DIR/main.py" "$@" 2> >(
  grep -v -E '^(libEGL warning: DRI[23]|MESA: warning:|libGL error: failed to authenticate)' >&2
)
