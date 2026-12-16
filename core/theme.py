"""theme.py — Theme sombre / clair / auto inspire de BenchSuite (noir #0d0d0d / orange #ff6600).

Le theme clair est deduit automatiquement par inversion de luminosite HLS de la feuille sombre.
"""

from __future__ import annotations

import colorsys
import json
import os
import re

SETTINGS_FILE = os.path.expanduser("~/.openbmc_fan_control/settings.json")
MODES = ("dark", "light", "auto")
LABELS = {"dark": "🌙 Sombre", "light": "☀ Clair", "auto": "🖥 Auto"}

CSS = """
window { background-color: #0d0d0d; color: #f0f0f0; }

headerbar {
    background-color: #141414;
    border-bottom: 1px solid #2a2a2a;
    color: #f0f0f0;
}

.sidebar {
    background-color: #141414;
    border-right: 1px solid #2a2a2a;
}
.sidebar-section-label {
    font-size: 10px;
    font-weight: 800;
    letter-spacing: 1.5px;
    color: #666666;
    padding: 12px 14px 4px 14px;
}
.sidebar-item {
    background: transparent;
    color: #a0a0a0;
    border: none;
    border-radius: 8px;
    padding: 9px 14px;
    font-size: 13px;
    font-weight: 500;
    margin: 2px 8px;
}
.sidebar-item:hover {
    background-color: #222222;
    color: #ffffff;
}
.sidebar-item.active {
    background-color: rgba(255, 102, 0, 0.16);
    color: #ff6600;
    border-left: 3px solid #ff6600;
    font-weight: 700;
}

.page-title { font-size: 20px; font-weight: 800; color: #ffffff; }
.page-subtitle { font-size: 12px; color: #888888; }

.home-hero {
    background: linear-gradient(135deg, #1f140f, #141414);
    border: 1px solid #ff6600;
    border-radius: 16px;
    padding: 18px 22px;
}
.score-box {
    background-color: #141414;
    border: 1px solid #2a2a2a;
    border-radius: 14px;
    padding: 14px 18px;
    box-shadow: inset 0 0 18px rgba(255, 102, 0, 0.04);
}
.score-value { font-size: 30px; font-weight: 900; color: #ff6600; }

.metric-card {
    background-color: #141414;
    border: 1px solid #2a2a2a;
    border-radius: 12px;
    padding: 12px 16px;
}
.metric-label { color: #888888; font-size: 11px; font-weight: 700; letter-spacing: 0.6px; }
.metric-value { color: #f0f0f0; font-size: 16px; font-weight: 800; }
.metric-sub   { color: #888888; font-size: 11px; }

.params-panel {
    background-color: #141414;
    border: 1px solid #2a2a2a;
    border-radius: 12px;
    padding: 16px;
}
.params-title { font-size: 10px; font-weight: 800; letter-spacing: 1.2px; color: #777777; }
.param-label  { color: #a0a0a0; font-size: 13px; }

.fan-card {
    background-color: #141414;
    border: 1px solid #2a2a2a;
    border-radius: 12px;
    padding: 12px 16px;
}
.fan-card-active {
    background-color: #161412;
    border: 1px solid #443322;
    border-radius: 12px;
    padding: 12px 16px;
}

.pill-ok {
    background-color: #122a16;
    color: #4caf50;
    border: 1px solid #4caf50;
    border-radius: 999px;
    padding: 4px 12px;
    font-size: 11px;
    font-weight: 800;
}
.pill-warn {
    background-color: #2d220d;
    color: #f59e0b;
    border: 1px solid #f59e0b;
    border-radius: 999px;
    padding: 4px 12px;
    font-size: 11px;
    font-weight: 800;
}
.pill-fault {
    background-color: #2e1111;
    color: #f44336;
    border: 1px solid #f44336;
    border-radius: 999px;
    padding: 4px 12px;
    font-size: 11px;
    font-weight: 800;
}
.pill-na {
    background-color: #1e1e1e;
    color: #888888;
    border: 1px solid #3a3a3a;
    border-radius: 999px;
    padding: 4px 12px;
    font-size: 11px;
    font-weight: 700;
}

.btn-run {
    background: linear-gradient(135deg, #ff6600, #e65c00);
    color: #ffffff;
    border: none;
    border-radius: 10px;
    padding: 9px 18px;
    font-size: 13px;
    font-weight: 800;
}
.btn-run:hover { background: linear-gradient(135deg, #ff7b22, #ff6600); }
.btn-run:disabled { opacity: 0.5; }

.btn-auto {
    background-color: #132a17;
    color: #4caf50;
    border: 1px solid #4caf50;
    border-radius: 10px;
    padding: 9px 18px;
    font-size: 13px;
    font-weight: 800;
}
.btn-auto:hover { background-color: #1a3a20; }

.btn-preset {
    background-color: #1c1c1c;
    color: #f0f0f0;
    border: 1px solid #333333;
    border-radius: 9px;
    padding: 8px 14px;
    font-size: 12px;
    font-weight: 700;
}
.btn-preset:hover { border-color: #ff6600; color: #ff9966; }

.btn-soft {
    background-color: #1c1c1c;
    color: #f0f0f0;
    border: 1px solid #333333;
    border-radius: 9px;
    padding: 8px 14px;
    font-size: 12px;
    font-weight: 700;
}
.btn-soft:hover { border-color: #ff6600; color: #ff9966; }

scale trough { background-color: #262626; border-radius: 6px; min-height: 8px; }
scale highlight { background: linear-gradient(90deg, #ff6600, #ff8c00); border-radius: 6px; }
scale slider { background-color: #ffffff; border: 2px solid #ff6600; border-radius: 999px; min-width: 18px; min-height: 18px; }

.log-view { background-color:#0a0a0a; color:#4caf50; border:1px solid #2a2a2a; border-radius:8px; padding:8px; font-family:monospace; font-size:12px; }
.log-view text { background-color:#0a0a0a; color:#4caf50; font-family:monospace; font-size:12px; }

.statusbar { background-color:#141414; border-top:1px solid #2a2a2a; padding:6px 14px; font-size:11px; color:#888888; }

button { background-color:#1c1c1c; color:#e8e8e8; border:1px solid #2a2a2a; border-radius:8px; }
button:hover { background-color:#262626; }
entry, spinbutton { background-color:#0a0a0a; color:#f0f0f0; border:1px solid #2a2a2a; border-radius:6px; padding:5px 8px; font-size:13px; }
entry:focus, spinbutton:focus { border-color:#ff6600; }
dropdown > button { background-color:#0a0a0a; border:1px solid #2a2a2a; }
separator { background-color:#2a2a2a; }
scrolledwindow, viewport { background-color:transparent; }

.mono { font-family: monospace; font-size: 12px; }
"""

LIGHT_EXTRA = """
.btn-run, .btn-run label { color: #ffffff; }
.log-view, .log-view text { color: #1b6e20; }
"""

_HEX = re.compile(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
_RGBA = re.compile(r"rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+)\s*)?\)")


def _invert_rgb(r: int, g: int, b: int) -> tuple[int, int, int]:
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    r2, g2, b2 = colorsys.hls_to_rgb(h, 1.0 - l, s)
    return round(r2 * 255), round(g2 * 255), round(b2 * 255)


def light_css(css: str = CSS) -> str:
    def _hex_sub(m: re.Match) -> str:
        v = m.group(1)
        if len(v) == 3:
            v = "".join(c * 2 for c in v)
        r, g, b = _invert_rgb(int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
        return f"#{r:02x}{g:02x}{b:02x}"

    def _rgba_sub(m: re.Match) -> str:
        r, g, b = _invert_rgb(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return f"rgba({r}, {g}, {b}, {m.group(4)})" if m.group(4) is not None else f"rgb({r}, {g}, {b})"

    return _RGBA.sub(_rgba_sub, _HEX.sub(_hex_sub, css)) + LIGHT_EXTRA


def load_settings() -> dict:
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_settings(updates: dict) -> None:
    try:
        data = load_settings()
        data.update(updates)
        os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except Exception:
        pass


def next_mode(mode: str) -> str:
    return MODES[(MODES.index(mode) + 1) % len(MODES)] if mode in MODES else "dark"
