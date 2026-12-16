#!/usr/bin/env python3
"""OpenBMC Fan Control — Interface GTK4 / Libadwaita inspiree de BenchSuite.

Permet de piloter la ventilation d'un module DC-SCM OpenBMC (AST2600/AST2700) :
- Mode Manuel : curseurs par ventilateur + curseur global (0..100 % / 0..255)
- Prereglages rapides : 25 %, 50 %, 75 %, 100 %
- Mode Auto (PID BMC) : remise propre a 255 + redemarrage phosphor-pid-control
- Graphique temps reel Cairo (RPM + Temperature max) et tableau des sondes thermiques
- Securite surchauffe automatique + option retour Auto a la fermeture
"""

from __future__ import annotations

import os
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import theme
from core.openbmc_fan import (
    BMCConfig,
    OpenBMCFanController,
    detect_bmc_ip_ipmitool,
    pct_to_pwm,
)

APP_ID = "io.openbmcfancontrol.app"
APP_NAME = "OpenBMC Fan Control"
VERSION = "1.0.0"

try:
    import cairo as _cairo  # noqa: F401

    gi.require_foreign("cairo")
    _HAS_CAIRO = True
except Exception:
    _HAS_CAIRO = False

_PALETTE = [
    "ff6600",
    "22d3ee",
    "4caf50",
    "a855f7",
    "f59e0b",
    "ec4899",
    "3b82f6",
    "f43f5e",
]


def _hex_rgb(h: str) -> tuple[float, float, float]:
    h = h.lstrip("#")
    return tuple(int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))


def _clear_container(widget: Gtk.Widget) -> None:
    child = widget.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        widget.remove(child)
        child = nxt


# ─────────────────────────────────────────────────────────────────────────────
# Graphique temps reel Cairo (inspire de LiveThermalChart dans BenchSuite)
# ─────────────────────────────────────────────────────────────────────────────


class LiveFanChart(Gtk.DrawingArea):
    """Graphique temps reel des vitesses RPM et de la temperature max."""

    def __init__(self, height: int = 200):
        super().__init__()
        self._pts: dict[str, list] = {"t": []}
        self._series: list[tuple[str, str, tuple[float, float, float]]] = []
        self._dark = True
        self.set_size_request(-1, height)
        self.set_hexpand(True)
        if _HAS_CAIRO:
            self.set_draw_func(self._draw_func)

    def set_dark(self, dark: bool) -> None:
        self._dark = dark
        self.queue_draw()

    def reset(self) -> None:
        self._pts = {"t": []}
        self._series = []
        self.queue_draw()

    def push(self, t_rel: float, channels: list[dict], max_temp: float | None, custom_names: dict[str, str]) -> None:
        self._pts["t"].append(t_rel)
        n_t = len(self._pts["t"])

        # Ajouter serie temperature max en premier si disponible
        if max_temp is not None:
            self._ensure_series("max_temp", "Temp Max °C", _hex_rgb("f43f5e"), n_t)
            self._pts["max_temp"].append(max_temp)

        for ch in channels:
            if not ch.get("is_active") and ch["id"] not in self._pts:
                continue
            key = ch["id"]
            lbl = custom_names.get(key) or f"{ch['hwmon']}/pwm{ch['pwm_num']}"
            idx = len([s for s in self._series if s[0] != "max_temp"])
            col = _hex_rgb(_PALETTE[idx % len(_PALETTE)])
            self._ensure_series(key, f"{lbl} RPM", col, n_t)
            self._pts[key].append(ch["rpm"])

        # Completer avec None les series absentes de ce point
        for k, _, _ in self._series:
            lst = self._pts[k]
            if len(lst) < n_t:
                lst.append(None)

        # Borner a 3600 points en memoire
        if n_t > 3600:
            for k in list(self._pts.keys()):
                self._pts[k] = self._pts[k][-3600:]
        self.queue_draw()

    def _ensure_series(self, key: str, label: str, col: tuple[float, float, float], n_t: int) -> None:
        for i, (k, _l, c) in enumerate(self._series):
            if k == key:
                if _l != label:
                    self._series[i] = (k, label, c)
                return
        self._series.append((key, label, col))
        self._pts[key] = [None] * max(0, n_t - 1)

    def _draw_func(self, _area, cr, w: int, h: int) -> None:
        if not _HAS_CAIRO:
            return
        bg = _hex_rgb("141414") if self._dark else _hex_rgb("f5f5f5")
        frame = _hex_rgb("2a2a2a") if self._dark else _hex_rgb("d0d0d0")
        grid = _hex_rgb("303038") if self._dark else _hex_rgb("dcdcdc")
        fg = _hex_rgb("e8e8e8") if self._dark else _hex_rgb("1a1a1a")
        muted = _hex_rgb("777777")

        cr.set_source_rgb(*bg)
        cr.paint()

        cr.select_font_face("Sans", 0, 0)
        cr.set_source_rgb(*fg)
        cr.set_font_size(11.5)
        cr.move_to(12, 18)
        cr.show_text("Ventilation (RPM) & Température max (°C)")

        t_vals = self._pts.get("t", [])
        if len(t_vals) < 2:
            cr.set_source_rgb(*muted)
            cr.set_font_size(11)
            cr.move_to(max(12, w / 2 - 75), h / 2 + 4)
            cr.show_text("En attente de données…")
            return

        ml, mr, mt, mb = 50, 18, 28, 42
        pw, ph = max(1, w - ml - mr), max(1, h - mt - mb)
        t_min, t_max = t_vals[0], max(t_vals[-1], t_vals[0] + 1.0)

        cr.set_source_rgb(*frame)
        cr.set_line_width(1.0)
        cr.rectangle(ml, mt, pw, ph)
        cr.stroke()

        cr.set_source_rgba(*grid, 0.7)
        cr.set_line_width(0.6)
        for i in range(1, 4):
            y = mt + ph * i / 4.0
            cr.move_to(ml, y)
            cr.line_to(w - mr, y)
            cr.stroke()
        for i in range(1, 5):
            x = ml + pw * i / 5.0
            cr.move_to(x, mt)
            cr.line_to(x, mt + ph)
            cr.stroke()

        for key, _lbl, col in self._series:
            vals = self._pts.get(key, [])
            clean = [float(v) for v in vals if v is not None]
            if len(clean) < 2:
                continue
            if key == "max_temp":
                vmin, vmax = 0.0, max(100.0, ((max(clean) + 19) // 20) * 20)
            else:
                vmin = 0.0
                vmax = max(2000.0, ((max(clean) + 999) // 1000) * 1000)

            n = min(len(t_vals), len(vals))
            step = max(1, -(-n // 600))
            idx = list(range(0, n, step))
            if idx[-1] != n - 1:
                idx.append(n - 1)

            cr.set_source_rgb(*col)
            cr.set_line_width(2.0)
            first = True
            last_xy = None
            for i in idx:
                v = vals[i]
                if v is None:
                    first = True
                    continue
                x = ml + pw * (t_vals[i] - t_min) / (t_max - t_min)
                y = mt + ph * (1.0 - (float(v) - vmin) / (vmax - vmin))
                y = max(mt, min(mt + ph, y))
                if first:
                    cr.move_to(x, y)
                    first = False
                else:
                    cr.line_to(x, y)
                last_xy = (x, y)
            cr.stroke()
            if last_xy:
                cr.arc(last_xy[0], last_xy[1], 3.2, 0, 6.2832)
                cr.fill()

        cr.set_source_rgb(*muted)
        cr.set_font_size(9.5)
        cr.move_to(ml, h - 8)
        cr.show_text("0s")
        lbl_t = f"{int(t_max - t_min)}s"
        cr.move_to(w - mr - max(26, len(lbl_t) * 6), h - 8)
        cr.show_text(lbl_t)

        lx, ly = ml, h - mb + 14
        cr.set_font_size(9.5)
        for key, lbl, col in self._series:
            vals = self._pts.get(key, [])
            last = next((v for v in reversed(vals) if v is not None), None)
            if last is None:
                continue
            txt = f"{lbl}: {float(last):.1f}" if key == "max_temp" else f"{lbl}: {int(round(float(last)))}"
            est_w = 14 + len(txt) * 5.6
            if lx + est_w > w - mr:
                lx = ml
                ly += 13
            cr.set_source_rgb(*col)
            cr.rectangle(lx, ly - 8, 8, 7)
            cr.fill()
            cr.set_source_rgb(*fg)
            cr.move_to(lx + 11, ly)
            cr.show_text(txt)
            lx += est_w + 14


# ─────────────────────────────────────────────────────────────────────────────
# Fenetre principale GTK4 / Libadwaita
# ─────────────────────────────────────────────────────────────────────────────


class FanControlWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app)
        self.set_title(f"{APP_NAME} {VERSION}")
        self.set_default_size(1200, 800)

        self._settings = theme.load_settings()
        self._theme_mode = self._settings.get("theme", "dark")
        self._css_provider: Gtk.CssProvider | None = None

        self._config = BMCConfig(
            host=self._settings.get("host", "10.5.13.177"),
            user=self._settings.get("user", "root"),
            password=self._settings.get("password", "0penBmc"),
            port=int(self._settings.get("port", 22)),
            pid_service=self._settings.get("pid_service", "phosphor-pid-control"),
        )
        self._controller = OpenBMCFanController(self._config)

        self._custom_names: dict[str, str] = dict(self._settings.get("custom_names") or {})
        self._interval_s: float = float(self._settings.get("interval_s", 2.0))
        self._min_pwm_pct: int = int(self._settings.get("min_pwm_pct", 20))
        self._failsafe_enabled: bool = bool(self._settings.get("failsafe_enabled", True))
        self._failsafe_temp_c: float = float(self._settings.get("failsafe_temp_c", 90.0))
        self._auto_on_close: bool = bool(self._settings.get("auto_on_close", True))
        self._only_active: bool = bool(self._settings.get("only_active", True))

        self._channels: list[dict] = []
        self._temperatures: list[dict] = []
        self._pid_active: bool = True
        self._hostname: str = ""
        self._t0: float = time.time()

        self._stop_evt = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._writing_lock = threading.Lock()
        self._auto_switching = False
        self._ignore_slider_signals = False
        self._pending_timers: dict[str, int] = {}
        self._channel_widgets: dict[str, dict] = {}
        self._rendered_channel_ids: list[str] = []
        self._nav_buttons: dict[str, Gtk.Button] = {}

        self._build_ui()
        self._apply_theme(self._theme_mode)
        self.connect("close-request", self._on_close)

        # Demarrage automatique de la lecture continue
        self._start_polling()

    # ── Theme ─────────────────────────────────────────────────────────────

    def _apply_theme(self, mode: str) -> None:
        self._theme_mode = mode
        theme.save_settings({"theme": mode})

        sm = Adw.StyleManager.get_default()
        if mode == "dark":
            sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
            is_dark = True
        elif mode == "light":
            sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
            is_dark = False
        else:
            sm.set_color_scheme(Adw.ColorScheme.DEFAULT)
            is_dark = sm.get_dark()

        display = Gdk.Display.get_default()
        if display is not None:
            if self._css_provider is not None:
                Gtk.StyleContext.remove_provider_for_display(display, self._css_provider)
            prov = Gtk.CssProvider()
            css_str = theme.CSS if is_dark else theme.light_css(theme.CSS)
            prov.load_from_data(css_str.encode("utf-8"))
            Gtk.StyleContext.add_provider_for_display(
                display, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            self._css_provider = prov

        self.btn_theme.set_label(theme.LABELS.get(mode, "🌙 Sombre"))
        self.chart.set_dark(is_dark)

    def _on_toggle_theme(self, _btn) -> None:
        self._apply_theme(theme.next_mode(self._theme_mode))

    # ── Interface ─────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(root)

        hb = Adw.HeaderBar()
        t_lbl = Gtk.Label()
        t_lbl.set_markup(
            f'<span weight="bold" foreground="#ff6600">🌀 {APP_NAME}</span>  '
            f'<span size="small" foreground="#888888">v{VERSION}</span>'
        )
        hb.set_title_widget(t_lbl)

        btn_refresh = Gtk.Button(label="↻ Rafraîchir")
        btn_refresh.add_css_class("btn-soft")
        btn_refresh.connect("clicked", lambda _b: self._trigger_one_poll())
        hb.pack_start(btn_refresh)

        self.btn_theme = Gtk.Button(label=theme.LABELS.get(self._theme_mode, "🌙 Sombre"))
        self.btn_theme.add_css_class("btn-soft")
        self.btn_theme.connect("clicked", self._on_toggle_theme)
        hb.pack_end(self.btn_theme)
        root.append(hb)

        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        body.set_vexpand(True)
        root.append(body)

        body.append(self._build_sidebar())

        self.stack = Gtk.Stack()
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(120)

        self.stack.add_named(self._wrap_scroll(self._build_fans_page()), "fans")
        self.stack.add_named(self._wrap_scroll(self._build_temps_page()), "temps")
        self.stack.add_named(self._wrap_scroll(self._build_settings_page()), "settings")
        body.append(self.stack)

        sb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        sb.add_css_class("statusbar")
        self.lbl_status = Gtk.Label(label=f"Connexion à {self._config.user}@{self._config.host}…")
        self.lbl_status.set_halign(Gtk.Align.START)
        self.lbl_status.set_hexpand(True)
        self.lbl_last_update = Gtk.Label(label="—")
        sb.append(self.lbl_status)
        sb.append(self.lbl_last_update)
        root.append(sb)

        self._switch_page("fans")

    def _wrap_scroll(self, widget: Gtk.Widget) -> Gtk.ScrolledWindow:
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sw.set_child(widget)
        return sw

    def _build_sidebar(self) -> Gtk.Box:
        sb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sb.add_css_class("sidebar")
        sb.set_size_request(220, -1)

        sec = Gtk.Label(label="VENTILATION OPENBMC")
        sec.add_css_class("sidebar-section-label")
        sec.set_halign(Gtk.Align.START)
        sb.append(sec)

        for key, label in [
            ("fans", "🌀  Contrôle Fans"),
            ("temps", "🌡  Températures & Logs"),
            ("settings", "⚙  Connexion & Sécurité"),
        ]:
            btn = Gtk.Button(label=label)
            btn.add_css_class("sidebar-item")
            btn.get_child().set_halign(Gtk.Align.START)
            btn.connect("clicked", lambda _b, k=key: self._switch_page(k))
            self._nav_buttons[key] = btn
            sb.append(btn)

        sb.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        sec_p = Gtk.Label(label="ACTIONS RAPIDES")
        sec_p.add_css_class("sidebar-section-label")
        sec_p.set_halign(Gtk.Align.START)
        sb.append(sec_p)

        qbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        qbox.set_margin_start(10)
        qbox.set_margin_end(10)
        qbox.set_margin_top(4)

        b_auto = Gtk.Button(label="🤖 Mode Auto (PID)")
        b_auto.add_css_class("btn-auto")
        b_auto.connect("clicked", self._on_auto_clicked)
        qbox.append(b_auto)

        b_full = Gtk.Button(label="🔥 Forcer 100 %")
        b_full.add_css_class("btn-run")
        b_full.connect("clicked", lambda _b: self._apply_global_pct(100))
        qbox.append(b_full)

        b_half = Gtk.Button(label="⚖ Forcer 50 %")
        b_half.add_css_class("btn-preset")
        b_half.connect("clicked", lambda _b: self._apply_global_pct(50))
        qbox.append(b_half)
        sb.append(qbox)

        spacer = Gtk.Box()
        spacer.set_vexpand(True)
        sb.append(spacer)

        self.lbl_sidebar_host = Gtk.Label(label=f"BMC : {self._config.user}@{self._config.host}")
        self.lbl_sidebar_host.add_css_class("metric-sub")
        self.lbl_sidebar_host.set_margin_start(12)
        self.lbl_sidebar_host.set_margin_end(12)
        self.lbl_sidebar_host.set_margin_bottom(12)
        self.lbl_sidebar_host.set_halign(Gtk.Align.START)
        self.lbl_sidebar_host.set_wrap(True)
        sb.append(self.lbl_sidebar_host)
        return sb

    def _switch_page(self, key: str) -> None:
        self.stack.set_visible_child_name(key)
        for k, btn in self._nav_buttons.items():
            if k == key:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

    # ── Page 1 : Controle des fans ────────────────────────────────────────

    def _build_fans_page(self) -> Gtk.Box:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        page.set_margin_top(20)
        page.set_margin_bottom(20)
        page.set_margin_start(24)
        page.set_margin_end(24)

        # Bandeau Hero
        hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        hero.add_css_class("home-hero")

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        left.set_hexpand(True)
        self.lbl_hero_title = Gtk.Label(label=f"OpenBMC — {self._config.host}")
        self.lbl_hero_title.add_css_class("page-title")
        self.lbl_hero_title.set_halign(Gtk.Align.START)
        left.append(self.lbl_hero_title)

        self.lbl_hero_sub = Gtk.Label(label="Lecture continue des contrôleurs hwmon / PWM")
        self.lbl_hero_sub.add_css_class("page-subtitle")
        self.lbl_hero_sub.set_halign(Gtk.Align.START)
        left.append(self.lbl_hero_sub)

        pills = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        pills.set_margin_top(6)
        self.lbl_mode_pill = Gtk.Label(label="EN ATTENTE")
        self.lbl_mode_pill.add_css_class("pill-na")
        pills.append(self.lbl_mode_pill)

        self.lbl_temp_pill = Gtk.Label(label="Temp Max : —")
        self.lbl_temp_pill.add_css_class("pill-na")
        pills.append(self.lbl_temp_pill)
        left.append(pills)
        hero.append(left)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_valign(Gtk.Align.CENTER)

        btn_auto = Gtk.Button(label="🤖 Remettre en Auto (PID BMC)")
        btn_auto.add_css_class("btn-auto")
        btn_auto.connect("clicked", self._on_auto_clicked)
        right.append(btn_auto)

        opt_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        opt_row.set_halign(Gtk.Align.END)
        lbl_i = Gtk.Label(label="Rafraîchissement :")
        lbl_i.add_css_class("param-label")
        opt_row.append(lbl_i)

        self._intervals = [1.0, 2.0, 5.0]
        self.dd_interval = Gtk.DropDown(model=Gtk.StringList.new(["1 s", "2 s", "5 s"]))
        self.dd_interval.set_selected(
            self._intervals.index(self._interval_s) if self._interval_s in self._intervals else 1
        )
        self.dd_interval.connect("notify::selected", self._on_interval_changed)
        opt_row.append(self.dd_interval)
        right.append(opt_row)
        hero.append(right)
        page.append(hero)

        # Panneau Prereglages + Controle Global
        global_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        global_panel.add_css_class("params-panel")

        top_g = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        t_g = Gtk.Label(label="PRÉRÉGLAGES & CONTRÔLE GLOBAL (MODE MANUEL)")
        t_g.add_css_class("params-title")
        t_g.set_halign(Gtk.Align.START)
        t_g.set_hexpand(True)
        top_g.append(t_g)

        self.chk_only_active = Gtk.CheckButton(label="Afficher uniquement les fans actifs (RPM > 0)")
        self.chk_only_active.set_active(self._only_active)
        self.chk_only_active.connect("toggled", self._on_filter_toggled)
        top_g.append(self.chk_only_active)
        global_panel.append(top_g)

        preset_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        for pct, txt in [
            (25, "🌙 25 % Silencieux"),
            (50, "⚖ 50 % Équilibré"),
            (75, "💨 75 % Performance"),
            (100, "🔥 100 % Max"),
        ]:
            b = Gtk.Button(label=txt)
            b.add_css_class("btn-preset")
            b.set_hexpand(True)
            b.connect("clicked", lambda _btn, p=pct: self._apply_global_pct(p))
            preset_row.append(b)
        global_panel.append(preset_row)

        slider_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        lbl_gl = Gtk.Label(label="Consigne globale :")
        lbl_gl.add_css_class("param-label")
        slider_row.append(lbl_gl)

        self.scale_global = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.scale_global.set_hexpand(True)
        self.scale_global.set_draw_value(False)
        self.scale_global.set_value(100)
        self.scale_global.connect("value-changed", self._on_global_slider_changed)
        slider_row.append(self.scale_global)

        self.lbl_global_pct = Gtk.Label(label="100 % (255)")
        self.lbl_global_pct.add_css_class("metric-value")
        self.lbl_global_pct.set_size_request(110, -1)
        self.lbl_global_pct.set_halign(Gtk.Align.END)
        slider_row.append(self.lbl_global_pct)
        global_panel.append(slider_row)
        page.append(global_panel)

        # Liste dynamique des canaux PWM / Ventilateurs
        fans_hdr = Gtk.Label(label="VENTILATEURS DÉTECTÉS")
        fans_hdr.add_css_class("params-title")
        fans_hdr.set_halign(Gtk.Align.START)
        page.append(fans_hdr)

        self.fans_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.fans_list_box.append(Gtk.Label(label="Découverte des contrôleurs PWM sur le BMC…", halign=Gtk.Align.START))
        page.append(self.fans_list_box)

        # Graphique temps reel
        self.chart = LiveFanChart()
        chart_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        chart_card.add_css_class("metric-card")
        chart_card.append(self.chart)
        page.append(chart_card)

        return page

    # ── Page 2 : Temperatures & Logs ──────────────────────────────────────

    def _build_temps_page(self) -> Gtk.Box:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        page.set_margin_top(20)
        page.set_margin_bottom(20)
        page.set_margin_start(24)
        page.set_margin_end(24)

        hdr = Gtk.Label(label="🌡 Sondes thermiques BMC & Journal")
        hdr.add_css_class("page-title")
        hdr.set_halign(Gtk.Align.START)
        page.append(hdr)

        t_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        t_panel.add_css_class("params-panel")
        t1 = Gtk.Label(label="TEMPÉRATURES EN DIRECT (HWMON BMC)")
        t1.add_css_class("params-title")
        t1.set_halign(Gtk.Align.START)
        t_panel.append(t1)

        self.temps_grid = Gtk.Grid()
        self.temps_grid.set_row_spacing(8)
        self.temps_grid.set_column_spacing(18)
        t_panel.append(self.temps_grid)
        page.append(t_panel)

        l_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        l_panel.add_css_class("params-panel")
        t2 = Gtk.Label(label="JOURNAL DES COMMANDES & ALERTES")
        t2.add_css_class("params-title")
        t2.set_halign(Gtk.Align.START)
        l_panel.append(t2)

        self.log_view = Gtk.TextView()
        self.log_view.set_editable(False)
        self.log_view.set_cursor_visible(False)
        self.log_view.set_monospace(True)
        self.log_view.add_css_class("log-view")
        sw = Gtk.ScrolledWindow()
        sw.set_min_content_height(240)
        sw.set_child(self.log_view)
        l_panel.append(sw)
        page.append(l_panel)
        return page

    # ── Page 3 : Connexion & Securite ─────────────────────────────────────

    def _build_settings_page(self) -> Gtk.Box:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        page.set_margin_top(20)
        page.set_margin_bottom(20)
        page.set_margin_start(24)
        page.set_margin_end(24)

        hdr = Gtk.Label(label="⚙ Connexion OpenBMC & Sécurité thermique")
        hdr.add_css_class("page-title")
        hdr.set_halign(Gtk.Align.START)
        page.append(hdr)

        # Connexion SSH
        c_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        c_panel.add_css_class("params-panel")
        tc = Gtk.Label(label="ACCÈS SSH AU CONTRÔLEUR DC-SCM (OPENBMC)")
        tc.add_css_class("params-title")
        tc.set_halign(Gtk.Align.START)
        c_panel.append(tc)

        g = Gtk.Grid()
        g.set_row_spacing(10)
        g.set_column_spacing(14)

        def add_row(row: int, label: str, widget: Gtk.Widget) -> None:
            l = Gtk.Label(label=label)
            l.add_css_class("param-label")
            l.set_halign(Gtk.Align.END)
            l.set_size_request(180, -1)
            g.attach(l, 0, row, 1, 1)
            widget.set_hexpand(True)
            g.attach(widget, 1, row, 1, 1)

        self.ent_host = Gtk.Entry()
        self.ent_host.set_text(self._config.host)
        add_row(0, "IP du BMC :", self.ent_host)

        self.ent_user = Gtk.Entry()
        self.ent_user.set_text(self._config.user)
        add_row(1, "Utilisateur SSH :", self.ent_user)

        self.ent_pass = Gtk.Entry()
        self.ent_pass.set_visibility(False)
        self.ent_pass.set_text(self._config.password)
        add_row(2, "Mot de passe :", self.ent_pass)

        self.ent_svc = Gtk.Entry()
        self.ent_svc.set_text(self._config.pid_service)
        add_row(3, "Service PID OpenBMC :", self.ent_svc)
        c_panel.append(g)

        act = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        b_save = Gtk.Button(label="✓ Appliquer & Reconnecter")
        b_save.add_css_class("btn-run")
        b_save.connect("clicked", self._on_save_connection)
        act.append(b_save)

        b_det = Gtk.Button(label="🔍 Détecter IP BMC (ipmitool)")
        b_det.add_css_class("btn-soft")
        b_det.connect("clicked", self._on_detect_bmc_ip)
        act.append(b_det)

        b_key = Gtk.Button(label="🔑 Installer clé SSH sur le BMC")
        b_key.add_css_class("btn-soft")
        b_key.connect("clicked", self._on_install_ssh_key)
        act.append(b_key)
        c_panel.append(act)
        page.append(c_panel)

        # Securite thermique
        s_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        s_panel.add_css_class("params-panel")
        ts = Gtk.Label(label="SÉCURITÉ THERMIQUE (MODE MANUEL)")
        ts.add_css_class("params-title")
        ts.set_halign(Gtk.Align.START)
        s_panel.append(ts)

        gs = Gtk.Grid()
        gs.set_row_spacing(10)
        gs.set_column_spacing(14)

        self.chk_failsafe = Gtk.CheckButton(label="Passer automatiquement en Auto / 100 % en cas de surchauffe")
        self.chk_failsafe.set_active(self._failsafe_enabled)
        self.chk_failsafe.connect("toggled", self._on_safety_changed)
        gs.attach(self.chk_failsafe, 0, 0, 2, 1)

        l_th = Gtk.Label(label="Seuil température critique (°C) :")
        l_th.add_css_class("param-label")
        l_th.set_halign(Gtk.Align.END)
        self.spin_failsafe = Gtk.SpinButton.new_with_range(60, 110, 1)
        self.spin_failsafe.set_value(self._failsafe_temp_c)
        self.spin_failsafe.connect("value-changed", self._on_safety_changed)
        gs.attach(l_th, 0, 1, 1, 1)
        gs.attach(self.spin_failsafe, 1, 1, 1, 1)

        l_min = Gtk.Label(label="Plancher PWM minimum en manuel (%) :")
        l_min.add_css_class("param-label")
        l_min.set_halign(Gtk.Align.END)
        self.spin_min_pct = Gtk.SpinButton.new_with_range(0, 50, 5)
        self.spin_min_pct.set_value(self._min_pwm_pct)
        self.spin_min_pct.connect("value-changed", self._on_safety_changed)
        gs.attach(l_min, 0, 2, 1, 1)
        gs.attach(self.spin_min_pct, 1, 2, 1, 1)

        self.chk_auto_close = Gtk.CheckButton(label="Remettre le BMC en Auto (PID) automatiquement à la fermeture")
        self.chk_auto_close.set_active(self._auto_on_close)
        self.chk_auto_close.connect("toggled", self._on_safety_changed)
        gs.attach(self.chk_auto_close, 0, 3, 2, 1)

        s_panel.append(gs)
        page.append(s_panel)
        return page

    # ── Logique de polling et controle ────────────────────────────────────

    def _log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}\n"
        buf = self.log_view.get_buffer()
        buf.insert(buf.get_end_iter(), line)

    def _set_pill(self, lbl: Gtk.Label, text: str, cls: str) -> None:
        for c in ("pill-ok", "pill-warn", "pill-fault", "pill-na"):
            lbl.remove_css_class(c)
        lbl.add_css_class(cls)
        lbl.set_label(text)

    def _start_polling(self) -> None:
        self._stop_evt.clear()
        self._t0 = time.time()

        def loop():
            while not self._stop_evt.is_set():
                t_start = time.time()
                snap = self._controller.fetch_snapshot()
                GLib.idle_add(self._on_snapshot, snap)
                wait = max(0.3, self._interval_s - (time.time() - t_start))
                self._stop_evt.wait(wait)

        self._poll_thread = threading.Thread(target=loop, daemon=True)
        self._poll_thread.start()

    def _trigger_one_poll(self) -> None:
        def worker():
            snap = self._controller.fetch_snapshot()
            GLib.idle_add(self._on_snapshot, snap)

        threading.Thread(target=worker, daemon=True).start()

    def _on_snapshot(self, snap: dict) -> bool:
        if not snap.get("ok"):
            err = snap.get("error", "Connexion SSH impossible")
            self._set_pill(self.lbl_mode_pill, "HORS LIGNE", "pill-fault")
            self.lbl_status.set_label(f"Erreur BMC ({self._config.host}) : {err}")
            return False

        self._hostname = snap.get("hostname", "")
        self._pid_active = bool(snap.get("pid_active"))
        self._channels = snap.get("channels") or []
        self._temperatures = snap.get("temperatures") or []
        max_temp = snap.get("max_temp")

        active_cnt = sum(1 for c in self._channels if c["is_active"])
        self.lbl_hero_title.set_label(f"OpenBMC — {self._hostname or self._config.host}")
        self.lbl_hero_sub.set_label(
            f"{self._config.user}@{self._config.host} · {active_cnt} fan(s) actif(s) / {len(self._channels)} canaux PWM"
        )

        if self._pid_active:
            self._set_pill(self.lbl_mode_pill, "MODE AUTO (PID BMC)", "pill-ok")
        else:
            self._set_pill(self.lbl_mode_pill, "MODE MANUEL", "pill-warn")

        if max_temp is not None:
            cls = "pill-fault" if max_temp >= self._failsafe_temp_c else ("pill-warn" if max_temp >= self._failsafe_temp_c - 10 else "pill-ok")
            self._set_pill(self.lbl_temp_pill, f"Temp Max : {max_temp:.1f} °C", cls)
        else:
            self._set_pill(self.lbl_temp_pill, "Temp Max : —", "pill-na")

        # Securite thermique automatique en mode manuel
        if (
            self._failsafe_enabled
            and not self._pid_active
            and not self._auto_switching
            and max_temp is not None
            and max_temp >= self._failsafe_temp_c
        ):
            hot = max(self._temperatures, key=lambda t: t["temp_c"]) if self._temperatures else None
            src = f"{hot['label']} ({hot['hwmon']})" if hot else "capteur inconnu"
            self._log(
                f"[SÉCURITÉ] {src} à {max_temp:.1f} °C >= {self._failsafe_temp_c:.0f} °C -> retour AUTO / 100 % !"
            )
            self._on_auto_clicked(None)

        self._sync_fan_cards()
        self._render_temps()
        self.chart.push(time.time() - self._t0, self._channels, max_temp, self._custom_names)

        self.lbl_status.set_label(
            f"Connecté à {self._hostname or self._config.host} — PID: {snap.get('pid_state')}"
        )
        self.lbl_last_update.set_label(time.strftime("%H:%M:%S"))
        return False

    def _visible_channels(self) -> list[dict]:
        if not self._only_active:
            return self._channels
        active = [c for c in self._channels if c["is_active"]]
        return active if active else self._channels

    def _sync_fan_cards(self) -> None:
        vis = self._visible_channels()
        vis_ids = [c["id"] for c in vis]

        if vis_ids != self._rendered_channel_ids:
            self._rendered_channel_ids = vis_ids
            self._channel_widgets.clear()
            _clear_container(self.fans_list_box)

            if not vis:
                self.fans_list_box.append(
                    Gtk.Label(label="Aucun canal PWM trouvé dans /sys/class/hwmon.", halign=Gtk.Align.START)
                )
                return

            for ch in vis:
                self._channel_widgets[ch["id"]] = self._create_fan_card(ch)

        self._ignore_slider_signals = True
        try:
            for ch in vis:
                w = self._channel_widgets.get(ch["id"])
                if not w:
                    continue
                w["rpm_lbl"].set_label(f"{ch['rpm']} RPM" if ch["rpm"] > 0 else "0 RPM")
                w["pwm_lbl"].set_label(f"{ch['pct']} % ({ch['pwm']})")
                w["tach_lbl"].set_label(f"{ch['driver']} · {ch['pwm_path']} · {ch['tach_text']}")
                if ch["id"] not in self._pending_timers:
                    w["scale"].set_value(ch["pct"])
        finally:
            self._ignore_slider_signals = False

    def _create_fan_card(self, ch: dict) -> dict:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("fan-card-active" if ch["is_active"] else "fan-card")

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        left.set_hexpand(True)

        name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        display_name = self._custom_names.get(ch["id"]) or f"{ch['hwmon'].upper()} / PWM{ch['pwm_num']}"
        lbl_name = Gtk.Label(label=display_name, halign=Gtk.Align.START)
        lbl_name.add_css_class("metric-value")
        name_row.append(lbl_name)

        btn_rename = Gtk.Button(label="✎")
        btn_rename.add_css_class("btn-soft")
        btn_rename.set_tooltip_text("Renommer ce ventilateur")
        btn_rename.connect("clicked", lambda _b, cid=ch["id"], ln=lbl_name: self._prompt_rename(cid, ln))
        name_row.append(btn_rename)
        left.append(name_row)

        tach_lbl = Gtk.Label(
            label=f"{ch['driver']} · {ch['pwm_path']} · {ch['tach_text']}",
            halign=Gtk.Align.START,
        )
        tach_lbl.add_css_class("metric-sub")
        left.append(tach_lbl)
        top.append(left)

        rpm_lbl = Gtk.Label(label=f"{ch['rpm']} RPM", halign=Gtk.Align.END)
        rpm_lbl.add_css_class("score-value")
        top.append(rpm_lbl)
        card.append(top)

        bot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        scale.set_hexpand(True)
        scale.set_draw_value(False)
        scale.set_value(ch["pct"])
        scale.connect("value-changed", lambda sc, cid=ch["id"]: self._on_channel_slider(cid, sc.get_value()))
        bot.append(scale)

        pwm_lbl = Gtk.Label(label=f"{ch['pct']} % ({ch['pwm']})", halign=Gtk.Align.END)
        pwm_lbl.add_css_class("metric-value")
        pwm_lbl.set_size_request(95, -1)
        bot.append(pwm_lbl)

        for p in (30, 50, 75, 100):
            bp = Gtk.Button(label=f"{p}%")
            bp.add_css_class("btn-soft")
            bp.connect("clicked", lambda _b, cid=ch["id"], val=p: self._apply_single_pct(cid, val))
            bot.append(bp)

        card.append(bot)
        self.fans_list_box.append(card)
        return {
            "card": card,
            "name_lbl": lbl_name,
            "tach_lbl": tach_lbl,
            "rpm_lbl": rpm_lbl,
            "pwm_lbl": pwm_lbl,
            "scale": scale,
        }

    def _prompt_rename(self, ch_id: str, lbl_name: Gtk.Label) -> None:
        win = Adw.Window(transient_for=self, modal=True, title="Renommer le ventilateur")
        win.set_default_size(360, 140)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.set_margin_start(16)
        box.set_margin_end(16)
        ent = Gtk.Entry()
        ent.set_text(self._custom_names.get(ch_id) or lbl_name.get_text())
        box.append(ent)
        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btns.set_halign(Gtk.Align.END)
        b_ok = Gtk.Button(label="Enregistrer")
        b_ok.add_css_class("btn-run")

        def save(_w=None):
            txt = ent.get_text().strip()
            if txt:
                self._custom_names[ch_id] = txt
                lbl_name.set_label(txt)
            else:
                self._custom_names.pop(ch_id, None)
            theme.save_settings({"custom_names": self._custom_names})
            win.close()

        ent.connect("activate", save)
        b_ok.connect("clicked", save)
        btns.append(b_ok)
        box.append(btns)
        win.set_content(box)
        win.present()

    def _clamp_pct(self, pct: float) -> int:
        p = int(round(pct))
        if p < self._min_pwm_pct:
            p = self._min_pwm_pct
        return max(0, min(100, p))

    def _on_global_slider_changed(self, scale: Gtk.Scale) -> None:
        pct = self._clamp_pct(scale.get_value())
        self.lbl_global_pct.set_label(f"{pct} % ({pct_to_pwm(pct)})")
        if self._ignore_slider_signals:
            return
        self._schedule_debounced("__global__", lambda: self._apply_global_pct(pct))

    def _on_channel_slider(self, ch_id: str, val: float) -> None:
        pct = self._clamp_pct(val)
        w = self._channel_widgets.get(ch_id)
        if w:
            w["pwm_lbl"].set_label(f"{pct} % ({pct_to_pwm(pct)})")
        if self._ignore_slider_signals:
            return
        self._schedule_debounced(ch_id, lambda: self._apply_single_pct(ch_id, pct))

    def _schedule_debounced(self, key: str, fn) -> None:
        old = self._pending_timers.pop(key, None)
        if old:
            GLib.source_remove(old)

        def fire():
            self._pending_timers.pop(key, None)
            fn()
            return False

        self._pending_timers[key] = GLib.timeout_add(250, fire)

    def _apply_global_pct(self, pct: int) -> None:
        pct = self._clamp_pct(pct)
        pwm = pct_to_pwm(pct)
        self._ignore_slider_signals = True
        try:
            self.scale_global.set_value(pct)
            self.lbl_global_pct.set_label(f"{pct} % ({pwm})")
        finally:
            self._ignore_slider_signals = False

        targets = {ch["pwm_path"]: pwm for ch in self._channels}
        if not targets:
            return
        self._send_manual_targets(targets, f"Consigne globale -> {pct} % (PWM {pwm})")

    def _apply_single_pct(self, ch_id: str, pct: int) -> None:
        pct = self._clamp_pct(pct)
        pwm = pct_to_pwm(pct)
        ch = next((c for c in self._channels if c["id"] == ch_id), None)
        if not ch:
            return
        label = self._custom_names.get(ch_id) or ch_id
        self._send_manual_targets({ch["pwm_path"]: pwm}, f"{label} -> {pct} % (PWM {pwm})")

    def _send_manual_targets(self, targets: dict[str, int], log_msg: str) -> None:
        self.lbl_status.set_label(f"Application : {log_msg}…")

        def worker():
            with self._writing_lock:
                ok, msg = self._controller.set_manual_pwms(targets, self._channels)
                snap = self._controller.fetch_snapshot()
            GLib.idle_add(self._on_write_done, ok, msg, log_msg, snap)

        threading.Thread(target=worker, daemon=True).start()

    def _on_auto_clicked(self, _btn) -> None:
        self._auto_switching = True
        self.lbl_status.set_label("Passage en mode Auto (remise à 255 + restart PID)…")

        def worker():
            with self._writing_lock:
                ok, msg = self._controller.set_auto_mode(self._channels, reset_pwm=255)
                snap = self._controller.fetch_snapshot()
            GLib.idle_add(self._on_write_done, ok, msg, "Mode Auto (PID BMC) activé", snap, True)

        threading.Thread(target=worker, daemon=True).start()

    def _on_write_done(self, ok: bool, msg: str, log_msg: str, snap: dict, is_auto: bool = False) -> bool:
        if is_auto:
            self._auto_switching = False
        if ok:
            self._log(log_msg)
        else:
            self._log(f"[ERREUR] {log_msg} : {msg}")
        self._on_snapshot(snap)
        return False

    def _render_temps(self) -> None:
        _clear_container(self.temps_grid)
        for c, h in enumerate(["HWMON", "PILOTE", "SONDE", "TEMPÉRATURE"]):
            lbl = Gtk.Label(label=h, halign=Gtk.Align.START)
            lbl.add_css_class("params-title")
            self.temps_grid.attach(lbl, c, 0, 1, 1)

        for idx, t in enumerate(self._temperatures, start=1):
            self.temps_grid.attach(Gtk.Label(label=t["hwmon"], halign=Gtk.Align.START), 0, idx, 1, 1)
            self.temps_grid.attach(Gtk.Label(label=t["driver"], halign=Gtk.Align.START), 1, idx, 1, 1)
            self.temps_grid.attach(Gtk.Label(label=t["label"], halign=Gtk.Align.START), 2, idx, 1, 1)
            v_lbl = Gtk.Label(label=f"{t['temp_c']:.1f} °C", halign=Gtk.Align.START)
            v_lbl.add_css_class(
                "pill-fault" if t["temp_c"] >= self._failsafe_temp_c else ("pill-warn" if t["temp_c"] >= self._failsafe_temp_c - 10 else "pill-ok")
            )
            self.temps_grid.attach(v_lbl, 3, idx, 1, 1)

    # ── Parametres & Evenements ───────────────────────────────────────────

    def _on_filter_toggled(self, chk: Gtk.CheckButton) -> None:
        self._only_active = chk.get_active()
        theme.save_settings({"only_active": self._only_active})
        self._sync_fan_cards()

    def _on_interval_changed(self, _dd, _pspec) -> None:
        idx = self.dd_interval.get_selected()
        if 0 <= idx < len(self._intervals):
            self._interval_s = self._intervals[idx]
            theme.save_settings({"interval_s": self._interval_s})

    def _on_safety_changed(self, _w=None) -> None:
        self._failsafe_enabled = self.chk_failsafe.get_active()
        self._failsafe_temp_c = float(self.spin_failsafe.get_value())
        self._min_pwm_pct = int(self.spin_min_pct.get_value())
        self._auto_on_close = self.chk_auto_close.get_active()
        theme.save_settings(
            {
                "failsafe_enabled": self._failsafe_enabled,
                "failsafe_temp_c": self._failsafe_temp_c,
                "min_pwm_pct": self._min_pwm_pct,
                "auto_on_close": self._auto_on_close,
            }
        )

    def _on_save_connection(self, _btn) -> None:
        self._config = BMCConfig(
            host=self.ent_host.get_text().strip() or "10.5.13.177",
            user=self.ent_user.get_text().strip() or "root",
            password=self.ent_pass.get_text(),
            pid_service=self.ent_svc.get_text().strip() or "phosphor-pid-control",
        )
        theme.save_settings(
            {
                "host": self._config.host,
                "user": self._config.user,
                "password": self._config.password,
                "pid_service": self._config.pid_service,
            }
        )
        self._controller.update_config(self._config)
        self.lbl_sidebar_host.set_label(f"BMC : {self._config.user}@{self._config.host}")
        self.chart.reset()
        self._t0 = time.time()
        self._log(f"Reconnexion vers {self._config.user}@{self._config.host}")
        self._trigger_one_poll()

    def _on_detect_bmc_ip(self, _btn) -> None:
        def worker():
            ip = detect_bmc_ip_ipmitool()
            GLib.idle_add(self._on_ip_detected, ip)

        threading.Thread(target=worker, daemon=True).start()

    def _on_ip_detected(self, ip: str) -> bool:
        if ip:
            self.ent_host.set_text(ip)
            self.lbl_status.set_label(f"IP BMC détectée via ipmitool : {ip}")
            self._log(f"IP BMC détectée : {ip}")
        else:
            self.lbl_status.set_label("Impossible de détecter l'IP via ipmitool (saisir manuellement).")
        return False

    def _on_install_ssh_key(self, _btn) -> None:
        self._on_save_connection(None)
        self.lbl_status.set_label("Installation de la clé SSH sur le BMC…")

        def worker():
            ok, msg = self._controller.runner.install_ssh_key()
            GLib.idle_add(self._on_key_installed, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_key_installed(self, ok: bool, msg: str) -> bool:
        self.lbl_status.set_label(msg)
        self._log(msg if ok else f"[ERREUR CLÉ SSH] {msg}")
        return False

    def _on_close(self, _win) -> bool:
        self._stop_evt.set()
        if self._auto_on_close and not self._pid_active and self._channels:
            try:
                self._controller.set_auto_mode(self._channels, reset_pwm=255)
            except Exception:
                pass
        self._controller.runner.close_master()
        return False


class FanControlApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self) -> None:
        win = self.props.active_window
        if not win:
            win = FanControlWindow(self)
        win.present()


def main() -> int:
    app = FanControlApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
